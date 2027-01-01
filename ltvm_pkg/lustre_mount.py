"""Mounting and unmounting Lustre, on a cluster or a single VM.

Every mount and unmount that ltvm does from the host is mount() and
unmount() here: `llmount`, `llumount` and `deploy-lustre --mount`, and
their `ltvm cluster` forms.  A single VM is a cluster of one node
(vm_state.load_nodes), so a check or a step added here is there for
both.  The few places that ask which of the two they have say why.

A suite run mounts inside the guest instead, through auster (suite_run).
"""

from __future__ import annotations

import argparse
import contextlib
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import NoReturn, TypeVar

from . import (
    admission,
    deploy,
    host_dump,
    nvme_pi,
    real_nids,
    remote_host,
    vm_claim,
)
from .cli.util import died_as_error
from .deploy import (
    _LUSTRE_MOUNTS,
    FORCE_UNMOUNT,
    ROLE_FSTYPES,
    UNMOUNT_CLIENTS,
)
from .qemu_run import die, is_running
from .vm_cluster import CLUSTER_BLOCK_BEGIN, _node_state
from .vm_commands import _in_hand, _os_family_for_vm
from .vm_net import SSH_KEEPALIVE_OPTS, run_ssh, sshpass_ssh_argv
from .vm_state import (
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    ClusterInfo,
    ClusterNode,
    ClusterNotFound,
    VMInfo,
    lustre_libdir,
)

T = TypeVar("T")

# What an unmount may take unless the command says.
UNMOUNT_TIMEOUT = 300


@dataclass(frozen=True)
class MountOptions:
    """What a command asked of a mount, whichever command it is."""

    # None: llmount_timeout() for the targets cfg/local.sh names.
    timeout: int | None = None
    server_only: bool = False
    # Mount the targets as the disks hold them.
    no_format: bool = False
    # None leaves the nodes' setting as it is.
    real_nids: bool | None = None

    @classmethod
    def of(cls, args: argparse.Namespace) -> MountOptions:
        """What a mount command, or a deploy with --mount, was given."""
        timeout = getattr(args, "timeout", None)
        return cls(
            timeout=getattr(args, "mount_timeout", timeout),
            server_only=bool(getattr(args, "server_only", False)),
            no_format=bool(getattr(args, "no_format", False)),
            real_nids=getattr(args, "real_nids", None),
        )


class ScriptFailed(RuntimeError):
    """llmount.sh or llmountcleanup.sh exited with a status."""

    def __init__(self, script: str, rc: int) -> None:
        super().__init__(f"{script} failed (rc={rc})")
        self.rc = rc


# llmount.sh --server-only, or what that does for a llmount.sh without
# the option (before 2.15.56, so every 2.15.x release), which hands its
# arguments to init_test_env: that prints its usage and exits 0, having
# mounted nothing.  setupall's server_only argument is older.
_SERVER_ONLY_MOUNT = (
    "if grep -q -e --server-only llmount.sh; then "
    "exec bash llmount.sh --server-only; fi; "
    'echo "ltvm: this llmount.sh has no --server-only; mounting the '
    'servers through test-framework.sh"; '
    '. "$LUSTRE/tests/test-framework.sh"; init_test_env; '
    '[ -z "$NOFORMAT" ] && formatall; '
    "setupall server_only"
)


# Lustre mounts on a node: its targets, and its clients (whose device is
# the MGS NID and fsname, nid:/fsname).
_COUNT_MOUNTS = (
    'awk \'$3 == "lustre" || $3 == "lustre_tgt" '
    '{ if (index($1, ":/")) c++; else t++ } '
    "END { print t + 0, c + 0 }' /proc/mounts"
)


