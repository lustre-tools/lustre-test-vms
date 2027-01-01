"""Mounting and unmounting Lustre, on a cluster or a single VM."""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import time

from . import deploy, host_dump, nvme_pi, remote_host
from .qemu_run import die, is_running, run
from .vm_cluster import CLUSTER_BLOCK_BEGIN
from .vm_net import sshpass_ssh_argv
from .vm_state import (
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    ClusterInfo,
    ClusterNode,
    VMInfo,
    lustre_libdir,
)


def _require_cluster_block(cluster: ClusterInfo, os_family: str) -> None:
    """Refuse to mount from a node whose cfg/local.sh does not describe
    the cluster: llmount.sh would format a filesystem on that node alone
    and report success."""
    node = cluster.local_node()
    try:
        blocks = deploy.read_kept_blocks(
            VMInfo.load(node.name).ssh_host, os_family
        )
    except subprocess.TimeoutExpired:
        return
    except RuntimeError as e:
        die(f"{node.name} is unreachable: {e}", EXIT_UNREACHABLE)
    if CLUSTER_BLOCK_BEGIN not in blocks:
        die(
            f"{node.name}'s cfg/local.sh has no cluster configuration, so "
            f"llmount.sh would format a single-node filesystem on it.  "
            f"Write it first: ltvm cluster deploy {cluster.name} --build "
            f"<lustre tree> --userspace-only, or --image-lustre to run the "
            f"images' Lustre"
        )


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


def expected_targets(cluster: ClusterInfo, ost_count: int = 0) -> int:
    """How many targets llmount.sh mounts, as the cluster block counts
    them: the MDTs, the OSTs, and an MGT that is not MDT0."""
    mdts = sum(n.mdt_disks for n in cluster.mds_nodes())
    osts = ost_count or sum(n.ost_disks for n in cluster.oss_nodes())
    return mdts + osts + int(cluster.mgs_node().own_mgt)


