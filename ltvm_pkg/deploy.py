"""Deploy Lustre staging tree to a running VM.

Shared by single-node deploy (cli.py cmd_deploy) and
multi-node cluster deploy (vm_cluster.py).
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO

from . import (
    artifact_lock,
    fast_copy,
    nvme_pi,
    sizes,
    staging_sources,
    vm_claim,
    vm_net,
)
from .paths import read_modinfo_field
from .vm_net import (
    SSH_CONNECT_RETRY_DELAYS,
    SSH_KEEPALIVE_OPTS,
    SshTimeout,
    fork_source_ssh,
    run_ssh,
    ssh_never_connected,
    sshpass_ssh_argv,
)
from .vm_state import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    VMInfo,
    VMNotFound,
    lustre_libdir,
)

DEPLOY_TIMEOUT_ENV = "LTVM_DEPLOY_TIMEOUT"
# A deploy's guest steps are short (depmod, ldconfig, rewriting
# cfg/local.sh) but a guest on a host at load 60 has taken over a minute
# for depmod alone.  A dead guest fails sooner, through ssh's keepalives.
DEFAULT_STEP_TIMEOUT = 600


def step_timeout() -> int:
    """Seconds one guest step of a deploy may take.

    Also how long the tree transfer may go without moving a byte.
    LTVM_DEPLOY_TIMEOUT overrides it.
    """
    raw = os.environ.get(DEPLOY_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
        print(
            f"warning: ignoring {DEPLOY_TIMEOUT_ENV}={raw!r}: not a whole "
            f"number of seconds > 0",
            file=sys.stderr,
        )
    return DEFAULT_STEP_TIMEOUT


def timeout_hint() -> str:
    return f"raise {DEPLOY_TIMEOUT_ENV}=<seconds> on a slow host"


def llmount_timeout(targets: int, *, zfs: bool = False) -> int:
    """A time limit for llmount.sh that grows with what it formats.

    Each target is formatted and mounted in turn, and on ZFS each is a
    zpool create as well: 1 MDT and 4 OSTs took 10 minutes on a loaded
    host.  The framework's own default is 1 MDT and 2 OSTs.
    """
    per_target = 180 if zfs else 60
    return 180 + per_target * (targets or 3)


_CHUNK = 1 << 20


def _compressor() -> list[str]:
    # pigz writes the same format on every core; gzip -1 alone is about
    # 100 MB/s, as fast as ssh to a VM on an idle host.
    return [shutil.which("pigz") or "gzip", "-1", "-c"]


class _NotConnected(RuntimeError):
    pass


def _stream_tree(
    vm: VMInfo, tree: Path, *, exclude_modules: bool = False
) -> None:
    """_stream_tree_once, again when its ssh never got in."""
    for delay in SSH_CONNECT_RETRY_DELAYS:
        try:
            _stream_tree_once(vm, tree, exclude_modules=exclude_modules)
            return
        except _NotConnected as e:
            print(f"{e}; retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)
    try:
        _stream_tree_once(vm, tree, exclude_modules=exclude_modules)
    except _NotConnected as e:
        raise RuntimeError(str(e)) from None


def _tar_create_argv(tree: Path) -> tuple[list[str], dict[str, str] | None]:
    """``tar cf - -C tree`` for the host, and the environment to run it in.

    macOS's bsdtar, given a file with xattrs -- and APFS gives every file
    com.apple.provenance -- writes an AppleDouble ``._name`` entry beside
    it and pax xattr headers GNU tar warns about.  Unpacked in the guest
    those are real files: a ``._libcfs.ko`` that depmod fails on with
    "Exec format error", and a ``._`` twin of every script and binary in
    the tree (over 1300 per deploy).  The flags are bsdtar's own, so it
    is called by path; a Homebrew GNU tar first on PATH would refuse
    them.  image_build and build_volumes do the same.
    """
    from .build_volumes import BSDTAR
    from .host_setup import is_macos

    if not is_macos():
        return ["tar", "cf", "-", "-C", str(tree)], None
    return (
        [
            BSDTAR,
            "--no-mac-metadata",
            "--no-xattrs",
            "-cf",
            "-",
            "-C",
            str(tree),
        ],
        {**os.environ, "COPYFILE_DISABLE": "1"},
    )


def _stream_tree_once(
    vm: VMInfo, tree: Path, *, exclude_modules: bool = False
) -> None:
    """tar | gzip | ssh a DESTDIR tree into the VM's /.

    ``exclude_modules`` drops lib/modules/ so kernel modules already in
    the VM are not overwritten (the --userspace-only path; depmod is
    skipped for it too).

    The stream goes through this process so that the limit is on
    progress rather than on the whole transfer: a 380 MB staging takes
    minutes to cross ssh on a loaded host, so any fixed limit on the
    whole either fails such a host or waits that long on a hung one.
    gzip -1 takes a staging to about 40% of its size.
    """
    tar_argv, tar_env = _tar_create_argv(tree)
    if exclude_modules:
        tar_argv.append("--exclude=./lib/modules")
    # Never ship ltvm's own build bookkeeping into the VM's /.
    tar_argv += ["--exclude=./.ltvm-*", "."]
    ssh_argv = sshpass_ssh_argv(
        vm.ssh_host,
        "tar xzf - -C / --keep-directory-symlink --no-same-owner",
        extra_opts=["-o", "ConnectTimeout=5", *SSH_KEEPALIVE_OPTS],
    )
    stall = step_timeout()
    last = [time.monotonic()]
    stalled = threading.Event()
    done = threading.Event()
    sent = 0

    with (
        tempfile.TemporaryFile() as local_err,
        tempfile.TemporaryFile() as ssh_out,
    ):
        tar = subprocess.Popen(
            tar_argv, stdout=subprocess.PIPE, stderr=local_err, env=tar_env
        )
        assert tar.stdout is not None
        gz = subprocess.Popen(
            _compressor(),
            stdin=tar.stdout,
            stdout=subprocess.PIPE,
            stderr=local_err,
        )
        # gzip holds the pipe now; tar must see SIGPIPE if gzip dies.
        tar.stdout.close()
        ssh = subprocess.Popen(
            ssh_argv,
            stdin=subprocess.PIPE,
            stdout=ssh_out,
            stderr=subprocess.STDOUT,
        )
        procs = (tar, gz, ssh)

        def watchdog() -> None:
            while not done.wait(min(5.0, stall / 4)):
                if time.monotonic() - last[0] > stall:
                    stalled.set()
                    for p in procs:
                        with contextlib.suppress(OSError):
                            p.kill()
                    return

        dog = threading.Thread(target=watchdog, daemon=True)
        dog.start()
        assert gz.stdout is not None and ssh.stdin is not None
        try:
            while chunk := os.read(gz.stdout.fileno(), _CHUNK):
                ssh.stdin.write(chunk)
                sent += len(chunk)
                last[0] = time.monotonic()
        except (BrokenPipeError, ValueError):
            # ssh exited, or the watchdog killed it; its status says which.
            pass
        finally:
            gz.stdout.close()
            with contextlib.suppress(BrokenPipeError, ValueError):
                ssh.stdin.close()
        tar_rc, gz_rc = tar.wait(), gz.wait()
        local_rc = tar_rc or gz_rc
        # The guest is still writing out what it has received.
        last[0] = time.monotonic()
        ssh_rc = ssh.wait()
        done.set()
        dog.join()

        if stalled.is_set():
            raise RuntimeError(
                f"tar deploy to {vm.ssh_host} stopped: no progress for {stall}s "
                f"after {sent // (1 << 20)} MB (compressed) of {tree}; "
                f"{timeout_hint()}"
            )
        local_err.seek(0)
        local_msg = local_err.read().decode(errors="replace").strip()
        if ssh_rc != 0:
            ssh_out.seek(0)
            output = ssh_out.read().decode(errors="replace").strip()
            if ssh_never_connected(ssh_rc, output):
                raise _NotConnected(
                    f"tar deploy failed (rc={ssh_rc}): {output}"
                )
            if local_rc != 0 and local_msg:
                output += f"; {local_msg}"
            raise RuntimeError(f"tar deploy failed (rc={ssh_rc}): {output}")
        if local_rc != 0:
            raise RuntimeError(
                f"tar deploy failed reading {tree} (rc={local_rc}): {local_msg}"
            )


# What the last deploy installed from its Lustre staging, one absolute
# path per line.  In the guest, so it follows the disk through snapshots.
DEPLOYED_FILES = "/var/lib/ltvm/deployed-files"

# In the guest from a deploy's first change until its last (UNFINISHED in
# guest_copy_agent.py).
UNFINISHED_DEPLOY = "/etc/modprobe.d/ltvm-deploy-unfinished.conf"

# Paths per ssh command: one argument of a guest's `sh -c` caps at 128 KB.
_SCRIPT_CHUNK = 64 * 1024


def staged_files(staging: Path) -> set[str]:
    """The guest path of every file and symlink *staging* installs.

    Kernel modules are left to remove_unstaged_modules.
    """
    files = set()
    for dirpath, dirnames, filenames in os.walk(staging):
        d = Path(dirpath)
        rel = d.relative_to(staging)
        links = [n for n in dirnames if (d / n).is_symlink()]
        dirnames[:] = [
            n
            for n in dirnames
            if not (n == "modules" and rel.parts[-1:] == ("lib",))
            and not (rel.parts == () and n.startswith(".ltvm-"))
        ]
        for name in filenames + links:
            if rel.parts == () and name.startswith(".ltvm-"):
                continue
            path = "/" + str(rel / name)
            if "\n" not in path:
                files.add(path)
    return files


def _chunked(lines: list[str]) -> Iterator[list[str]]:
    chunk: list[str] = []
    size = 0
    for line in lines:
        if chunk and size + len(line) > _SCRIPT_CHUNK:
            yield chunk
            chunk, size = [], 0
        chunk.append(line)
        size += len(line) + 1
    if chunk:
        yield chunk


def _guest_step(vm: VMInfo, script: str, what: str) -> str:
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"{what} on {vm.name} failed (rc={r.returncode}): {r.stderr}"
        )
    return r.stdout or ""


def read_deployed_files(vm: VMInfo) -> set[str]:
    """The files the last deploy recorded; empty when there is no record."""
    out = _guest_step(
        vm,
        f"[ ! -f {DEPLOYED_FILES} ] || cat {DEPLOYED_FILES}",
        "reading the list of deployed files",
    )
    return {line for line in out.splitlines() if line.startswith("/")}


def write_deployed_files(vm: VMInfo, files: set[str]) -> None:
    tmp = f"{DEPLOYED_FILES}.new"
    what = "recording the deployed files"
    _guest_step(
        vm,
        f"mkdir -p {shlex.quote(os.path.dirname(DEPLOYED_FILES))} && : > {tmp}",
        what,
    )
    for chunk in _chunked([shlex.quote(f) for f in sorted(files)]):
        _guest_step(vm, f"printf '%s\\n' {' '.join(chunk)} >> {tmp}", what)
    _guest_step(vm, f"mv {tmp} {DEPLOYED_FILES}", what)


# Never a file a package owns, nor one that is another name for a file
# this build ships (/sbin and /usr/sbin are one directory in the guest).
# The echo comes first: it ends the script once its deploy has gone, whose
# successor may just have installed the file.
_REMOVE_FUNCTIONS = """\
owned() { rpm -qf "$1" >/dev/null 2>&1 || dpkg -S "$1" >/dev/null 2>&1; }
drop() {
f=$1; shift
[ -L "$f" ] || [ -f "$f" ] || return 0
for n in "$@"; do [ "$f" -ef "$n" ] && return 0; done
owned "$f" && return 0
echo "removed $f" && rm -f -- "$f"
}
prune() { [ ! -d "$1" ] || owned "$1" || rmdir -- "$1" 2>/dev/null || :; }
"""


def stale_files_scripts(
    gone: set[str], kept: set[str], root: str = ""
) -> list[str]:
    """Shell scripts that remove *gone* from the guest, and then the
    directories that leaves empty and *kept* has nothing under."""
    by_name: dict[str, list[str]] = {}
    for path in kept:
        by_name.setdefault(os.path.basename(path), []).append(path)
    kept_dirs = {str(d) for path in kept for d in Path(path).parents}
    dirs = {str(d) for path in gone for d in Path(path).parents} - kept_dirs
    dirs.discard("/")

    def q(path: str) -> str:
        return shlex.quote(root + path)

    lines = [
        " ".join(
            ["drop", q(f)]
            + [q(n) for n in sorted(by_name.get(os.path.basename(f), []))]
        )
        for f in sorted(gone)
    ]
    # deepest first, so a parent is empty by the time it is tried
    lines += [
        f"prune {q(d)}" for d in sorted(dirs, key=lambda d: (-d.count("/"), d))
    ]
    return [
        _REMOVE_FUNCTIONS + "\n".join(chunk) + "\n:\n"
        for chunk in _chunked(lines)
    ]


def remove_stale_files(vm: VMInfo, gone: set[str], kept: set[str]) -> None:
    """Remove files an earlier deploy installed and this one does not."""
    removed: list[str] = []
    for script in stale_files_scripts(gone, kept):
        out = _guest_step(vm, script, "removing stale files")
        removed += [
            ln[8:] for ln in out.splitlines() if ln.startswith("removed ")
        ]
    if removed:
        print(
            f"{vm.name}: removed {len(removed)} file(s) an earlier deploy "
            f"installed and this build does not: "
            f"{staging_sources.sample(removed)}",
            file=sys.stderr,
        )


# Images since 2026-10-06 carry this (targets/common/build-tools.sh):
# auster by name without the tests directory on PATH, exec'd by full
# path since it finds the tree from its own $0.  Older ones get it here.
_AUSTER_WRAPPER = """#!/bin/sh
for d in /usr/lib64/lustre/tests /usr/lib/lustre/tests; do
\t[ -x "$d/auster" ] && exec "$d/auster" "$@"
done
echo "auster: Lustre tests are not installed" >&2
exit 127
"""
AUSTER_WRAPPER_SCRIPT = (
    "{ [ -e /usr/local/bin/auster ] || "
    "{ mkdir -p /usr/local/bin && printf '%s' "
    + shlex.quote(_AUSTER_WRAPPER)
    + " > /usr/local/bin/auster && chmod 755 /usr/local/bin/auster; }; }"
)


def ensure_auster_wrapper(vm: VMInfo) -> None:
    """Write the auster wrapper into an image from before it had one."""
    try:
        r = run_ssh(vm.ssh_host, AUSTER_WRAPPER_SCRIPT, timeout=step_timeout())
    except subprocess.TimeoutExpired:
        r = None
    if r is None or r.returncode != 0:
        print(
            f"warning: could not write /usr/local/bin/auster on {vm.name}; "
            f"run auster from the Lustre tests directory there",
            file=sys.stderr,
        )


def deploy_to_vm(
    vm: VMInfo,
    staging: Path,
    *,
    os_family: str = "rhel",
    userspace_only: bool = False,
    ram_osts: int = 0,
    ram_ost_size_gb: int = 32,
    ram_mdt: bool = False,
    zfs_staging: Path | None = None,
    fstype: str | None = None,
    ost_count: int | None = None,
    lnet: bool = False,
    lnet_required: bool = False,
    zfs_arc_max: str | None = None,
) -> None:
    """Stream a Lustre staging tree into a VM.

    1. tar | ssh the ZFS staging dir into / (``zfs_staging``), then the
       Lustre one -- ZFS first so one depmod covers both
       and remove what an earlier deploy installed that this staging
       no longer has (DEPLOYED_FILES)
    2. depmod + ldconfig
    3. Configure test disk mappings in cfg/local.sh
    4. Optionally set the OST count (``ost_count``), file-backing the
       OSTs past the VM's disks, or repoint the OSTs at brd ram devices
       (``ram_osts``), for benchmarks that want the backing store out
       of the picture.
    5. Pin FSTYPE in cfg/local.sh (``fstype``)
    6. Put back the OST count, FSTYPE and cluster blocks the staging's
       stock cfg/local.sh replaced, where this deploy did not set them
    7. With ``lnet``, for a VM not in a cluster, set NETTYPE and MGSNID
       to the net its lnet.conf runs (configure_single_lnet); a net it
       cannot work out fails the deploy only with ``lnet_required``

    A ZFS deploy also caps the ARC (configure_zfs_arc, ``zfs_arc_max``)
    and turns off MMP's pool suspend (configure_zfs_mmp).

    Raises RuntimeError on failure.
    """
    if vm.ost_pi and (
        fstype == "zfs" or ram_osts or ost_count not in (None, 0)
    ):
        raise RuntimeError(
            "--ost-pi requires ldiskfs and the VM's configured OSTs"
        )
    try:
        with (
            artifact_lock.using(staging),
            artifact_lock.using(zfs_staging or staging),
            fork_source_ssh(vm),
            vm_claim.deploy_lock(vm.name),
            fast_copy.session(vm.ssh_host, step_timeout()),
        ):
            if not userspace_only:
                _check_btf_base(vm, staging)
            _deploy_to_vm(
                vm,
                staging,
                os_family=os_family,
                userspace_only=userspace_only,
                ram_osts=ram_osts,
                ram_ost_size_gb=ram_ost_size_gb,
                ram_mdt=ram_mdt,
                zfs_staging=zfs_staging,
                fstype=fstype,
                ost_count=ost_count,
                lnet=lnet,
                lnet_required=lnet_required,
                zfs_arc_max=zfs_arc_max,
            )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"deploy to {vm.name}: {e}; {timeout_hint()}"
        ) from None


def _check_btf_base(vm: VMInfo, staging: Path) -> None:
    """Refuse modules whose BTF is split against another build of the
    kernel *vm* runs: a rebuild keeps the release and can keep every
    symbol CRC, and the guest then rejects the modules at modprobe."""
    from .lustre_build import read_staging_meta
    from .vm_commands import _vm_kernel_build_id

    want = (read_staging_meta(staging) or {}).get("kernel_vmlinux_id") or ""
    # "" is no BTF; size:mtime is a vmlinux with no build ID
    if not want or ":" in want:
        return
    have = _vm_kernel_build_id(vm) or _vm_kernel_build_id(vm)
    if not have:
        raise RuntimeError(
            f"{vm.name}: could not read its kernel's build ID to check "
            f"these modules' BTF against; Lustre was not changed"
        )
    if have != want:
        raise RuntimeError(
            f"{vm.name} runs another build of this kernel (build ID "
            f"{have[:12]}, these modules' {want[:12]}): restart it "
            f"(ltvm stop, ltvm start) to boot the current one, or, if it "
            f"runs that already, rebuild the Lustre (a fetched snapshot "
            f"may predate the kernel)"
        )


def fits_kernel(node: str, staging: Path) -> bool:
    """Whether a deploy of *staging* to *node* passes _check_btf_base."""
    try:
        _check_btf_base(VMInfo.load(node), staging)
    except (RuntimeError, VMNotFound, OSError, subprocess.SubprocessError):
        return False
    return True


def _deploy_to_vm(
    vm: VMInfo,
    staging: Path,
    *,
    os_family: str,
    userspace_only: bool,
    ram_osts: int,
    ram_ost_size_gb: int,
    ram_mdt: bool,
    zfs_staging: Path | None,
    fstype: str | None,
    ost_count: int | None,
    lnet: bool,
    lnet_required: bool,
    zfs_arc_max: str | None = None,
) -> None:
    if not staging.is_dir():
        raise RuntimeError(f"Staging directory not found: {staging}")

    if userspace_only and fstype == "zfs":
        require_zfs_modules(vm)

    session = vm_net.open_session(vm.ssh_host)
    if session is None and (lost := vm_net.SESSIONS.get(vm.ssh_host)):
        print(
            f"  warning: {lost.broken}; copying the whole build instead",
            file=sys.stderr,
        )
    with ThreadPoolExecutor(1) as beside:
        if session is not None:
            # Hashed while the guest unmounts, which waits on nothing here.
            beside.submit(
                fast_copy.manifest,
                staging,
                modules=not userspace_only,
                strip=not _keeps_debug_info(),
            )
        if not userspace_only:
            unload_lustre(vm)

    blocks = read_kept_blocks(vm.ssh_host, os_family)

    stagings = [staging]
    if zfs_staging is not None and not userspace_only:
        if not zfs_staging.is_dir():
            raise RuntimeError(
                f"ZFS staging directory not found: {zfs_staging}"
            )
        stagings.insert(0, zfs_staging)
    if session is not None:
        finish = _copy_changed(session, vm, stagings, userspace_only)
    else:
        _copy_all(vm, stagings, userspace_only)

    if zfs_staging is not None and not userspace_only:
        retire_stale_zfs(vm)

    if (zfs_staging is not None and not userspace_only) or fstype == "zfs":
        configure_zfs_mmp(vm)
        configure_zfs_arc(vm, zfs_arc_max)

    # Configure test framework's local.sh with VM disk topology
    if vm.mdt_disks or vm.ost_disks:
        configure_test_disks(
            vm.ssh_host,
            vm.mdt_disks,
            vm.ost_disks,
            vm.disk_size,
            os_family=os_family,
            pi_vm=vm if vm.ost_pi else None,
        )

    if ost_count is not None:
        configure_ost_count(
            vm.ssh_host,
            ost_count,
            vm.ost_disks,
            vm.disk_size,
            os_family=os_family,
            prune=not userspace_only,
            name=vm.name,
        )

    # ... then let ram OSTs override it, if asked for.  Ordering is
    # deliberate: the virtio block stays in the file and the ram block
    # follows it, so `source cfg/local.sh` takes the ram devices.
    if ram_osts:
        configure_ram_osts(
            vm.ssh_host,
            ram_osts,
            ram_ost_size_gb,
            ram_mdt=ram_mdt,
            os_family=os_family,
        )

    if fstype is not None:
        configure_fstype(vm.ssh_host, fstype, os_family=os_family)

    skip = set()
    if ost_count is not None or ram_osts:
        skip.add(OST_COUNT_BEGIN)
    if fstype is not None:
        skip.add(FSTYPE_BEGIN)
    restore_kept_blocks(vm.ssh_host, blocks, skip, os_family=os_family)

    if lnet and uses_own_lnet(vm):
        configure_single_lnet(
            vm.ssh_host, os_family=os_family, required=lnet_required
        )
    if session is not None:
        session.ask({"op": "done", "installs": finish})


def _keeps_debug_info() -> bool:
    return os.environ.get(STRIP_MODULES, "") == "0"


def _copy_changed(
    session: fast_copy.GuestSession,
    vm: VMInfo,
    stagings: list[Path],
    userspace_only: bool,
) -> list[str]:
    """Make what the VM has installed what *stagings* hold, the last of
    which is Lustre's.  Returns the files to record once the deploy is
    whole."""
    staging = stagings[-1]
    strip = not _keeps_debug_info()
    trees = [
        fast_copy.manifest(s, modules=not userspace_only, strip=strip)
        for s in stagings
    ]
    installs = sorted(staged_files(staging))
    kept = set().union(*(staged_files(s) for s in stagings))
    kver = ""
    if not userspace_only:
        modroot = staging / "lib" / "modules"
        kver = next((d.name for d in modroot.glob("*") if d.is_dir()), "")
    plan = fast_copy.send(session, fast_copy.merged(trees), installs, kver)
    removed = 0
    if not userspace_only:
        removed = remove_unstaged_modules(vm, staging)
    remove_unstaged_test_files(vm, staging)
    if gone := set(plan["gone"]) - kept:
        remove_stale_files(vm, gone, kept)
    ensure_auster_wrapper(vm)
    done = session.ask(
        {
            "op": "finish",
            "removed_modules": "modules removed" if removed else "",
            "ldconfig": bool(gone),
        }
    )
    if done["wrong"]:
        names = ", ".join(n for n, _ in done["wrong"][:5])
        print(
            f"warning: {len(done['wrong'])} module(s) on {vm.name} are not "
            f"the ones modprobe loads: {names}.  Another copy of them is in "
            f"/lib/modules there.",
            file=sys.stderr,
        )
    print(
        f"  {vm.name}: sent {len(plan['sent'])} file(s), "
        f"{plan['sent_bytes'] / 1e6:.1f} MB"
        + (f"; depmod: {done['depmod']}" if done["depmod"] else ""),
        file=sys.stderr,
    )
    return installs


def _copy_all(vm: VMInfo, stagings: list[Path], userspace_only: bool) -> None:
    """Stream every file, for a guest that cannot run the agent."""
    staging = stagings[-1]
    zfs_staging = stagings[0] if len(stagings) > 1 else None
    # ZFS first: osd_zfs.ko depends on zfs.ko, and the single depmod
    # below only resolves that if both are already on disk.
    if zfs_staging is not None:
        _stream_tree(vm, zfs_staging, exclude_modules=False)

    # Recorded before the stream as well as after, so a deploy that
    # fails part way leaves nothing behind that no record names.
    installs = staged_files(staging)
    previous = read_deployed_files(vm) if installs else set()
    if previous:
        write_deployed_files(vm, previous | installs)

    _stream_tree(vm, staging, exclude_modules=userspace_only)

    if not userspace_only:
        remove_unstaged_modules(vm, staging)
        if os.environ.get(STRIP_MODULES, "0") != "0":
            strip_modules(vm, [s for s in (staging, zfs_staging) if s])
    remove_unstaged_test_files(vm, staging)

    if installs:
        if previous:
            kept = installs
            if zfs_staging is not None:
                kept = kept | staged_files(zfs_staging)
            remove_stale_files(vm, previous - kept, kept)
        write_deployed_files(vm, installs)

    # depmod + ldconfig to pick up new modules and libraries.
    post_deploy_cmd = "ldconfig"
    if not userspace_only:
        # Only a full deploy repairs the modules an unfinished one left.
        post_deploy_cmd = f"depmod -a && ldconfig && rm -f {UNFINISHED_DEPLOY}"
    r = run_ssh(vm.ssh_host, post_deploy_cmd, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"post-deploy ({post_deploy_cmd}) failed "
            f"(rc={r.returncode}): {r.stderr}"
        )

    ensure_auster_wrapper(vm)

    if not userspace_only:
        verify_deployed_modules(vm, staging)


def require_zfs_modules(vm: VMInfo) -> None:
    """Refuse to pin FSTYPE=zfs on a VM without ZFS and osd_zfs."""
    r = run_ssh(
        vm.ssh_host,
        "modinfo -n zfs >/dev/null 2>&1 && modinfo -n osd_zfs >/dev/null 2>&1",
        timeout=step_timeout(),
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"{vm.name} has no ZFS or no osd_zfs module, so a "
            f"userspace-only deploy cannot run it on ZFS; deploy with "
            f"--zfs first"
        )


# A client, or a target mounted with -t lustre, is type lustre; newer
# test frameworks mount their targets as lustre_tgt.
_LUSTRE_MOUNTS = (
    'awk \'$3 == "lustre" || $3 == "lustre_tgt" {print $2}\' /proc/mounts'
)
# A client's device is NID:/FSNAME, a target's a local disk or dataset.
_LUSTRE_CLIENTS = (
    "awk '$3 == \"lustre\" && $1 ~ /:\\// {print $2}' /proc/mounts"
)

# Unmounts the node's clients without -f, when all their servers answer.
# `umount -f` of a client waits 10 s for a reference that is never dropped
# (ll_umount_begin(), LU-10824), where a plain one takes 40 ms.  But a
# plain one waits for a server that is gone, and an import stays FULL for
# a while after its server died, so each server is pinged too, though not
# with `lctl ping`, which no signal ends while the peer is gone.  Unless
# all answer, the clients are left to the forced unmount that follows.
#
# A server that answers a ping can still be stuck, or have evicted the
# client.  Nothing could end an umount that waits for one: `active=0`
# does nothing once the client has begun to disconnect
# (client_disconnect_export() has marked the import inactive), and the
# mount is gone from /proc/mounts, where `umount -f` would look for it.
# Its lock cancels mostly fail at once instead of waiting, but writing
# its dirty data waits for as long as the OST does.  So what needs the
# servers is done while the client is mounted: its locks are given up,
# which writes its dirty data.  If that takes over 5 s, the imports are
# deactivated, which ends it, and the client is left to `umount -f`.
# The imports are looked at again, as one may have dropped meanwhile.
UNMOUNT_CLIENTS = (
    "( up() { nids=$(lctl get_param -n 'mgc.*.import' 'mdc.*.import' "
    "'osc.*.import' 2>/dev/null | awk '"
    '$1 == "state:" { n++; if ($2 != "FULL" && $2 != "IDLE") bad = 1 } '
    '$1 == "current_connection:" { gsub(/"/, "", $2); '
    "if ($2 ~ /@/) nid[$2] } "
    "END { for (i in nid) print i; exit !n || bad }') || return 1; "
    'for n in $nids; do [ "$n" = 0@lo ] || '
    'ping -c 1 -W 2 "${n%@*}" >/dev/null 2>&1 || return 1; done; }; '
    # Whether process $1 ends within $2 tenths of a second.
    'ends() { n=0; while kill -0 "$1" 2>/dev/null; do '
    '[ "$n" -lt "$2" ] || return 1; sleep 0.1; n=$((n + 1)); done; }; '
    "up || exit 0; "
    "lctl set_param 'ldlm.namespaces.*-mdc-*.lru_size=clear' "
    "'ldlm.namespaces.*-osc-*.lru_size=clear' >/dev/null 2>&1 & "
    "ends $! 50 || { lctl set_param 'mdc.*.active=0' 'osc.*.active=0' "
    ">/dev/null 2>&1 & ends $! 50; exit 0; }; "
    "up || exit 0; "
    f"for m in $({_LUSTRE_CLIENTS} | tac); do "
    'umount "$m" >/dev/null 2>&1 & ends $! 300; done; true )'
)

# libcfs is under every Lustre and LNet module; ldiskfs is the one that
# is not, and lustre_rmmod unloads it too.
_UNLOAD_SCRIPT = (
    "[ -d /sys/module/libcfs ] || [ -d /sys/module/ldiskfs ] || exit 0; "
    f"all=$({_LUSTRE_MOUNTS} | tac); "
    # Not on a cluster, where the servers may be going down on another
    # node at the same time.  unmount_clients() has done it there.
    f'if [ -n "$single" ]; then {UNMOUNT_CLIENTS}; fi; '
    # The clients that are left, then the targets, forced as
    # llmountcleanup.sh does.  The targets together: an MDT waits about
    # a second for each other target that is already gone.
    f"for m in $({_LUSTRE_CLIENTS} | tac); do "
    'umount -f "$m"; done; '
    f'for m in $({_LUSTRE_MOUNTS} | tac); do umount -f "$m" & done; wait; '
    "lustre_rmmod >/dev/null 2>&1; "
    'echo "unmounted" $all; '
    f'echo "mounted" $({_LUSTRE_MOUNTS}); '
    'echo "loaded" $(cd /sys/module && ls -d libcfs ldiskfs 2>/dev/null)'
)


def unload_lustre(vm: VMInfo) -> None:
    """Unmount every Lustre filesystem on the VM and unload its modules.

    New modules on disk change nothing while the old ones stay loaded,
    so skipping this leaves the VM running the previous build -- however
    its targets were mounted, by llmount.sh or by hand.  Raises when
    anything is still mounted or loaded afterwards.
    """
    from .admission import _cluster_nodes

    restart = f"ltvm stop {vm.name} && ltvm start {vm.name}"
    single = "" if vm.name in _cluster_nodes() else "1"
    try:
        r = run_ssh(
            vm.ssh_host, f"single={single}; {_UNLOAD_SCRIPT}", timeout=180
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"unmounting Lustre on {vm.name} timed out after {e.timeout}s; "
            f"restart it ({restart}) and deploy again"
        )
    if r.returncode != 0:
        raise RuntimeError(
            f"could not unload Lustre on {vm.name} (rc={r.returncode}): "
            f"{(r.stderr or '').strip()}"
        )
    state: dict[str, list[str]] = {}
    for line in (r.stdout or "").splitlines():
        key, _, rest = line.partition(" ")
        state[key] = rest.split()
    if not state:
        return
    mounted, loaded = state.get("mounted", []), state.get("loaded", [])
    if mounted or loaded:
        still = (
            f"still mounted on {', '.join(mounted)}"
            if mounted
            else f"still loaded ({', '.join(loaded)})"
        )
        raise RuntimeError(
            f"Lustre on {vm.name} is {still} after umount and lustre_rmmod, "
            f"so the new modules would not take effect.  Restart it "
            f"({restart}) and deploy again."
        )
    unmounted = state.get("unmounted", [])
    detail = f"; unmounted {', '.join(unmounted)}" if unmounted else ""
    print(
        f"  Unloaded the running Lustre on {vm.name}{detail}", file=sys.stderr
    )


def unmount_clients(nodes: Iterable[str]) -> None:
    """Unmount the clients on a cluster's *nodes*, before a server stops.

    The nodes come down at the same time, and a client whose servers are
    going has to be forced (UNMOUNT_CLIENTS).  Best effort: whatever takes
    the nodes down next unmounts what is left.
    """

    def one(node: str) -> None:
        with contextlib.suppress(
            subprocess.TimeoutExpired, OSError, VMNotFound
        ):
            run_ssh(VMInfo.load(node).ssh_host, UNMOUNT_CLIENTS, timeout=60)

    threads = [
        threading.Thread(target=one, args=(n,), daemon=True) for n in nodes
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def unstaged_modules_script(staging: Path, root: str = "") -> str:
    """Shell script that removes, from each module directory the build
    staged into, every module the build did not stage there.

    Copying a tree over the VM only adds and replaces files.  A module
    the new build does not produce (a client-only build over an image
    that had a server build, or a module since removed from the tree)
    stays on disk with the old symbol versions, and modprobe later
    fails with "Unknown symbol".  Only directories that hold staged
    modules are pruned, so ZFS and the distro's own modules are left
    alone.  A module is matched by name, so a .ko.xz on the VM counts
    as the staged .ko.  Returns "" when nothing was staged.
    """
    modroot = staging / "lib" / "modules"
    dirs: dict[str, set[str]] = {}
    if modroot.is_dir():
        for ko in sorted(modroot.rglob("*.ko*")):
            if not ko.is_file():
                continue
            rel = "/" + str(ko.parent.relative_to(staging))
            dirs.setdefault(rel, set()).add(ko.name.split(".ko")[0])
    if not dirs:
        return ""
    parts = []
    for rel, names in sorted(dirs.items()):
        keep = " ".join(shlex.quote(n) for n in sorted(names))
        d = shlex.quote(root + rel)
        parts.append(
            f"for f in {d}/*.ko*; do "
            '[ -f "$f" ] || continue; '
            'b=$(basename "$f"); b=${b%%.ko*}; '
            f'case " {keep} " in *" $b "*) continue;; esac; '
            'echo "removed $f"; rm -f "$f"; done'
        )
    return "\n".join(parts) + "\n"


# "0" sends modules with their debug info.  "1", which a suite queue sets
# for its own machines, also strips them in the guest after a tar copy.
STRIP_MODULES = "LTVM_DEPLOY_STRIP_MODULES"


def strip_modules(vm: VMInfo, stagings: list[Path]) -> None:
    """Take the debug info out of the modules the VM was given.

    It is most of a module's size, and each load reads the whole file, so
    a guest that reloads Lustre keeps hundreds of MB of it in its page
    cache.  A crash is analysed with the build tree's modules.  A guest
    that cannot strip keeps them as they are.
    """
    files = sorted(
        "/" + str(ko.relative_to(staging))
        for staging in stagings
        for ko in (staging / "lib" / "modules").rglob("*.ko")
    )
    if not files:
        return
    names = " ".join(map(shlex.quote, files))
    r = run_ssh(
        vm.ssh_host, f"strip --strip-debug {names}", timeout=step_timeout()
    )
    if r.returncode != 0:
        print(
            f"warning: {vm.name}: could not strip the modules' debug info "
            f"(rc={r.returncode}): {(r.stderr or '').strip()[:200]}",
            file=sys.stderr,
        )


def remove_unstaged_modules(vm: VMInfo, staging: Path) -> int:
    """Remove modules the build did not produce from the directories it
    installed into (see unstaged_modules_script), before depmod.  Returns
    how many."""
    script = unstaged_modules_script(staging)
    if not script:
        return 0
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"removing stale modules on {vm.name} failed "
            f"(rc={r.returncode}): {r.stderr}"
        )
    removed = [
        ln for ln in (r.stdout or "").splitlines() if ln.startswith("removed ")
    ]
    if removed:
        print(
            f"{vm.name}: removed {len(removed)} module(s) the build "
            "did not produce: "
            + ", ".join(Path(ln[8:]).name for ln in removed[:8])
            + ("" if len(removed) <= 8 else f" (+{len(removed) - 8} more)"),
            file=sys.stderr,
        )
    return len(removed)


def unstaged_test_files_script(staging: Path, root: str = "") -> str:
    """Shell script that removes from the VM's tests directory every file
    the tree's install wildcards (``*.d/*.ltsh`` and the like) cover there
    but staging does not hold.

    As with modules, the stream only adds and replaces, so a test file
    renamed or deleted in the tree would stay on the VM: a renamed .ltsh
    then runs under its old name too, and the same subtest in two files
    fails.  Returns "" when staging recorded no wildcards.
    """
    from .staging_sources import glob_files, read_globs, staged_test_roots

    globs = read_globs(staging)
    if not globs:
        return ""
    parts = []
    for rel_dir in staged_test_roots(staging):
        d = shlex.quote(f"{root}/{rel_dir}")
        for pattern in globs:
            keep = sorted(glob_files(staging / rel_dir, pattern))
            case = (
                f'case "${{f#{d}/}}" in '
                + "|".join(shlex.quote(k) for k in keep)
                + ") continue;; esac; "
                if keep
                else ""
            )
            parts.append(
                f"for f in {d}/{pattern}; do "
                '[ -f "$f" ] && [ ! -L "$f" ] || continue; '
                + case
                + 'echo "removed $f"; rm -f "$f"; done'
            )
    return "\n".join(parts) + "\n" if parts else ""


def remove_unstaged_test_files(vm: VMInfo, staging: Path) -> None:
    """Remove test files staging no longer holds from the VM (see
    unstaged_test_files_script)."""
    script = unstaged_test_files_script(staging)
    if not script:
        return
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"removing stale test files on {vm.name} failed "
            f"(rc={r.returncode}): {r.stderr}"
        )
    removed = [
        ln for ln in (r.stdout or "").splitlines() if ln.startswith("removed ")
    ]
    if removed:
        print(
            f"{vm.name}: removed {len(removed)} test file(s) no longer in "
            "the tree: "
            + ", ".join(ln[8:] for ln in removed[:8])
            + ("" if len(removed) <= 8 else f" (+{len(removed) - 8} more)"),
            file=sys.stderr,
        )


def verify_deployed_modules(vm: VMInfo, staging: Path) -> None:
    """Check the modules on the VM are the ones we just staged.

    A deploy that silently ships stale modules is expensive: every
    test result afterwards describes the previous build.  It happens
    easily -- a build that failed leaves the old .ko in place, and the
    Lustre version string does not change between two builds of the
    same tree, so the usual "lctl get_param version" check still
    agrees.

    srcversion is a hash of the module's own sources, so it does
    distinguish them, but only per module: editing osc_cache.c leaves
    obdclass.ko byte-identical.  Checking one module is therefore not
    a proxy for the rest, which is why this compares every staged
    module against its counterpart on the VM.

    Warns rather than raises: the deploy itself did happen, and a VM
    that is merely mid-reboot should not turn into a hard failure.
    """
    staged: dict[str, str] = {}
    for ko in staging.rglob("*.ko"):
        srcver = read_modinfo_field(ko, "srcversion")
        if srcver:
            staged[ko.name] = srcver
    if not staged:
        return

    # One round trip, asking by MODULE NAME so modinfo resolves the
    # path itself: modules land under .../extra on some images and
    # .../updates on others, and compressed .ko.xz is also possible.
    names = sorted(n[:-3] for n in staged)
    script = "; ".join(
        f"printf '%s %s\\n' {shlex.quote(n)} "
        f'"$(modinfo -F srcversion {shlex.quote(n)} 2>/dev/null)"'
        for n in names
    )
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        print(
            f"warning: could not verify deployed modules on {vm.name} "
            f"(rc={r.returncode}); skipping the check",
            file=sys.stderr,
        )
        return

    on_vm = {}
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            on_vm[parts[0]] = parts[1]

    stale = [
        name
        for name, srcver in staged.items()
        # only compare modules the VM actually has loaded on disk;
        # a staged module absent there is not evidence of staleness
        if on_vm.get(name[:-3]) and on_vm[name[:-3]] != srcver
    ]
    if stale:
        shown = ", ".join(sorted(stale)[:5])
        more = "" if len(stale) <= 5 else f" (+{len(stale) - 5} more)"
        print(
            f"warning: {len(stale)} module(s) on {vm.name} do not match "
            f"the staged build: {shown}{more}\n"
            "  The VM is running different code than was just built, so "
            "test results will describe the older modules.  Check that "
            "the build actually succeeded, then redeploy.",
            file=sys.stderr,
        )


ZFS_MMP_CONF = "/etc/modprobe.d/ltvm-zfs-mmp.conf"
_ZFS_MMP_PARAM = "/sys/module/zfs/parameters/zfs_multihost_fail_intervals"


def configure_zfs_mmp(vm: VMInfo) -> None:
    """Keep ZFS from suspending a pool whose MMP writes run late.

    mkfs.lustre turns multihost on for every pool it makes, and ZFS then
    suspends a pool whose MMP writes have not landed in ten intervals,
    which Lustre's failmode=panic turns into a kernel panic.  A guest on
    a loaded host stalls that long: three servers of one cluster
    panicked within 40 minutes.  zfs_multihost_fail_intervals=0 keeps
    the MMP writes and the import check, and drops only the suspend.
    In modprobe.d for the next load, and on the loaded module now.
    """
    script = (
        f"echo 'options zfs zfs_multihost_fail_intervals=0' > {ZFS_MMP_CONF}"
        f" && {{ [ ! -e {_ZFS_MMP_PARAM} ] || echo 0 > {_ZFS_MMP_PARAM}; }}"
    )
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        print(
            f"warning: could not turn off ZFS's MMP suspend on {vm.name} "
            f"({(r.stderr or '').strip()}); a stalled guest may panic",
            file=sys.stderr,
        )


ZFS_ARC_CONF = "/etc/modprobe.d/ltvm-zfs-arc.conf"
_ZFS_ARC_PARAM = "/sys/module/zfs/parameters/zfs_arc_max"
ZFS_ARC_ENV = "LTVM_ZFS_ARC_MAX"
# The default cap: this share of the VM's memory, and never under the
# floor.  ZFS's own default on Linux is 5/8 of memory or all but 1 GiB,
# whichever is more, which leaves a test VM too little for the client
# and the Lustre servers.
ZFS_ARC_SHARE = 4
# A transaction whose memory reservation exceeds the ARC target is never
# assigned, and the MDT thread holding it spins forever: unlinking a
# 2000-stripe file (sanity 27Cd) reserves 504 MiB.
ZFS_ARC_FLOOR_MB = 640
# ZFS ignores a zfs_arc_max under 64 MiB (MIN_ARC_MAX).
_ZFS_ARC_MIN_MB = 64


def parse_zfs_arc_max(value: str) -> str:
    """Check a --zfs-arc-max / LTVM_ZFS_ARC_MAX value; return it normalised.

    ``auto`` (the cap scaled to the VM), ``off`` (ZFS's own default), a
    percentage of the VM's memory (``30%``), or a size (``768M``, ``1G``;
    a bare number is MiB).  Raises ValueError for anything else.
    """
    v = value.strip().lower()
    if v in ("", "auto"):
        return "auto"
    if v in ("off", "default", "0"):
        return "off"
    if v.endswith("%"):
        pct = v[:-1]
        if not pct.isdigit() or not 0 < int(pct) < 100:
            raise ValueError(
                f"zfs_arc_max {value!r}: a percentage is 1% to 99%"
            )
        return f"{int(pct)}%"
    try:
        sizes.parse(v, bare="M", lone_b=True)
    except sizes.SizeError:
        raise ValueError(
            f"zfs_arc_max {value!r}: give auto, off, a percentage (30%) "
            f"or a size (768M, 1G)"
        ) from None
    return v.upper()


def zfs_arc_max_bytes(mem_mb: int, setting: str | None) -> int | None:
    """The zfs_arc_max for a VM of *mem_mb* MiB, or None for ZFS's own.

    *setting* is as parse_zfs_arc_max takes it; None means ``auto``: a
    quarter of the memory with a 640 MiB floor, or None where that is
    not below ZFS's own default.  Raises ValueError for a setting ZFS
    would ignore.
    """
    s = parse_zfs_arc_max(setting or "auto")
    if s == "off":
        return None
    mem = int(mem_mb) << 20
    if s == "auto":
        n = max(mem // ZFS_ARC_SHARE, ZFS_ARC_FLOOR_MB << 20)
        zfs_default = max(mem * 5 // 8, mem - (1 << 30))
        return n if n < zfs_default else None
    if s.endswith("%"):
        n = mem * int(s[:-1]) // 100
    else:
        n = sizes.parse(s, bare="M", lone_b=True)
    if n < _ZFS_ARC_MIN_MB << 20 or n >= mem:
        raise ValueError(
            f"zfs_arc_max {setting}: {n >> 20} MiB is outside what ZFS "
            f"takes on a {mem_mb} MiB VM ({_ZFS_ARC_MIN_MB} MiB up to "
            f"less than its memory)"
        )
    return n


def _guest_mem_mb(vm: VMInfo) -> int:
    """The guest kernel's MemTotal in MiB, else the VM's ``-m``.

    ZFS sizes the ARC from what the kernel manages, which is the VM's
    memory less the kernel's own and any kdump reserve (crashkernel=,
    512 MiB from 2 GiB up): 1958 MiB of a 2048 MiB VM, 1448 with kdump.
    """
    try:
        r = run_ssh(
            vm.ssh_host,
            "awk '/^MemTotal:/{print $2}' /proc/meminfo",
            timeout=step_timeout(),
        )
        kb = int((r.stdout or "").strip() or 0) if r.returncode == 0 else 0
    except (subprocess.TimeoutExpired, ValueError):
        kb = 0
    return kb // 1024 if kb > 0 else int(vm.mem)


def configure_zfs_arc(vm: VMInfo, setting: str | None = None) -> None:
    """Cap the ZFS ARC on *vm*, scaled to its memory.

    The ARC grows to ZFS's default of most of RAM, and a 2-3 GB test VM
    then runs out of memory.  *setting* (``--zfs-arc-max``), else
    ``LTVM_ZFS_ARC_MAX``, else ``auto`` picks the cap from the guest's
    MemTotal (zfs_arc_max_bytes); ``off`` removes ltvm's cap.  Written
    to modprobe.d for the next load, and to the loaded module now.
    Raises RuntimeError for a setting that is not valid on this VM.
    """
    if setting is None:
        setting = os.environ.get(ZFS_ARC_ENV)
    try:
        parse_zfs_arc_max(setting or "auto")
    except ValueError as e:
        raise RuntimeError(f"{vm.name}: {e}") from None
    try:
        nbytes = zfs_arc_max_bytes(_guest_mem_mb(vm), setting)
    except ValueError as e:
        raise RuntimeError(f"{vm.name}: {e}") from None
    if nbytes is not None and nbytes < ZFS_ARC_FLOOR_MB << 20:
        print(
            f"warning: a ZFS ARC cap of {nbytes >> 20} MiB on {vm.name} is "
            f"under {ZFS_ARC_FLOOR_MB} MiB; a large Lustre transaction "
            f"(unlinking a 2000-stripe file) can then wait forever",
            file=sys.stderr,
        )
    if nbytes is None:
        script = f"rm -f {ZFS_ARC_CONF}"
    else:
        script = (
            f"echo 'options zfs zfs_arc_max={nbytes}' > {ZFS_ARC_CONF}"
            f" && {{ [ ! -e {_ZFS_ARC_PARAM} ] || "
            f"echo {nbytes} > {_ZFS_ARC_PARAM}; }}"
        )
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    if r.returncode != 0:
        print(
            f"warning: could not set the ZFS ARC cap on {vm.name} "
            f"({(r.stderr or '').strip()}); a small VM may run out of "
            f"memory",
            file=sys.stderr,
        )


def retire_stale_zfs(vm: VMInfo) -> None:
    """Unload a running zfs.ko that the new osd_zfs.ko cannot bind to.

    Modules are matched by symbol version, and installing a new zfs.ko
    on disk does not touch the one already in the kernel -- so after a
    version change osd_zfs fails to load with "disagrees about version
    of symbol ...", several steps from the deploy that caused it.

    Warns rather than raises if the old module can't go: the deploy
    itself succeeded, and stopping Lustre is the caller's call.
    """
    script = (
        "loaded=$(cat /sys/module/zfs/version 2>/dev/null || true); "
        '[ -n "$loaded" ] || exit 0; '
        "ondisk=$(modinfo -F version zfs 2>/dev/null || true); "
        '[ "$loaded" != "$ondisk" ] || exit 0; '
        'echo "retiring loaded ZFS $loaded for $ondisk"; '
        "for p in $(zpool list -H -o name 2>/dev/null); do "
        'zpool export -f "$p" 2>/dev/null; done; '
        "rmmod osd_zfs 2>/dev/null; "
        "modprobe -r zfs 2>/dev/null; "
        "cat /sys/module/zfs/version 2>/dev/null || true"
    )
    r = run_ssh(vm.ssh_host, script, timeout=step_timeout())
    still = (r.stdout or "").strip().splitlines()
    still = [ln for ln in still if ln and not ln.startswith("retiring")]
    if still:
        print(
            f"warning: {vm.name} still has ZFS {still[-1]} loaded; the "
            f"ZFS just deployed is a different version and osd_zfs will "
            f"not load against the old one.  Stop Lustre (ltvm llmount "
            f"{vm.name} --cleanup) or reboot the VM.",
            file=sys.stderr,
        )


def configure_test_disks(
    ip: str,
    mdt_disks: int,
    ost_disks: int,
    disk_size_bytes: int = 0,
    os_family: str = "rhel",
    *,
    before: str = "",
    pi_vm: VMInfo | None = None,
) -> None:
    """Write OSTCOUNT/OSTDEV*/MDSCOUNT/MDSDEV*/OSTSIZE into cfg/local.sh.

    Virtio disks are attached in order (MDT first, then OST),
    starting at /dev/vdb (vda = rootfs).
    """
    testdir = f"{lustre_libdir(os_family)}/tests"
    if pi_vm is not None:
        nvme_pi.require_devices(ip, pi_vm.name, ost_disks)
    script = test_disks_script(
        mdt_disks, ost_disks, disk_size_bytes, os_family, pi_vm=pi_vm
    )
    try:
        r = run_ssh(ip, before + script, timeout=step_timeout())
    except SshTimeout as e:
        # Name the disk configuration, not the guard prepended to it.
        raise SshTimeout(ip, script, e.timeout, e.output, e.stderr) from None
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to configure test disks in {testdir}/cfg/local.sh: "
            f"{r.stderr.strip()}"
        )


def test_disks_script(
    mdt_disks: int,
    ost_disks: int,
    disk_size_bytes: int,
    os_family: str,
    *,
    pi_vm: VMInfo | None = None,
) -> str:
    """Shell for configure_test_disks, also run under the guest clock lock."""
    testdir = f"{lustre_libdir(os_family)}/tests"
    lines = []

    # Set device sizes in KB (test framework uses KB for OSTSIZE/MDSSIZE)
    if disk_size_bytes:
        size_kb = disk_size_bytes // 1024
        if mdt_disks:
            lines.append(f"MDSSIZE={size_kb}")
        if ost_disks:
            lines.append(f"OSTSIZE={size_kb}")

    if mdt_disks:
        lines.append(env_count("MDSCOUNT", mdt_disks))
        for n in range(1, mdt_disks + 1):
            letter = chr(ord("a") + n)
            lines.append(f"MDSDEV{n}=/dev/vd{letter}")

    if ost_disks:
        lines.append(env_count("OSTCOUNT", ost_disks))
        for n in range(1, ost_disks + 1):
            if pi_vm is not None:
                lines.extend(
                    nvme_pi.config_lines(pi_vm.name, n, pi_vm.ost_pi, n)
                )
            else:
                letter = chr(ord("a") + mdt_disks + n)
                lines.append(f"OSTDEV{n}=/dev/vd{letter}")
    if pi_vm is not None:
        lines[0:0] = ["LTVM_PI_INTERVAL=()"]
        lines.extend(nvme_pi.FLAKEY_CONFIG)

    # The framework sets these in init_clients_lists(), but init_gss()
    # (SHARED_KEY setup) runs first and uses both: an empty CLIENTS sends
    # do_nodes to no_dsh, an empty CLIENTCOUNT is a bash syntax error.
    lines.append("CLIENTS=${CLIENTS:-$HOSTNAME}")
    lines.append("CLIENTCOUNT=${CLIENTCOUNT:-1}")

    snippet = "\\n".join(lines)
    cfg = f"{testdir}/cfg/local.sh"
    tmp = "/tmp/.ltvm-disk-block"
    return (
        f"printf '# --- VM disk configuration (generated by ltvm deploy) ---\\n"
        f"{snippet}\\n"
        f"# --- END VM disk configuration ---\\n' > {tmp}; "
        + splice_local_sh_block(
            cfg,
            tmp,
            "# --- VM disk configuration",
            "# --- END VM disk configuration",
        )
        + f"; rm -f {tmp}"
    )


# The settings ltvm's blocks write that the environment still overrides.
ENV_SAVED = (
    "MDSCOUNT",
    "OSTCOUNT",
    "FSTYPE",
    "SHARED_DIRECTORY",
    "LOAD_MODULES_REMOTE",
)
ENV_SAVE_BEGIN = "# --- ltvm: target counts from the environment"
ENV_SAVE_END = "# --- END ltvm: target counts from the environment"


def env_count(var: str, n: int) -> str:
    """``var=n``, unless the environment set ``var`` before cfg/local.sh.

    The blocks sit after the stock ``${VAR:-default}`` lines, which have
    already filled in any unset count, so the environment's own value is
    the one ensure_env_save() kept at the top of the file.
    """
    return f"{var}=${{_ltvm_env_{var}:-{n}}}"


def ensure_env_save(cfg: str) -> str:
    """Shell that puts the lines saving the environment's settings at
    the top of ``cfg``, ahead of the stock defaults, once.

    A block from an older ltvm that saved fewer of them is replaced.
    """
    saves = "\\n".join(f"_ltvm_env_{v}=${{{v}-}}" for v in ENV_SAVED)
    return (
        f"if ! grep -q '^_ltvm_env_{ENV_SAVED[-1]}=' {cfg} 2>/dev/null; then "
        f"{{ printf '{ENV_SAVE_BEGIN} ---\\n{saves}\\n{ENV_SAVE_END} ---\\n'; "
        f"sed '/^{ENV_SAVE_BEGIN}/,/^{ENV_SAVE_END}/d' {cfg} 2>/dev/null; }} "
        f"> {cfg}.ltvmnew && mv {cfg}.ltvmnew {cfg}; fi"
    )


def splice_local_sh_block(cfg: str, block: str, begin: str, end: str) -> str:
    """Shell that puts the marked block in file ``block`` into ``cfg``.

    The block is rewritten where it already sits, or appended.  Deleting
    and re-appending would be wrong: cfg/local.sh is sourced, so the last
    assignment wins, and moving a block past a later one changes which
    wins -- that is how an llmount silently put the OSTs back on the
    virtio disks after configure_ram_osts had repointed them at brd.
    ``begin`` and ``end`` are the starts of the marker lines, matched as
    patterns by grep and awk, so they must hold no pattern characters.
    """
    return (
        f"{{ {ensure_env_save(cfg)}; "
        f"if grep -q '^{begin}' {cfg} 2>/dev/null; then "
        f"awk -v f={block} '"
        f"/^{begin}/ "
        f"{{ while ((getline l < f) > 0) print l; close(f); s=1; next }} "
        f"/^{end}/ {{ s=0; next }} "
        f"!s {{ print }}' {cfg} > {cfg}.ltvmnew "
        f"&& mv {cfg}.ltvmnew {cfg}; "
        f"else printf '\\n' >> {cfg}; cat {block} >> {cfg}; fi; }}"
    )


def configure_ram_osts(
    ip: str,
    count: int,
    size_gb: int,
    ram_mdt: bool = False,
    os_family: str = "rhel",
) -> None:
    """Back the OSTs with brd ram devices instead of virtio disks.

    For benchmarks that want the OST's backing store out of the
    measurement: a ram OST is the honest "infinitely fast disk".  It is
    not the same as the 0x238 fake-IO fail_loc, which short-circuits the
    OST's IO submission but leaves the full RPC and bulk path -- a ram
    OST runs everything and removes only the disk.

    Two brd properties this has to work around:

    * Pages are allocated on write, so ``rd_size`` is a ceiling rather
      than a reservation -- but the memory is real and is not reclaimed
      until the device goes away.  Size for the intended sweep, not for
      the node's RAM.
    * ``rd_nr``/``rd_size`` are load-time only and cannot be changed on a
      loaded module, which in turn cannot be unloaded while a device is
      held open.  So a differing geometry needs Lustre unmounted first;
      say that plainly rather than failing inside modprobe.

    The OSTDEV block is appended *after* whatever ``configure_test_disks``
    wrote.  cfg/local.sh is sourced, so the later assignment wins, and
    both blocks stay visible in the file -- which matters when someone
    is trying to work out why an OST is not where they expected.
    """
    testdir = f"{lustre_libdir(os_family)}/tests"
    env_save = ensure_env_save(f"{testdir}/cfg/local.sh")
    ndev = count + 1 if ram_mdt else count
    rd_size_kb = size_gb * 1024 * 1024
    size_kb = size_gb * 1024 * 1024

    lines = [env_count("OSTCOUNT", count), f"OSTSIZE={size_kb}"]
    for n in range(1, count + 1):
        lines.append(f"OSTDEV{n}=/dev/ram{n - 1}")
    if ram_mdt:
        lines += [
            env_count("MDSCOUNT", 1),
            f"MDSSIZE={size_kb}",
            f"MDSDEV1=/dev/ram{count}",
        ]
    snippet = "\\n".join(lines)

    script = (
        # Reload brd only when the geometry actually differs: a needless
        # rmmod would fail on a mounted filesystem for no reason.
        f"want_nr={ndev}; want_kb={rd_size_kb}; "
        f"if [ -d /sys/module/brd ]; then "
        f"  have_nr=$(ls -d /sys/block/ram* 2>/dev/null | wc -l); "
        f"  have_kb=$(( $(cat /sys/block/ram0/size 2>/dev/null || echo 0) / 2 )); "
        f'  if [ "$have_nr" -lt "$want_nr" ] || '
        f'     [ "$have_kb" -ne "$want_kb" ]; then '
        f"    rmmod brd || {{ echo 'brd is in use; unmount Lustre first' >&2; "
        f"      exit 1; }}; "
        f"    modprobe brd rd_nr=$want_nr rd_size=$want_kb || exit 1; "
        f"  fi; "
        f"else modprobe brd rd_nr=$want_nr rd_size=$want_kb || exit 1; fi; "
        # A ram device reloaded with a new geometry can still carry a
        # stale ldiskfs superblock, which mkfs.lustre refuses.
        f"for i in $(seq 0 $((want_nr - 1))); do "
        f'  [ -b /dev/ram$i ] || {{ echo "/dev/ram$i missing" >&2; exit 1; }}; '
        f"  wipefs -a /dev/ram$i >/dev/null 2>&1 || true; "
        f"done; "
        f"{env_save}; "
        f"sed -i '/^# --- RAM OST configuration/,/^# --- END RAM OST/d' "
        f"{testdir}/cfg/local.sh 2>/dev/null || true; "
        f"printf '\\n# --- RAM OST configuration (generated by ltvm deploy) ---\\n"
        f"{snippet}\\n"
        f"# --- END RAM OST configuration ---\\n' >> {testdir}/cfg/local.sh"
    )
    r = run_ssh(ip, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to configure ram OSTs: {r.stderr.strip() or r.stdout.strip()}"
        )


OST_FILE_DIR = "/var/lib/ltvm/ost-files"
# Root space left over when every file-backed OST is full.
OST_FILE_RESERVE_KB = 1024 * 1024
OST_FILE_MIN_KB = 256 * 1024
OST_COUNT_BEGIN = "# --- OST count"
OST_COUNT_END = "# --- END OST count"


def ost_file_path(n: int) -> str:
    return f"{OST_FILE_DIR}/ost{n}"


def prepare_ost_files(ip: str, keep: list[int], *, prune: bool) -> int:
    """Make the node ready for file-backed OSTs ``keep``; return the KB
    they may share.

    That is the free space plus what the kept files hold already, since
    mkfs.lustre recreates a file-backed target empty.  With ``prune``,
    the files of every other OST are removed first.  Without either,
    nothing runs and 0 comes back.
    """
    names = [f"ost{n}" for n in keep]
    script = f"mkdir -p {OST_FILE_DIR} && cd {OST_FILE_DIR} || exit 1; "
    if prune:
        script += (
            f"keep={shlex.quote(' ' + ' '.join(names) + ' ')}; "
            'for f in ost*; do [ -e "$f" ] || continue; '
            'case "$keep" in *" $f "*) ;; *) rm -f "$f" ;; esac; done; '
        )
    if names:
        script += (
            "used=$(du -kc " + " ".join(names) + " 2>/dev/null "
            "| awk 'END {print $1}'); "
            "echo \"$(df -kP . | awk 'NR == 2 {print $4}') ${used:-0}\""
        )
    elif not prune:
        return 0
    r = run_ssh(ip, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to prepare {OST_FILE_DIR} on {ip}: "
            f"{r.stderr.strip() or r.stdout.strip()}"
        )
    if not names:
        return 0
    try:
        avail, used = (int(x) for x in r.stdout.split()[-2:])
    except ValueError:
        raise RuntimeError(
            f"Cannot read the free space in {OST_FILE_DIR} on {ip}: "
            f"{r.stdout.strip()!r}"
        )
    return avail + used


def ost_file_kb(space_kb: int, nfiles: int, cap_kb: int) -> int:
    """OSTSIZE for ``nfiles`` file-backed OSTs sharing ``space_kb``.

    An equal share of the space after the reserve, no larger than
    ``cap_kb`` (the VM's disk size, when it has one) and rounded down to
    a MiB.  0 when the share is below OST_FILE_MIN_KB.
    """
    share = (space_kb - OST_FILE_RESERVE_KB) // nfiles
    if cap_kb:
        share = min(share, cap_kb)
    share = share // 1024 * 1024
    return share if share >= OST_FILE_MIN_KB else 0


def ost_space_error(where: str, nfiles: int, space_kb: int) -> str:
    need_mb = (nfiles * OST_FILE_MIN_KB + OST_FILE_RESERVE_KB) // 1024
    return (
        f"{nfiles} file-backed OSTs need at least {need_mb} MB free in "
        f"{OST_FILE_DIR} on {where}, which has {space_kb // 1024} MB.  "
        f"Ask for fewer OSTs, or recreate it with a larger --root-size "
        f"or more --ost-disks."
    )


def configure_ost_count(
    ip: str,
    count: int,
    ost_disks: int,
    disk_size_bytes: int = 0,
    os_family: str = "rhel",
    *,
    prune: bool = True,
    name: str = "",
) -> None:
    """Run ``count`` OSTs, file-backing those past the VM's OST disks.

    The block stays in cfg/local.sh until a deploy asks for another
    count; 0 removes it, which puts the VM back on one OST per disk.
    It is spliced in place after the disk block, which llmount and
    `suite run` rewrite in place too, so neither undoes it.  A RAM OST
    block would outrank it, being appended later, so it goes.

    ``prune`` removes the files of OSTs no longer wanted; leave it off
    when Lustre may still be running on them (--userspace-only).
    """
    testdir = f"{lustre_libdir(os_family)}/tests"
    cfg = f"{testdir}/cfg/local.sh"
    keep = list(range(ost_disks + 1, count + 1))
    space = prepare_ost_files(ip, keep, prune=prune)

    drop_ram = (
        f"sed -i '/^# --- RAM OST configuration/,/^# --- END RAM OST/d' "
        f"{cfg} 2>/dev/null || true"
    )
    if count == 0:
        script = (
            f"sed -i '/^{OST_COUNT_BEGIN}/,/^{OST_COUNT_END}/d' {cfg} "
            f"2>/dev/null || true"
        )
    else:
        lines = [env_count("OSTCOUNT", count)]
        if keep:
            size_kb = ost_file_kb(space, len(keep), disk_size_bytes // 1024)
            if not size_kb:
                raise RuntimeError(
                    ost_space_error(name or ip, len(keep), space)
                )
            # One OSTSIZE for every OST: the disk-backed ones are
            # formatted down to the files' size, so all are alike.
            lines.append(f"OSTSIZE={size_kb}")
            lines += [f"OSTDEV{n}={ost_file_path(n)}" for n in keep]
            print(
                f"  {count} OSTs: {min(count, ost_disks)} on disks, "
                f"{len(keep)} file-backed in {OST_FILE_DIR}, "
                f"{size_kb // 1024} MB each",
                file=sys.stderr,
            )
        snippet = "\\n".join(lines)
        tmp = "/tmp/.ltvm-ost-count-block"
        script = (
            f"{drop_ram}; "
            f"printf '{OST_COUNT_BEGIN} (generated by ltvm deploy) ---\\n"
            f"{snippet}\\n"
            f"{OST_COUNT_END} ---\\n' > {tmp}; "
            + splice_local_sh_block(cfg, tmp, OST_COUNT_BEGIN, OST_COUNT_END)
            + f"; rm -f {tmp}"
        )
    r = run_ssh(ip, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to set the OST count in {cfg}: {r.stderr.strip()}"
        )


FSTYPE_BEGIN = "# --- FSTYPE"
FSTYPE_END = "# --- END FSTYPE"


# What the framework can put a target on.  wbcfs keeps it in memory.
FSTYPES = ("ldiskfs", "zfs", "wbcfs")
# The framework's variable for the backend of each kind of target.
ROLE_FSTYPES = {"mdt": "MDSFSTYPE", "ost": "OSTFSTYPE", "mgt": "MGSFSTYPE"}


def role_fstype_line(role: str, fstype: str) -> str:
    """The backend of the *role* targets where it is not FSTYPE's, unless
    the environment set that or FSTYPE.  Exported, or a script started
    from another would take the first one's FSTYPE for the environment's.
    """
    var = ROLE_FSTYPES[role]
    return f"export {var}=${{{var}:-${{_ltvm_env_FSTYPE:-{fstype}}}}}"


def fstype_line(fstype: str) -> str:
    """``FSTYPE=fstype``, unless the environment set FSTYPE.

    Set it in the environment (``FSTYPE=ldiskfs sanity.sh``) to run the
    other backend on a VM that has both, as with the counts.
    """
    return f"FSTYPE=${{_ltvm_env_FSTYPE:-{fstype}}}"


def configure_fstype(ip: str, fstype: str, os_family: str = "rhel") -> None:
    """Pin FSTYPE in cfg/local.sh.

    In the file rather than exported for llmount.sh alone: auster and a
    bare sanity.sh source cfg/local.sh too, and would otherwise take
    the stock ``FSTYPE=${FSTYPE:-ldiskfs}``.

    Nothing else changes for ZFS.  The framework reads MDSDEV*/OSTDEV*
    as the *vdevs* to build pools on (mdsvdevname/ostvdevname in
    test-framework.sh) and derives the dataset names itself, so the
    /dev/vd* mapping configure_test_disks wrote is what ZFS wants too.
    """
    if fstype not in FSTYPES:
        raise ValueError(f"unsupported fstype: {fstype!r}")
    cfg = f"{lustre_libdir(os_family)}/tests/cfg/local.sh"
    script = (
        f"sed -i '/^{FSTYPE_BEGIN}/,/^{FSTYPE_END}/d' {cfg} "
        f"2>/dev/null || true; "
        f"{ensure_env_save(cfg)}; "
        f"printf '\\n{FSTYPE_BEGIN} (generated by ltvm deploy) ---\\n"
        f"{fstype_line(fstype)}\\n"
        f"{FSTYPE_END} ---\\n' >> {cfg}"
    )
    r = run_ssh(ip, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to set FSTYPE={fstype} in {cfg}: {r.stderr.strip()}"
        )


LNET_BEGIN = "# --- LNet"
LNET_END = "# --- END LNet"
_CLUSTER_MEMBER = "ltvm-cluster-member"


def uses_own_lnet(vm: VMInfo) -> bool:
    """Whether *vm*'s LNet may be other than tcp on eth0, which is all the
    stock cfg/local.sh's NETTYPE and MGSNID can name."""
    return bool(vm.shmrdma or vm.nics)


def configure_single_lnet(
    ip: str, os_family: str = "rhel", required: bool = True
) -> None:
    """Set NETTYPE and MGSNID in a single VM's cfg/local.sh to the net
    its lnet.conf runs, as a cluster deploy does for its MGS.

    The stock file takes tcp and the first Ethernet address, so a VM on
    o2ib0(eth0) (``--shmrdma``) or with LNet on an extra NIC mounted an
    MGS NID its LNet has no route to.  A cluster member is left to its
    cluster block.  Unless *required*, a net that cannot be worked out
    leaves the stock file with a warning rather than failing.
    """
    from .vm_cluster import CLUSTER_BLOCK_BEGIN, LNET_PROBE, lnet_from_probe

    cfg = f"{lustre_libdir(os_family)}/tests/cfg/local.sh"
    probe = (
        f"grep -q '^{CLUSTER_BLOCK_BEGIN}' {cfg} 2>/dev/null && "
        f"{{ echo {_CLUSTER_MEMBER}; exit 0; }}; {LNET_PROBE}"
    )
    r = run_ssh(ip, probe, timeout=step_timeout())
    if r.returncode == 0 and r.stdout.startswith(_CLUSTER_MEMBER):
        return
    try:
        if r.returncode != 0:
            raise ValueError(f"cannot read the LNet config: {r.stderr.strip()}")
        lnet = lnet_from_probe(r.stdout)
    except ValueError as e:
        if required:
            raise RuntimeError(f"cannot set NETTYPE in {cfg}: {e}") from None
        print(
            f"warning: {e}; leaving NETTYPE and MGSNID in {cfg} as "
            f"shipped, which a mount may not reach",
            file=sys.stderr,
        )
        return
    script = (
        f"sed -i '/^{LNET_BEGIN}/,/^{LNET_END}/d' {cfg} && "
        f"printf '\\n{LNET_BEGIN} (generated by ltvm deploy) ---\\n"
        f"NETTYPE={lnet.nettype}\\nMGSNID={lnet.mgsnid}\\n"
        f"{LNET_END} ---\\n' >> {cfg}"
    )
    r = run_ssh(ip, script, timeout=step_timeout())
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to set NETTYPE={lnet.nettype} in {cfg}: {r.stderr.strip()}"
        )


