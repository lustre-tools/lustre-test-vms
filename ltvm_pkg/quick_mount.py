"""Mount Lustre without the test framework: --quick-mount.

It takes the place of llmount.sh in lustre_mount.mount(), on a single VM
and on a cluster: the targets, disks and backends that cfg/local.sh names,
formatted and mounted by quick-mount.sh.  What it gains, and what it
leaves out, is in docs/internals/deploy.md, "Quick mount".
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .vm_options import Option

SCRIPT = Path(__file__).parent / "quick-mount.sh"

OPTION = Option(
    ("--quick-mount",),
    spelling="switch",
    help="Format and mount without the test framework's llmount.sh, in a "
    "fraction of the time and with Lustre's own default settings: for your "
    "own commands, not for running sanity.sh by hand",
)

NOTE = (
    "  Mounted without the test framework: for your own commands, not for "
    "sanity.sh or auster.  `suite run` is fine, it mounts afresh."
)

# Prints the layout that llmount.sh would set up, in the shell that has
# read cfg/local.sh.  The defaults are the framework's (facet_fstype,
# mdsdevname, mdsvdevname and the like in test-framework.sh).
READ = r"""
target() { # name, disk, dataset, size, backend of its kind, default host
	local host=$1_HOST partner=$1failover_HOST own=$1_FSTYPE
	local backend=${!own:-${5:-${FSTYPE:-ldiskfs}}}
	echo "$1 target ${!host:-${6:--}} ${!partner:--} $backend" \
		"${2:--} $3 ${4:--}"
}
echo "quick $FSNAME ${MGSNID:--} $TIMEOUT $MOUNT ${MOUNT_OPTS:--}" \
	"${FORCE_LARGE_NID:-false} ${ZPOOL:-zpool}"
target mgs "$MGSDEV" "${MGSZFSDEV:-$FSNAME-mgs/mgs}" "$MGSSIZE" \
	"$MGSFSTYPE" "$mgs_HOST"
for ((i = 1; i <= ${MDSCOUNT:-1}; i++)); do
	disk=MDSDEV$i set=MDSZFSDEV$i
	target "mds$i" "${!disk:-$MDSDEVBASE$i}" \
		"${!set:-$FSNAME-mdt$i/mdt$i}" "$MDSSIZE" "$MDSFSTYPE" "$mds_HOST"
done
for ((i = 1; i <= ${OSTCOUNT:-2}; i++)); do
	disk=OSTDEV$i set=OSTZFSDEV$i
	target "ost$i" "${!disk:-$OSTDEVBASE$i}" \
		"${!set:-$FSNAME-ost$i/ost$i}" "$OSTSIZE" "$OSTFSTYPE" "$ost_HOST"
done
"""


@dataclass(frozen=True)
class Target:
    """One target, by the framework's name for it: mgs, mds1, ost1."""

    name: str
    host: str
    # The node that takes it over on a failover, or "".
    partner: str
    backend: str
    disk: str
    # Its pool and dataset, where the backend is ZFS.
    dataset: str
    size: str

    @property
    def kind(self) -> str:
        return self.name[:3]


@dataclass(frozen=True)
class Layout:
    """What READ printed."""

    targets: list[Target]
    # quick-mount.sh's variables.
    settings: dict[str, str]

    def named(self, name: str) -> Target:
        return next(t for t in self.targets if t.name == name)

    def of(self, kind: str) -> list[Target]:
        return [t for t in self.targets if t.kind == kind]

    @property
    def own_mgt(self) -> bool:
        """Whether the MGS has a target of its own, not MDT0000."""
        mgs, first = self.named("mgs"), self.named("mds1")
        return mgs.host != first.host or mgs.disk not in ("", first.disk)


def _word(word: str) -> str:
    """READ prints "-" for a variable that is empty."""
    return "" if word == "-" else word


def parse(said: dict[str, list[str]], only_node: str = "") -> Layout:
    """The layout in READ's output, by the first word of each line.

    *only_node* is the name of a single VM: cfg/local.sh may have its
    hostname, or nothing, for where a target is.
    """
    try:
        (fsname, mgsnid, timeout, mount, opts, large, zpool) = said["quick"]
        targets = [
            Target(
                name,
                only_node or host,
                "" if only_node or partner in ("-", host) else partner,
                backend,
                *map(_word, rest),
            )
            for name, (what, host, partner, backend, *rest) in (
                (k, v) for k, v in said.items() if v[:1] == ["target"]
            )
        ]
    except (KeyError, ValueError, TypeError) as e:
        raise RuntimeError(
            f"cannot read the targets in cfg/local.sh ({e!r}); "
            f"`llmount` without --quick-mount may say more"
        ) from e
    return Layout(
        targets,
        {
            "FSNAME": fsname,
            "MGSNID": _word(mgsnid),
            "TIMEOUT": timeout,
            "MOUNT": mount,
            "MOUNT_OPTS": _word(opts),
            "LARGE_NID": large,
            "ZPOOL": zpool,
        },
    )


