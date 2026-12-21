"""The version a Lustre build carries, decided on the host.

Lustre's configure takes its version from LUSTRE-VERSION-GEN, which runs
``git describe`` and falls back to LUSTRE-VERSION-FILE and then to a
hard-coded DEFAULT_VERSION.  Inside the build container that describe
fails for a git worktree (its ``.git`` names a gitdir under the main
repository, which is not mounted) and for a rootful build of a tree the
container's root does not own (git's safe.directory check).  The build
then silently carries DEFAULT_VERSION, and every test gated on a newer
version skips.

So the host runs the same describe and writes LUSTRE-VERSION-FILE, which
LUSTRE-VERSION-GEN reads whenever its own describe fails.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

VERSION_FILE = "LUSTRE-VERSION-FILE"
VERSION_GEN = "LUSTRE-VERSION-GEN"


@dataclass(frozen=True)
class LustreVersion:
    version: str | None
    # "git", "file" (LUSTRE-VERSION-FILE, e.g. a release tarball) or
    # "default" (nothing could tell; the build gets DEFAULT_VERSION).
    source: str
    default: str | None
    reason: str = ""


def _git(tree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # safe.directory: under sudo the tree belongs to someone else.
    # GIT_OPTIONAL_LOCKS=0: status must not rewrite the index, which
    # would leave it root-owned under sudo.
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(tree), *args],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        check=False,
    )


def git_version(tree: Path) -> tuple[str | None, str]:
    """What LUSTRE-VERSION-GEN derives from git, or (None, why not)."""
    if not (tree / ".git").exists():
        return None, f"{tree} is not a git checkout"
    try:
        r = _git(tree, "describe", "--match", "[0-9]*", "--abbrev=7", "HEAD")
    except OSError as e:
        return None, f"cannot run git: {e}"
    vn = r.stdout.strip()
    if r.returncode != 0 or not vn or "\n" in vn:
        err = r.stderr.strip().splitlines()
        return None, "git describe failed: " + (err[-1] if err else "no output")
    st = _git(tree, "status", "--porcelain", "--untracked-files=no")
    if st.returncode == 0 and st.stdout.strip():
        vn += "-dirty"
    return vn.replace("-", "_"), ""


def default_version(tree: Path) -> str | None:
    try:
        text = (tree / VERSION_GEN).read_text()
    except OSError:
        return None
    m = re.search(r"^DEFAULT_VERSION=(\S+)", text, re.MULTILINE)
    return m.group(1) if m else None


def read_version_file(tree: Path) -> str | None:
    try:
        text = (tree / VERSION_FILE).read_text()
    except OSError:
        return None
    m = re.match(r"LUSTRE_VERSION = (\S+)", text)
    return m.group(1) if m else None


def pin_version(tree: Path) -> LustreVersion:
    """Decide the build's version and write it where configure finds it."""
    pin = describe_version(tree)
    if pin.source == "git" and read_version_file(tree) != pin.version:
        (tree / VERSION_FILE).write_text(f"LUSTRE_VERSION = {pin.version}\n")
    return pin


def describe_version(tree: Path) -> LustreVersion:
    """The version a build of *tree* would carry, decided as pin_version
    does it, without writing LUSTRE-VERSION-FILE."""
    default = default_version(tree)
    version, why = git_version(tree)
    if version is not None:
        return LustreVersion(version, "git", default)
    from_file = read_version_file(tree)
    if from_file is not None:
        return LustreVersion(from_file, "file", default)
    return LustreVersion(None, "default", default, why)


def version_warning(tree: Path) -> str | None:
    """What a deploy that skips the build says about *tree*'s version:
    undetermined, older than the tree itself says it is, or a release
    other than the last build's (tags fetched since); None when it is
    fine."""
    pin = describe_version(tree)
    if pin.source == "default":
        return undetermined_warning(pin)
    if warning := stale_tags_warning(tree, pin):
        return warning
    built = configured_version(tree)
    if built and pin.version and release_of(built) != release_of(pin.version):
        return (
            f"--- WARNING: the staged build of {tree} is {built}, but git "
            f"now describes the tree as {pin.version}.\n"
            f"    A deploy ships the build, so version-gated tests see "
            f"{release_of(built)}.\n"
            f"    Fix: `ltvm build lustre` before deploying (the staging "
            f"looks current because no source changed)."
        )
    return None


