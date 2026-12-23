"""Keep a staging tree's uncompiled files in step with their sources.

`make install` copies scripts, test-framework files, cfg/*.sh, headers
and man pages into staging verbatim.  Nothing about deploy's rebuild
decision can be trusted to notice when one of them is edited: a
`--userspace-only` deploy never rebuilds, and the full deploy's fast
path compares source mtimes against a stamp, which an mtime-preserving
copy (`cp -p`, `rsync -a`, `tar x`) or an edit that races the build
walks straight past.  Either way the old file is what reaches the VM.

So a build records which source file each uncompiled staged file came
from -- proven by identical content at install time -- and every deploy
compares the pairs by content and copies across whatever moved.  That
is cheap (a few thousand small files) and does not depend on mtimes.

Pairs only cover files staging already has.  lustre/tests/Makefile.am
also installs by wildcard (``*.d/*.ltsh``, ``except/*.ex``), which `make
install` expands when it runs, so a test file added, renamed or deleted
after the build is not in staging, or stays there, and no rebuild is
triggered (git mv keeps the mtime).  Each deploy therefore also brings
the files those wildcards cover into line with the tree, and records the
wildcards so the deploy can remove the same files from the VM.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

MANIFEST_NAME = ".ltvm-staging-sources.json"
_MANIFEST_VERSION = 1

GLOBS_NAME = ".ltvm-staging-globs.json"
_GLOBS_VERSION = 1

# A wildcard install variable of lustre/tests/Makefile.am.
_GLOB_VAR = re.compile(r"^(nobase_)?noinst_(SCRIPTS|DATA)\s*\+?=\s*(.*)$")
# Wildcards are also written into a shell script run in the VM.
_SAFE_GLOB = re.compile(r"^[A-Za-z0-9_.*-]+(/[A-Za-z0-9_.*-]+)*$")

# Directories in a Lustre tree that never hold an installed source.
_PRUNE_DIRS = frozenset(
    {
        ".git",
        ".libs",
        ".ltvm-staging",
        "autom4te.cache",
        "_lpb",
        "kconftest.dir",
    }
)

# Build output that is not ELF but is still compiled or generated.
_BUILT_SUFFIXES = (".a", ".la", ".pc", ".o", ".ko")

# Where refresh stages its temp files: beside the staging tree, never in
# it, so nothing half-written can be streamed into a VM.
_TMP_PREFIX = ".ltvm-refresh-"

# Where `make install` puts lustre/tests, for either libdir.
_STAGED_TEST_DIRS = ("usr/lib64/lustre/tests", "usr/lib/lustre/tests")

# What _reuse remembers: the stats an answer was for, and the answer.
_answers: dict[tuple[str, ...], tuple[tuple[Any, ...], bool]] = {}
_SETTLED_NS = 2_000_000_000


def _same_content(a: Path, b: Path) -> bool:
    """Byte comparison; filecmp's cache is keyed on stat, not content."""
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as fa, b.open("rb") as fb:
        while True:
            ca, cb = fa.read(65536), fb.read(65536)
            if ca != cb:
                return False
            if not ca:
                return True


