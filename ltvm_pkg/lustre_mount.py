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
    deploy,
    host_dump,
    local_sh,
    mount_check,
    nvme_pi,
    quick_mount,
    real_nids,
    remote_host,
    timewarp,
    vm_claim,
)
from .cli.util import died_as_error
from .deploy import (
    _LUSTRE_MOUNTS,
    FORCE_UNMOUNT,
    UNMOUNT_CLIENTS,
)
from .local_sh import BLOCKS, CLUSTER, ROLE_FSTYPES
from .processes import die, is_running
from .vm_cluster import _node_state
from .vm_commands import _in_hand, _os_family_for_vm
from .vm_net import (
    SSH_KEEPALIVE_OPTS,
    SshFailed,
    command_argv,
    run_ssh,
)
from .vm_state import (
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    ClusterInfo,
    ClusterNode,
    VMInfo,
    clusters_of_vms,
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
    # Without llmount.sh.
    quick_mount: bool = False
    # Skips the VM's idle time meanwhile.
    warp: timewarp.Timewarp | None = None

    @classmethod
    def of(
        cls, args: argparse.Namespace, warp: timewarp.Timewarp | None = None
    ) -> MountOptions:
        """What a mount command, or a deploy with --mount, was given."""
        timeout = getattr(args, "timeout", None)
        return cls(
            timeout=getattr(args, "mount_timeout", timeout),
            server_only=bool(getattr(args, "server_only", False)),
            no_format=bool(getattr(args, "no_format", False)),
            real_nids=getattr(args, "real_nids", None),
            quick_mount=bool(getattr(args, "quick_mount", False)),
            warp=warp,
        )


class ScriptFailed(RuntimeError):
    """llmount.sh, llmountcleanup.sh or the quick mount exited with a
    status."""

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


class _NodeWatch:
    """Ends a cluster-wide script when a node dies, and all that a command
    runs when *limit* seconds are over.

    The scripts wait on a node that stopped answering for as long as they
    are let, and ssh does not notice that its own guest rebooted.  With
    *warp*, of a single VM, its idle time is skipped while they run.
    """

    def __init__(
        self,
        names: list[str],
        limit: int,
        warp: timewarp.Timewarp | None = None,
    ) -> None:
        self.warp = warp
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
        self.limit = limit
        self.deadline = time.monotonic() + limit

    def left(self) -> float:
        """The seconds until the limit, 0 once it is over."""
        return max(0.0, self.deadline - time.monotonic())

    # Seconds.  The longest wait in quick-mount.sh is 30.
    END_LIMIT = 45

    def check(self, script: str) -> None:
        """Die if a node panicked since the watch began, or its QEMU
        exited.  For one thread only: a console's saw() uses up the
        marker it finds."""
        for vm, console in self.nodes:
            if isinstance(console, remote_host.ConsoleWatch):
                # A host that does not answer must not hold up the limit.
                wait = min(60, max(1, self.left()))
                panicked = console.saw(host_dump.PANIC_MARKER, wait)
                gone = remote_host.node_gone(vm, wait)
            else:
                panicked = console.saw(host_dump.PANIC_MARKER)
                gone = not is_running(vm)
            if panicked:
                die(
                    f"{vm.name} panicked during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows the panic and "
                    f"`ltvm vm crash-collect {vm.name}` collects the vmcore"
                )
            if gone:
                die(
                    f"{vm.name}'s QEMU exited during {script}\n"
                    f"  `ltvm vm console-log {vm.name}` shows its last output"
                )

    def run(
        self, node: str, command: str, script: str, *, quiet: bool = False
    ) -> int:
        """Run *command* on *node* and return its status; raises
        TimeoutExpired unless it ends within the limit."""
        return self.run_all({node: command}, script, quiet=quiet)[node]

    def _run_warped(self, command: str, script: str, quiet: bool) -> int | None:
        assert self.warp
        r = self.warp.run(
            command,
            self.left(),
            stream=None if quiet else sys.stdout,
            check=lambda: self.check(script),
        )
        self.check(script)
        return r.returncode if r else None

    def run_all(
        self, commands: dict[str, str], script: str, *, quiet: bool = False
    ) -> dict[str, int]:
        """Run each node's command, all at once, and return the statuses;
        raises TimeoutExpired unless they end within the limit.

        Once one fails the others have END_LIMIT to end, and those that do
        not are left out.  Killing their ssh at once would leave a guest
        formatting or mounting under the next attempt."""
        if self.warp:
            ((node, command),) = commands.items()
            rc = self._run_warped(command, script, quiet)
            if rc is not None:
                return {node: rc}
        out = subprocess.DEVNULL if quiet else None
        failed = False
        started: dict[str, subprocess.Popen[bytes]] = {}
        try:
            for node, command in commands.items():
                argv = command_argv(
                    _ssh_host(node), command, extra_opts=SSH_KEEPALIVE_OPTS
                )
                started[node] = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out
                )
            while True:
                running = [p for p in started.values() if p.poll() is None]
                if running:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        running[0].wait(timeout=min(1, self.left()))
                # Both before the check, which takes time of its own: what
                # ends during it may have ended too late.
                ended = {
                    node: p.returncode
                    for node, p in started.items()
                    if p.poll() is not None
                }
                late = not self.left()
                self.check(script)
                if late and not failed:
                    raise subprocess.TimeoutExpired(script, self.limit)
                if late or len(ended) == len(started):
                    return ended
                if not failed and any(ended.values()):
                    failed = True
                    self.deadline = min(
                        self.deadline, time.monotonic() + self.END_LIMIT
                    )
        finally:
            for p in started.values():
                if p.poll() is None:
                    p.kill()
                    p.wait()