def tree_version(tree: Path) -> str | None:
    """The version a build of *tree* would carry, as pin_version decides
    it, without writing anything: git's, else LUSTRE-VERSION-FILE's,
    else DEFAULT_VERSION's."""
    version, _ = git_version(tree)
    return version or read_version_file(tree) or default_version(tree)


_RELEASE_RE = re.compile(r"^v?(\d+)[._](\d+)[._](\d+)")


def release_of(version: str | None) -> str | None:
    """MAJOR.MINOR.PATCH of a version (2.17.50 of 2.17.50_123_gabcdef1),
    or None."""
    m = _RELEASE_RE.match(version or "")
    return ".".join(m.groups()) if m else None


def configure_is_stale(tree: Path, pin: LustreVersion) -> bool:
    """Whether <tree>/configure was generated for another version.

    The version reaches configure through m4_esyscmd, which autoconf
    cannot track, so autogen.sh keeps the old one (and autom4te.cache)
    until they are removed.
    """
    try:
        text = (tree / "configure").read_text(errors="replace")
    except OSError:
        return False
    m = re.search(r"^PACKAGE_VERSION='([^']*)'", text, re.MULTILINE)
    return bool(pin.version and m and m.group(1) != pin.version)


_VERSION_HOMES = {
    "config.h": "VERSION",
    "include/lustre_build_version.h": "PACKAGE_VERSION",
}


def configured_version_in(tree: Path, name: str) -> str | None:
    """The version *name* (a key of _VERSION_HOMES) holds, if any."""
    try:
        text = (tree / name).read_text()
    except OSError:
        return None
    macro = _VERSION_HOMES[name]
    m = re.search(rf'^#define {macro} "([^"]*)"', text, re.MULTILINE)
    return m.group(1) if m else None


def configured_version(tree: Path) -> str | None:
    """The version configure baked into the tree, if any.

    Trees with LU-21490 keep it out of config.h, in
    include/lustre_build_version.h.
    """
    for name in _VERSION_HOMES:
        v = configured_version_in(tree, name)
        if v is not None:
            return v
    return None


def undetermined_warning(pin: LustreVersion) -> str:
    return (
        f"--- WARNING: cannot determine the Lustre version "
        f"({pin.reason}).\n"
        f"    The build will report LUSTRE-VERSION-GEN's default "
        f"{pin.default or '(unknown)'}, and tests gated on a newer "
        f"version will skip.\n"
        f"    Fix: build from a checkout with its tags (git fetch --tags, "
        f"or deepen a shallow clone)."
    )


def _release_numbers(version: str | None) -> tuple[int, ...] | None:
    release = release_of(version)
    return tuple(int(x) for x in release.split(".")) if release else None


def stale_tags_warning(tree: Path, pin: LustreVersion) -> str | None:
    """A warning when git describes *tree* as an older release than its
    own LUSTRE-VERSION-GEN's DEFAULT_VERSION, which each release tag's
    commit sets: the checkout lacks that tag.  None when the version
    came from elsewhere or looks current.  Local only: no fetch."""
    if pin.source != "git":
        return None
    have = _release_numbers(pin.version)
    want = _release_numbers(pin.default)
    if have is None or want is None or have >= want:
        return None
    tag = "v" + "_".join(str(x) for x in want)
    return (
        f"--- WARNING: git describes {tree} as {pin.version}, older than "
        f"its LUSTRE-VERSION-GEN's {pin.default}.\n"
        f"    The checkout lacks the {pin.default} tag ({tag}), so the "
        f"build reports {release_of(pin.version)} and tests gated on a "
        f"newer version skip.\n"
        f"    Fix: git -C {tree} fetch --tags, then `ltvm build lustre` "
        f"(a deploy keeps a staging built before the fetch)."
    )