def _kept_blocks() -> list[tuple[str, str]]:
    """The cfg/local.sh blocks a deploy keeps unless it rewrites them,
    in the order it puts them back."""
    from .vm_cluster import CLUSTER_BLOCK_BEGIN, CLUSTER_BLOCK_END

    return [
        (OST_COUNT_BEGIN, OST_COUNT_END),
        (FSTYPE_BEGIN, FSTYPE_END),
        (CLUSTER_BLOCK_BEGIN, CLUSTER_BLOCK_END),
    ]


def parse_kept_blocks(text: str) -> dict[str, str]:
    """The kept blocks in a cfg/local.sh, by begin marker."""
    lines = text.splitlines()
    blocks: dict[str, str] = {}
    for begin, end in _kept_blocks():
        start = next(
            (i for i, ln in enumerate(lines) if ln.startswith(begin)), None
        )
        if start is None:
            continue
        stop = next(
            (
                i
                for i in range(start + 1, len(lines))
                if lines[i].startswith(end)
            ),
            None,
        )
        if stop is not None:
            blocks[begin] = "\n".join(lines[start : stop + 1]) + "\n"
    # An older ltvm pinned FSTYPE outright, ignoring the environment.
    if FSTYPE_BEGIN in blocks:
        blocks[FSTYPE_BEGIN] = re.sub(
            r"^FSTYPE=(\w+)$",
            lambda m: fstype_line(m.group(1)),
            blocks[FSTYPE_BEGIN],
            flags=re.M,
        )
    return blocks