class _NodeWatch:
    """Ends a cluster-wide script when a node dies.

    The scripts wait on a node that stopped answering for as long as they
    are let, and ssh does not notice that its own guest rebooted.
    """

    def __init__(self, names: list[str]) -> None:
        self.nodes: list[
            tuple[VMInfo, host_dump.Console | remote_host.ConsoleWatch]
        ] = []
        for name in names:
            vm = VMInfo.load(name)
            if remote_host.host_of(vm):
                self.nodes.append((vm, remote_host.ConsoleWatch(vm)))
                continue
            try:
                size = vm.log_path.stat().st_size
            except OSError:
                size = 0
            self.nodes.append((vm, host_dump.Console(vm.log_path, size)))

    def check(self, script: str) -> None:
        """Die if a node panicked since the watch began, or its QEMU
        exited.  For one thread only: a console's saw() uses up the
        marker it finds."""
        for vm, console in self.nodes:
            if console.saw(host_dump.PANIC_MARKER):
                die(
                    f"{vm.name} panicked during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows the panic and "
                    f"`ltvm vm crash-collect {vm.name}` collects the vmcore"
                )
            if remote_host.host_of(vm):
                gone = remote_host.node_gone(vm)
            else:
                gone = not is_running(vm)
            if gone:
                die(
                    f"{vm.name}'s QEMU exited during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows its last output"
                )

    def run(
        self,
        node: str,
        command: str,
        script: str,
        timeout: int,
        *,
        quiet: bool = False,
    ) -> int:
        """Run *command* on *node* and return its status; raises
        TimeoutExpired."""
        argv = sshpass_ssh_argv(
            _ssh_host(node), command, extra_opts=SSH_KEEPALIVE_OPTS
        )
        out = subprocess.DEVNULL if quiet else None
        deadline = time.monotonic() + timeout
        with subprocess.Popen(argv, stdout=out, stderr=out) as p:
            try:
                while True:
                    left = deadline - time.monotonic()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p.wait(timeout=max(0, min(1, left)))
                    self.check(script)
                    if p.returncode is not None:
                        return p.returncode
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
            except BaseException:
                p.kill()
                raise


def llmount_timeout(targets: int, *, zfs: bool = False) -> int:
    """A time limit for llmount.sh that grows with what it formats.

    Each target is formatted and mounted in turn, and on ZFS each is a
    zpool create as well: 1 MDT and 4 OSTs took 10 minutes on a loaded
    host.  The framework's own default is 1 MDT and 2 OSTs.
    """
    per_target = 180 if zfs else 60
    return 180 + per_target * (targets or 3)


