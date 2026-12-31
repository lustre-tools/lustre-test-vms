"""Thin wrappers around ``ltvm_pkg.vm_commands`` for VM lifecycle /
observation commands.

Each cmd_* here just forwards args to the underlying vm_commands
function through ``_vm_call``, which normalizes SystemExit and
VMNotFound into the CLI's (int exit code) protocol. Lifecycle commands
prime sudo once and their implementation elevates only the individual
host operations that require it.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from ltvm_pkg.cli.shared_args import (
    Subparsers,
    _mem_floor_arg,
    _mem_wait_arg,
)
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _claim_error,
    _drop_to_vm_owner,
    _error,
    _vm_privileges,
    _vms_root_nic,
)
from ltvm_pkg.completion import (
    complete_snapshot_tags,
    complete_targets,
    complete_vms,
)
from ltvm_pkg.nic_spec import DEFAULT_SPEED
from ltvm_pkg.vm_options import (
    _wait_seconds,
    add_options,
    numa_dist_options,
)
from ltvm_pkg.vm_state import DISK_CACHE_MODES


def _vm_call(fn: Any, ns: argparse.Namespace, use_json: bool) -> int:
    """Call a vm_commands function, catching SystemExit and VMNotFound.

    Honors the return code of the wrapped function so handlers like
    cmd_doctor can signal "issues found" via a non-zero exit.
    """
    from ltvm_pkg.vm_state import VMNotFound

    try:
        rc = fn(ns)
        return rc if isinstance(rc, int) else EXIT_OK
    except SystemExit as e:
        return int(e.code) if e.code is not None else EXIT_ERROR
    except VMNotFound as e:
        return _error(str(e), use_json)
    except FileNotFoundError as e:
        return _error(str(e), use_json)


def cmd_vm_start(args: argparse.Namespace) -> int:
    use_json = args.json
    names = list(args.names)
    err = _claim_error(list(args.names), "start", use_json)
    if err is not None:
        return err
    err = _vm_privileges(
        "ltvm start needs root for tap setup",
        use_json,
        root_nic=_vms_root_nic(names),
        drop=lambda: _drop_to_vm_owner(names),
    )
    if err is not None:
        return err
    from ltvm_pkg.vm_commands import cmd_start as _start

    return _vm_call(_start, args, use_json)


def cmd_vm_stop(args: argparse.Namespace) -> int:
    use_json = args.json
    err = _claim_error(list(args.names), "stop", use_json)
    if err is not None:
        return err
    err = _vm_privileges(
        "ltvm stop needs root for tap teardown",
        use_json,
        root_nic=_vms_root_nic(list(args.names)),
    )
    if err is not None:
        return err
    from ltvm_pkg.vm_commands import cmd_stop as _stop

    return _vm_call(_stop, args, use_json)


def cmd_list(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_list as _list

    return _vm_call(_list, args, use_json)


def cmd_console_log(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_console_log as _log

    return _vm_call(_log, args, use_json)


def cmd_crash_collect(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_crash_collect as _crash_collect

    return _vm_call(_crash_collect, args, use_json)


def cmd_exec(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_exec as _exec

    return _vm_call(_exec, args, use_json)


def cmd_nmi(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_nmi as _nmi

    return _vm_call(_nmi, args, use_json)


def cmd_vm_power(args: argparse.Namespace) -> int:
    from ltvm_pkg.vm_power import cmd_power

    return _vm_call(cmd_power, args, args.json)


def _create_problems(name: str, nics: list[str] | None) -> list[str]:
    """What would stop `ltvm create NAME --nic ...` on this host."""
    from ltvm_pkg import host_nics, rootless
    from ltvm_pkg.vm_commands import parse_nics
    from ltvm_pkg.vm_state import SOCKETS

    problems = []
    # create of a VM that exists takes it over, as it is.
    if (SOCKETS / f"{name}.info").exists():
        problems.append(f"it already has a VM {name}")
    if not rootless.ready():
        problems.append(
            "VMs need root there: "
            + "; ".join(rootless.readiness().problems or ["this is root"])
            + "; run `sudo ltvm install` there"
        )
    try:
        parsed = parse_nics(list(nics or []))
    except SystemExit:
        return [*problems, f"its ltvm refuses --nic {' '.join(nics or [])}"]
    for nic in parsed:
        problem = host_nics.problem(nic)
        if problem:
            problems.append(problem)
    return problems


def cmd_vm_record(args: argparse.Namespace) -> int:
    """Print VM *name*'s record as this host stores it.

    The host that runs a cluster spanning hosts copies its remote
    nodes' records with this (remote_host.mirror_record).
    """
    from ltvm_pkg.vm_commands import _validate_vm_name
    from ltvm_pkg.vm_state import SOCKETS

    _validate_vm_name(args.name)
    path = SOCKETS / f"{args.name}.info"
    if args.probe:
        import json

        print(json.dumps({"problems": _create_problems(args.name, args.nic)}))
        return 0
    try:
        sys.stdout.write(path.read_text())
    except FileNotFoundError:
        print(f"error: VM {args.name!r} not found", file=sys.stderr)
        return 1
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    use_json = args.json
    if getattr(args, "memory", False) or getattr(args, "list", False):
        from ltvm_pkg.cli.snapshot import cmd_vm_snapshot_memory

        return cmd_vm_snapshot_memory(args)
    from ltvm_pkg.vm_commands import cmd_snapshot as _snapshot

    return _vm_call(_snapshot, args, use_json)


def cmd_restore(args: argparse.Namespace) -> int:
    use_json = args.json
    if getattr(args, "memory", False):
        from ltvm_pkg.cli.snapshot import cmd_vm_restore_memory

        return cmd_vm_restore_memory(args)
    from ltvm_pkg.vm_commands import cmd_restore as _restore

    return _vm_call(_restore, args, use_json)


def cmd_vm_set(args: argparse.Namespace) -> int:
    use_json = args.json
    from ltvm_pkg.vm_commands import cmd_set as _set

    return _vm_call(_set, args, use_json)


def cmd_vm_reimage(args: argparse.Namespace) -> int:
    use_json = args.json
    names = [args.name]
    err = _claim_error(names, "reimage", use_json)
    if err is not None:
        return err
    err = _vm_privileges(
        "ltvm vm reimage needs root for tap setup",
        use_json,
        root_nic=_vms_root_nic(names),
        drop=lambda: _drop_to_vm_owner(names),
    )
    if err is not None:
        return err
    from ltvm_pkg.vm_commands import cmd_reimage as _reimage

    return _vm_call(_reimage, args, use_json)


def cmd_vm_link(args: argparse.Namespace) -> int:
    """Show or change the faults on a VM's links (shmrdmad)."""
    import json

    from ltvm_pkg import shmlink
    from ltvm_pkg.qemu_run import is_running
    from ltvm_pkg.vm_state import VMInfo, VMNotFound

    use_json = args.json
    try:
        vm = VMInfo.load(args.name)
    except VMNotFound as e:
        return _error(str(e), use_json)
    action = args.action
    changing = action in ("down", "up", "set")
    if changing and not args.nic:
        return _error(
            f"vm link {action} needs a NIC (eth0, eth1, ...)", use_json
        )
    if changing and not is_running(vm):
        return _error(f"VM '{vm.name}' is not running", use_json)
    if changing:
        from ltvm_pkg import vm_claim

        try:
            vm_claim.check(vm.name, "change links on")
        except vm_claim.ClaimError as e:
            return _error(str(e), use_json)
    opts = {
        "delay_ms": args.delay or 0,
        "loss_pct": args.loss or 0,
        "rate_mbit": args.rate or 0,
        "retry_ms": args.retry or 0,
    }
    if args.carrier_only and any(opts.values()):
        return _error(
            "--carrier-only changes only the carrier: --delay, --loss, "
            "--rate and --retry need the daemon",
            use_json,
        )
    if args.carrier_only and args.silent:
        return _error(
            "--carrier-only changes only the carrier, which --silent "
            "leaves alone",
            use_json,
        )
    if action != "set" and any(opts.values()) and action != "down":
        return _error(
            "--delay, --loss, --rate and --retry go with set or down", use_json
        )
    try:
        if action == "show":
            links = (
                [shmlink.link_of(vm, args.nic)]
                if args.nic
                else shmlink.links_of(vm)
            )
            have = (
                shmlink.rules(vm) if any(lk.on_switch for lk in links) else {}
            )
            off = {lk.nic for lk in links if not lk.on_switch}
            own = set()
            for lk in links:
                if lk.on_switch:
                    try:
                        shmlink.control_socket(vm, lk)
                    except shmlink.LinkError:
                        own.add(lk.nic)
            out = {
                lk.nic: {"own_daemon": "1"}
                if lk.nic in own
                else have.get(lk.nic)
                for lk in links
            }
            if use_json:
                print(json.dumps(out))
            elif not out:
                print(f"{vm.name}: no links on shmrdmad")
            else:
                for nic, r in out.items():
                    if nic in off:
                        print(f"{vm.name} {nic}: not on shmrdmad")
                        continue
                    if nic in own:
                        print(f"{vm.name} {nic}: on a shmrdmad of its own")
                        continue
                    if not r:
                        print(f"{vm.name} {nic}: ok")
                        continue
                    what = []
                    if r.get("down") == "1":
                        what.append("down")
                    for k, unit in (
                        ("delay_ms", "ms delay"),
                        ("loss_pct", "% loss"),
                        ("rate_mbit", " Mbit/s"),
                        ("retry_ms", "ms retry"),
                    ):
                        if r.get(k, "0") != "0":
                            what.append(f"{r[k]}{unit}")
                    print(
                        f"{vm.name} {nic}: {', '.join(what)} "
                        f"(drops {r.get('drops')}, lost {r.get('lost')}, "
                        f"failed sends {r.get('fails')}, "
                        f"for {r.get('age_s')} s)"
                    )
            return EXIT_OK
        link = shmlink.link_of(vm, args.nic)
        if (
            action == "up"
            and not link.netdev
            and (args.carrier_only or not link.on_switch)
        ):
            return _error(
                f"{vm.name} {link.nic} has nothing `up` can raise: "
                + (
                    "eth0's carrier never goes down"
                    if link.nic == "eth0"
                    else "a passthrough NIC has no carrier ltvm controls"
                ),
                use_json,
            )
        with shmlink.change_lock(vm):
            return _link_change(vm, link, action, args, opts, use_json)
    except shmlink.LinkError as e:
        return _error(str(e), use_json)