def refusal(backends: Iterable[str]) -> str:
    """Why a file system on *backends* cannot have a quick mount, or ""."""
    if other := sorted(set(backends) - {"ldiskfs", "zfs"}):
        return (
            f"a quick mount is for ldiskfs and ZFS, not {', '.join(other)}; "
            f"use llmount.sh instead (--mount, or `llmount` alone)"
        )
    return ""


class _Steps:
    """What each node runs, in steps: a step starts on every node once the
    one before it has ended on all of them."""

    def __init__(self, first: dict[str, list[str]]) -> None:
        self.calls = [first]

    def then(self, calls: dict[str, str], after: Iterable[str]) -> None:
        """Run *calls*, by node, after what the nodes *after* have to do.
        That needs no step of its own if it is all on one node."""
        if not calls:
            return
        if len({*calls, *after}) > 1:
            self.calls.append({})
        for node, call in calls.items():
            self.calls[-1].setdefault(node, []).append(call)


def steps(
    layout: Layout, clients: list[str], *, no_format: bool = False
) -> list[dict[str, str]]:
    """The steps of a quick mount: what to run on each node, by node."""
    mgs = layout.named("mgs" if layout.own_mgt else "mds1")
    used = [t for t in layout.targets if t.kind != "mgs" or t is mgs]
    first = {}
    for node in dict.fromkeys(h for t in used for h in (t.host, t.partner)):
        if not node:
            continue
        held = {t.backend for t in used if node in (t.host, t.partner)}
        first[node] = [f"load_server {' '.join(sorted(held))}"]
        if not no_format and any(t.host == node for t in used):
            first[node].append("format")
    for node in clients:
        first.setdefault(node, ["load_client"])

    def start(targets: list[Target]) -> dict[str, str]:
        names: dict[str, list[str]] = {}
        for t in targets:
            names.setdefault(t.host, []).append(t.name)
        return {node: f"start {' '.join(ts)}" for node, ts in names.items()}

    # An OST that registers while an MDT does is refused for good: the MGS
    # finds the MDT's log empty ("log is empty! Logical error").
    mdts, osts = layout.of("mds"), layout.of("ost")
    plan = _Steps(first)
    plan.then(start([mgs]), [mgs.host])
    if layout.own_mgt:
        plan.then(start(mdts[:1]), [mgs.host])
    plan.then(start(mdts[1:]), [mdts[0].host])
    plan.then(start(osts), [t.host for t in [*mdts, *osts]])
    others = len(osts) + len(mdts) - 1
    for node in dict.fromkeys(t.host for t in mdts):
        mine = sum(t.host == node for t in mdts)
        plan.calls[-1].setdefault(node, []).append(f"wait_mdts {mine * others}")
    plan.then(
        {node: "mount_client" for node in clients},
        [t.host for t in layout.targets],
    )
    return [
        {node: _script(layout, used, node, calls) for node, calls in s.items()}
        for s in plan.calls
    ]


def _script(
    layout: Layout, used: list[Target], node: str, calls: list[str]
) -> str:
    """quick-mount.sh for one node, with its targets, to run *calls*."""
    quote = shlex.quote
    head = [f"{k}={quote(v)}" for k, v in layout.settings.items()]
    mine = [t for t in used if t.host == node]
    for var, value in (
        ("DISK", lambda t: t.disk),
        ("BACKEND", lambda t: t.backend),
        ("DATASET", lambda t: t.dataset),
        ("SIZE", lambda t: t.size),
        ("PARTNER", lambda t: t.partner),
        ("ROLE", lambda t: _role(layout, t)),
    ):
        pairs = " ".join(f"[{t.name}]={quote(value(t))}" for t in mine)
        head.append(f"declare -A {var}=({pairs})")
    return "\n".join([*head, SCRIPT.read_text(), *calls])


def _role(layout: Layout, t: Target) -> str:
    """mkfs.lustre's options for what *t* is."""
    if t.kind == "mgs":
        return "--mgs"
    kind = {"mds": "--mdt", "ost": "--ost"}[t.kind]
    role = f"{kind} --index={int(t.name[3:]) - 1}"
    role += f" --fsname={layout.settings['FSNAME']}"
    if t.name == "mds1" and not layout.own_mgt:
        role = f"--mgs {role}"
    return role
