"""Cluster nodes that run on another host (`cluster create --node-host`).

A node placed on another host is created, started, stopped and destroyed
by ltvm on that host, reached over ssh as the user running this ltvm.
This host keeps a copy of the node's record (vm_state.remote_dir()), in
which the node's IP is spelled ``IP~HOST``: every ssh, scp and tar stream
to that spelling goes through HOST (vm_net.ssh_target), so deploy, exec,
llmount and the rest reach the node as they reach a local one.

The two hosts' VM subnets are separate networks (both are usually
192.168.100.0/24), so the nodes talk to each other on a network they
share across hosts, with addresses from --cluster-subnet: InfiniBand
through a passthrough NIC (`--node-nic NODE=passthrough:BDF`), or the
hosts' own Ethernet (`tcp:lan=IFACE`).  /etc/hosts on every node names
the others by those addresses, and LNet runs there.

Nothing here uses sudo on the other host.  What needs root there, `sudo
ltvm install` did (rootless, host_nics).
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

# IP~HOST: a VM on HOST.  "~" appears in neither an IP nor an ssh
# destination we accept.
SEP = "~"

# [user@]host[:port]: what `--node-host` accepts, and what ends up in an
# ssh command line and a ProxyCommand, so nothing shell- or ssh-special.
_HOST_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_.-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}(?::[0-9]{1,5})?$"
)

SSH_HOST_OPTS = [
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
]


class RemoteHostError(RuntimeError):
    """ltvm on a node's host failed, or the host could not be reached."""


def valid_host(host: str) -> bool:
    return bool(_HOST_RE.match(host or ""))


def check_host(host: str) -> str:
    if not valid_host(host):
        raise ValueError(
            f"{host!r} is not an ssh destination ltvm accepts "
            f"([user@]host[:port])"
        )
    return host


def ssh_argv(host: str, *opts: str) -> list[str]:
    """argv of ssh to *host*, up to and with the destination."""
    dest, _, port = check_host(host).partition(":")
    return ssh_to(dest, port, [*SSH_HOST_OPTS, *opts])


def ssh_to(dest: str, port: object, opts: list[str]) -> list[str]:
    """argv of ssh to *dest* without a prompt, as the user's own key
    allows, up to and with the destination."""
    return [
        *as_user(),
        "ssh",
        "-o",
        "BatchMode=yes",
        *(["-p", str(port)] if port else []),
        *opts,
        dest,
    ]


def join(ip: str, host: str) -> str:
    """The address ltvm records for a VM *ip* on *host*."""
    return f"{ip}{SEP}{check_host(host)}" if host else ip


def split(addr: object) -> tuple[str, str]:
    """(ip, host) of a recorded address; host is "" for a local VM.

    Anything but a str (a test's mock) is a local address, as it is.
    """
    if not isinstance(addr, str):
        return addr, ""  # type: ignore[return-value]
    ip, sep, host = addr.partition(SEP)
    return (ip, host) if sep else (addr, "")


def host_of(vm: object) -> str:
    """The host a VM record says it runs on, "" for this one."""
    host = getattr(vm, "remote_host", "")
    return host if isinstance(host, str) else ""


def is_remote(addr: str) -> bool:
    return SEP in (addr or "")


def as_user() -> list[str]:
    """Prefix running ssh as the user behind `sudo ltvm`.

    The other host trusts that user's ssh key, not root's.
    """
    user = os.environ.get("SUDO_USER", "")
    if os.geteuid() == 0 and user and user != "root" and _USER_RE.match(user):
        return ["sudo", "-n", "-H", "-u", user, "--"]
    return []


_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")


def proxy_opts(host: str) -> list[str]:
    """ssh options that reach a VM on *host* through *host*.

    A ProxyCommand rather than ProxyJump so the hop to the host runs in
    BatchMode: sshpass answers the VM's password prompt, and must never
    see one from the host.
    """
    hop = shlex.join(ssh_argv(host, "-W", "%h:%p"))
    return ["-o", f"ProxyCommand={hop}"]