def check_configured(tree: Path, pin: LustreVersion) -> list[str]:
    """Lines to print after a build about the version it carries."""
    built = configured_version(tree)
    if built is None:
        return []
    if pin.source == "default":
        return [undetermined_warning(pin)]
    # Editing a file flips _dirty without anyone wanting a reconfigure.
    if built.removesuffix("_dirty") == (pin.version or "").removesuffix(
        "_dirty"
    ):
        return [f"  Lustre version: {built}"]
    if built == pin.default:
        return [
            f"--- WARNING: Lustre was configured as the default version "
            f"{built}, not {pin.version}.\n"
            f"    Tests gated on a newer version will skip.  Rebuild "
            f"with --force."
        ]
    return [
        f"  Lustre version: {built} (HEAD is {pin.version}; configure has "
        f"not re-run since -- rebuild with --force to refresh it)"
    ]


# --- refreshing the version of an already configured tree -------------

# What configure derives from the version (config/lustre-version.m4).
# MAJOR, MINOR and PATCH are left out: refresh_configured_version
# reconfigures when they change.
_VERSION_MACROS = frozenset(
    {
        "VERSION",
        "PACKAGE_VERSION",
        "PACKAGE_STRING",
        "LUSTRE_VERSION_STRING",
        "LUSTRE_FIX",
    }
)
_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")
_FIX_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-._][a-z]*([0-9]+))?")


def version_numbers(version: str) -> tuple[int, int, int, int] | None:
    """MAJOR, MINOR, PATCH and FIX as lustre-version.m4 derives them."""
    m = _VERSION_RE.match(version)
    f = _FIX_RE.match(version)
    if not m or not f:
        return None
    return (int(m[1]), int(m[2]), int(m[3]), int(f[1] or 0))


def _logical_lines(text: str) -> list[str]:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    return text.replace("\\\n", " ").splitlines()


def version_users(tree: Path, names: frozenset[str] | None = None) -> list[str]:
    """The tracked C sources and headers whose code uses the version.

    A macro defined from one of *names* (LIBCFS_VERSION,
    LUSTRE_VERSION_CODE) joins them.  Preprocessor conditionals do not
    count: refresh_configured_version only runs where none can change.
    """
    r = _git(tree, "ls-files", "-z", "--", "*.c", "*.h")
    if r.returncode != 0:
        raise OSError(f"git ls-files failed in {tree}: {r.stderr.strip()}")
    files: dict[str, list[str]] = {}
    for rel in r.stdout.split("\0"):
        if not rel:
            continue
        try:
            files[rel] = _logical_lines(
                (tree / rel).read_text(errors="replace")
            )
        except OSError:
            continue
    define = re.compile(r"\s*#\s*define\s+(\w+)(.*)")
    directive = re.compile(r"\s*#")
    defines = [
        (m[1], set(re.findall(r"\w+", m[2])))
        for lines in files.values()
        for ln in lines
        if (m := define.match(ln))
    ]
    found = set(names or _VERSION_MACROS)
    grew = True
    while grew:
        grew = False
        for name, words in defines:
            if name not in found and words & found:
                found.add(name)
                grew = True
    return sorted(
        rel
        for rel, lines in files.items()
        if any(
            not directive.match(ln) and found & set(re.findall(r"\w+", ln))
            for ln in lines
        )
    )


# git grep -E takes POSIX classes everywhere; macOS's regex has no \s.
_S = "[[:space:]]*"


def _thresholds_between(
    tree: Path, nums: tuple[int, int, int, int], lo: int, hi: int
) -> list[str]:
    """OBD_OCD_VERSION(MAJOR, MINOR, PATCH, F) in the tree for this
    release with lo < F <= hi: a comparison a FIX change can flip."""
    r = _git(
        tree,
        "grep",
        "-n",
        "-E",
        rf"OBD_OCD_VERSION\({_S}{nums[0]}{_S},{_S}{nums[1]}{_S},{_S}{nums[2]}"
        rf"{_S},{_S}[0-9]+{_S}\)",
        "--",
        "*.c",
        "*.h",
    )
    hits = []
    for ln in r.stdout.splitlines():
        m = re.search(r",\s*([0-9]+)\s*\)", ln)
        if m and lo < int(m[1]) <= hi:
            hits.append(ln)
    return hits


