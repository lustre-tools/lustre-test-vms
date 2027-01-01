"""Whether modules built earlier fit their kernel as it is now.

A kernel that is rebuilt, or fetched again, keeps its directory and its
release string, so neither says whether a module was built against this
build of it.  What the module's build recorded about the kernel does.
Every check of that goes through :func:`mismatch`: for a Lustre staging
or snapshot (:func:`staging_mismatch`), ZFS, MOFED kmods, kfabric and
shmrdma.ko.  ltvm_timewarp.ko needs none: both kinds of record below are
in the name of its directory.

Two kinds of record are in use:

* Lustre records the kernel's contents (:func:`contents`): digests of
  Module.symvers and .config, and which vmlinux it has.
* The others record its build generation (:func:`marks`), which changes
  when ltvm builds a kernel differently from the same inputs.  Those
  inputs, and the kernel's release, are in the module's own input_hash,
  which each builder compares itself: it covers the module's sources too.

A record from an ltvm that recorded less is judged by what it has.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .lustre_build import (
    _hash_file,
    module_btf_possible,
    read_staging_meta,
    vmlinux_id,
)
from .paths import load_meta_safe


def marks(kdir: Path) -> dict[str, Any]:
    """What a module built against the kernel in *kdir* records of it,
    beside its input_hash."""
    generation = _kernel_meta(kdir).get("build_generation")
    if generation is None:
        return {}
    return {"kernel_build_generation": generation}


def contents(kdir: Path) -> dict[str, str]:
    """The same as digests of the kernel's files, by the names a Lustre
    staging uses."""
    tree = kdir / "build-tree"
    return {
        "module_symvers_sha256": _hash_file(tree / "Module.symvers") or "",
        "kernel_config_sha256": _hash_file(tree / ".config") or "",
        "kernel_vmlinux_id": vmlinux_id(tree),
    }


def mismatch(
    record: Mapping[str, Any] | None,
    kdir: Path,
    *,
    what: str = "the module",
    built: float | None = None,
    strict: bool = False,
) -> str | None:
    """Why the module that *record* describes does not fit the kernel in
    *kdir*, or None when it does.

    *built*, when the module was built, is for a module whose records had
    no mark of the kernel until ltvm began to write one: without the
    mark, only a module older than the kernel is known not to fit.

    *strict* also refuses a Lustre that records less than one built now
    would, for a caller that can build it again at once.
    """
    record = record or {}
    since = f"since {what} was built"
    tree = kdir / "build-tree"
    if symvers := record.get("module_symvers_sha256"):
        if symvers != _hash_file(tree / "Module.symvers"):
            return f"Kernel ABI changed {since}"
        config, now = (
            record.get("kernel_config_sha256"),
            _hash_file(tree / ".config"),
        )
        if now and config != now and (config or strict):
            return f"Kernel config changed {since}"
        # The modules' BTF is split against it; "" when built without,
        # which a build that could now mount it (the link is there) fixes.
        vmlinux = record.get("kernel_vmlinux_id")
        if vmlinux != vmlinux_id(tree) and (
            vmlinux or (strict and module_btf_possible(tree))
        ):
            return f"Kernel vmlinux changed {since}"
        return None

    kernel = _kernel_meta(kdir)
    want = kernel.get("build_generation")
    got = record.get("kernel_build_generation")
    # A kernel without the mark was built before there was one.  Any
    # module fits it, so that it and its modules stay in use together.
    if want is None or got == want:
        return None
    if got is not None:
        return f"Kernel build generation changed {since}: {got}, now {want}"
    if built is not None and not _older(built, kernel.get("built_at")):
        return None
    return f"Kernel may have been rebuilt {since}, by generation {want}"


def staging_mismatch(
    staging: Path, kdir: Path, *, strict: bool = False
) -> str | None:
    """:func:`mismatch` for the Lustre staged, or snapshotted, in
    *staging*.  One that does not record its kernel does not fit."""
    meta = read_staging_meta(staging) or {}
    if not meta.get("module_symvers_sha256"):
        return "Staging does not say which kernel it was built against"
    return mismatch(meta, kdir, what="staging", strict=strict)


def _kernel_meta(kdir: Path) -> dict[str, Any]:
    meta = load_meta_safe(kdir / "meta.json")
    return meta if isinstance(meta, dict) else {}


def _older(built: float, kernel_built_at: Any) -> bool:
    """Whether a module built at *built* is older than its kernel."""
    try:
        at = datetime.fromisoformat(kernel_built_at)
    except (TypeError, ValueError):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return built < at.timestamp()