def via(addr: str) -> tuple[str, list[str]]:
    """(ip, extra ssh options) for a recorded VM address.

    For a tool that runs ssh itself (rsync -e): a node on another host
    is reached at its own IP through that host.
    """
    ip, host = split(addr)
    return ip, proxy_opts(host) if host else []


# Runs its arguments with no stdin, and ends them when its own closes:
# sshd leaves a command running when the ssh that started it goes away.
_TIED = (
    'exec 3<&0; "$@" </dev/null 3<&- & p=$!; '
    "{ cat <&3; kill -TERM $p; } >/dev/null 2>&1 & w=$!; exec 3<&-; "
    "wait $p; rc=$?; kill $w 2>/dev/null; exit $rc"
)


def host_ltvm_argv(
    host: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    tty: bool = False,
    tied: bool = False,
) -> list[str]:
    """argv running `ltvm ARGS` on *host* over ssh, as the user there.

    The remote command line is quoted here: ssh hands it to the remote
    shell.  *env* is set for the remote ltvm, besides who is asking, so
    that claims there know this session, and no self-update.  *tied*
    ends the remote ltvm (SIGTERM) when this ssh's stdin closes; give it
    a pipe (Tied).
    """
    from . import vm_claim
    from .vm_owner import OWNER_ID_ENV

    env = {
        OWNER_ID_ENV: vm_claim.current_owner(),
        "LTVM_NO_UPDATE": "1",
        **(env or {}),
    }
    for k in env:
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", k):
            raise ValueError(f"bad environment name {k!r}")
    pre = ["env", *(f"{k}={v}" for k, v in sorted(env.items()))]
    if tied:
        pre = ["sh", "-c", _TIED, "ltvm", *pre]
    return [
        *ssh_argv(host, *(["-t"] if tty else [])),
        shlex.join([*pre, "ltvm", *args]),
    ]


def stop_tied(proc: subprocess.Popen[Any], timeout: float = 90) -> None:
    """End a *tied* ltvm by closing its stdin, and wait for it to clean
    up after itself."""
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_host_ltvm(
    host: str, args: list[str], *, timeout: float = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        host_ltvm_argv(host, args),
        capture_output=True,
        text=True,
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )


def _said(r: subprocess.CompletedProcess[str]) -> str:
    return (r.stderr or r.stdout).strip()[-500:]


def probe(host: str, name: str, nics: list[str]) -> str:
    """Why *host* cannot create VM *name* with *nics*, or "".

    Asked of every node before any is created: an ltvm there without
    `vm record` would otherwise be found out once the VMs run.
    """
    args = ["vm", "record", name, "--probe"]
    for nic in nics:
        args += ["--nic", nic]
    try:
        r = run_host_ltvm(host, args, timeout=60)
    except subprocess.TimeoutExpired:
        return f"{host}: no answer in 60s"
    if r.returncode == 255:
        return f"{host}: cannot reach it over ssh: {_said(r)}"
    try:
        got = json.loads(r.stdout)
        problems = [str(x) for x in got["problems"]]
    except (ValueError, KeyError, TypeError):
        return (
            f"{host}: its ltvm is missing, or older than this one and "
            f"without `ltvm vm record --probe`: {_said(r)}"
        )
    return "; ".join(f"{host}: {p}" for p in problems)


def fetch_record(host: str, name: str) -> str:
    """The text of VM *name*'s record on *host*."""
    try:
        r = run_host_ltvm(host, ["vm", "record", name], timeout=60)
    except subprocess.TimeoutExpired:
        raise RemoteHostError(
            f"{host}: ltvm vm record {name}: no answer in 60s"
        ) from None
    if r.returncode != 0:
        raise RemoteHostError(f"{host}: ltvm vm record {name}: {_said(r)}")
    return r.stdout


