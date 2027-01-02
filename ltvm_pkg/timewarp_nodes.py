"""Who else is there when a VM's idle time is skipped: --timewarp moves the
clock of one VM, and no other machine's with it.

One that ltvm knows of is a reason to refuse (:func:`not_alone`), and one
that Lustre in the VM is connected to is worth a warning
(:func:`other_machines`).  How the time is skipped makes no difference here.
"""

from __future__ import annotations

from .vm_state import ClusterInfo, ClusterNotFound, VMInfo

WHY = (
    "each node's idle time is skipped by itself, so their clocks drift "
    "apart and Lustre sees timeouts and evictions"
)
INSTEAD = (
    "use a single VM that holds the client and the servers, or run it "
    "without --timewarp"
)


def refusal(what: str) -> str:
    """Why --timewarp is not for *what*, which is more than one node."""
    return f"--timewarp cannot be used on {what}: {WHY}; {INSTEAD}"


def not_alone(vm: VMInfo) -> str | None:
    """Why it cannot be used on *vm*, by what ltvm knows of the others."""
    if vm.share_disks or vm.disks_from:
        return refusal("a VM that shares its data disks")
    for name in ClusterInfo.all_names():
        try:
            nodes = ClusterInfo.load(name).get_nodes()
        except ClusterNotFound:
            continue
        if any(n.name == vm.name for n in nodes):
            return refusal(f"a node of a cluster ({name})")
    return None


# Prints the NIDs of this node and of what its Lustre is connected to now,
# for other_machines().  For bash in the guest, in the ssh that gets it ready:
# it takes a few ms, changes nothing and always succeeds.
CONNECTIONS = r"""
if [[ -d /sys/module/lnet ]]; then
    lctl list_nids | sed 's/^/ltvm-nid own /'
    # The servers of its mounts and targets.
    lctl get_param -n '*.*.import' |
        sed -nE 's/^ *current_connection: *"?([^" ]+@[^" ]+).*/ltvm-nid peer \1/p'
    # The clients of its targets.  A NID stays after its last client left,
    # with no uuid.
    lctl get_param '*.*.exports.*.uuid' | awk '
        /\.exports\..*\.uuid=/ {
            nid = uuid = $0
            sub(/.*\.exports\./, "", nid)
            sub(/\.uuid=.*/, "", nid)
            sub(/.*\.uuid=/, "", uuid)
            if (uuid == "") next
        }
        nid { print "ltvm-nid peer " nid; nid = "" }'
fi 2>/dev/null
true
"""


def other_machines(name: str, said: str) -> str | None:
    """A warning if VM *name*'s Lustre is connected to another machine, by
    what CONNECTIONS printed there."""
    nids: dict[str, dict[str, None]] = {"own": {"0@lo": None}, "peer": {}}
    for line in said.splitlines():
        match line.split():
            case ["ltvm-nid", "own" | "peer" as whose, nid]:
                nids[whose][nid] = None
    others = [nid for nid in nids["peer"] if nid not in nids["own"]]
    if not others:
        return None
    shown = ", ".join(others[:3])
    if len(others) > 3:
        shown += f" and {len(others) - 3} more"
    return (
        f"warning: Lustre on {name} is connected to another machine "
        f"({shown}), and --timewarp skips the idle time of {name} only.  "
        "Their clocks drift apart, and Lustre may see timeouts and "
        f"evictions: {INSTEAD}"
    )
