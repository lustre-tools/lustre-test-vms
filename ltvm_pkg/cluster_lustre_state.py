"""The Lustre part of `ltvm cluster status`: the targets of each server
with their recovery state, and the imports of each client and MDT.

A node that does not answer in a few seconds is reported as unreachable.
A failover test often leaves a node frozen, down or cut off, and status
must not wait for it.  `--wait-recovery` waits for `not_ready()` to find
nothing: an unreachable node counts as ready only when it is the failed
half of a failover pair whose partner holds all its targets.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .processes import is_running
from .vm_net import run_ssh
from .vm_state import ClusterInfo, ClusterNode, VMInfo, VMNotFound

_SSH_PROBE = 10
_TARGET_TYPES = ("mgs", "mdt", "obdfilter")
_HEALTHY = ("FULL", "IDLE")
_RECOVERY_KEYS = (
    "status",
    "connected_clients",
    "completed_clients",
    "evicted_clients",
    "time_remaining",
    "recovery_duration",
)


def parse_targets(dl: str, recovery: str) -> list[dict[str, Any]]:
    """Targets set up on a node, from `lctl dl` and recovery_status."""
    status: dict[str, dict[str, str]] = {}
    current = None
    for line in recovery.splitlines():
        # A one-line value follows the "=" (status: INACTIVE).
        m = re.match(r"^\w+\.([^.]+)\.recovery_status=(.*)$", line)
        if m:
            current = status.setdefault(m.group(1), {})
            line = m.group(2)
        key, sep, value = line.strip().partition(": ")
        if current is not None and sep and key in _RECOVERY_KEYS:
            current[key] = value
    targets = []
    for line in dl.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] in _TARGET_TYPES:
            name = fields[3]
            targets.append({"target": name, **status.get(name, {})})
    return targets


def parse_imports(text: str) -> list[dict[str, str]]:
    """Imports, from `lctl get_param {mgc,mdc,osc,osp}.*.import`."""
    imports: list[dict[str, str]] = []
    parts = re.split(r"^\w+\.(\S+)\.import=$", text, flags=re.M)
    for device, block in zip(parts[1::2], parts[2::2]):
        row = {}
        for key in ("target", "state", "current_connection"):
            m = re.search(rf"^\s+{key}: (.*)$", block, re.M)
            if m:
                row[key] = m.group(1).strip().strip('"')
        if row:
            imports.append({"device": device, **row})
    return imports


def _probe(node: ClusterNode) -> dict[str, Any]:
    try:
        vm = VMInfo.load(node.name)
    except (VMNotFound, ValueError):
        # The node table already says "missing" or "corrupt".
        return {"node": node.name, "reachable": False}
    # A node on another host has no QEMU here; ssh tells whether it is up.
    from .remote_host import host_of

    if not host_of(vm) and not is_running(vm):
        return {"node": node.name, "reachable": False}
    cmd = (
        "lctl dl 2>/dev/null; echo @@; "
        "lctl get_param '*.*.recovery_status' 2>/dev/null; echo @@; "
        "lctl get_param 'mgc.*.import' 'mdc.*.import' 'osc.*.import' "
        "2>/dev/null; echo @@; "
        "lctl get_param 'osp.*.import' 2>/dev/null"
    )
    try:
        r = run_ssh(vm.ssh_host, cmd, timeout=_SSH_PROBE, retry_connect=False)
    except subprocess.TimeoutExpired:
        return {"node": node.name, "reachable": False}
    # lctl's own status means nothing here: get_param fails on a server
    # with no osc.  Only ssh's 255 says the node did not answer.
    parts = (r.stdout or "").split("@@\n")
    if r.returncode == 255 or len(parts) != 4:
        return {"node": node.name, "reachable": False}
    row: dict[str, Any] = {"node": node.name, "reachable": True}
    if node.is_server:
        row["targets"] = parse_targets(parts[0], parts[1])
        row["osp"] = parse_imports(parts[3])
    if node.is_client:
        row["imports"] = parse_imports(parts[2])
    return row


def lustre_state(cluster: ClusterInfo) -> list[dict[str, Any]]:
    """Each node's targets and recovery state, or its client imports.

    A node that does not answer in a few seconds (frozen, down, link
    cut) is reported as unreachable, not waited for.
    """
    nodes = cluster.get_nodes()
    with ThreadPoolExecutor(max_workers=len(nodes) or 1) as pool:
        return list(pool.map(_probe, nodes))


FSNAME = "lustre"


def _target_of(facet: str) -> str:
    """The target a facet of local.sh names: mds2 is MDT0001."""
    kind = "MDT" if facet.startswith("mds") else "OST"
    return f"{FSNAME}-{kind}{int(facet[3:]) - 1:04x}"


def expected_targets(cluster: ClusterInfo) -> dict[str, tuple[str, ...]]:
    """target -> the nodes that may hold it: its host and that host's
    failover partner.  An empty tuple is an OST in a file
    (--ost-count), whose host local.sh does not name without its plan.
    """
    from .cluster_failover import node_facets

    if not any(n.is_mgs for n in cluster.get_nodes()):
        return {}
    partner_of = cluster.failover_partners()

    def holders(host: str) -> tuple[str, ...]:
        return (host, partner_of[host]) if host in partner_of else (host,)

    out = {"MGS": holders(cluster.mgs_node().name)}
    for host, facets in node_facets(cluster).items():
        for facet in facets:
            if facet != "mgs":
                out[_target_of(facet)] = holders(host)
    n_mdt = len(cluster.mdt_hosts())
    n_ost = cluster.ost_count or sum(n.ost_disks for n in cluster.oss_nodes())
    for i in range(n_mdt):
        out.setdefault(f"{FSNAME}-MDT{i:04x}", ())
    for i in range(n_ost):
        out.setdefault(f"{FSNAME}-OST{i:04x}", ())
    # local.sh may name more OSTs than --ost-count keeps.
    return {
        t: h
        for t, h in out.items()
        if not t.startswith(f"{FSNAME}-OST") or int(t[-4:], 16) < n_ost
    }


# A target whose recovery has ended, or never started.
_RECOVERY_DONE = ("COMPLETE", "INACTIVE")


def _import_problem(i: dict[str, str] | None) -> str:
    if i is None:
        return "missing"
    state = i.get("state", "?")
    if state in _HEALTHY:
        return ""
    return "evicted" if state == "EVICTED" else state


def not_ready(cluster: ClusterInfo, rows: list[dict[str, Any]]) -> list[str]:
    """Why the cluster is not ready for work after a failover; empty
    when it is.

    Each expected target must be mounted on exactly one reachable node
    of its own, out of recovery.  Each client must answer and have a
    FULL or IDLE import of the MGS and of every MDT and OST, and each
    MDT an OSP of every other target.  A node that does not answer is
    ready only as the failed half of a failover pair whose partner
    answers and holds all the pair's targets.
    """
    nodes = {n.name: n for n in cluster.get_nodes()}
    by_node = {r["node"]: r for r in rows}
    expected = expected_targets(cluster)
    holders: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for r in rows:
        for t in r.get("targets", []) if r.get("reachable") else []:
            holders.setdefault(t["target"], []).append((r["node"], t))
    why: list[str] = []
    for target, allowed in expected.items():
        held = holders.get(target, [])
        if not held:
            why.append(f"{target} not mounted on any node that answers")
            continue
        if len(held) > 1:
            why.append(
                f"{target} mounted on {' and '.join(n for n, _ in held)}"
            )
            continue
        holder, t = held[0]
        if allowed and holder not in allowed:
            why.append(f"{target} mounted on {holder}, not {'/'.join(allowed)}")
        status = t.get("status", "")
        if target == "MGS":
            continue
        if status not in _RECOVERY_DONE:
            why.append(f"{holder} {target} {status or 'no recovery_status'}")
        elif status == "COMPLETE" and "/" not in t.get("completed_clients", ""):
            # LU-18937: read between the end of recovery and its totals.
            why.append(f"{holder} {target} recovery_status incomplete")

    partner_of = cluster.failover_partners()
    for name, cn in nodes.items():
        if by_node.get(name, {}).get("reachable"):
            continue
        mate = partner_of.get(name) or cn.failover_for
        pair_targets = [t for t, a in expected.items() if name in a]
        excused = (
            not cn.is_client
            and mate
            and by_node.get(mate, {}).get("reachable")
            and all(
                [n for n, _ in holders.get(t, [])] == [mate]
                for t in pair_targets
            )
        )
        if not excused:
            why.append(f"{name} unreachable")

    mdts = sorted(t for t in expected if "-MDT" in t)
    osts = sorted(t for t in expected if "-OST" in t)
    for name, cn in nodes.items():
        row = by_node.get(name, {})
        if not cn.is_client or not row.get("reachable"):
            continue
        imports: dict[str, list[dict[str, str] | None]] = {}
        for i in row.get("imports", []):
            imports.setdefault(i.get("target", ""), []).append(i)
        for target in ["MGS", *mdts, *osts]:
            uuid = target if target == "MGS" else f"{target}_UUID"
            for i in imports.get(uuid) or [None]:
                problem = _import_problem(i)
                if problem:
                    why.append(f"{name} import of {target} {problem}")
    for mdt in mdts:
        held = holders.get(mdt, [])
        if len(held) != 1:
            continue
        osp = {i["device"]: i for i in by_node[held[0][0]].get("osp", [])}
        for target in [*mdts, *osts]:
            if target == mdt:
                continue
            kind = "osc" if "-OST" in target else "osp"
            problem = _import_problem(
                osp.get(f"{target}-{kind}-{mdt.split('-')[-1]}")
            )
            if problem:
                why.append(f"{mdt} OSP of {target} {problem}")
    return why


def wait_recovery(
    cluster: ClusterInfo, timeout: int, interval: int = 5
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """Probe until not_ready() finds nothing or *timeout* seconds pass.

    Returns the last probe, whether the cluster became ready, and each
    change in what kept it from ready, with its time.  Only a caller
    that asks waits: in a test, recovery may never end.
    """
    start = time.monotonic()
    deadline = start + timeout
    history: list[dict[str, Any]] = []
    while True:
        rows = lustre_state(cluster)
        why = not_ready(cluster, rows)
        if not history or history[-1]["not_ready"] != why:
            history.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "elapsed": round(time.monotonic() - start),
                    "not_ready": why,
                }
            )
        if not why:
            return rows, True, history
        left = deadline - time.monotonic()
        if left <= 0:
            return rows, False, history
        time.sleep(min(interval, left))


def print_history(history: list[dict[str, Any]]) -> None:
    """What kept the cluster from ready, at each change."""
    print()
    print("not ready:")
    for h in history:
        why = h["not_ready"]
        shown = "; ".join(why[:4]) or "ready"
        if len(why) > 4:
            shown += f"; and {len(why) - 4} more"
        print(f"  {h['time']} +{h['elapsed']}s  {shown}")
    # Before the error that follows on stderr.
    sys.stdout.flush()


def print_lustre_state(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    print()
    print("lustre:")
    for row in rows:
        if not row["reachable"]:
            print(f"  {row['node']:<20} unreachable")
            continue
        if row.get("targets") == []:
            print(f"  {row['node']:<20} no targets")
        for t in row.get("targets", []):
            state = t.get("status", "")
            done = t.get("completed_clients")
            if state == "RECOVERING":
                state += (
                    f" {done or '?'} done, {t.get('connected_clients', '?')}"
                    f" connected, {t.get('time_remaining', '?')}s left"
                )
            elif done:
                state += f" {done} clients"
            print(f"  {row['node']:<20} {t['target']:<20} {state}")
        imports = row.get("imports", [])
        if imports:
            counts: dict[str, int] = {}
            for i in imports:
                counts[i.get("state", "?")] = (
                    counts.get(i.get("state", "?"), 0) + 1
                )
            summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
            print(f"  {row['node']:<20} {len(imports)} imports: {summary}")
            for i in imports:
                # IDLE is an idle OSC that disconnected on purpose.
                if i.get("state") not in _HEALTHY:
                    print(
                        f"  {'':<20}   {i.get('target', '?')} "
                        f"{i.get('state', '?')} via "
                        f"{i.get('current_connection', '?')}"
                    )
