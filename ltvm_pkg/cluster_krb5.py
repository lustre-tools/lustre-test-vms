"""Kerberos for a cluster: the setup Lustre's sanity-krb5 needs.

The KDC runs on the cluster's first MDS node (the MGS node when it has
none).  Every node gets krb5.conf naming it and its own lustre_{mgs,
mds,oss,root}/<node> and host/<node> keys in /etc/krb5.keytab; the users
that own sanity-krb5's uids (RUNAS_ID 500 and 501) get password
principals, named as the nodes name them, since krb5_login.sh kinits as
`getent passwd $UID`.  The request-key rule for lgss_keyring
is Lustre's own, from the deployed tree, so Lustre must be deployed
first.  Every node, the KDC included, may be rhel- or debian-family
(Ubuntu, Debian).  The guest-side work is krb5-node.sh and krb5-kdc.sh
beside this module.

A single VM cannot run sanity-krb5 at all: every connection there is
over 0@lo, and sptlrpc applies no flavor on 0@lo (LU-13343).
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
from pathlib import Path

from . import vm_claim
from .qemu_run import die
from .vm_net import sshpass_ssh_argv
from .vm_state import ClusterInfo, ClusterNode, VMInfo

NODE_SCRIPT = Path(__file__).parent / "krb5-node.sh"
KDC_SCRIPT = Path(__file__).parent / "krb5-kdc.sh"

DEFAULT_REALM = "LTVM.TEST"
# sanity-krb5's RUNAS_ID and the second user its tests run as
RUNAS_UIDS = (500, 501)


def _ssh(
    ip: str, command: str, *, stdin: str | bytes | None = None, timeout: int
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            sshpass_ssh_argv(ip, command),
            input=stdin,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        die(f"{ip}: a krb5 setup step did not finish within {timeout} s")


def _run_script(
    node: ClusterNode, ip: str, script: Path, args: list[str], timeout: int
) -> None:
    cmd = "bash -s -- " + " ".join(shlex.quote(a) for a in args)
    r = _ssh(ip, cmd, stdin=script.read_bytes(), timeout=timeout)
    if r.returncode != 0:
        out = (r.stdout + r.stderr).decode(errors="replace").strip()
        die(f"{script.name} failed on {node.name} (rc={r.returncode}):\n{out}")


def kdc_node(cluster: ClusterInfo) -> ClusterNode:
    mds = cluster.mds_nodes()
    return mds[0] if mds else cluster.mgs_node()


# OS families krb5-node.sh and krb5-kdc.sh know how to set up, in any
# role.  suse has no path in either yet.
FAMILIES = ("rhel", "debian")


def family_problem(cluster: ClusterInfo, families: dict[str, str]) -> str:
    """Why ``cluster krb5`` cannot set up these nodes, or "".

    ``families`` maps each node to its target's OS family.  Every node
    is checked, so a mixed cluster is refused before anything runs.
    """
    kdc = kdc_node(cluster).name
    bad = []
    for n in cluster.get_nodes():
        fam = families[n.name]
        if fam not in FAMILIES:
            what = "KDC" if n.name == kdc else ", ".join(n.roles)
            bad.append(f"{n.name} ({what}, {fam})")
    if not bad:
        return ""
    return (
        "cluster krb5 supports rhel- and debian-family (Ubuntu, Debian) "
        "nodes; not: " + ", ".join(bad)
    )


def uid_owners(
    node: ClusterNode, ip: str, uids: tuple[int, ...], timeout: int
) -> dict[int, str]:
    """The user each of ``uids`` belongs to on ``node``."""
    r = _ssh(ip, "getent passwd " + " ".join(map(str, uids)), timeout=timeout)
    # getent exits 2 when it found only some of the uids.
    if r.returncode not in (0, 2):
        out = (r.stdout + r.stderr).decode(errors="replace").strip()
        die(f"{node.name}: cannot look up users (rc={r.returncode}):\n{out}")
    owners: dict[int, str] = {}
    for line in r.stdout.decode(errors="replace").splitlines():
        f = line.split(":")
        if len(f) > 2 and f[2].isdigit():
            owners[int(f[2])] = f[0]
    missing = [u for u in uids if u not in owners]
    if missing:
        die(
            f"{node.name}: no user owns uid "
            f"{', '.join(map(str, missing))}, which sanity-krb5 runs as"
        )
    return owners


def runas_users(
    nodes: list[ClusterNode],
    ips: dict[str, str],
    uids: tuple[int, ...],
    timeout: int,
) -> tuple[str, ...]:
    """The users owning ``uids``, the same on every node.

    A principal maps to a uid through the server's own passwd, so a
    node that names a uid differently would get another user's identity.
    """
    by_node = {n.name: uid_owners(n, ips[n.name], uids, timeout) for n in nodes}
    for uid in uids:
        names = {owners[uid] for owners in by_node.values()}
        if len(names) > 1:
            detail = ", ".join(
                f"{node}: {owners[uid]}" for node, owners in by_node.items()
            )
            die(f"the nodes disagree on who owns uid {uid} ({detail})")
    first = next(iter(by_node.values()))
    return tuple(first[u] for u in uids)


def setup(
    cluster: ClusterInfo,
    *,
    realm: str = DEFAULT_REALM,
    uids: tuple[int, ...] = RUNAS_UIDS,
    timeout: int = 600,
) -> None:
    nodes = cluster.get_nodes()
    ips = {n.name: VMInfo.load(n.name).ip for n in nodes}
    kdc = kdc_node(cluster)
    users = runas_users(nodes, ips, uids, timeout)
    print(
        "user principals: "
        + ", ".join(f"{u} (uid {i})" for u, i in zip(users, uids)),
        flush=True,
    )

    for n in nodes:
        print(f"{n.name}: krb5 client configuration", flush=True)
        _run_script(n, ips[n.name], NODE_SCRIPT, [realm, kdc.name], timeout)

    print(f"{kdc.name}: KDC for {realm}", flush=True)
    _run_script(
        kdc,
        ips[kdc.name],
        KDC_SCRIPT,
        [realm, " ".join(users), *(n.name for n in nodes)],
        timeout,
    )

    for n in nodes:
        r = _ssh(
            ips[kdc.name], f"cat /root/krb5-keytabs/{n.name}.keytab", timeout=60
        )
        if r.returncode != 0 or not r.stdout:
            die(f"cannot read {n.name}'s keytab from {kdc.name}")
        smoke = (
            "cat > /etc/krb5.keytab && chmod 600 /etc/krb5.keytab && "
            f"kinit -k -t /etc/krb5.keytab lustre_root/{n.name}@{realm} && "
            "kdestroy"
        )
        for u in users:
            login = (
                f"echo {shlex.quote(u)} | kinit > /dev/null && "
                "klist -s && kdestroy"
            )
            smoke += f" && su - {shlex.quote(u)} -c {shlex.quote(login)}"
        r = _ssh(ips[n.name], smoke, stdin=r.stdout, timeout=120)
        if r.returncode != 0:
            out = (r.stdout + r.stderr).decode(errors="replace").strip()
            die(f"{n.name}: keytab or kinit check failed:\n{out}")
        print(f"{n.name}: keytab installed, kinit OK", flush=True)

    print(f"krb5 ready: realm {realm}, KDC {kdc.name}")


def cmd_cluster_krb5(args: argparse.Namespace) -> None:
    from .vm_cluster import _node_state

    cluster = ClusterInfo.load(args.name)
    names = [n.name for n in cluster.get_nodes()]
    vm_claim.require_all(names, "krb5")
    down = [n for n in names if _node_state(n) != "up"]
    if down:
        die(
            f"cluster '{cluster.name}' has nodes not running: "
            f"{', '.join(down)}\n"
            f"  start them with: ltvm cluster start {cluster.name}"
        )
    from .vm_commands import _os_family_for_vm

    families = {
        n.name: _os_family_for_vm(VMInfo.load(n.name), "krb5")
        for n in cluster.get_nodes()
    }
    problem = family_problem(cluster, families)
    if problem:
        die(problem)
    setup(cluster, realm=args.realm, timeout=args.timeout)