def read_kept_blocks(ip: str, os_family: str = "rhel") -> dict[str, str]:
    """The kept blocks in the VM's cfg/local.sh, read before a deploy
    replaces the file with the staging's stock one."""
    cfg = f"{lustre_libdir(os_family)}/tests/cfg/local.sh"
    r = run_ssh(ip, f"cat {cfg} 2>/dev/null; true", timeout=step_timeout())
    # The command itself always succeeds.
    if r.returncode != 0:
        raise RuntimeError(
            f"cannot read {cfg} over ssh (rc={r.returncode}): "
            f"{(r.stderr or '').strip() or '(no stderr)'}"
        )
    return parse_kept_blocks(r.stdout)


def restore_kept_blocks(
    ip: str,
    blocks: dict[str, str],
    skip: set[str],
    os_family: str = "rhel",
) -> None:
    """Put back the blocks a deploy did not rewrite itself."""
    cfg = f"{lustre_libdir(os_family)}/tests/cfg/local.sh"
    tmp = "/tmp/.ltvm-kept-block"
    steps = []
    for begin, end in _kept_blocks():
        if begin in skip or begin not in blocks:
            continue
        data = base64.b64encode(blocks[begin].encode()).decode()
        steps.append(
            f"echo {data} | base64 -d > {tmp} && "
            + splice_local_sh_block(cfg, tmp, begin, end)
        )
    if not steps:
        return
    r = run_ssh(
        ip,
        " && ".join(steps) + f"; rc=$?; rm -f {tmp}; exit $rc",
        timeout=step_timeout(),
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"Failed to keep ltvm's settings in {cfg}: {r.stderr.strip()}"
        )


