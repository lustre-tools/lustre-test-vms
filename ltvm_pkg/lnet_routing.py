"""LNet networks, routers and routes of a cluster (docs/LNET_ROUTING.md).

A node spec's ``@NET[/TYPE],...`` list becomes that node's extra NICs,
one ``NicSpec`` each, with ``net=`` and a subnet of the net's own.  At
deploy, ``plan_routes`` reads which nets every node is on and which
nodes are routers, and ``node_yaml`` turns one node's routes into the
YAML that ``lnetctl import`` loads.  The guest files that apply it on
every LNet load are at the end of this module.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass

from .nic_spec import NicSpec, NicSpecError

ROUTER_ROLE = "router"

# The NIC type a net gets when its item names none.
DEFAULT_TYPES = {"tcp": "tcp", "o2ib": "shmrdma"}
# The NIC types each LND runs on, as NicSpec.parse checks them.
LND_TYPES = {"tcp": ("tcp", "shmnet"), "o2ib": ("shmrdma", "softroce")}
# The second octet of each LND's subnets: tcpN is 10.210.N.0/24.
SUBNET_OCTET = {"tcp": 210, "o2ib": 211}
MAX_NET_NUMBER = 255

_NET_RE = re.compile(r"(tcp|o2ib)(0|[1-9][0-9]{0,2})")


class NetListError(ValueError):
    """A node spec's network list that does not parse or validate."""


def net_lnd(net: str) -> str:
    """The LND part of a net name: "tcp" for tcp1."""
    return net.rstrip("0123456789")


def printed_net(net: str) -> str:
    """*net* as Lustre prints it: net number 0 has none (tcp0 is tcp)."""
    lnd = net_lnd(net)
    return lnd if net[len(lnd) :] == "0" else net


def net_subnet(net: str) -> str:
    """The IPv4 /24 every NIC on *net* is addressed from."""
    m = _NET_RE.fullmatch(net)
    if m is None:
        raise NetListError(f"not a routed-cluster net: {net!r}")
    return f"10.{SUBNET_OCTET[m[1]]}.{int(m[2])}.0/24"


def parse_net_list(text: str) -> list[NicSpec]:
    """Parse ``NET[/TYPE][,NET[/TYPE]...]`` into one NicSpec per NIC."""
    if not text:
        raise NetListError("empty network list after '@'")
    nics: list[NicSpec] = []
    for item in text.split(","):
        net, _, nic_type = item.strip().partition("/")
        net = net.lower()
        m = _NET_RE.fullmatch(net)
        if m is None or int(m[2]) > MAX_NET_NUMBER:
            raise NetListError(
                f"network {item!r}: expected tcpN or o2ibN, N from 0 to "
                f"{MAX_NET_NUMBER}, optionally /TYPE"
            )
        lnd = m[1]
        nic_type = nic_type.lower() or DEFAULT_TYPES[lnd]
        if nic_type not in LND_TYPES[lnd]:
            raise NetListError(
                f"network {item!r}: a {lnd} net runs on "
                f"{' or '.join(LND_TYPES[lnd])}, not {nic_type!r}"
            )
        try:
            nics.append(
                NicSpec.parse(f"{nic_type}:net={net},subnet={net_subnet(net)}")
            )
        except NicSpecError as e:
            raise NetListError(str(e)) from None
    return nics


def nic_nets(nics: list[NicSpec]) -> list[str]:
    """The distinct nets of a node's NICs, in NIC order."""
    return list(dict.fromkeys(n.net for n in nics if n.net))


@dataclass(frozen=True)
class NodeNets:
    """What routing needs to know about one node."""

    name: str
    router: bool
    # (net, IPv4, IPv6) per extra NIC, in eth1, eth2 order.
    nids: tuple[tuple[str, str, str], ...]

    @property
    def nets(self) -> list[str]:
        return list(dict.fromkeys(net for net, _, _ in self.nids))

    def nid(self, net: str, ipv6: bool = False) -> str:
        """The node's first NID on *net*."""
        for n, ip4, ip6 in self.nids:
            if n == net:
                return f"{ip6 if ipv6 else ip4}@{printed_net(net)}"
        raise KeyError(f"{self.name} has no NIC on {net}")