# What a deploy from this host wrote into the copy; the VM's own host
# does not know it.
_DEPLOY_FIELDS = ("last_deploy", "build_path", "kver", "lustre")


def mirror_record(host: str, name: str, *, keep_deploy: bool = False) -> None:
    """Copy VM *name*'s record from *host* into this host's remote dir.

    *keep_deploy* keeps what the present copy says of the last deploy.
    """
    from .vm_state import SOCKETS, VMInfo, VMNotFound, remote_dir

    if (SOCKETS / f"{name}.info").exists():
        raise RemoteHostError(f"this host has a VM {name} of its own")
    text = fetch_record(host, name)
    vals = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if vals.get("NAME") != name or not vals.get("IP"):
        raise RemoteHostError(f"{host}: no usable record for {name}")
    ip, _ = split(vals["IP"])
    ipaddress.ip_address(ip)  # a record is data: refuse anything else
    kept = {}
    if keep_deploy:
        with contextlib.suppress(VMNotFound, ValueError):
            old = VMInfo.load(name)
            kept = {k: getattr(old, k) for k in _DEPLOY_FIELDS}
    remote_dir().mkdir(parents=True, exist_ok=True)
    path = remote_dir() / f"{name}.info"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)
    # Rewrite through VMInfo, so the copy holds IP~HOST and REMOTE_HOST
    # in the one format load() reads.
    vm = VMInfo.load(name)
    vm.ip = join(ip, host)
    vm.remote_host = host
    vm.pid = 0
    for k, v in kept.items():
        setattr(vm, k, v)
    vm.save()


def drop_record(name: str) -> None:
    from .vm_state import remote_dir

    (remote_dir() / f"{name}.info").unlink(missing_ok=True)


# -- the cluster network ------------------------------------------------------
DEFAULT_CLUSTER_SUBNET = "10.199.0.0/24"


def cluster_addresses(names: list[str], subnet: str) -> dict[str, str]:
    """An address in *subnet* for every node, in node order, from .1."""
    net = ipaddress.ip_network(subnet, strict=True)
    if net.version != 4:
        raise ValueError(f"--cluster-subnet {subnet}: IPv4 only")
    hosts = net.hosts()
    out: dict[str, str] = {}
    for name in names:
        try:
            out[name] = str(next(hosts))
        except StopIteration:
            raise ValueError(
                f"--cluster-subnet {subnet} is too small for {len(names)} nodes"
            ) from None
    return out


def ib_subnet(subnet: str) -> str:
    """The InfiniBand subnet of a cluster that mixes fabrics.

    Ethernet is the network every node of such a cluster shares, and it
    takes --cluster-subnet; the nodes with a VF are on InfiniBand too,
    in the subnet of the same size right after it.
    """
    net = ipaddress.ip_network(subnet, strict=True)
    nxt = int(net.broadcast_address) + 1
    if nxt >= 2**32:
        raise ValueError(f"--cluster-subnet {subnet}: no subnet after it")
    return str(ipaddress.ip_network((nxt, net.prefixlen)))


def ipoib_script(addr: str, prefix: int) -> str:
    """link_script() for a node's passthrough InfiniBand VF."""
    return link_script(addr, prefix)


