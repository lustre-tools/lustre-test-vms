"""Lustre source provenance for portable setups. No source leaves the host."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from .build_check import BuildCheckError, _tracked_and_new

UPSTREAM = "git://git.whamcloud.com/fs/lustre-release.git"
PUBLIC = {
    UPSTREAM,
    "https://git.whamcloud.com/fs/lustre-release.git",
    "https://github.com/lustre/lustre-release.git",
}
ATTACHMENT = {"kind": "attachment", "file": "lustre-source.tar.gz"}


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
        timeout=30,
    ).stdout.strip()


def source_files(tree: Path) -> list[Path]:
    if (tree / ".git").exists():
        try:
            files = {Path(os.fsdecode(n)) for n in _tracked_and_new(tree)}
            version = Path("LUSTRE-VERSION-FILE")
            if (tree / version).is_file():
                files.add(version)
            return sorted(files)
        except BuildCheckError as e:
            raise ValueError(str(e)) from e
    return sorted(
        p.relative_to(tree)
        for p in tree.rglob("*")
        if (p.is_symlink() or p.is_file())
        and not p.relative_to(tree).parts[0].startswith(".ltvm-")
    )


def tree_hash(tree: Path, files: list[Path]) -> str:
    h = hashlib.sha256()
    for name in files:
        path = tree / name
        h.update(os.fsencode(name) + b"\0")
        if path.is_symlink():
            h.update(b"l" + os.fsencode(os.readlink(path)) + b"\0")
        elif path.is_file():
            h.update(b"x" if path.stat().st_mode & 0o111 else b"f")
            h.update(bytes.fromhex(file_hash(path)))
        else:
            raise ValueError(f"unsupported source file {name}")
    return h.hexdigest()


def identify(tree: Path) -> dict[str, str]:
    """Only advertise commits reachable from an upstream tracking branch."""
    if not (tree / ".git").exists():
        return ATTACHMENT.copy()
    try:
        head = _git(tree, "rev-parse", "HEAD")
        status = _git(
            tree,
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--",
            ".",
            ":(exclude).ltvm-*",
        )
        if not status and "origin" in _git(tree, "remote").splitlines():
            repo = _git(tree, "remote", "get-url", "origin")
            if repo in PUBLIC and _git(
                tree,
                "for-each-ref",
                "--count=1",
                "--format=%(refname)",
                "--contains",
                head,
                "refs/remotes/origin/",
            ):
                return dict(kind="git", repo=repo, commit=head)
        return {
            **ATTACHMENT,
            "tree_sha256": tree_hash(tree, source_files(tree)),
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return ATTACHMENT.copy()


def deployed_id(path: Path) -> str:
    try:
        if not path.is_dir():
            return ""
        return tree_hash(path, source_files(path))
    except (OSError, ValueError):
        return ""


def deployment(
    tree: Path,
    meta: dict[str, Any] | None,
    *,
    stage_id: str = "",
    zfs_id: str = "",
    bundled: bool = False,
    userspace: bool = False,
    configure: str | None = None,
    backend: str | None = None,
    ost_count: int | None = None,
    unsupported: bool = False,
) -> str:
    """Stored with the VM, so later builds in the same checkout cannot change it."""
    info: dict[str, Any] = {"kind": "bundled" if bundled else "build"}
    if not bundled:
        recorded = (meta or {}).get("setup_source")
        # Scripts can be refreshed independently of the compiled modules.
        info["source"] = (
            recorded
            if recorded and not userspace and recorded == identify(tree)
            else ATTACHMENT
        )
        flags = (meta or {}).get("setup_configure")
        if flags is None and configure:
            try:
                flags = shlex.split(configure)
            except ValueError:
                unsupported = True
        if flags:
            info["configure"] = flags
        if meta:
            if meta.get("setup_version"):
                info["version"] = meta["setup_version"]
            if meta.get("zfs_version"):
                info["zfs_version"] = meta["zfs_version"]
            unsupported |= bool(meta.get("dkms") or meta.get("lnds"))
    return json.dumps(
        dict(
            stage_id=stage_id if not userspace else "",
            zfs_id=zfs_id,
            lustre=info,
            backend=backend or "ldiskfs",
            ost_count=ost_count or 0,
            unsupported=unsupported,
        ),
        separators=(",", ":"),
    )


def save_source(tree: Path, path: Path, expected: str) -> None:
    files = source_files(tree)
    if not expected or tree_hash(tree, files) != expected:
        raise ValueError(
            "cannot verify the original build tree for this attachment"
        )
    with tarfile.open(path, "x:gz", dereference=False) as archive:
        for name in files:
            archive.add(tree / name, arcname=str(name), recursive=False)


def unpack_source(path: Path, dest: Path, expected: str) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise ValueError(
            "source archives require Python with tarfile.data_filter"
        )
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            parts = Path(member.name).parts
            if not parts and member.isdir():
                continue
            if not parts or ".git" in parts or parts[0].startswith(".ltvm-"):
                raise ValueError(
                    f"unexpected source archive entry {member.name!r}"
                )
            archive.extract(member, dest, filter="data")
    if expected and tree_hash(dest, source_files(dest)) != expected:
        raise ValueError("source attachment does not match tree_sha256")


def checkout(source: dict[str, str], dest: Path) -> None:
    repo = source["repo"]
    if repo not in PUBLIC:
        raise ValueError("supply --lustre-tree for a non-upstream repository")
    commit = source["commit"]
    if not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("expected a full git commit")
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", repo],
        ["fetch", "--tags", "origin", f"{commit}:refs/remotes/origin/imported"],
        ["checkout", "-q", "--detach", commit],
    ):
        subprocess.run(
            ["git", "-C", str(dest), *args],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=900,
        )