@dataclass(frozen=True)
class Route:
    """One ``lnetctl route add``: *net* through *gateway*, *hops* away."""

    net: str
    gateway: str
    hops: int


def _hops_to(nodes: list[NodeNets], target: str) -> dict[str, int]:
    """Routers needed to reach *target* from each net: BFS over nets."""
    dist = {target: 0}
    queue = deque([target])
    routers = [n for n in nodes if n.router]
    while queue:
        net = queue.popleft()
        for r in routers:
            if net not in r.nets:
                continue
            for other in r.nets:
                if other not in dist:
                    dist[other] = dist[net] + 1
                    queue.append(other)
    return dist


def plan_routes(
    nodes: list[NodeNets], ipv6: bool = False
) -> dict[str, list[Route]]:
    """Every node's routes to the nets it is not on.

    The gateways for a net are the routers on one of the node's own
    nets from which that net is fewest routers away; ``hops`` counts
    the routers on the path, the gateway included.  A net no router
    leads to gets no route (``reach_problem`` reports it).
    """
    all_nets = sorted({net for n in nodes for net in n.nets})
    plans: dict[str, list[Route]] = {n.name: [] for n in nodes}
    for target in all_nets:
        dist = _hops_to(nodes, target)
        for node in nodes:
            if target in node.nets:
                continue
            best: list[Route] = []
            best_hops = 0
            for r in nodes:
                if not r.router or r.name == node.name:
                    continue
                # One gateway per router: LNet takes a router's NIDs for
                # one peer, and a second route through it is a duplicate.
                shared = [n for n in node.nets if n in r.nets]
                via = min((dist[n] for n in r.nets if n in dist), default=None)
                if not shared or via is None:
                    continue
                hops = via + 1
                if best and hops > best_hops:
                    continue
                if not best or hops < best_hops:
                    best, best_hops = [], hops
                best.append(Route(target, r.nid(shared[0], ipv6), hops))
            plans[node.name].extend(dict.fromkeys(best))
    return plans


def reach_problem(
    nodes: list[NodeNets], must_reach: list[tuple[list[str], str]]
) -> str | None:
    """Why some node cannot reach a server it needs, or None.

    Each *must_reach* entry is a server's nets and its description
    ("the MGS co1-mds"): every node but a router must reach one of them,
    on its own net or through routers.
    """
    routes = plan_routes(nodes)
    for node in nodes:
        if node.router:
            continue
        reachable = set(node.nets) | {r.net for r in routes[node.name]}
        for nets, why in must_reach:
            if not reachable & set(nets):
                return (
                    f"{node.name} (on {', '.join(node.nets) or 'no net'}) "
                    f"cannot reach {why} (on {', '.join(nets)}): no "
                    f"router joins their nets"
                )
    return None


def wire_problem(node_nics: dict[str, list[NicSpec]]) -> str | None:
    """Why one net would span the host bridge and shmrdmad's switch."""
    seen: dict[str, tuple[bool, str]] = {}
    for name, nics in node_nics.items():
        for nic in nics:
            first = seen.setdefault(nic.net, (nic.on_switch, name))
            if first[0] != nic.on_switch:
                return (
                    f"{nic.net} is on shmrdmad's switch on "
                    f"{first[1] if first[0] else name} and on the host "
                    f"bridge on {name if first[0] else first[1]}, which "
                    f"cannot reach each other: give each its own net"
                )
    return None


def node_yaml(routes: list[Route], router: bool) -> str:
    """The YAML ``lnetctl import`` reads for one node."""
    lines = ["# Written by ltvm cluster deploy; see docs/LNET_ROUTING.md."]
    if routes:
        lines.append("route:")
        for r in routes:
            lines += [
                f"    - net: {printed_net(r.net)}",
                f"      gateway: {r.gateway}",
                f"      hop: {r.hops}",
            ]
    if router:
        lines += ["routing:", "    enable: 1"]
    return "\n".join(lines) + "\n"


# ── guest files ──────────────────────────────────────────