def targets_unformatted(vm: VMInfo) -> bool:
    """True when the VM's first target disk holds no filesystem.

    Only llmount.sh, or a suite run with REFORMAT=yes, formats the
    targets; a plain sanity.sh on such a VM fails setup with "has not
    been formatted with mkfs.lustre".  False whenever it cannot tell.
    """
    if not (vm.mdt_disks or vm.ost_disks):
        return False
    try:
        r = run_ssh(
            vm.ssh_host, "blkid -p -s TYPE -o value /dev/vdb", timeout=15
        )
    except subprocess.TimeoutExpired:
        return False
    # blkid exits 2 when the device carries nothing it can identify.
    return r.returncode == 2


def premount_sweep_script() -> str:
    """Shell that frees a node's disks for llmount.sh to format.

    llmount.sh stops whatever is mounted before it formats, but with
    CLEANUP_DM_DEV=false, which init_test_env forces: the dm-flakey
    maps the targets were mounted through survive and hold the disks,
    and mkfs.lustre fails with "Unable to build fs /dev/vdb".  So the
    maps go here, after every Lustre mount, since a mounted map cannot
    be removed.  Every step tolerates having nothing to do.
    """
    return (
        f"for m in $({_LUSTRE_MOUNTS} | tac); do "
        'umount -f "$m" 2>/dev/null; done; '
        # Export any imported zpool, as unconditionally as the dmsetup
        # sweep and for the same reason: an imported pool holds its vdev
        # open whichever backend is formatted next.  Export, not
        # destroy: formatall reformats with --reformat anyway.
        "if command -v zpool >/dev/null 2>&1; then "
        "for p in $(zpool list -H -o name 2>/dev/null); do "
        'zpool export -f "$p" 2>/dev/null; done; fi; '
        "lustre_rmmod 2>/dev/null; "
        # Must follow lustre_rmmod, which takes osd_zfs off the top of
        # zfs.ko.  llmount.sh reloads it, which is what makes a
        # newly-deployed ZFS of a different version take effect.
        "modprobe -r zfs 2>/dev/null; "
        "dmsetup remove_all 2>/dev/null; true"
    )