def _link_change(
    vm: Any,
    link: Any,
    action: str,
    args: argparse.Namespace,
    opts: dict[str, float],
    use_json: bool,
) -> int:
    """One change to *link*, under its VM's link lock."""
    import json

    from ltvm_pkg import shmlink

    try:
        if action == "up":
            had = (
                shmlink.clear_fault(vm, link)
                if link.on_switch and not args.carrier_only
                else False
            )
            if link.netdev and not args.silent:
                try:
                    shmlink.set_carrier(vm, link, True)
                except shmlink.LinkError as e:
                    return _error(
                        f"{e} (its faults were cleared; the carrier is "
                        f"still down)",
                        use_json,
                    )
            if use_json:
                print(json.dumps({"cleared": had}))
            else:
                print(
                    f"{vm.name} {link.nic}: up"
                    + (
                        ""
                        if had or not link.on_switch
                        else " (it had no fault)"
                    )
                )
        else:
            rule = {}
            if link.on_switch and not args.carrier_only:
                rule = shmlink.set_fault(
                    vm, link, down=action == "down" or args.down, **opts
                )
            elif not link.netdev or action != "down" or not args.carrier_only:
                return _error(
                    f"{vm.name} {link.nic} is not on shmrdmad's switch: "
                    + (
                        "only `down --carrier-only` applies to it"
                        if link.netdev
                        else "nothing applies to it"
                    ),
                    use_json,
                )
            going_down = action == "down" or bool(args.down)
            if link.netdev and not args.silent:
                try:
                    shmlink.set_carrier(vm, link, not going_down)
                except shmlink.LinkError as e:
                    return _error(
                        f"{e} ("
                        + ("the rule is in place; " if rule else "")
                        + "`up` undoes it)",
                        use_json,
                    )
            if use_json:
                print(json.dumps(rule))
            else:
                carrier = (
                    ""
                    if not going_down or not link.netdev or args.silent
                    else ", carrier off"
                )
                print(f"{vm.name} {link.nic}: {action}{carrier}")
    except shmlink.LinkError as e:
        return _error(str(e), use_json)
    return EXIT_OK