def _address_link(addr: str, prefix: int, mac: str, var: str) -> str:
    """Shell finding a node's link to the other hosts into $*var* and
    giving it *addr*.

    With *mac*, the link is the Ethernet NIC with that address (a
    tcp:lan= NIC); without, the IPoIB netdev of the first non-emulated
    RDMA device (not rxe*, not shmrdma*).  The address is set
    persistently through NetworkManager where the image has it, else for
    this boot with ip(8) plus an rc.local line.  Each link has its own
    connection and rc.local tag, so a node can have both.
    """
    a = shlex.quote(f"{addr}/{prefix}")
    if mac:
        m = shlex.quote(mac.lower())
        find = (
            f"{var}=; for n in /sys/class/net/*; do "
            f'[ "$(cat "$n/address" 2>/dev/null)" = {m} ] && '
            f'{var}=$(basename "$n") && break; done; '
            f'[ -n "${var}" ] || {{ echo "no NIC with MAC "{m} >&2; exit 3; }}; '
        )
        con_type, con = "ethernet", "ltvm-cluster"
    else:
        find = (
            f"{var}=; for d in /sys/class/infiniband/*; do "
            '[ -e "$d" ] || continue; b=$(basename "$d"); '
            'case "$b" in rxe*|shmrdma*) continue;; esac; '
            f'for n in "$d"/device/net/*; do [ -e "$n" ] && {var}=$(basename "$n") && break; done; '
            f'[ -n "${var}" ] && break; done; '
            f'[ -n "${var}" ] || {{ echo "no InfiniBand netdev" >&2; exit 3; }}; '
            "modprobe ib_ipoib 2>/dev/null || true; "
        )
        con_type, con = "infiniband", "ltvm-cluster-ib"
    dev = f'"${var}"'
    return (
        find
        + "if command -v nmcli >/dev/null && nmcli -t general status >/dev/null 2>&1; then "
        f'nmcli -t -f NAME con show | grep -qx "{con}" && '
        f"nmcli con delete {con} >/dev/null; "
        f"nmcli con add type {con_type} con-name {con} ifname {dev} "
        f"ipv4.method manual ipv4.addresses {a} ipv6.method disabled "
        "connection.autoconnect yes >/dev/null; "
        f"nmcli con up {con} >/dev/null; "
        "else "
        f"ip addr flush dev {dev}; ip addr add {a} dev {dev}; ip link set {dev} up; "
        "f=/etc/rc.d/rc.local; [ -e $f ] || f=/etc/rc.local; "
        f"sed -i '/# {con}$/d' $f; "
        f'echo "ip addr add {a} dev ${var}; ip link set ${var} up # {con}" >> $f; '
        "fi; "
    )


def link_script(
    addr: str,
    prefix: int,
    mac: str = "",
    ib_addr: str = "",
    lnet: tuple[str, ...] = (),
) -> str:
    """Shell run on a node: put its addresses on its links to the other
    hosts and run LNet there.

    *addr* goes on the Ethernet NIC with MAC *mac* (a tcp:lan= NIC), or
    without *mac* on the IPoIB netdev of its VF.  *ib_addr*, with *mac*,
    puts the node on InfiniBand too (a cluster that mixes fabrics).
    *lnet* names the nets LNet runs, of "o2ib" and "tcp"; by default the
    one its link carries.  Prints the netdevs.
    """
    script = "set -e; "
    # Each net LNet can run here, and the shell variable naming its netdev.
    nets: dict[str, str] = {}
    if mac:
        script += _address_link(addr, prefix, mac, "edev")
        nets["tcp"] = "edev"
        if ib_addr:
            script += _address_link(ib_addr, prefix, "", "idev")
            nets["o2ib"] = "idev"
    else:
        script += _address_link(addr, prefix, "", "idev")
        nets["o2ib"] = "idev"
    wanted = list(lnet) or list(nets)[:1]
    missing = [n for n in wanted if n not in nets]
    if missing:
        raise ValueError(
            f"LNet on {', '.join(missing)}: the node has no such link"
        )
    # o2ib first: a node's first net is the one its own NID is taken from.
    wanted.sort(key=lambda n: n != "o2ib")
    fmt = ",".join(f"{n}0(%s)" for n in wanted)
    args = " ".join(f'"${nets[n]}"' for n in wanted)
    devs = " ".join(f"${v}" for v in nets.values())
    return (
        script
        # LNet on the links: the nodes reach each other only there.  An
        # image's own emitter may predate passthrough NICs and write
        # nothing, and rc.local leaves an existing file alone.
        + f"printf 'options lnet networks=\"{fmt}\"\\n' {args} "
        "> /etc/modprobe.d/lnet.conf; "
        f'echo "{devs}"'
    )