LNET_YAML = "/etc/ltvm/lnet.yaml"
LNET_UP = "/usr/sbin/ltvm-lnet-up"
LNET_MODPROBE = "/etc/modprobe.d/ltvm-lnet.conf"
LNET_UNIT = "ltvm-lnet.service"
LNET_UNIT_PATH = f"/etc/systemd/system/{LNET_UNIT}"
# Holds LNET_CONFIGURE_OPTS: "--all", or "--all --large" for IPv6 NIDs.
LNET_UP_CONF = "/etc/ltvm/lnet-up.conf"

MODPROBE_RULE = (
    "# Written by ltvm cluster deploy: bring LNet up with its routes on\n"
    "# every load (docs/LNET_ROUTING.md).\n"
    "install lnet /sbin/modprobe --ignore-install lnet $CMDLINE_OPTS && "
    f"{LNET_UP} --modprobe\n"
)
# A router's buffer pools at LNet's per-CPT minimums: the defaults take
# about 1 GiB, half of a small VM, and a pool size set after forwarding
# is enabled only resizes pools already allocated.
ROUTER_BUFFERS = (
    "options lnet tiny_router_buffers=512 small_router_buffers=4096 "
    "large_router_buffers=256\n"
)

UNIT = f"""\
# Written by ltvm cluster deploy: an LNet router routes from boot.
[Unit]
Description=ltvm LNet router
After=network-online.target rc-local.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=true
ExecStart={LNET_UP}
ExecStop=/usr/sbin/lustre_rmmod

[Install]
WantedBy=multi-user.target
"""

# Run by the modprobe rule (--modprobe) with lnet just inserted, or by
# the unit.  Netlink import stops a route block at a route that already
# exists, so the result is checked route by route rather than trusted.
# Under modprobe a failure unloads LNet again: left loaded, the next
# modprobe would succeed without running this.
LNET_UP_SCRIPT = f"""\
#!/bin/bash
# Written by ltvm cluster deploy (docs/LNET_ROUTING.md): configure LNet
# from the module options, then import routes and forwarding.
LNET_CONFIGURE_OPTS=--all
[[ -r {LNET_UP_CONF} ]] && . {LNET_UP_CONF}
fail() {{
	echo "ltvm-lnet-up: $2" >&2
	[[ $1 == --modprobe ]] && /usr/sbin/lustre_rmmod >/dev/null 2>&1
	exit 1
}}
mode=${{1:-}}
lsmod | grep -q '^lnet ' || /sbin/modprobe --ignore-install lnet ||
	exit 1
/usr/sbin/lnetctl lnet configure $LNET_CONFIGURE_OPTS ||
	fail "$mode" "lnetctl lnet configure $LNET_CONFIGURE_OPTS failed"
[[ -s {LNET_YAML} ]] || exit 0
out=$(/usr/sbin/lnetctl import < {LNET_YAML} 2>&1)
# One "net gateway hop" line per route, from the YAML and from LNet,
# which print the fields in the same order.
routes() {{
	awk '$1 == "-" {{ $1 = ""; $0 = $0 }}
		$1 == "net:" {{ n = $2 }}
		$1 == "gateway:" {{ g = $2 }}
		$1 == "hop:" {{ print n, g, $2 }}'
}}
have=$(/usr/sbin/lnetctl route show -v 2>/dev/null | routes)
missing=()
while read -r route; do
	grep -qFx -- "$route" <<<"$have" || missing+=("$route")
done < <(routes < {LNET_YAML})
(( ${{#missing[@]}} == 0 )) ||
	fail "$mode" "missing route (net gateway hop): ${{missing[*]}}; import said: $out"
# 1 is forwarding, 3 the delay before it (LNET_ROUTING_STARTING).
if grep -q '^routing:' {LNET_YAML}; then
	/usr/sbin/lnetctl routing show 2>/dev/null | grep -Eq 'enable: [13]$' ||
		fail "$mode" "forwarding is off; import said: $out"
fi
exit 0
"""