def cmd_vm_shmrdmad(args: argparse.Namespace) -> int:
    """Status, start or stop of this user's shmrdmad."""
    import json

    from ltvm_pkg import shmrdma

    use_json = args.json
    action = args.action
    try:
        if action == "stop":
            msg = shmrdma.stop_daemon(force=args.force)
            if not use_json:
                print(msg)
        elif action == "start":
            shmrdma.ensure_daemon()
        st = shmrdma.status()
    except (RuntimeError, OSError) as e:
        return _error(str(e), use_json)
    if use_json:
        print(json.dumps(st))
    elif action != "stop":
        if not st["running"]:
            print("shmrdmad: not running (VMs that need it start it)")
            return EXIT_OK
        print(f"shmrdmad: running, pid {st['pid']}, user {st['user']}")
        print(f"  rdma socket: {st['rdma_socket']}")
        print(f"  net socket:  {st['net_socket']}")
        print(f"  link faults: {st['ctl_socket']} (ltvm vm link)")
        print(f"  log:         {st['log']}")
        if st["cpus"]:
            print(f"  cpus:        {st['cpus']}")
        if st["current"] is False:
            print("  built from older sources; stop it once no VM uses it")
        vms = st["vms"]
        print(f"  VMs:         {', '.join(vms) if vms else 'none'}")  # type: ignore[arg-type]
    return EXIT_OK


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_lifecycle_parsers(
    sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm start``, ``stop`` and ``list``."""
    # -- VM lifecycle: start --
    sp = sub.add_parser(
        "start",
        parents=[common],
        help="Start one or more stopped VMs",
    )
    _start_names = sp.add_argument("names", nargs="+", help="VM name(s)")
    _start_names.completer = complete_vms  # type: ignore[attr-defined]
    sp.add_argument(
        "--wait",
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        help=(
            "When the host has no room for the VM (memory or CPU), wait up "
            "to SECONDS for it instead of failing at once (default: 0)"
        ),
    )
    sp.set_defaults(func=cmd_vm_start)

    # -- VM lifecycle: stop --
    sp = sub.add_parser(
        "stop",
        parents=[common],
        help="Stop one or more running VMs",
    )
    _stop_names = sp.add_argument("names", nargs="+", help="VM name(s)")
    _stop_names.completer = complete_vms  # type: ignore[attr-defined]
    sp.add_argument(
        "--force",
        action="store_true",
        help="Cut the power without first flushing the guest's root "
        "filesystem over ssh (for a guest that no longer answers)",
    )
    sp.set_defaults(func=cmd_vm_stop)

    # -- VM info: list --
    sp = sub.add_parser(
        "list",
        parents=[common],
        help="List all VMs",
    )
    sp.set_defaults(func=cmd_list)


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> Subparsers:
    """Register ``ltvm vm`` and the actions only it has; return its
    subparsers, for the VM commands that answer under both names."""
    vm_parser = sub.add_parser(
        "vm",
        parents=[common],
        help="VM ops: inspection and crash/snapshot, plus every "
        "top-level VM command (`ltvm vm create` == `ltvm create`)",
    )
    vm_sub = vm_parser.add_subparsers(dest="vm_action", metavar="<action>")

    _add_console_log_parser(vm_sub, common)
    _add_crash_collect_parser(vm_sub, common)
    _add_exec_parser(vm_sub, common)
    _add_nmi_parser(vm_sub, common)
    _add_power_parser(vm_sub, common)
    _add_record_parser(vm_sub, common)
    _add_snapshot_parsers(vm_sub, common)
    _add_reimage_parser(vm_sub, common)
    _add_set_parser(vm_sub, common)
    _add_shmrdmad_parser(vm_sub, common)
    _add_link_parser(vm_sub, common)

    def _vm_no_action(args: argparse.Namespace) -> int:
        vm_parser.print_help()
        return EXIT_ERROR

    vm_parser.set_defaults(func=_vm_no_action)
    return vm_sub


def _add_console_log_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vclp = vm_sub.add_parser(
        "console-log",
        parents=[common],
        help="Show QEMU console log for a VM",
    )
    _vclp_name = vclp.add_argument("name", help="VM name")
    _vclp_name.completer = complete_vms  # type: ignore[attr-defined]
    vclp.add_argument(
        "--lines",
        type=int,
        default=50,
        help="Number of lines to show (default: 50)",
    )
    vclp.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="Keep streaming as the VM writes (Ctrl-C to stop).  Picks "
        "up the new log when the VM reboots, and waits for one if the "
        "VM has not started yet.",
    )
    vclp.set_defaults(func=cmd_console_log)


def _add_crash_collect_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vccp = vm_sub.add_parser(
        "crash-collect",
        parents=[common],
        help="Collect vmcore from a VM (optionally trigger crash first)",
    )
    _vccp_name = vccp.add_argument("name", help="VM name")
    _vccp_name.completer = complete_vms  # type: ignore[attr-defined]
    vccp.add_argument(
        "--outdir",
        default=None,
        help="Local directory for crash dumps (default: ~/ltvm-crashes)",
    )
    vccp.add_argument(
        "--trigger",
        action="store_true",
        default=False,
        help="Trigger a crash via sysrq before collecting",
    )
    vccp.add_argument(
        "--wait",
        type=int,
        default=None,
        help="Seconds to wait for the VM to come back after --trigger "
        "(default: 120, or 600 when the guest writes the dump itself, with "
        "kdump, before it reboots)",
    )
    vccp.add_argument(
        "--mod-dir",
        dest="mod_dir",
        default=None,
        help="Lustre build tree for triage (enables auto-triage)",
    )
    vccp.set_defaults(func=cmd_crash_collect)


def _add_exec_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vxp = vm_sub.add_parser(
        "exec",
        parents=[common],
        help="Run a command in a VM over ssh and return its exit status",
    )
    _vxp_name = vxp.add_argument("name", help="VM name")
    _vxp_name.completer = complete_vms  # type: ignore[attr-defined]
    vxp.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Command timeout in seconds (default: 120).  Must come "
        "before the VM name -- everything after it is the command.",
    )
    # REMAINDER keeps the command's own flags verbatim, as in `cluster
    # exec`: ltvm's flags have to precede the VM name.  The dest must
    # not be `command`, which the top-level subparsers own.
    vxp.add_argument(
        "exec_command",
        nargs=argparse.REMAINDER,
        metavar="COMMAND...",
        help="Command to run; everything after the VM name is passed "
        "through untouched, flags included",
    )
    vxp.set_defaults(func=cmd_exec)


def _add_nmi_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vnp = vm_sub.add_parser(
        "nmi",
        parents=[common],
        help="Inject NMI into a VM (kernel panic, then a dump and a reboot)",
    )
    _vnp_name = vnp.add_argument("name", help="VM name")
    _vnp_name.completer = complete_vms  # type: ignore[attr-defined]
    vnp.set_defaults(func=cmd_nmi)


def _add_power_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vpwp = vm_sub.add_parser(
        "power",
        parents=[common],
        help="Cut a running VM's power, or give it back (it boots)",
        description="off stops the VM's CPUs and resets it at once, as "
        "pulling its plug does: nothing in the guest is flushed, closed or "
        "told.  Its QEMU stays, so on boots it again with the same memory, "
        "disks and addresses.  A disk write that the guest was told had "
        "completed survives, even one it never flushed.",
    )
    _vpwp_name = vpwp.add_argument("name", help="VM name")
    _vpwp_name.completer = complete_vms  # type: ignore[attr-defined]
    vpwp.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["status", "off", "on"],
        help="What to do (default: status)",
    )
    vpwp.set_defaults(func=cmd_vm_power)


def _add_record_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vrecp = vm_sub.add_parser(
        "record",
        parents=[common],
        help="Print a VM's stored record (what a cluster spanning hosts "
        "copies from the node's host)",
    )
    _vrecp_name = vrecp.add_argument("name", help="VM name")
    vrecp.add_argument(
        "--probe",
        action="store_true",
        help="Say in JSON what would stop `ltvm create NAME` here, "
        "instead of printing a record",
    )
    vrecp.add_argument(
        "--nic",
        action="append",
        default=None,
        metavar="SPEC",
        help="With --probe: a NIC the VM would have. Repeat for more.",
    )
    _vrecp_name.completer = complete_vms  # type: ignore[attr-defined]
    vrecp.set_defaults(func=cmd_vm_record)


def _add_snapshot_parsers(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm vm snapshot`` and ``restore``."""
    vsp = vm_sub.add_parser(
        "snapshot",
        parents=[common],
        help="Create a snapshot of a VM's overlay disk",
    )
    _vsp_name = vsp.add_argument("name", help="VM name")
    _vsp_name.completer = complete_vms  # type: ignore[attr-defined]
    # The positional tag names a snapshot being *created*, so existing
    # tags are not candidates for it -- but --delete names one that has
    # to already exist.
    vsp.add_argument(
        "tag",
        nargs="?",
        default=None,
        help="Snapshot tag (default: auto-generated timestamp)",
    )
    _vsp_delete = vsp.add_argument(
        "--delete",
        metavar="TAG",
        default=None,
        help="Delete the named snapshot instead of creating one",
    )
    _vsp_delete.completer = complete_snapshot_tags  # type: ignore[attr-defined]
    vsp.add_argument(
        "--memory",
        action="store_true",
        help="Save RAM and device state with the disks, while the VM keeps "
        "running after a short pause (see docs/CLUSTER_SNAPSHOTS.md)",
    )
    vsp.add_argument(
        "--list",
        action="store_true",
        help="List the VM's memory snapshots",
    )
    _mem_floor_arg(vsp)
    vsp.set_defaults(func=cmd_snapshot)

    vrp = vm_sub.add_parser(
        "restore",
        parents=[common],
        help="Restore a VM to a snapshot (or list snapshots if no tag)",
    )
    _vrp_name = vrp.add_argument("name", help="VM name")
    _vrp_name.completer = complete_vms  # type: ignore[attr-defined]
    _vrp_tag = vrp.add_argument(
        "tag",
        nargs="?",
        default=None,
        help="Snapshot tag to restore (omit to list snapshots)",
    )
    _vrp_tag.completer = complete_snapshot_tags  # type: ignore[attr-defined]
    vrp.add_argument(
        "--memory",
        action="store_true",
        help="Restore a memory snapshot: the VM resumes where it was",
    )
    _mem_wait_arg(vrp)
    vrp.set_defaults(func=cmd_restore)


def _add_reimage_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vrip = vm_sub.add_parser(
        "reimage",
        parents=[common],
        help="Give a VM a new root disk from an OS target's image, keeping "
        "its name, addresses and data disks, and start it",
    )
    _vrip_name = vrip.add_argument("name", help="VM name")
    _vrip_name.completer = complete_vms  # type: ignore[attr-defined]
    _vrip_target = vrip.add_argument(
        "--target", required=True, help="OS target whose image it boots"
    )
    _vrip_target.completer = complete_targets  # type: ignore[attr-defined]
    vrip.add_argument(
        "--kernel",
        default=None,
        help="One of the target's kernels (default: the target's default)",
    )
    vrip.set_defaults(func=cmd_vm_reimage)


def _add_set_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vsetp = vm_sub.add_parser(
        "set",
        parents=[common],
        help="Change the vCPUs, memory, NUMA layout, disk cache or "
        "kernel of a stopped VM, or balloon a running WHPX VM",
    )
    _vsetp_name = vsetp.add_argument("name", help="VM name")
    _vsetp_name.completer = complete_vms  # type: ignore[attr-defined]
    vsetp.add_argument("--vcpus", type=int, default=None, help="New vCPU count")
    vsetp.add_argument(
        "--mem", type=int, default=None, help="New memory size in MB"
    )
    vsetp.add_argument(
        "--live",
        action="store_true",
        help="Use --mem as a balloon target for this running WHPX VM",
    )
    vsetp.add_argument(
        "--numa-nodes",
        dest="numa_nodes",
        type=int,
        default=None,
        metavar="N",
        help="New simulated NUMA node count (0 for none)",
    )
    add_options(vsetp, numa_dist_options("('default' for QEMU's)"))
    vsetp.add_argument(
        "--ksm",
        dest="ksm",
        choices=["on", "off"],
        default=None,
        help="Whether the host may merge the VM's memory (KSM): 'off' "
        "is `ltvm create --no-ksm`",
    )
    vsetp.add_argument(
        "--disk-cache",
        dest="disk_cache",
        choices=[*DISK_CACHE_MODES, "default"],
        default=None,
        help="New QEMU cache mode for the root overlay and data disks; "
        "'default' is ltvm's (unsafe, or [storage] disk_cache in "
        "/etc/ltvm.conf)",
    )
    vsetp.add_argument(
        "--host-node",
        dest="host_node",
        type=int,
        default=None,
        metavar="N",
        help="Bind to host NUMA node N (-1 for none)",
    )
    vsetp.add_argument(
        "--guest-reclaim",
        dest="guest_reclaim",
        choices=["on", "off", "default"],
        default=None,
        help="Guest memory reclaim ('default' for [memory] guest_reclaim "
        "in /etc/ltvm.conf), as `ltvm create --guest-reclaim`",
    )
    vsetp.add_argument(
        "--init-on-free",
        dest="init_on_free",
        choices=["on", "off", "default"],
        default=None,
        help="Zero freed pages in the guest ('default' for what guest "
        "reclaim makes of it).  off boots a 4 GiB VM in about 4 s, not 11 "
        "to 13, on a host with KSM: for a VM that you expect to reboot "
        "over and over, and not otherwise, as it holds more of the host's "
        "memory",
    )
    vsetp.add_argument(
        "--kdump",
        dest="kdump",
        choices=["on", "off", "default"],
        default=None,
        help="In-guest kdump ('default' for [crash] kdump in "
        "/etc/ltvm.conf), as `ltvm create --kdump`",
    )
    vsetp.add_argument(
        "--nesting",
        dest="nesting",
        choices=["on", "off"],
        default=None,
        help="Nested virtualization on a Mac, as `ltvm create --nesting`",
    )
    vsetp.add_argument(
        "--page-reporting",
        dest="page_reporting",
        choices=["on", "off", "default"],
        default=None,
        help="Free page reporting ('default' for [memory] page_reporting "
        "in /etc/ltvm.conf), as `ltvm create --page-reporting`",
    )
    vsetp.add_argument(
        "--pin",
        dest="pin",
        choices=["on", "off", "default"],
        default=None,
        help="Pin each vCPU to a host core of its own ('default' for "
        "[host] pin in /etc/ltvm.conf), as `ltvm create --pin`",
    )
    vsetp.add_argument(
        "--l3-bind",
        dest="l3_bind",
        choices=["on", "off", "default"],
        default=None,
        help="Bind QEMU to one L3 cache group ('default' for [host] "
        "l3_bind in /etc/ltvm.conf), as `ltvm create --l3-bind`",
    )
    vsetp.add_argument(
        "--shmrdma",
        dest="shmrdma",
        default=None,
        metavar="auto|SOCKET|none",
        help="Add a shmrdma device ('auto' for ltvm's daemon), or "
        "'none' to drop it",
    )
    vsetp.add_argument(
        "--p2pmem",
        dest="p2pmem",
        default=None,
        metavar="SIZE[:near=NIC]|none",
        help="Add or change P2PDMA memory, as `ltvm create --p2pmem`, or "
        "'none' to drop it",
    )
    vsetp.add_argument(
        "--eth0-speed",
        dest="eth0_speed",
        default=None,
        metavar="MBPS",
        help="New link speed for eth0 in Mbps; 0 or 'none' advertises "
        f"none, 'default' is ltvm's ({DEFAULT_SPEED})",
    )
    vsetp.add_argument(
        "--current-kernel",
        dest="current_kernel",
        action="store_true",
        default=None,
        help="Boot its kernel dir's current kernel, after a rebuild "
        "replaced the one the VM was created with (its modules must "
        "then be copied into the guest)",
    )
    vsetp.set_defaults(func=cmd_vm_set)


def _add_shmrdmad_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vshp = vm_sub.add_parser(
        "shmrdmad",
        parents=[common],
        help="Show, start or stop this user's shmrdmad (the host daemon "
        "behind --shmrdma and --nic shmnet)",
    )
    vshp.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["status", "start", "stop"],
        help="What to do (default: status)",
    )
    vshp.add_argument(
        "--force",
        action="store_true",
        help="stop it even though running VMs use it (their devices "
        "stop working until they restart)",
    )
    vshp.set_defaults(func=cmd_vm_shmrdmad)