def _check_mounted(
    cluster: ClusterInfo,
    node: ClusterNode,
    *,
    server_only: bool,
    ost_count: int,
) -> None:
    """Die unless the cluster's targets, and unless ``server_only`` a
    client on ``node``, are mounted.

    llmount.sh's exit status is not enough: one that does not know an
    option may print its usage and exit 0, or ignore it and mount
    something else.
    """
    servers = {
        n.name for n in cluster.get_nodes() if n.is_mgs or n.is_mds or n.is_oss
    }
    targets: dict[str, int] = {}
    clients = 0
    for name in sorted(servers | {node.name}):
        try:
            r = run(
                sshpass_ssh_argv(VMInfo.load(name).ssh_host, _COUNT_MOUNTS),
                capture_output=True,
                timeout=60,
            )
            if r.returncode != 0:
                die(
                    f"cannot read the Lustre mounts on {name} "
                    f"(rc={r.returncode}): "
                    f"{(r.stderr or '').strip() or '(no stderr)'}"
                )
            t, c = (int(x) for x in r.stdout.split())
        except (subprocess.TimeoutExpired, ValueError) as e:
            die(f"cannot read the Lustre mounts on {name}: {e}")
        if name in servers:
            targets[name] = t
        if name == node.name:
            clients = c
    want = expected_targets(cluster, ost_count)
    found = sum(targets.values())
    problems = []
    if found < want:
        per_node = ", ".join(f"{k} {v}" for k, v in sorted(targets.items()))
        problems.append(f"{found} of {want} targets are mounted ({per_node})")
    if not server_only and not clients:
        problems.append(f"no client is mounted on {node.name}")
    if problems:
        die(
            f"the mount exited 0, but {' and '.join(problems)}; the output "
            f"above says why"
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
        exited."""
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
        self, argv: list[str], script: str, timeout: int, *, quiet: bool = False
    ) -> int:
        """Run *argv* and return its status; raises TimeoutExpired."""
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


def _run_llmount(
    cluster: ClusterInfo,
    os_family: str,
    *,
    cleanup: bool = False,
    server_only: bool = False,
    timeout: int = 300,
    ost_count: int | None = None,
    no_format: bool = False,
) -> None:
    """Run llmount.sh, or with ``cleanup`` llmountcleanup.sh, for the cluster.

    The cluster block in cfg/local.sh names every node, so the one run
    brings the whole cluster up or down, remote module loads included.
    It runs on the first client, the node that block treats as local: run
    anywhere else, llmount.sh also mounts a client there that
    llmountcleanup.sh never unmounts, and lustre_rmmod then fails on it.
    A servers-only mount mounts no client, so it runs on the MGS node
    with the servers' own scripts: the clients may hold another Lustre,
    or none yet.  ``no_format`` mounts the targets as the disks hold them.
    """
    from .cluster_failover import require_no_moved_facets

    require_no_moved_facets(cluster, "unmount" if cleanup else "mount")
    node = cluster.local_node()
    if server_only and not cleanup:
        node = cluster.mgs_node()
    node_vm = VMInfo.load(node.name)
    lustre_dir = lustre_libdir(os_family)
    script = "llmountcleanup.sh" if cleanup else "llmount.sh"
    cmd = f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} bash {script}"
    if cleanup:
        cmd += " && lustre_rmmod"
    elif server_only:
        cmd = (
            f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} bash -c "
            f"{shlex.quote(_SERVER_ONLY_MOUNT)} llmount.sh"
        )

    if no_format:
        # The variable, not llmount.sh --no-format, which 2.15 has not.
        cmd = f"export NOFORMAT=true; {cmd}"

    watch = _NodeWatch([n.name for n in cluster.get_nodes()])
    # Both ways: llmount.sh starts by taking a mounted cluster down.
    deploy.unmount_clients(n.name for n in cluster.get_nodes())
    if not cleanup:
        # A mounted cluster first comes down as llumount takes it down,
        # from the same node; then every node is swept for what that
        # left, dm-flakey maps above all, which hold the disks and fail
        # the format in llmount.sh.
        down = cluster.local_node()
        print(f"Cleaning up previous Lustre state from {down.name}...")
        with contextlib.suppress(subprocess.TimeoutExpired):
            watch.run(
                sshpass_ssh_argv(
                    VMInfo.load(down.name).ssh_host,
                    f"cd {lustre_dir}/tests && LUSTRE={lustre_dir} "
                    "bash llmountcleanup.sh; true",
                ),
                "llmountcleanup.sh",
                timeout,
                quiet=True,
            )
        for n in cluster.get_nodes():
            with contextlib.suppress(subprocess.TimeoutExpired):
                run(
                    sshpass_ssh_argv(
                        VMInfo.load(n.name).ssh_host,
                        deploy.premount_sweep_script(),
                    ),
                    capture_output=True,
                    timeout=180,
                )
            watch.check(f"the sweep before {script}")

    print(f"Running {script} from {node.name}...", flush=True)
    try:
        rc = watch.run(sshpass_ssh_argv(node_vm.ssh_host, cmd), script, timeout)
    except subprocess.TimeoutExpired as e:
        die(
            f"{script} timed out after {e.timeout}s on {node.name}\n"
            f"  check `ssh {node.name} dmesg` and "
            f"`ltvm cluster exec {cluster.name} mds 'lctl dl'`; if it was "
            f"still making progress, rerun with a longer limit: "
            f"`ltvm cluster llmount {cluster.name} --timeout <seconds>`",
            EXIT_TIMEOUT,
        )
    if rc != 0:
        die(f"{script} failed (rc={rc})")
    if not cleanup:
        _check_mounted(
            cluster,
            node,
            server_only=server_only,
            ost_count=cluster.ost_count if ost_count is None else ost_count,
        )
        if any(VMInfo.load(oss.name).ost_pi for oss in cluster.oss_nodes()):
            try:
                print(
                    nvme_pi.verify_mount(
                        node_vm.ssh_host, lustre_dir, server_only=server_only
                    )
                )
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                die(str(e))
        # A servers-only mount leaves the clients to whatever they hold.
        deploy.drop_page_cache(
            {
                n.name: VMInfo.load(n.name).ssh_host
                for n in cluster.get_nodes()
                if not server_only or n.is_mgs or n.is_mds or n.is_oss
            }
        )