# -- nodes on other hosts, as the cluster commands see them ------------------
def remote_nodes(names: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Split VM *names* into this host's and, per host, other hosts'."""
    from .vm_state import VMInfo, VMNotFound

    local: list[str] = []
    by_host: dict[str, list[str]] = {}
    for name in names:
        try:
            host = host_of(VMInfo.load(name))
        except (VMNotFound, ValueError):
            host = ""
        if host:
            by_host.setdefault(host, []).append(name)
        else:
            local.append(name)
    return local, by_host


def on_hosts(
    action: str, by_host: dict[str, list[str]], *extra: str, wait: int = 0
) -> list[str]:
    """Run `ltvm ACTION [EXTRA] NAME...` on each host for its nodes, on
    all the hosts at once.

    Prints each host's output; returns the names whose host failed.
    """
    from concurrent.futures import ThreadPoolExecutor

    if not by_host:
        return []
    if wait:
        extra = (*extra, "--wait", str(wait))

    def one(host: str) -> tuple[int, str]:
        try:
            r = run_host_ltvm(
                host, [action, *extra, *by_host[host]], timeout=1800 + wait
            )
        except subprocess.TimeoutExpired as e:
            return 1, f"ltvm {action}: no answer in {e.timeout:.0f}s"
        return r.returncode, (r.stdout + r.stderr).strip()

    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=len(by_host)) as pool:
        results = dict(zip(by_host, pool.map(one, by_host)))
    for host, (rc, out) in results.items():
        for line in out.splitlines():
            print(f"  {host}: {line}")
        _LISTS.pop(host, None)
        if rc != 0:
            failed += by_host[host]
        elif action == "destroy":
            for name in by_host[host]:
                drop_record(name)
        elif action == "start":
            for name in by_host[host]:
                _refresh(host, name)
    return failed


def on_each_host(
    action: str,
    names: list[str],
    here: Callable[[list[str]], object],
    *extra: str,
    wait: int = 0,
) -> None:
    """Start, stop or destroy the VMs *names*, each on its own host: as
    `ltvm ACTION [EXTRA] NAME...` there, and with *here* on this one.

    The VMs here get their turn also when another host fails, and one
    error names all that failed.  The caller has checked the claims.
    """
    from .cli.util import died_as_error
    from .vm_commands import _in_hand
    from .vm_state import CommandError

    local, by_host = remote_nodes(names)
    # A mount or deploy from here holds a VM's lock here, and its own
    # host does not see that.  Nothing mounts one that a start finds
    # down, and a destroy takes no lock (vm_commands._destroy).
    away = [n for ns in by_host.values() for n in ns]
    with (
        _in_hand(away, action)
        if away and action == "stop"
        else contextlib.nullcontext()
    ):
        failed = on_hosts(action, by_host, *extra, wait=wait)
    if not failed:
        if local:
            here(local)
        return
    why = f"{action} failed on their hosts for {', '.join(failed)}"
    try:
        if local:
            with died_as_error():
                here(local)
    except Exception as e:
        code = getattr(e, "exit_code", 1)
        raise CommandError(f"{why}; here: {e}", code) from e
    raise CommandError(why, 1)


def _refresh(host: str, name: str) -> None:
    """Bring this host's copy of a record up to date; a warning if not."""
    try:
        mirror_record(host, name, keep_deploy=True)
    except (RemoteHostError, ValueError, OSError) as e:
        print(f"warning: record of {name} not refreshed: {e}", file=sys.stderr)


# `ltvm vm ACTION NAME` that only the VM's own host can do: they use its
# QEMU, its disks or its console log.  exec, llmount and deploy-lustre
# reach the guest over ssh from here, and crash-collect does both.
_ONE_VM = (
    "console-log",
    "nmi",
    "snapshot",
    "restore",
    "set",
    "link",
    "power",
    "reimage",
)
_CHANGES_RECORD = ("restore", "set", "reimage")


def forward(args: argparse.Namespace, argv: list[str]) -> int | None:
    """Run a command about one VM of another host there: *argv*, the
    command line as typed.  Returns the exit code, or None when the
    command is this host's, or is about several VMs (on_each_host).
    """
    from .vm_state import remote_dir

    if args.command == "create":
        host = args.host or _host_by_name(args.name)
        return create_on_host(host, args, argv) if host else None
    if not remote_dir().is_dir():
        return None
    if args.command == "vm" and args.vm_action in _ONE_VM:
        _, by_host = remote_nodes([args.name])
        for host in by_host:
            if args.vm_action == "reimage":
                from .vm_commands import refuse_spanning_node

                refuse_spanning_node(args.name)
            return _on_its_host(host, args, argv)
    return None


def _changes(args: argparse.Namespace) -> bool:
    """Does this `ltvm vm` command take the VM's lock where it runs?"""
    if args.vm_action == "power":
        return bool(getattr(args, "action", "") != "status")
    if args.vm_action in ("snapshot", "restore"):  # else it lists them
        return bool(getattr(args, "tag", "") or getattr(args, "delete", ""))
    return args.vm_action in ("set", "reimage") and not getattr(
        args, "live", False
    )


def _without_host(argv: list[str]) -> list[str]:
    """*argv* less `--host HOST`."""
    out: list[str] = []
    skip = False
    for word in argv:
        if skip:
            skip = False
        elif word == "--host":
            skip = True
        elif not word.startswith("--host="):
            out.append(word)
    return out


def create_on_host(host: str, args: argparse.Namespace, argv: list[str]) -> int:
    """`ltvm create NAME --host HOST`: *argv* on *host*, and a copy of
    the VM's record here.  A VM already known to be there is started if
    it is down, as a create here does."""
    from .cli.util import _error
    from .vm_commands import _validate_vm_name
    from .vm_state import SOCKETS

    name, use_json = args.name, bool(args.json)
    _validate_vm_name(name)
    try:
        check_host(host)
    except ValueError as e:
        return _error(f"--host: {e}", use_json)
    if (SOCKETS / f"{name}.info").exists():
        return _error(f"this host has a VM {name} of its own", use_json)
    known = _host_by_name(name)
    if known and known != host:
        return _error(f"{name} exists already, on {known}", use_json)
    if getattr(args, "numa_dist_file", None):
        return _error(
            "--numa-dist-file names a file here; with --host give the "
            "table itself, --numa-dist",
            use_json,
        )
    if not known and (why := probe(host, name, list(args.nic or []))):
        return _error(why, use_json)
    argv = _without_host(argv)
    if args.dry_run:
        return subprocess.run(host_ltvm_argv(host, argv)).returncode
    rc, out = _create_there(host, name, argv, use_json, undo=not known)
    _LISTS.pop(host, None)
    if rc != 0:
        sys.stdout.write(out)
        return 1 if rc == 255 else rc
    try:
        mirror_record(host, name, keep_deploy=True)
    except (RemoteHostError, ValueError, OSError) as e:
        if not known:
            run_host_ltvm(host, ["destroy", name])
        return _error(f"{name}: {e}", use_json)
    if use_json:
        with contextlib.suppress(TypeError, ValueError):
            out = json.dumps({**json.loads(out), "host": host}) + "\n"
        sys.stdout.write(out)
    else:
        print(f"  host:  {host} (commands about {name} go there from here)")
    return 0


def ssh_timeout_env() -> dict[str, str]:
    """The user's LTVM_SSH_TIMEOUT, for an ltvm on another host."""
    given = os.environ.get("LTVM_SSH_TIMEOUT", "")
    return {"LTVM_SSH_TIMEOUT": given} if given.isdigit() else {}


def start_create(
    host: str, argv: list[str], *, env: dict[str, str] | None = None, **how: Any
) -> subprocess.Popen[str]:
    """Start a create on *host*, which ends with stop_tied()."""
    env = {**(env or {}), **ssh_timeout_env()}
    return subprocess.Popen(
        host_ltvm_argv(host, argv, env=env, tied=True),
        stdin=subprocess.PIPE,
        text=True,
        errors="replace",
        # Not in this process group, or a Ctrl-C would end the ssh before
        # the ltvm there has cleaned up.
        start_new_session=True,
        **how,
    )


def _create_there(
    host: str, name: str, argv: list[str], capture: bool, *, undo: bool
) -> tuple[int, str]:
    """Run the create on *host*; (rc, its stdout if *capture*).  When
    interrupted, it is stopped there and, with *undo*, a VM it had made
    by then is destroyed."""
    from . import interrupts

    with interrupts.handled():
        proc = start_create(
            host, argv, stdout=subprocess.PIPE if capture else None
        )
        try:
            # Not communicate(): it closes stdin, which ends the create.
            out = proc.stdout.read() if proc.stdout else ""
            return proc.wait(), out
        except KeyboardInterrupt:
            print(f"stopping the create on {host}...", file=sys.stderr)
            stop_tied(proc)
            if undo:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    run_host_ltvm(host, ["destroy", name], timeout=120)
            raise


def _on_its_host(host: str, args: argparse.Namespace, argv: list[str]) -> int:
    from . import vm_claim
    from .vm_commands import _in_hand
    from .vm_state import VMInfo

    name, action = args.name, args.vm_action
    if action != "console-log":
        vm_claim.require(name, action)
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    # As in on_each_host().
    with _in_hand([name] if _changes(args) else [], action):
        if action in ("restore", "reimage") and _changes(args):
            # Its cfg/local.sh will be another, and only the copy here has
            # the settings of a deploy from here.
            VMInfo.load(name).update_lustre({})
        rc = subprocess.run(host_ltvm_argv(host, argv, tty=tty)).returncode
    if rc == 255:
        print(f"error: cannot reach {host}, which runs {name}", file=sys.stderr)
        return 1
    _LISTS.pop(host, None)
    if rc == 0 and action in _CHANGES_RECORD:
        _refresh(host, name)
    return rc


# -- claims -------------------------------------------------------------------
# How long a claim made from here stands on the node's host.  The claim
# here ends with its session's process, which that host cannot see.
CLAIM_TTL = 12 * 3600


def host_claim(name: str) -> dict | None:
    """The live claim on VM *name* at its own host, as `ltvm list` there
    gives it; None for a local VM, or when there is none to be seen."""
    host = _host_by_name(name)
    if not host:
        return None
    for vm in _host_vms(host) or []:
        if vm.get("name") == name:
            c = vm.get("claim")
            return c if isinstance(c, dict) and c.get("live") else None
    return None


def claim_on_host(
    name: str, owner: str, tree: str | None, stale: str | None, force: bool
) -> str:
    """Claim VM *name* at its own host too; why it was refused, or "".

    *stale* is the owner of a dead claim just replaced here, whose copy
    there may still stand.
    """
    host = _host_by_name(name)
    if not host:
        return ""
    if stale:
        with contextlib.suppress(subprocess.TimeoutExpired):
            run_host_ltvm(host, ["release", name, "--owner", stale], timeout=60)
    args = ["claim", name, "--owner", owner, "--ttl", str(CLAIM_TTL)]
    if tree:
        args += ["--tree", tree]
    if force:
        args.append("--force")
    _LISTS.pop(host, None)
    try:
        r = run_host_ltvm(host, args, timeout=60)
    except subprocess.TimeoutExpired:
        return f"{host}: no answer in 60s"
    return "" if r.returncode == 0 else f"{host}: {_said(r)}"


def release_on_host(name: str, owner: str) -> None:
    host = _host_by_name(name)
    if host:
        _LISTS.pop(host, None)
        with contextlib.suppress(subprocess.TimeoutExpired):
            run_host_ltvm(host, ["release", name, "--owner", owner], timeout=60)


def _host_by_name(name: str) -> str:
    from .vm_state import remote_dir

    # Most hosts have no remote node: do not read every record for that.
    if not (remote_dir() / f"{name}.info").exists():
        return ""
    _, by_host = remote_nodes([name])
    return next(iter(by_host), "")


_LISTS: dict[str, tuple[float, list[dict] | None]] = {}
_LIST_TTL = 20.0


def _host_vms(host: str, timeout: float = 60) -> list[dict] | None:
    """`ltvm list` on *host*, at most _LIST_TTL seconds old."""
    seen = _LISTS.get(host)
    if seen and time.monotonic() - seen[0] < _LIST_TTL:
        return seen[1]
    try:
        r = run_host_ltvm(host, ["list", "--json"], timeout=timeout)
        vms = json.loads(r.stdout).get("vms", []) if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError):
        vms = None
    _LISTS[host] = (time.monotonic(), vms)
    return vms