def premount_cleanup_script(libdir: str) -> str:
    """Shell that takes a single VM's Lustre down before llmount.sh.

    llmountcleanup.sh first, which stops the targets the way the test
    framework set them up, then the sweep for anything it left.

    llmountcleanup.sh only when there is something for it to stop: a
    Lustre or LNet module loaded, or a Lustre mount.  Its test-framework
    setup alone takes a second, nested on a 16-vCPU host, and
    deploy-lustre --mount has always unloaded Lustre just before
    (unload_lustre), as has a fresh VM.  The sweep runs either way, for the dm-flakey maps.
    """
    return (
        "if [ -d /sys/module/libcfs ] || [ -d /sys/module/ldiskfs ] || "
        f'[ -n "$({_LUSTRE_MOUNTS})" ]; then '
        f"{UNMOUNT_CLIENTS}; "
        f"(cd {libdir}/tests && LUSTRE={libdir} bash llmountcleanup.sh "
        f"2>/dev/null); fi; {premount_sweep_script()}"
    )


# Run once the modules are loaded and Lustre is mounted: nothing reads
# the deployed files again, and guest reclaim returns them to the host
# only once they are dropped.  Root's filesystem alone is synced, since
# a whole sync on a Lustre client can hang.
DROP_PAGE_CACHE = "sync -f /; echo 1 > /proc/sys/vm/drop_caches"