def _replace_keeping_mtime(path: Path, text: str) -> None:
    st = path.stat()
    tmp = path.with_name(f".{path.name}.ltvm-{os.getpid()}")
    tmp.write_text(text)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)


# The sources refresh_configured_version rebuilds: those that show the
# version at run time.  obdclass serves `lctl get_param version` and the
# version ioctl; the rest are the userspace tools and their libraries.
VISIBLE_PREFIXES = (
    "lustre/obdclass/obd_sysfs.c",
    "lustre/obdclass/class_obd.c",
    "lib/",
    "lustre/utils/",
    "lnet/utils/",
)


def refresh_configured_version(tree: Path, pin: LustreVersion) -> bool:
    """Bring a configured tree's version up to *pin* without configure.

    A build that skips configure keeps the version of the last one, so
    its modules and tools report an old commit.  When only the commit
    part moved, the new version is written into config.h and
    config.status (or LU-21490's lustre_build_version.h) with their
    times kept, since every object depends on config.h and a newer one
    rebuilds the whole tree.  Only the sources that show the version at
    run time are touched for make to rebuild (:data:`VISIBLE_PREFIXES`):
    obdclass's version file and ioctl (``lctl get_param version``) and
    the userspace tools (``lctl --version``, ``lfs --version``,
    mkfs.lustre, mount.lustre).  Everything else that compiles the
    version in (each module's MODULE_VERSION, so modinfo, and the
    version sent in connect data) keeps the old one until the next real
    configure.

    Returns True when configure must run instead: the release number
    changed, or the fix level crossed a version comparison in the code.
    A change of _dirty alone is left be, as a file edit should not
    rebuild anything.
    """
    built = configured_version(tree)
    new = pin.version
    if pin.source != "git" or not new or not built:
        return False
    if built.removesuffix("_dirty") == new.removesuffix("_dirty"):
        return False
    old_n, new_n = version_numbers(built), version_numbers(new)
    if old_n is None or new_n is None or old_n[:3] != new_n[:3]:
        print(f"  Lustre version changed ({built} -> {new}), reconfiguring")
        return True
    header = tree / "include" / "lustre_build_version.h"
    # LU-21490 derives FIX without describe's suffix: it cannot move here
    in_header = configured_version_in(tree, "config.h") is None
    lo, hi = sorted((old_n[3], new_n[3]))
    if not in_header and (lo == 0 or _thresholds_between(tree, new_n, lo, hi)):
        print(
            f"  Lustre fix level changed ({built} -> {new}) across a "
            f"version check, reconfiguring"
        )
        return True
    fix_old, fix_new = f" {old_n[3]}", f" {new_n[3]}"
    status = tree / "config.status"
    targets = [status, header if in_header else tree / "config.h"]
    for path in targets:
        try:
            text = path.read_text()
        except OSError:
            if path is status:
                continue
            print(f"  Cannot read {path}, reconfiguring")
            return True
        text = text.replace(built, new)
        text = re.sub(
            r'^(D\["LUSTRE_FIX"\]=")' + re.escape(fix_old) + '"',
            lambda m: m[1] + fix_new + '"',
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(
            rf"^(#define LUSTRE_FIX) {old_n[3]}$",
            rf"\1 {new_n[3]}",
            text,
            flags=re.MULTILINE,
        )
        _replace_keeping_mtime(path, text)
    try:
        users = [
            u for u in version_users(tree) if u.startswith(VISIBLE_PREFIXES)
        ]
    except OSError as e:
        print(f"  {e}, reconfiguring")
        return True
    for rel in users:
        try:
            os.utime(tree / rel)
        except OSError:
            pass
    print(
        f"  Lustre version: {built} -> {new} without configure, in lctl "
        f"get_param version and the tools ({len(users)} sources rebuilt); "
        f"modinfo keeps {built} until configure runs"
    )
    return False