def node_up(vm: object) -> bool:
    """Is this VM running: its QEMU here, or on its own host?"""
    host = host_of(vm)
    if host:
        return state(getattr(vm, "name", ""), host)[0] == "up"
    from .qemu_run import is_running

    return is_running(vm)  # type: ignore[arg-type]


def state(name: str, host: str, timeout: float = 60) -> tuple[str, str | None]:
    """NodeState's state and paused of VM *name*, from the list of *host*."""
    vms = _host_vms(host, timeout)
    if vms is None:
        return "unknown", None
    for vm in vms:
        if vm.get("name") == name:
            status = str(vm.get("status"))
            known = {"running": "up", "corrupt": "corrupt"}
            return known.get(status, "down"), vm.get("paused")
    return "missing", None


def node_gone(vm: object, timeout: float = 60) -> bool:
    """Is this VM's QEMU known to have ended?  A host that does not
    answer says nothing about it."""
    host = host_of(vm)
    if host:
        now, _paused = state(getattr(vm, "name", ""), host, timeout)
        return now in ("down", "missing")
    return not node_up(vm)


def fetch_dir(host: str, there: str, here: object) -> str:
    """Move directory *there* on *host* to *here*; why not, or ""."""
    q = shlex.quote(there)
    base = ssh_argv(host)
    os.makedirs(str(here), exist_ok=True)
    with subprocess.Popen(
        [*base, f"tar -C {q} -cSf - ."], stdout=subprocess.PIPE
    ) as src:
        un = subprocess.run(
            ["tar", "-C", str(here), "-xSf", "-"],
            stdin=src.stdout,
            capture_output=True,
            text=True,
        )
    if src.returncode or un.returncode:
        return un.stderr.strip() or f"tar on {host} exited {src.returncode}"
    subprocess.run([*base, f"rm -rf -- {q}"], capture_output=True)
    return ""


def console_tail(vm: object, lines: int = 4000, timeout: float = 60) -> bytes:
    """The end of the console log of a VM on another host."""
    host, name = host_of(vm), getattr(vm, "name", "")
    try:
        r = run_host_ltvm(
            host,
            ["vm", "console-log", name, "--lines", str(lines)],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return b""
    return r.stdout.encode() if r.returncode == 0 else b""


class ConsoleWatch:
    """The console of a VM on another host, looked at now and then;
    host_dump.Console's saw() for a log this host does not have."""

    PERIOD = 20.0

    def __init__(self, vm: object) -> None:
        self.vm = vm
        self.seen = console_tail(vm)[-400:]
        self.due = time.monotonic() + self.PERIOD

    def saw(self, marker: bytes, timeout: float = 60) -> bool:
        """Whether *marker* appeared since the last look."""
        if time.monotonic() < self.due:
            return False
        text = console_tail(self.vm, timeout=timeout)
        self.due = time.monotonic() + self.PERIOD
        new = text
        if self.seen and self.seen in text:
            new = text.rpartition(self.seen)[2]
        self.seen = text[-400:] or self.seen
        return marker in new