def drop_page_cache(nodes: dict[str, str], out: IO[str] | None = None) -> None:
    """Drop the page cache of every node (name to ip), in parallel.

    A node that fails gets a warning; the mount stands either way.
    """
    failed: dict[str, str] = {}

    def one(name: str, ip: str) -> None:
        try:
            r = run_ssh(ip, DROP_PAGE_CACHE, timeout=60)
        except (subprocess.TimeoutExpired, OSError) as e:
            failed[name] = str(e)
            return
        if r.returncode != 0:
            failed[name] = (r.stderr or "").strip() or f"rc={r.returncode}"

    t0 = time.monotonic()
    threads = [
        threading.Thread(target=one, args=(n, ip), daemon=True)
        for n, ip in nodes.items()
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for name, why in failed.items():
        print(
            f"  warning: could not drop the page cache on {name}: {why}",
            file=sys.stderr,
        )
    done = [n for n in nodes if n not in failed]
    if done:
        print(
            f"  Dropped the page cache on {', '.join(done)} "
            f"({time.monotonic() - t0:.1f}s)",
            file=out or sys.stdout,
        )


def lustre_mount_vm(
    name: str,
    os_family: str,
    *,
    quiet: bool = False,
    timeout: int | None = None,
    zfs: bool = False,
    ost_count: int | None = None,
) -> int:
    """Run llmount.sh inside a VM. Returns exit code.

    ``quiet`` sends llmount's own stdout to stderr instead -- for
    ``deploy-lustre --json``, whose stdout belongs to the JSON
    document.  ``timeout`` defaults to llmount_timeout() for the VM's
    targets.
    """
    try:
        vm = VMInfo.load(name)
    except VMNotFound as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_NOT_FOUND
    if timeout is None:
        osts = vm.ost_disks if ost_count is None else ost_count
        timeout = llmount_timeout(vm.mdt_disks + osts, zfs=zfs)
    libdir = lustre_libdir(os_family)
    out = sys.stderr if quiet else sys.stdout
    try:
        print(f"  Cleaning up previous Lustre state on {name}...", file=out)
        run_ssh(vm.ssh_host, premount_cleanup_script(libdir), timeout=timeout)
        print(f"  Running llmount.sh on {name} (up to {timeout}s)...", file=out)
        # Streamed: llmount.sh takes minutes, and captured its progress
        # would only appear once it was over.
        r = run_ssh(
            vm.ssh_host,
            f"cd {libdir}/tests && LUSTRE={libdir} bash llmount.sh",
            timeout=timeout,
            stream=out,
        )
        if r.returncode == 0 and vm.ost_pi:
            print(nvme_pi.verify_mount(vm.ssh_host, libdir), file=out)
        if r.returncode == 0:
            drop_page_cache({name: vm.ssh_host}, out)
        return r.returncode
    except subprocess.TimeoutExpired as e:
        print(
            f"error: Lustre mount failed: {e}\n"
            f"  {name} may be left partly mounted.  Retry with a longer "
            f"limit: ltvm llmount {name} --timeout <seconds> (or "
            f"deploy-lustre --mount-timeout)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    except Exception as e:
        print(f"error: Lustre mount failed: {e}", file=sys.stderr)
        return EXIT_ERROR