def llmount_timeout(targets: int, *, zfs: bool = False) -> int:
    """A time limit for a mount that grows with what llmount.sh formats.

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
    require_up(c, own)
    with _in_hand(names, doing):
        yield


def require_up(c: ClusterInfo, names: list[str]) -> None:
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
    name = clusters_of_vms().get(c.name) if c.single else None
    return ClusterInfo.load(name) if name else c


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


def before_deploy(
    c: ClusterInfo, args: argparse.Namespace
) -> timewarp.Timewarp | None:
    """What the end of a deploy has to say or refuse, before its build,
    which takes minutes.  A quick mount is a mount from here on.  Returns
    what after_deploy() is to have as *warp*."""
    if getattr(args, "quick_mount", False):
        args.mount = True
        asked = (getattr(args, k, None) for k in BACKEND_OPTIONS)
        if why := quick_mount.refusal(filter(None, asked)):
            die(why)
        if (cluster := whole(c)) is not c:
            _no_quick_node(c, cluster.name)
    real = getattr(args, "real_nids", None)
    warn_of_cluster(c, real, args.mount)
    if real and not args.mount:
        die(
            "--real-nids needs --mount: only a mount shows whether this "
            "Lustre uses them"
        )
    if not args.mount:
        if getattr(args, "timewarp", None):
            die(
                "--timewarp needs --mount or --quick-mount: nothing else of "
                "a deploy waits for the guest"
            )
        return None
    return timewarp.Timewarp.of(args, c.name) if c.single else None


# The options of a deploy that name a backend.
BACKEND_OPTIONS = ("fstype", *(f"{role}_fstype" for role in ROLE_FSTYPES))

# In the tests directory: does its cfg/local.sh describe a cluster?  Half a
# block, from a deploy that was interrupted, names no other node.
HAS_BLOCK = (
    f"sed -n '/^{CLUSTER}/,/^{BLOCKS[CLUSTER]}/p' cfg/local.sh "
    f"| grep -q '^{BLOCKS[CLUSTER]}'"
)


def no_block(node: str, cluster: str) -> NoReturn:
    """Die because *node*'s cfg/local.sh is not the cluster's."""
    die(
        f"{node}'s cfg/local.sh has no cluster configuration, or not the one "
        f"on record, so llmount.sh or a suite would format another "
        f"filesystem.  Write it first: ltvm cluster deploy {cluster} --build "
        f"<lustre tree> --userspace-only, or --image-lustre to run the "
        f"images' Lustre"
    )


@dataclass(frozen=True)
class _Found:
    """What _look() read before a mount."""

    # The nodes that have Lustre loaded or mounted.
    up: list[str]
    # Which nodes have real NIDs on.
    real_nids: dict[str, bool]
    # The targets that llmount.sh will set up, and whether any is on ZFS,
    # by the cfg/local.sh it reads.
    targets: int
    zfs: bool
    # Whether that file describes a cluster.
    cluster: bool
    # What quick_mount.READ printed, by the first word of each line.
    layout: dict[str, list[str]]


def _suite_check(c: ClusterInfo) -> str:
    """Shell that fails while a suite runs on its node, for each node of
    *c*.  A suite's start has the nodes in hand as working_on() does, but
    not for as long as the suite then runs."""
    from .suite_active import active_run_check

    check = active_run_check()
    # A suite on the whole cluster runs from one node, maybe not in *c*.
    runs = whole(c).local_node().name
    if runs not in {n.name for n in c.get_nodes()}:
        if _node_state(runs) == "up":
            r = run_ssh(_ssh_host(runs), check, timeout=60)
            if r.returncode == 125:
                die(f"{runs}: {r.stderr.strip()}")
    return check


def _look(c: ClusterInfo, runner: ClusterNode, os_family: str) -> _Found:
    """Ask every node what the mount needs to know, in one ssh each.

    A single VM's cfg/local.sh is made to name its disks and its LNet in
    the same one: an image's own Lustre has the stock file.  A cluster's
    comes from `cluster deploy` alone, with the settings that only that
    command is given, and has to be the one on record: llmount.sh would
    format something else and report success.
    """
    libdir = lustre_libdir(os_family)
    up = (
        "if [ -d /sys/module/libcfs ] || [ -d /sys/module/ldiskfs ] || "
        f'[ -n "$({_LUSTRE_MOUNTS})" ]; then echo up; fi; '
        f"{real_nids.READ}; {timewarp.AHEAD}"
    )
    fstypes = " ".join(f"${v}" for v in ("FSTYPE", *ROLE_FSTYPES.values()))
    read = (
        ". cfg/local.sh >/dev/null 2>&1; "
        'echo "targets ${MDSCOUNT:-1} ${OSTCOUNT:-2}"; '
        f'echo "backends {fstypes}"; '
        f"{quick_mount.READ}"
    )
    config = (
        f"cd {libdir}/tests 2>/dev/null || exit 0; "
        f"! {HAS_BLOCK} || echo cluster; "
        f"LUSTRE={libdir} bash -c {shlex.quote(read)}; true"
    )
    files: dict[str, str] = {}
    readers = {c.local_node().name, runner.name}
    free = _suite_check(c)

    def ask(name: str) -> dict[str, list[str]]:
        command = up + "true"
        if name in readers:
            # As configure_vm() asks a VM.
            command = f"( {up}{config} )\n{deploy.ask_local_sh(os_family)}"
        vm = VMInfo.load(name)
        try:
            if c.single:
                out = deploy.configure_vm(
                    vm, os_family, before=free, then=up + config
                )
            else:
                limit = deploy.step_timeout()
                r = run_ssh(vm.ssh_host, free + command, timeout=limit)
                if r.returncode == 255:
                    raise SshFailed(vm.ssh_host, r)
                if r.returncode:
                    raise RuntimeError(r.stderr.strip())
                out, files[name] = deploy.split_local_sh(r.stdout)
        except (SshFailed, subprocess.TimeoutExpired) as e:
            die(f"{name} is unreachable: {e}", EXIT_UNREACHABLE)
        except RuntimeError as e:
            die(f"{name}: {e}")
        timewarp.ahead(name, out, "it is put right now, with Lustre unmounted")
        words = (line.split() for line in out.splitlines())
        return {w[0]: w[1:] for w in words if w}

    said = _each([n.name for n in c.get_nodes()], ask)
    for name in sorted(readers):
        counts = said[name].get("targets", [])
        if len(counts) != 2 or not all(n.isdigit() for n in counts):
            die(
                f"cannot read how many targets {libdir}/tests/cfg/local.sh on "
                f"{name} sets up: is Lustre installed there?"
            )
        if not c.single and (
            "cluster" not in said[name] or not _on_record(c, *map(int, counts))
        ):
            no_block(name, c.name)
    if not c.single:
        local_sh.take_over(c, files[runner.name])
    mine = said[runner.name]
    return _Found(
        up=[n for n, words in said.items() if "up" in words],
        real_nids={n: real_nids.SAID in words for n, words in said.items()},
        targets=sum(map(int, mine["targets"])),
        zfs="zfs" in mine.get("backends", []),
        cluster="cluster" in mine,
        layout=mine,
    )


def _on_record(c: ClusterInfo, mdts: int, osts: int) -> bool:
    """Whether *c* has these.  The framework makes up OSTs for none."""
    recorded = c.ost_count or sum(n.ost_disks for n in c.oss_nodes()) or osts
    return (sum(n.mdt_disks for n in c.mds_nodes()), recorded) == (mdts, osts)


def _take_down(
    c: ClusterInfo, libdir: str, watch: _NodeWatch, up: list[str], then: str
) -> None:
    """Take down what an earlier mount left, free the disks, and run
    *then* on every node.  Dies if any of it does not end, as nothing may
    be formatted while it goes on.

    As an unmount does it, from the same node, when any node has Lustre
    up; its test-framework setup alone takes a second.  Then every node
    is swept for what that left, or what a node that was restarted never
    took down: dm-flakey maps above all.
    """
    then = f"{timewarp.PUT_RIGHT}{then}"
    local = c.local_node().name
    others = [n.name for n in c.get_nodes() if n.name != local]
    print(f"Cleaning up previous Lustre state on {c.name}...", flush=True)
    # Each node's status, or None if it ran out of time.  Nothing in the
    # scripts fails but ssh and *then*.
    ended: dict[str, int | None] = {}
    if up:
        deploy.unmount_clients(others)
        script = f"{premount_cleanup_script(libdir)}; {then}"
        try:
            ended[local] = watch.run(
                local, script, "llmountcleanup.sh", quiet=True
            )
        except subprocess.TimeoutExpired:
            _timed_out(c, watch, local, "llmountcleanup.sh", "llmount")
    else:
        others.append(local)

    def sweep(name: str) -> int | None:
        try:
            r = run_ssh(
                _ssh_host(name),
                f"{premount_sweep_script()}; {then}",
                timeout=max(1, int(watch.left())),
            )
        except subprocess.TimeoutExpired:
            return None
        return r.returncode

    ended |= _each(others, sweep)
    what = "the cleanup before a mount"
    watch.check(what)
    for name, rc in sorted(ended.items()):
        if rc is None:
            _timed_out(c, watch, name, what, "llmount")
        if rc == real_nids.CANNOT_WRITE:
            die(f"cannot change {real_nids.CONF} on {name}")
        if rc:
            die(f"{what} failed on {name} (rc={rc})")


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
) -> None:
    """Run *script* for all of *c*, from *node*, or die saying why not."""
    left = f"up to {watch.left():.0f}s"
    print(f"Running {script} from {node.name} ({left})...", flush=True)
    try:
        rc = watch.run(node.name, command, script)
    except subprocess.TimeoutExpired:
        again = "llmount" if script == "llmount.sh" else "llumount"
        _timed_out(c, watch, node.name, script, again)
    if rc != 0:
        raise ScriptFailed(script, rc)


def _timed_out(
    c: ClusterInfo, watch: _NodeWatch, node: str, what: str, again: str
) -> NoReturn:
    die(
        f"{what} timed out after {watch.limit}s on {node}, and may "
        f"have left Lustre partly mounted\n"
        f"  check `ssh {node} dmesg` and "
        f"`ssh {c.mds_nodes()[0].name} lctl dl`; if it was still making "
        f"progress, rerun with a longer limit: "
        f"`{c.command} {again} {c.name} --timeout <seconds>` (a deploy "
        f"takes --mount-timeout)",
        EXIT_TIMEOUT,
    )


QUICK = "the quick mount"

# The framework's record of which node has each target.  llmount.sh starts
# by deleting it (init_test_env), and `ltvm cluster failover` reads it.
_FORGET_MOVED = 'rm -f "${TMP:-/tmp}"/{mgs,mds[0-9]*,ost[0-9]*}active'


def _no_quick_node(c: ClusterInfo, cluster: str) -> NoReturn:
    """Die because *c* is one node of a cluster.  llmount.sh reaches the
    others from there; a quick mount would format them all on this one."""
    die(
        f"{c.name} is a node of cluster {cluster}, and a quick mount is for "
        f"the whole cluster: ltvm cluster llmount {cluster} --quick-mount"
    )


def _quick_steps(
    c: ClusterInfo, o: MountOptions, found: _Found
) -> list[dict[str, str]]:
    """What a quick mount runs on each node, or die saying why it cannot."""
    if c.single and found.cluster:
        cluster = whole(c)
        _no_quick_node(c, "<name>" if cluster is c else cluster.name)
    layout = quick_mount.parse(found.layout, c.name if c.single else "")
    if why := quick_mount.refusal(t.backend for t in layout.targets):
        die(why)
    clients = [n.name for n in c.client_nodes() or [c.local_node()]]
    return quick_mount.steps(
        layout, [] if o.server_only else clients, no_format=o.no_format
    )


def _run_quick(
    c: ClusterInfo, watch: _NodeWatch, steps: list[dict[str, str]]
) -> None:
    """The step of mount() in place of _llmount() and _run()."""
    left = f"up to {watch.left():.0f}s"
    print(f"Mounting without llmount.sh ({left})...", flush=True)
    start = time.monotonic()
    for step in steps:
        try:
            ended = watch.run_all(step, QUICK)
        except subprocess.TimeoutExpired:
            _timed_out(c, watch, next(iter(step)), QUICK, "llmount")
        if rc := next(filter(None, ended.values()), 0):
            raise ScriptFailed(QUICK, rc)
    print(f"  Mounted in {time.monotonic() - start:.1f}s")
    print(quick_mount.NOTE)


class _NotReal(RuntimeError):
    """Real NIDs are on, and a node does not use them."""


def _check(
    c: ClusterInfo,
    o: MountOptions,
    runner: ClusterNode,
    targets: int,
    real: bool,
) -> None:
    """Die unless the targets and the clients are mounted, or after a
    servers-only mount a client is not on *runner*; and drop the nodes'
    page cache.  With *real*, raise _NotReal unless they use real NIDs.

    llmount.sh's exit status is not enough: one that does not know an
    option may print its usage and exit 0, or ignore it and mount
    something else.
    """
    # A servers-only mount leaves the clients to whatever they hold.
    nodes = [n for n in c.get_nodes() if n.is_server or not o.server_only]
    command = mount_check.script(real) + mount_check.TRY_DROP_PAGE_CACHE
    t0 = time.monotonic()

    def ask(name: str) -> tuple[mount_check.Answer, str]:
        try:
            r = run_ssh(_ssh_host(name), command, timeout=60)
        except subprocess.TimeoutExpired as e:
            die(f"cannot read the Lustre mounts on {name}: {e}")
        why = (r.stderr or "").strip() or "(no stderr)"
        answer = mount_check.read(r.stdout)
        if answer is None:
            die(
                f"cannot read the Lustre mounts on {name} "
                f"(rc={r.returncode}): {why}"
            )
        return answer, why if r.returncode else ""

    said = _each([n.name for n in nodes], ask)
    # An MGT that is not MDT0 is a target too.
    want = targets + int(c.mgs_node().own_mgt)
    # Without an OSS the framework has its OSTs on the node it runs on, which
    # is a client.
    mounted = {
        n.name: said[n.name][0].targets
        for n in nodes
        if n.is_server or said[n.name][0].targets
    }
    problems = []
    if sum(mounted.values()) < want:
        per_node = ", ".join(f"{k} {v}" for k, v in sorted(mounted.items()))
        problems.append(
            f"{sum(mounted.values())} of {want} targets are mounted "
            f"({per_node})"
        )
    if not o.server_only:
        clients = {runner.name, *(n.name for n in c.client_nodes())}
        if lacking := [n for n in sorted(clients) if not said[n][0].clients]:
            problems.append(f"no client is mounted on {', '.join(lacking)}")
    elif said[runner.name][0].clients:
        problems.append(f"a client is mounted on {runner.name} too")
    if problems:
        die(
            f"the mount exited 0, but {' and '.join(problems)}; the output "
            f"above says why"
        )
    for name, (answer, _) in sorted(said.items()):
        if answer.problems:
            raise _NotReal(f"{name}: {answer.problems[0]}")
    if dropped := [n for n, (_, kept) in said.items() if not kept]:
        print(
            f"  Dropped the page cache on {', '.join(dropped)} "
            f"({time.monotonic() - t0:.1f}s)"
        )
    for name, (_, kept) in said.items():
        if kept:
            print(
                f"  warning: could not drop the page cache on {name}: {kept}",
                file=sys.stderr,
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
    runner, script, command = _llmount(c, o, libdir)
    found = _look(c, runner, os_family)
    quick = _quick_steps(c, o, found) if o.quick_mount else []
    limit = o.timeout
    if limit is None:
        limit = llmount_timeout(found.targets, zfs=found.zfs)
    # A VM that is a cluster's node: most of its targets are on others.
    elsewhere = c.single and found.cluster
    watch = _NodeWatch([n.name for n in c.get_nodes()], limit, o.warp)
    with _real_nids(c, o, found.real_nids) as (real, write):
        if quick:
            write = f"{_FORGET_MOVED}; {write}"
        _take_down(c, libdir, watch, found.up, write)
        if quick:
            _run_quick(c, watch, quick)
        else:
            _run(c, watch, runner, script, command)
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
        if why := _ask_nids(name, real_nids.write_command(was[name]))[1]:
            print(
                f"  warning: real NIDs are not "
                f"{'on' if was[name] else 'off'} again on {name}: {why}",
                file=sys.stderr,
            )

    restore = changed
    try:
        yield real, real_nids.write_command(real) if changed else "true"
        restore = []
    except _NotReal as e:
        try:
            unmount(c)
            now = "Lustre is unmounted again"
        except (RuntimeError, SystemExit):
            now = "unmounting Lustre again failed"
        die(
            f"{e}\n  {now}; "
            + (
                "real NIDs are off, as before"
                if asked and not any(was.values())
                else real_nids.KEPT
            )
        )
    finally:
        _each(restore, put_back)
    if changed and asked:
        print(
            f"{c.name}: real NIDs are {'on until --no-real-nids' if real else 'off'}"
        )


def after_deploy(
    c: ClusterInfo,
    args: argparse.Namespace,
    os_family: str,
    warp: timewarp.Timewarp | None = None,
) -> None:
    """End a deploy: mount if it was asked to."""
    o = MountOptions.of(args, warp)
    if args.mount:
        mount(c, o, os_family)
    else:
        _leave_unmounted(c, o)
    if warp:
        warp.say()


def _ask_nids(name: str, command: str) -> tuple[str, str]:
    """What one of real_nids' commands prints on a node, and why it
    failed, or ""."""
    try:
        r = run_ssh(_ssh_host(name), command, timeout=60)
    except subprocess.TimeoutExpired as e:
        return "", str(e)
    why = (r.stderr or "").strip() or f"rc={r.returncode}"
    return r.stdout, why if r.returncode else ""


def _leave_unmounted(c: ClusterInfo, o: MountOptions) -> None:
    """Turn real NIDs off if asked to, or else say so if they are on."""
    asked = o.real_nids is not None
    command = real_nids.write_command(False) if asked else real_nids.READ

    def ask(name: str) -> bool:
        out, why = _ask_nids(name, command)
        if why and asked:
            die(f"cannot turn real NIDs off on {name}: {why}")
        return real_nids.SAID in out

    said = _each([n.name for n in c.get_nodes()], ask)
    if on := sorted(name for name, is_on in said.items() if is_on):
        print(
            f"  {', '.join(on)}: {real_nids.KEPT}.  Only a mount by ltvm "
            f"checks that this Lustre uses them."
        )


def unmount(
    c: ClusterInfo,
    timeout: int | None = None,
    warp: timewarp.Timewarp | None = None,
) -> None:
    """Unmount Lustre on *c* and unload its modules; as mount().

    On a node of a cluster, the test framework takes down the whole
    cluster, which works from any node.
    """
    from .cluster_failover import require_no_moved_facets

    require_no_moved_facets(whole(c), "unmount")
    libdir = lustre_libdir(_family(c))
    node = c.local_node()
    limit = UNMOUNT_TIMEOUT if timeout is None else timeout
    watch = _NodeWatch([n.name for n in c.get_nodes()], limit, warp)
    # The node's own clients go with the script.
    deploy.unmount_clients(n.name for n in c.get_nodes() if n.name != node.name)
    command = (
        f"{take_down_script(libdir)} && lustre_rmmod; rc=$?\n"
        f"{timewarp.PUT_RIGHT}exit $rc"
    )
    _run(c, watch, node, "llmountcleanup.sh", command)