def _write(path: str, body: str, mode: str = "644") -> str:
    """Shell that writes *body* to *path*; the marker never appears in it.

    Each command on its own line, so ``set -e`` stops at any failure
    before a later file names this one.
    """
    marker = "LTVM_LNET_EOF"
    if marker in body:
        raise ValueError(f"{path}: body holds the heredoc marker")
    tmp = f"{path}.ltvm.$$"
    return (
        f"cat > {tmp} <<'{marker}'\n{body}{marker}\n"
        f"chmod {mode} {tmp}\nmv -f {tmp} {path}\n"
    )


def config_script(routes: list[Route], router: bool, large: bool) -> str:
    """The script, run as root over ssh, that sets one node's LNet up.

    A node with routes, or a router, gets the YAML, ltvm-lnet-up and the
    modprobe rule; a router also gets the unit, enabled.  Any other node
    has them removed, so it loads LNet as a cluster without routers does.
    Nothing here touches a loaded LNet but a router's restart.
    """
    lines = ["set -e"]
    if not routes and not router:
        lines += [
            f"if [ -e {LNET_UNIT_PATH} ]; then",
            f"  systemctl disable --now {LNET_UNIT} >/dev/null 2>&1 || true",
            f"  rm -f {LNET_UNIT_PATH}",
            "  systemctl daemon-reload",
            "fi",
            f"rm -f {LNET_MODPROBE} {LNET_YAML} {LNET_UP} {LNET_UP_CONF}",
        ]
        return "\n".join(lines) + "\n"
    opts = "--all --large" if large else "--all"
    lines.append("mkdir -p /etc/ltvm")
    script = "\n".join(lines) + "\n"
    script += _write(LNET_YAML, node_yaml(routes, router))
    script += _write(LNET_UP_CONF, f'LNET_CONFIGURE_OPTS="{opts}"\n')
    script += _write(LNET_UP, LNET_UP_SCRIPT, "755")
    script += _write(
        LNET_MODPROBE, MODPROBE_RULE + (ROUTER_BUFFERS if router else "")
    )
    if router:
        script += _write(LNET_UNIT_PATH, UNIT)
        script += (
            "systemctl daemon-reload\n"
            f"systemctl enable {LNET_UNIT} >/dev/null 2>&1\n"
        )
    else:
        script += (
            f"if [ -e {LNET_UNIT_PATH} ]; then\n"
            f"  systemctl disable {LNET_UNIT} >/dev/null 2>&1 || true\n"
            f"  rm -f {LNET_UNIT_PATH}\n"
            "  systemctl daemon-reload\n"
            "fi\n"
        )
    return script


# How long a router may take to forward once started.  Forwarding
# enabled through lnetctl starts after alive_router_check_interval plus
# router_ping_timeout, 110 s by default (LU-15135); until then peers
# see its routes down and a mount through it fails.
ROUTER_READY_SECONDS = 240
_WAIT_FORWARDING = (
    f"for ((i = 0; i < {ROUTER_READY_SECONDS // 5}; i++)); do "
    "lnetctl routing show 2>/dev/null | grep -q 'enable: 1$' && exit 0; "
    "sleep 5; done; "
    "echo 'forwarding did not start:'; lnetctl routing show | tail -n 5; exit 1"
)
_UNIT_FAILED = f"{{ journalctl -u {LNET_UNIT} -n 20 --no-pager; exit 1; }}"

# Bring a router's LNet up again, as deploy needs once the new modules
# are in or the YAML changed, and wait until it forwards.
ROUTER_RESTART = (
    f"systemctl stop {LNET_UNIT} >/dev/null 2>&1; "
    "lsmod | grep -q '^lnet ' && /usr/sbin/lustre_rmmod; "
    f"systemctl start {LNET_UNIT} || {_UNIT_FAILED}; " + _WAIT_FORWARDING
)
# Start it only when it is not forwarding, as before a mount: the unit
# stays active after anything but itself unloads the modules.
ROUTER_START = (
    "lnetctl routing show 2>/dev/null | grep -Eq 'enable: [13]$' || "
    f"systemctl restart {LNET_UNIT} || {_UNIT_FAILED}; " + _WAIT_FORWARDING
)