def _add_link_parser(
    vm_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    vlinkp = vm_sub.add_parser(
        "link",
        parents=[common],
        help="Take a VM's link down or up, or delay, lose or rate-limit "
        "it (links on shmrdmad: shmnet and shmrdma NICs, and eth0's "
        "RDMA device under --shmrdma)",
        description="down is silent to the far end, as a dead switch "
        "port: RDMA sends to it wait until their retries run out, and "
        "frames are dropped.  The VM's own NIC loses carrier as well "
        "unless --silent (never eth0, which ssh uses).  up clears every "
        "fault on the link.  set replaces the link's faults with those "
        "given, its carrier following --down.",
    )
    vlinkp.add_argument("name", help="VM name")
    vlinkp.add_argument(
        "nic", nargs="?", help="eth0, eth1, ... (show: all, when omitted)"
    )
    vlinkp.add_argument(
        "action",
        nargs="?",
        default="show",
        choices=["show", "down", "up", "set"],
        help="What to do with the link (default: show)",
    )
    vlinkp.add_argument(
        "--delay", type=float, metavar="MS", help="added one-way latency"
    )
    vlinkp.add_argument(
        "--loss",
        type=float,
        metavar="PCT",
        help="packets lost: frames and RDMA UD sends dropped, RC "
        "messages sent again after the QP's ack timeout",
    )
    vlinkp.add_argument(
        "--rate", type=float, metavar="MBIT", help="rate limit each way"
    )
    vlinkp.add_argument(
        "--retry",
        type=float,
        metavar="MS",
        help="while down, fail RDMA sends after this long instead of "
        "the QP's own retry time (4.096 us << timeout, retry_cnt + 1 "
        "times)",
    )
    vlinkp.add_argument(
        "--down",
        action="store_true",
        help="with set: down as well as the other faults",
    )
    vlinkp.add_argument(
        "--silent",
        action="store_true",
        help="leave the VM's own carrier as it is",
    )
    vlinkp.add_argument(
        "--carrier-only",
        action="store_true",
        help="down and up: only the NIC's carrier (any extra NIC, "
        "bridge ones included)",
    )
    vlinkp.set_defaults(func=cmd_vm_link)