def premount_sweep_script() -> str:
    """Shell that frees a node's disks for llmount.sh to format.

    A 2.15 llmount.sh stops whatever is mounted before it formats, but
    with CLEANUP_DM_DEV=false, which init_test_env forces: the dm-flakey
    maps the targets were mounted through survive and hold the disks,
    and mkfs.lustre fails with "Unable to build fs /dev/vdb".  So the
    maps go here, after every Lustre mount, since a mounted map cannot
    be removed.  Every step tolerates having nothing to do.
    """
    return (
        f"{FORCE_UNMOUNT}; "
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
    """Shell that takes Lustre down before llmount.sh, on the node that
    llmount.sh treats as local.

    llmountcleanup.sh first, which stops the targets the way the test
    framework set them up, then the sweep for anything it left.
    """
    return (
        f"( {take_down_script(libdir)} 2>/dev/null); {premount_sweep_script()}"
    )


# Run once the modules are loaded and Lustre is mounted: nothing reads
# the deployed files again, and guest reclaim returns them to the host
# only once they are dropped.  Root's filesystem alone is synced, since
# a whole sync on a Lustre client can hang.
DROP_PAGE_CACHE = "sync -f /; echo 1 > /proc/sys/vm/drop_caches"


def _framework(libdir: str, script: str) -> str:
    """Shell that runs one of Lustre's test scripts."""
    return f"cd {libdir}/tests && LUSTRE={libdir} bash {script}"


def take_down_script(libdir: str = "") -> str:
    """Shell that takes Lustre down the way the test framework set it up,
    a node's clients first.  A suite's run.sh is in the tests directory
    with LUSTRE set already, and gives no *libdir*."""
    script = "llmountcleanup.sh"
    run = _framework(libdir, script) if libdir else f"bash {script}"
    return f"{UNMOUNT_CLIENTS}; {run}"


def _ssh_host(node: str) -> str:
    return VMInfo.load(node).ssh_host


def _each(nodes: Iterable[str], what: Callable[[str], T]) -> dict[str, T]:
    """*what* of every node, all at once.  A die() in it is raised here as
    a CommandError."""
    names = list(nodes)
    if not names:
        return {}

    def one(name: str) -> T:
        with died_as_error():
            return what(name)

    with died_as_error(), ThreadPoolExecutor(len(names)) as pool:
        return dict(zip(names, pool.map(one, names)))


@contextlib.contextmanager
def working_on(
    c: ClusterInfo, doing: str, names: list[str] | None = None
) -> Iterator[None]:
    """Goes around every change to the Lustre on *c*'s nodes, or on those
    in *names*: a deploy, a mount, an unmount.

    Refuses while another session has claimed one, one is not running, or
    something else has one in hand (a deploy, a snapshot, a stop), and
    keeps those off until it ends.  What has to start before such work
    and stop after it goes here.  A build does not: it runs on the host,
    for minutes, and needs nothing of the nodes.

    On a node of a cluster it works on the whole cluster, though only the
    node itself has to be running: the scripts do without another one.
    """
    own = names or [n.name for n in c.get_nodes()]
    names = names or [n.name for n in whole(c).get_nodes()]
    vm_claim.require_all(names, "deploy to" if doing == "deploy" else doing)
    _require_up(c, own)
    with _in_hand(names, doing):
        yield


def _require_up(c: ClusterInfo, names: list[str]) -> None:
    from . import vm_power
    from .vm_commands import paused_hint

    down = [n for n in names if _node_state(n) != "up"]
    if down:
        die(
            f"not running: {', '.join(down)}\n"
            f"  start with: {c.command} start {c.name}",
            EXIT_UNREACHABLE,
        )
    # A suite's hard failover may leave a node so, or `ltvm vm power`.
    partners = c.failover_partners()
    off = []
    for vm in map(VMInfo.load, names):
        if remote_host.host_of(vm) or not vm_power.is_off(vm):
            continue
        hint = paused_hint(vm, vm_power.OFF)
        if vm.name in partners:
            hint += (
                f"; `{c.command} failback {c.name} {vm.name}` also takes "
                f"its targets back from {partners[vm.name]}"
            )
        off.append(hint)
    if off:
        die("\n  ".join(off), EXIT_UNREACHABLE)


def whole(c: ClusterInfo) -> ClusterInfo:
    """The cluster that the VM *c* is a node of, or else *c*: what a mount
    or an unmount on it changes, as its cfg/local.sh names all nodes."""
    name = admission._clusters().get(c.name) if c.single else None
    if name:
        # Not there yet while it is being created.
        with contextlib.suppress(ClusterNotFound):
            return ClusterInfo.load(name)
    return c


def warn_of_cluster(
    c: ClusterInfo, real: bool | None, mounts: bool = True
) -> None:
    """Say so if a VM to mount on is a node of a cluster: llmount.sh mounts
    all of it, and run on a server it mounts a client there too.  Real
    NIDs are one setting of every node, so *real*, the option, is refused.
    """
    cluster = whole(c)
    if cluster is c:
        return
    if real is not None and len(cluster.get_nodes()) > 1:
        option = "--real-nids" if real else "--no-real-nids"
        die(
            f"{c.name} is a node of cluster {cluster.name}, and {option} is "
            f"for all of its nodes: give it with {cluster.name}, as in "
            f"`ltvm cluster llmount {cluster.name} {option}`"
        )
    if mounts:
        print(
            f"warning: {c.name} is a node of cluster {cluster.name}; to "
            f"mount the cluster use `ltvm cluster llmount {cluster.name}`",
            file=sys.stderr,
        )


def before_deploy(c: ClusterInfo, args: argparse.Namespace) -> None:
    """What the end of a deploy has to say or refuse, before its build,
    which takes minutes."""
    real = getattr(args, "real_nids", None)
    warn_of_cluster(c, real, args.mount)
    if real and not args.mount:
        die(
            "--real-nids needs --mount: only a mount shows whether this "
            "Lustre uses them"
        )


# In the tests directory: does its cfg/local.sh describe a cluster?
HAS_BLOCK = f"grep -q '^{CLUSTER_BLOCK_BEGIN}' cfg/local.sh"


def no_block(node: str, cluster: str) -> NoReturn:
    """Die because *node* fails HAS_BLOCK."""
    die(
        f"{node}'s cfg/local.sh has no cluster configuration, so llmount.sh "
        f"or a suite would format a single-node filesystem on it.  Write it "
        f"first: ltvm cluster deploy {cluster} --build <lustre tree> "
        f"--userspace-only, or --image-lustre to run the images' Lustre"
    )


@dataclass(frozen=True)
class _Found:
    """What _look() read before a mount."""

    # The nodes that have Lustre loaded or mounted.
    up: list[str]
    # Which nodes have real NIDs on.
    real_nids: dict[str, bool]
    # The MDTs and OSTs that llmount.sh will set up, and whether any is
    # on ZFS, by the cfg/local.sh it reads.
    targets: int
    zfs: bool
    # Whether that file describes a cluster.
    cluster: bool


def _look(c: ClusterInfo, runner: ClusterNode, libdir: str) -> _Found:
    """Ask every node what the mount needs to know, in one ssh each.

    Dies on a cluster whose cfg/local.sh does not describe it: llmount.sh
    would format a filesystem on that node alone and report success.
    """
    up = (
        "if [ -d /sys/module/libcfs ] || [ -d /sys/module/ldiskfs ] || "
        f'[ -n "$({_LUSTRE_MOUNTS})" ]; then echo up; fi; '
        f"{real_nids.READ}; "
    )
    fstypes = " ".join(f"${v}" for v in ("FSTYPE", *ROLE_FSTYPES.values()))
    read = (
        ". cfg/local.sh >/dev/null 2>&1; "
        'echo "targets ${MDSCOUNT:-1} ${OSTCOUNT:-2}"; '
        f'echo "backends {fstypes}"'
    )
    config = (
        f"cd {libdir}/tests 2>/dev/null || exit 0; "
        f"! {HAS_BLOCK} || echo cluster; "
        f"LUSTRE={libdir} bash -c {shlex.quote(read)}; true"
    )
    readers = {c.local_node().name, runner.name}

    def ask(name: str) -> dict[str, list[str]]:
        try:
            r = run_ssh(
                _ssh_host(name),
                up + (config if name in readers else "true"),
                timeout=deploy.step_timeout(),
            )
        except subprocess.TimeoutExpired as e:
            die(f"{name} does not answer: {e}", EXIT_UNREACHABLE)
        if r.returncode != 0:
            die(
                f"{name} is unreachable (rc={r.returncode}): "
                f"{(r.stderr or '').strip() or '(no stderr)'}",
                EXIT_UNREACHABLE,
            )
        words = (line.split() for line in r.stdout.splitlines())
        return {w[0]: w[1:] for w in words if w}

    said = _each([n.name for n in c.get_nodes()], ask)
    # A single VM has no such block.
    for name in sorted(readers) if not c.single else []:
        if "cluster" not in said[name]:
            no_block(name, c.name)
    mine = said[runner.name]
    return _Found(
        up=[n for n, words in said.items() if "up" in words],
        real_nids={n: real_nids.SAID in words for n, words in said.items()},
        targets=sum(int(n) for n in mine.get("targets", []) if n.isdigit()),
        zfs="zfs" in mine.get("backends", []),
        cluster="cluster" in mine,
    )


def _write_config(c: ClusterInfo, os_family: str) -> None:
    """Make a single VM's cfg/local.sh name its disks and its LNet.

    An image's own Lustre has the stock file, and the disks are known
    from the VM's record.  A cluster's comes from `cluster deploy` alone,
    with the settings that only that command is given.
    """
    if not c.single:
        return
    try:
        deploy.configure_vm(VMInfo.load(c.name), os_family)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        die(str(e))


def _take_down(
    c: ClusterInfo,
    libdir: str,
    watch: _NodeWatch,
    up: list[str],
    limit: int,
    then: str,
) -> None:
    """Take down what an earlier mount left, free the disks, and run
    *then* on every node.

    As an unmount does it, from the same node, when any node has Lustre
    up; its test-framework setup alone takes a second.  Then every node
    is swept for what that left, or what a node that was restarted never
    took down: dm-flakey maps above all.
    """
    local = c.local_node().name
    others = [n.name for n in c.get_nodes() if n.name != local]
    print(f"Cleaning up previous Lustre state on {c.name}...", flush=True)
    if up:
        deploy.unmount_clients(others)
        script = f"{premount_cleanup_script(libdir)}; {then}"
        try:
            watch.run(local, script, "llmountcleanup.sh", limit, quiet=True)
        except subprocess.TimeoutExpired:
            print(
                f"  warning: llmountcleanup.sh has not ended in {limit}s "
                f"on {local}",
                file=sys.stderr,
            )
    else:
        others.append(local)

    def sweep(name: str) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            run_ssh(
                _ssh_host(name),
                f"{premount_sweep_script()}; {then}",
                timeout=180,
            )

    _each(others, sweep)
    watch.check("the cleanup before a mount")


def _llmount(
    c: ClusterInfo, o: MountOptions, libdir: str
) -> tuple[ClusterNode, str, str]:
    """The step of mount() that formats and mounts: the node it runs on,
    its name for messages, and its command.

    The cluster block in cfg/local.sh names every node, so the one run
    brings the whole cluster up, remote module loads included.  It runs
    on the first client, the node that block treats as local: run
    anywhere else, llmount.sh also mounts a client there that
    llmountcleanup.sh never unmounts, and lustre_rmmod then fails on it.
    A servers-only mount mounts no client, so it runs on the MGS node
    with the servers' own scripts: the clients may hold another Lustre,
    or none yet.
    """
    node = c.local_node()
    command = _framework(libdir, "llmount.sh")
    if o.server_only:
        node = c.mgs_node()
        command = _framework(
            libdir, f"-c {shlex.quote(_SERVER_ONLY_MOUNT)} llmount.sh"
        )
    if o.no_format:
        # The variable, not llmount.sh --no-format, which 2.15 has not.
        command = f"export NOFORMAT=true; {command}"
    return node, "llmount.sh", command


def _run(
    c: ClusterInfo,
    watch: _NodeWatch,
    node: ClusterNode,
    script: str,
    command: str,
    limit: int,
) -> None:
    """Run *script* for all of *c*, from *node*, or die saying why not."""
    print(f"Running {script} from {node.name} (up to {limit}s)...", flush=True)
    try:
        rc = watch.run(node.name, command, script, limit)
    except subprocess.TimeoutExpired:
        again = "llmount" if script == "llmount.sh" else "llumount"
        die(
            f"{script} timed out after {limit}s on {node.name}, and may "
            f"have left Lustre partly mounted\n"
            f"  check `ssh {node.name} dmesg` and "
            f"`ssh {c.mds_nodes()[0].name} lctl dl`; if it was still making "
            f"progress, rerun with a longer limit: "
            f"`{c.command} {again} {c.name} --timeout <seconds>` (a deploy "
            f"takes --mount-timeout)",
            EXIT_TIMEOUT,
        )
    if rc != 0:
        raise ScriptFailed(script, rc)


class _NotReal(RuntimeError):
    """Real NIDs are on, and a node does not use them."""


# What _check() asks a node besides its mounts when real NIDs are on.
_LNET_DIST = "/sys/module/lnet/parameters/local_nid_dist_zero"
_REAL_NIDS = f"echo dist $(cat {_LNET_DIST}); {real_nids.IMPORTS}; "


def _check(
    c: ClusterInfo,
    o: MountOptions,
    runner: ClusterNode,
    targets: int,
    real: bool,
) -> None:
    """Die unless the targets, and unless servers-only a client on
    *runner*, are mounted; and drop the nodes' page cache.  With *real*,
    raise _NotReal unless they use real NIDs.

    llmount.sh's exit status is not enough: one that does not know an
    option may print its usage and exit 0, or ignore it and mount
    something else.
    """
    # A servers-only mount leaves the clients to whatever they hold.
    nodes = [n for n in c.get_nodes() if n.is_server or not o.server_only]
    asked = _REAL_NIDS if real else ""
    command = f"{_COUNT_MOUNTS}; {asked}{DROP_PAGE_CACHE}"
    t0 = time.monotonic()

    def ask(name: str) -> tuple[int, int, list[str], str]:
        try:
            r = run_ssh(_ssh_host(name), command, timeout=60)
        except subprocess.TimeoutExpired as e:
            die(f"cannot read the Lustre mounts on {name}: {e}")
        why = (r.stderr or "").strip() or f"rc={r.returncode}"
        counts, *rest = r.stdout.splitlines() or [""]
        if len(counts.split()) != 2:
            die(
                f"cannot read the Lustre mounts on {name} "
                f"(rc={r.returncode}): {why}"
            )
        held, clients = map(int, counts.split())
        return held, clients, rest, why if r.returncode else ""

    said = _each([n.name for n in nodes], ask)
    # An MGT that is not MDT0 is a target too.
    want = targets + int(c.mgs_node().own_mgt)
    mounted = {n.name: said[n.name][0] for n in nodes if n.is_server}
    problems = []
    if sum(mounted.values()) < want:
        per_node = ", ".join(f"{k} {v}" for k, v in sorted(mounted.items()))
        problems.append(
            f"{sum(mounted.values())} of {want} targets are mounted "
            f"({per_node})"
        )
    if not o.server_only and not said[runner.name][1]:
        problems.append(f"no client is mounted on {runner.name}")
    if problems:
        die(
            f"the mount exited 0, but {' and '.join(problems)}; the output "
            f"above says why"
        )
    if real:
        _check_real_nids({name: rest for name, (_, _, rest, _) in said.items()})
    dropped = []
    for name, (_, _, _, kept) in said.items():
        if kept:
            print(
                f"  warning: could not drop the page cache on {name}: {kept}",
                file=sys.stderr,
            )
        else:
            dropped.append(name)
    if dropped:
        print(
            f"  Dropped the page cache on {', '.join(dropped)} "
            f"({time.monotonic() - t0:.1f}s)"
        )


def _check_real_nids(said: dict[str, list[str]]) -> None:
    """Raise _NotReal unless each node, by what _REAL_NIDS printed on it,
    loaded LNet with the setting and has every import on a real NID."""
    for name, lines in sorted(said.items()):
        if "dist 0" not in lines:
            raise _NotReal(f"LNet on {name} loaded without {real_nids.CONF}")
        imports = "\n".join(lines)
        if not real_nids.connected(imports):
            raise _NotReal(
                f"this Lustre still connects over 0@lo on {name}: "
                f"{real_nids.NEEDS}"
                if "0@lo" in imports
                else f"no import is connected on {name}"
            )


def _check_pi(c: ClusterInfo, o: MountOptions, runner: str, lib: str) -> None:
    """Die unless the OSTs on NVMe PI disks run with PI."""
    if not any(VMInfo.load(oss.name).ost_pi for oss in c.oss_nodes()):
        return
    try:
        print(
            nvme_pi.verify_mount(
                _ssh_host(runner), lib, server_only=o.server_only
            )
        )
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        die(str(e))


def _family(c: ClusterInfo) -> str:
    return _os_family_for_vm(VMInfo.load(c.mgs_node().name), "libdir")


def mount(
    c: ClusterInfo, o: MountOptions = MountOptions(), os_family: str = ""
) -> None:
    """Format and mount Lustre on *c*, taking down what is mounted first.

    Dies with the reason; raises ScriptFailed when llmount.sh does.  To
    be called inside working_on().  *os_family* is for a deploy, which
    may know it better than the VM's record.
    """
    from .cluster_failover import require_no_moved_facets

    require_no_moved_facets(whole(c), "mount")
    os_family = os_family or _family(c)
    libdir = lustre_libdir(os_family)
    _write_config(c, os_family)
    runner, script, command = _llmount(c, o, libdir)
    found = _look(c, runner, libdir)
    limit = o.timeout
    if limit is None:
        limit = llmount_timeout(found.targets, zfs=found.zfs)
    # A VM that is a cluster's node: most of its targets are on others.
    elsewhere = c.single and found.cluster
    watch = _NodeWatch([n.name for n in c.get_nodes()])
    with _real_nids(c, o, found.real_nids) as (real, write):
        _take_down(c, libdir, watch, found.up, limit, write)
        _run(c, watch, runner, script, command, limit)
        _check(c, o, runner, 0 if elsewhere else found.targets, real)
        _check_pi(c, o, runner.name, libdir)
    what = "Lustre servers" if o.server_only else "Lustre"
    print(f"{what} mounted on {c.name}")


@contextlib.contextmanager
def _real_nids(
    c: ClusterInfo, o: MountOptions, was: dict[str, bool]
) -> Iterator[tuple[bool, str]]:
    """Goes around a mount that turns real NIDs on or off, or leaves them
    as they were.  Gives whether they are on, and the shell that sets each
    node's while no Lustre module is loaded.

    A mount that fails puts the nodes' settings back.  One that fails
    because this Lustre does not use real NIDs is taken down first, since
    what is mounted then is what the option is there to avoid.
    """
    real, asked = o.real_nids, o.real_nids is not None
    if real is None:
        kept = real_nids.kept(was)
        real = bool(kept)
        if kept:
            print(f"{c.name}: {kept}")
    changed = [name for name, on in was.items() if on != real]

    def put_back(name: str) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            command = real_nids.write_command(was[name])
            run_ssh(_ssh_host(name), command, timeout=60)

    try:
        yield real, real_nids.write_command(real) if changed else "true"
    except _NotReal as e:
        try:
            unmount(c)
            now = "Lustre is unmounted again"
        except (RuntimeError, SystemExit):
            now = "unmounting Lustre again failed"
        _each(changed, put_back)
        die(
            f"{e}\n  {now}; "
            + (
                "real NIDs are off, as before"
                if asked and not any(was.values())
                else real_nids.KEPT
            )
        )
    except BaseException:
        _each(changed, put_back)
        raise
    if changed and asked:
        print(
            f"{c.name}: real NIDs are {'on until --no-real-nids' if real else 'off'}"
        )


def after_deploy(
    c: ClusterInfo, args: argparse.Namespace, os_family: str
) -> None:
    """End a deploy: mount if it was asked to."""
    o = MountOptions.of(args)
    if args.mount:
        mount(c, o, os_family)
    else:
        _leave_unmounted(c, o)


def _leave_unmounted(c: ClusterInfo, o: MountOptions) -> None:
    """Turn real NIDs off if asked to, or else say so if they are on."""
    command = real_nids.READ
    if o.real_nids is not None:
        command = real_nids.write_command(o.real_nids)

    def ask(name: str) -> bool:
        try:
            r = run_ssh(_ssh_host(name), command, timeout=60)
        except subprocess.TimeoutExpired as e:
            die(f"cannot set or read real NIDs on {name}: {e}")
        return real_nids.SAID in r.stdout

    said = _each([n.name for n in c.get_nodes()], ask)
    if on := sorted(name for name, is_on in said.items() if is_on):
        print(
            f"  {', '.join(on)}: {real_nids.KEPT}.  Only a mount by ltvm "
            f"checks that this Lustre uses them."
        )


def unmount(c: ClusterInfo, timeout: int | None = None) -> None:
    """Unmount Lustre on *c* and unload its modules; as mount().

    On a node of a cluster, the test framework takes down the whole
    cluster, which works from any node.
    """
    from .cluster_failover import require_no_moved_facets

    require_no_moved_facets(whole(c), "unmount")
    libdir = lustre_libdir(_family(c))
    node = c.local_node()
    watch = _NodeWatch([n.name for n in c.get_nodes()])
    # The node's own clients go with the script.
    deploy.unmount_clients(n.name for n in c.get_nodes() if n.name != node.name)
    command = f"{take_down_script(libdir)} && lustre_rmmod"
    limit = UNMOUNT_TIMEOUT if timeout is None else timeout
    _run(c, watch, node, "llmountcleanup.sh", command, limit)