def _is_built(path: Path) -> bool:
    """ELF objects, ar archives and libtool/pkg-config output."""
    if path.name.endswith(_BUILT_SUFFIXES) or ".libs" in path.parts:
        return True
    try:
        with path.open("rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return head[:4] == b"\x7fELF" or head == b"!<arch>\n"


def _git_ls(tree: Path, *extra: str) -> set[str] | None:
    """Paths ``git ls-files`` reports for ``tree``, or None if not a repo."""
    try:
        r = subprocess.run(
            ["git", "-C", str(tree), "ls-files", "-z", *extra],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    raw: object = r.stdout
    if isinstance(raw, bytes):
        raw = raw.decode(errors="replace")
    if not isinstance(raw, str):
        return None
    # ltvm's own state, in case the tree's git exclude lacks it.
    return {p for p in raw.split("\0") if p and not p.startswith(".ltvm-")}


def tracked_files(tree: Path) -> set[str] | None:
    """Files git tracks in ``tree`` (relative paths), or None."""
    return _git_ls(tree)


def _source_files(tree: Path) -> set[str] | None:
    """Tracked files plus untracked ones git does not ignore.

    Build output is ignored by the tree's .gitignore, so this is the
    source and nothing generated from it.
    """
    return _git_ls(tree, "--cached", "--others", "--exclude-standard")


def _staged_candidates(staging: Path) -> list[Path]:
    """Staged regular files that could have been installed verbatim."""
    out = []
    for dirpath, dirnames, filenames in os.walk(staging):
        d = Path(dirpath)
        rel_dir = d.relative_to(staging)
        if rel_dir == Path("lib"):
            dirnames[:] = [n for n in dirnames if n != "modules"]
        for name in filenames:
            p = d / name
            if rel_dir == Path(".") and name.startswith(".ltvm-"):
                continue
            if p.is_symlink() or not p.is_file() or _is_built(p):
                continue
            out.append(p)
    return out


def _tree_index(tree: Path) -> dict[str, list[Path]]:
    index: dict[str, list[Path]] = {}
    sources = _source_files(tree)
    if sources is not None:
        for rel in sources:
            p = tree / rel
            index.setdefault(p.name, []).append(p)
        return index
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames[:] = [n for n in dirnames if n not in _PRUNE_DIRS]
        d = Path(dirpath)
        for name in filenames:
            index.setdefault(name, []).append(d / name)
    return index


def _suffix_score(a: Path, b: Path) -> int:
    """How many trailing path components a and b share."""
    n = 0
    for x, y in zip(reversed(a.parts), reversed(b.parts)):
        if x != y:
            break
        n += 1
    return n


def build_manifest(staging: Path, tree: Path) -> dict[str, str]:
    """Map each verbatim-installed staged file to its source in tree.

    A staged file maps to the tree file with the same name and identical
    content; among several, the one sharing the most trailing path
    components wins, and a tie maps nothing, since which copy a later
    edit would land in cannot be known.  ELF files and modules are left
    out: they are compiled, and the build owns them.
    """
    index = _tree_index(tree)
    manifest: dict[str, str] = {}
    for staged in _staged_candidates(staging):
        cands = index.get(staged.name)
        if not cands:
            continue
        same = []
        for c in cands:
            try:
                if (
                    not c.is_symlink()
                    and not _is_built(c)
                    and _same_content(staged, c)
                ):
                    same.append(c)
            except OSError:
                continue
        if not same:
            continue
        rel = staged.relative_to(staging)
        scored = sorted(
            ((_suffix_score(rel, c.relative_to(tree)), c) for c in same),
            key=lambda t: t[0],
            reverse=True,
        )
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            continue
        manifest[str(rel)] = str(scored[0][1].relative_to(tree))
    return manifest


def write_manifest(staging: Path, tree: Path) -> int:
    """Record the staged-file -> source map; returns how many it holds."""
    files = build_manifest(staging, tree)
    payload = {"version": _MANIFEST_VERSION, "files": files}
    (staging / MANIFEST_NAME).write_text(
        json.dumps(payload, indent=1, sort_keys=True) + "\n"
    )
    if staged_test_roots(staging):
        write_globs(staging, tree)
    return len(files)


def read_manifest(staging: Path) -> dict[str, str] | None:
    try:
        data = json.loads((staging / MANIFEST_NAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != _MANIFEST_VERSION:
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    return {str(k): str(v) for k, v in files.items()}


def _regular(path: str) -> os.stat_result | None:
    """The stat of a regular file that is no symlink, else None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _reuse(
    files: dict[str, os.stat_result], check: Callable[..., bool]
) -> bool:
    """*check* of the content of *files*, or its last answer while none
    of their stats has changed.

    The change time is in the stat, so a copy that keeps the mtime counts
    as a change.  A file that changed in the last 2 s can change again
    under the same timestamp, so an answer about it is not kept.
    """
    began = time.time_ns()
    paths = tuple(files)
    mark = tuple(
        (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        for st in files.values()
    )
    last = _answers.get(paths)
    if last and last[0] == mark:
        return last[1]
    answer = check(*map(Path, paths))
    if all(st.st_ctime_ns < began - _SETTLED_NS for st in files.values()):
        _answers[paths] = (mark, answer)
    return answer


def _test_dir_pairs(staging: Path, tree: Path) -> dict[str, str]:
    """lustre/tests files paired by path, for staging with no manifest.

    A staging tree built before the manifest existed still gets its test
    scripts and cfg files checked, which is where edits between deploys
    mostly land.
    """
    pairs: dict[str, str] = {}
    sources = _source_files(tree)
    for rel_dir in _STAGED_TEST_DIRS:
        root = f"{staging}/{rel_dir}"
        for dirpath, _dirnames, filenames in os.walk(root):
            below = dirpath[len(root) :]
            for name in filenames:
                rel_src = f"lustre/tests{below}/{name}"
                if sources is not None and rel_src not in sources:
                    continue
                staged, src = f"{dirpath}/{name}", f"{tree}/{rel_src}"
                files = {}
                for path in (staged, src):
                    if st := _regular(path):
                        files[path] = st
                if len(files) == 2 and not any(
                    _reuse({path: st}, _is_built) for path, st in files.items()
                ):
                    pairs[f"{rel_dir}{below}/{name}"] = rel_src
    return pairs


def installed_globs(tree: Path) -> list[tuple[str, int]]:
    """The wildcards lustre/tests/Makefile.am installs, with their mode.

    Patterns are relative to lustre/tests and to the installed tests
    directory alike: nobase variables keep the path, and a pattern
    without a directory installs under its own name.  A non-nobase
    pattern with a directory installs flattened and is left out.
    """
    try:
        text = (tree / "lustre" / "tests" / "Makefile.am").read_text()
    except OSError:
        return []
    out: list[tuple[str, int]] = []
    for line in text.replace("\\\n", " ").splitlines():
        m = _GLOB_VAR.match(line.strip())
        if not m:
            continue
        nobase, kind, rhs = m.groups()
        mode = 0o755 if kind == "SCRIPTS" else 0o644
        for tok in rhs.split():
            if "*" not in tok or not _SAFE_GLOB.match(tok):
                continue
            if ".." in tok.split("/") or (not nobase and "/" in tok):
                continue
            if (tok, mode) not in out:
                out.append((tok, mode))
    return out


def glob_files(root: Path, pattern: str) -> set[str]:
    """Regular files under root matching pattern, as the shell globs it
    (no hidden names), relative to root."""
    out = set()
    for p in root.glob(pattern):
        rel = p.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if p.is_symlink() or not p.is_file():
            continue
        out.add(str(rel))
    return out


def write_globs(staging: Path, tree: Path) -> None:
    """Record the tree's install wildcards in staging, for the deploy's
    removal of the files they no longer cover from the VM."""
    globs = [g for g, _mode in installed_globs(tree)]
    payload = {"version": _GLOBS_VERSION, "globs": globs}
    text = json.dumps(payload, indent=1) + "\n"
    path = staging / GLOBS_NAME
    try:
        if path.read_text() == text:
            return
    except OSError:
        pass
    path.write_text(text)


def read_globs(staging: Path) -> list[str]:
    try:
        data = json.loads((staging / GLOBS_NAME).read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("version") != _GLOBS_VERSION:
        return []
    globs = data.get("globs")
    if not isinstance(globs, list):
        return []
    return [str(g) for g in globs if _SAFE_GLOB.match(str(g))]


def staged_test_roots(staging: Path) -> list[str]:
    """The installed tests directories staging has, staging-relative."""
    return [d for d in _STAGED_TEST_DIRS if (staging / d).is_dir()]


def wildcard_changes(
    staging: Path, tree: Path
) -> tuple[list[tuple[Path, Path, str, int]], list[tuple[Path, str]]]:
    """What staging lacks and holds beyond the tree's install wildcards.

    Returns (to add: (source, staged path, source-relative path, mode),
    to remove: (staged path, staging-relative path)).  Only files git
    knows are added, as for a build; a staged file is removed only once
    its source is gone from the tree.
    """
    globs = installed_globs(tree)
    add: list[tuple[Path, Path, str, int]] = []
    remove: list[tuple[Path, str]] = []
    if not globs:
        return add, remove
    src_root = tree / "lustre" / "tests"
    sources = _source_files(tree)
    for rel_dir in staged_test_roots(staging):
        staged_root = staging / rel_dir
        for pattern, mode in globs:
            present = glob_files(src_root, pattern)
            have = glob_files(staged_root, pattern)
            for rel in sorted(present - have):
                rel_src = f"lustre/tests/{rel}"
                if sources is not None and rel_src not in sources:
                    continue
                add.append((src_root / rel, staged_root / rel, rel_src, mode))
            for rel in sorted(have - present):
                staged = staged_root / rel
                remove.append((staged, str(staged.relative_to(staging))))
    return add, remove


def needs_refresh(staging: Path, tree: Path) -> bool:
    """Whether :func:`refresh` would change anything in staging."""
    if stale_sources(staging, tree):
        return True
    add, remove = wildcard_changes(staging, tree)
    if add or remove:
        return True
    if not staged_test_roots(staging):
        return False
    want = [g for g, _mode in installed_globs(tree)]
    return not (staging / GLOBS_NAME).is_file() or read_globs(staging) != want


def source_pairs(staging: Path, tree: Path) -> dict[str, str]:
    """Every staged file -> source pair a deploy should keep in step."""
    pairs = _test_dir_pairs(staging, tree)
    manifest = read_manifest(staging)
    if manifest:
        pairs.update(manifest)
    return pairs


def _replace_from(
    src: Path, dest: Path, tmp_dir: Path, mode: int | None = None
) -> None:
    """Copy src over dest atomically, keeping dest's mode unless given."""
    if mode is None:
        mode = dest.stat().st_mode & 0o7777
    fd, tmp_str = tempfile.mkstemp(dir=str(tmp_dir), prefix="f.")
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, mode)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def stale_sources(staging: Path, tree: Path) -> list[tuple[Path, Path, str]]:
    """The staged copies whose source differs: (source, staged copy,
    source-relative path).  A source that is gone is left alone: it may
    be a generated file that `make clean` removed."""
    stale = []
    for rel_staged, rel_src in sorted(source_pairs(staging, tree).items()):
        staged, src = f"{staging}/{rel_staged}", f"{tree}/{rel_src}"
        staged_st, src_st = _regular(staged), _regular(src)
        if staged_st is None or src_st is None:
            continue
        if not _reuse({staged: staged_st, src: src_st}, _same_content):
            stale.append((Path(src), Path(staged), rel_src))
    return stale


def refresh(staging: Path, tree: Path) -> list[str]:
    """Bring staged copies up to date with their sources, by content.

    Also adds the test files the tree's install wildcards now cover and
    removes those they no longer do (see :func:`wildcard_changes`).

    Returns the source-relative paths copied in, and the staged paths
    removed with " (removed)" after them.  Raises OSError if a staged
    file cannot be rewritten, since carrying on would deploy the stale
    copy.
    """
    refreshed: list[str] = []
    stale = stale_sources(staging, tree)
    add, remove = wildcard_changes(staging, tree)
    if stale or add:
        # Same filesystem as staging, so the rename is atomic, but
        # outside the tree deploy streams.
        tmp_dir = Path(
            tempfile.mkdtemp(dir=str(staging.parent), prefix=_TMP_PREFIX)
        )
        try:
            for src, staged, rel_src in stale:
                _replace_from(src, staged, tmp_dir)
                refreshed.append(rel_src)
            for src, staged, rel_src, mode in add:
                staged.parent.mkdir(parents=True, exist_ok=True)
                _replace_from(src, staged, tmp_dir, mode)
                refreshed.append(rel_src)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    for staged, rel_staged in remove:
        staged.unlink()
        refreshed.append(f"{rel_staged} (removed)")
    if staged_test_roots(staging):
        write_globs(staging, tree)
    return refreshed


def describe(refreshed: list[str]) -> str:
    """Human line for what :func:`refresh` did."""
    return (
        f"  Refreshed {len(refreshed)} staged file(s) from source: "
        + sample(refreshed)
    )


def sample(paths: list[str], n: int = 5) -> str:
    shown = ", ".join(paths[:n])
    return shown if len(paths) <= n else f"{shown} (+{len(paths) - n} more)"
