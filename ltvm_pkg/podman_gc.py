"""The podman images ltvm builds and then leaves behind.

Every container build tags ``ltvm-build-<target>[-<arch>][-<variant>]``
and every image build ``ltvm-image-<target>[-<arch>][-<variant>]``, plus
``<that>-final-<hex>`` when it injects a kernel's modules.  Three kinds of
them are dead weight, a few GB each:

- the image a rebuild moved a tag off, whose layers stay untagged;
- ``-final-<hex>``, which only the export that follows its build reads
  (plain ``-final`` before the tag was made per build);
- tags of a target, arch or variant no longer in targets.yaml.

Builds drop the first two themselves (:class:`Superseded`,
:func:`discard`), or put them on a list for the next one while another
ltvm uses the store (podman_store).  ``ltvm clean`` offers all three,
the first from that list (:func:`dead_tags`).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import podman_store

log = logging.getLogger(__name__)

_PREFIXES = ("ltvm-build-", "ltvm-image-")
_ARCHES = ("x86_64", "aarch64")
_FINAL_RE = re.compile(r"-final(-[0-9a-f]{8})?$")
_ID_RE = re.compile(r"[0-9a-f]{64}")


def _podman(*args: str) -> str | None:
    """Run podman; its stdout, or None when it failed or is missing."""
    from ltvm_pkg.host_setup import hold_podman_usage

    hold_podman_usage()
    try:
        r = subprocess.run(["podman", *args], capture_output=True, text=True)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def image_id(tag: str) -> str | None:
    """The image *tag* names, or None when there is none."""
    out = _podman("image", "inspect", "--format", "{{.Id}}", tag)
    return (out or "").strip() or None


def final_image_tag(tag: str) -> str:
    """A tag for one image build's kernel-module stage on top of *tag*."""
    return f"{tag}-final-{secrets.token_hex(4)}"


def _inspect(ref: str) -> dict[str, Any] | None:
    try:
        rows = json.loads(_podman("image", "inspect", ref) or "[]")
    except ValueError:
        return None
    return rows[0] if rows and isinstance(rows[0], dict) else None


def _rmi(ref: str) -> bool:
    if not _ID_RE.fullmatch(ref):
        if _podman("rmi", ref) is not None:
            return True
        repos = _podman("images", "--format", "{{.Repository}}")
        return repos is not None and f"localhost/{ref}" not in repos.split()
    image = _inspect(ref)
    if image is None:
        # Gone already, unless podman could not be asked.
        ids = _podman("images", "--all", "--quiet", "--no-trunc")
        return ids is not None and ref not in ids
    # `podman rmi ID` takes an image's only tag with it, and a rebuild
    # from cache can have given a superseded image a tag again.
    if image.get("RepoTags"):
        return True
    if _podman("rmi", ref) is None:
        return False
    log.info("Removed superseded image %s", ref[:12])
    return True


def remove_tag(ref: str) -> bool:
    """``podman rmi`` a tag, or an image id that no tag names; False,
    quietly, when podman refuses.  Under :func:`podman_store.removing`."""
    if not _rmi(ref):
        return False
    podman_store.update_pending(drop=[ref])
    return True


def discard(*refs: str) -> None:
    """Remove *refs* and what earlier calls left.  Once another ltvm
    uses the store, leave the rest for a later call or `ltvm clean`."""
    pending = podman_store.update_pending(add=refs)
    tried: set[str] = set()
    while todo := [r for r in pending if r not in tried]:
        with podman_store.removing() as why_not:
            if why_not:
                log.info(
                    "Left %d podman image(s) to remove later: another ltvm "
                    "is building, loading or removing some",
                    len(todo),
                )
                return
            remove_tag(todo[0])
        tried.add(todo[0])
        # With what others left meanwhile because of this removal.
        pending = list(
            dict.fromkeys([*pending, *podman_store.update_pending()])
        )


class Superseded:
    """Images that the builds noted here move tags off.

    :meth:`note` each tag before the ``podman build`` that retags it,
    then :meth:`drop` once the whole build has succeeded.  Removal is
    newest first, so a variant image goes before the base it was built
    from, and without ``-f``: podman keeps an image a container or
    another tag still uses.
    """

    def __init__(self) -> None:
        self._noted: list[tuple[str, str]] = []

    def note(self, tag: str) -> None:
        old = image_id(tag)
        if old is not None:
            self._noted.append((tag, old))

    def drop(self) -> None:
        discard(
            *(old for tag, old in reversed(self._noted) if image_id(tag) != old)
        )
        self._noted.clear()


@dataclass
class TagInfo:
    tag: str  # without localhost/ and :latest; the id of an untagged image
    size: int
    created: float  # epoch seconds

    @property
    def label(self) -> str:
        return self.tag[:12] if _ID_RE.fullmatch(self.tag) else self.tag


def ltvm_tags() -> list[TagInfo]:
    """Every ltvm-build-* and ltvm-image-* tag in this user's store."""
    try:
        rows = json.loads(_podman("images", "--format", "json") or "[]")
    except ValueError:
        return []
    found: list[TagInfo] = []
    for row in rows:
        for name in row.get("Names") or []:
            bare = name.removeprefix("localhost/")
            if ":" in bare:
                bare, version = bare.rsplit(":", 1)
                if version != "latest":
                    continue
            if bare.startswith(_PREFIXES):
                found.append(
                    TagInfo(
                        tag=bare,
                        size=int(row.get("Size") or 0),
                        created=float(row.get("Created") or 0),
                    )
                )
    return found


def expected_tags() -> set[str]:
    """Every tag a target, arch and variant in targets.yaml builds."""
    from .image_build import _container_image_tag
    from .target_config import (
        DEFAULT_VARIANT,
        TargetConfig,
        build_container_tag,
        list_targets,
    )

    tags: set[str] = set()
    for name in list_targets():
        for arch in _ARCHES:
            try:
                tc = TargetConfig(name, arch=arch)
            except Exception:
                continue
            image_tag = _container_image_tag(tc)
            tags.add(image_tag)
            for variant in [DEFAULT_VARIANT, *tc._variants]:
                tags.add(build_container_tag(name, arch, variant))
                if variant != DEFAULT_VARIANT:
                    tags.add(f"{image_tag}-{variant}")
    return tags


def left_behind() -> list[tuple[TagInfo, str]]:
    """The untagged images that :func:`discard` left for later."""
    left: list[tuple[TagInfo, str]] = []
    for ref in podman_store.update_pending():
        image = _inspect(ref) if _ID_RE.fullmatch(ref) else None
        if image is None or image.get("RepoTags"):
            continue
        try:
            # UTC, to the nanosecond, which Python 3.10 cannot parse.
            created = datetime.fromisoformat(
                image["Created"][:19] + "+00:00"
            ).timestamp()
        except (KeyError, TypeError, ValueError):
            created = 0.0
        info = TagInfo(ref, int(image.get("Size") or 0), created)
        left.append((info, "a rebuild replaced it"))
    return left


def dead_tags() -> list[tuple[TagInfo, str]]:
    """The ltvm tags nothing builds on or from, and the replaced images
    a build left behind, with the reason."""
    dead = left_behind()
    tags = ltvm_tags()
    if not tags:
        return dead
    expected = expected_tags()
    for t in tags:
        if t.tag.startswith("ltvm-image-") and _FINAL_RE.search(t.tag):
            dead.append(
                (t, "image build's export stage; nothing reads it after")
            )
        elif t.tag not in expected:
            dead.append(
                (t, "no target, arch or variant in targets.yaml builds it")
            )
    return dead
