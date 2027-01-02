"""claim / release subcommands (see ltvm_pkg.vm_claim)."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from ltvm_pkg.cli.shared_args import Subparsers
from ltvm_pkg.cli.util import EXIT_ERROR, EXIT_OK, _error, _output
from ltvm_pkg.completion import complete_any


def _claim_line(c: object) -> str:
    from ltvm_pkg.vm_claim import Claim

    assert isinstance(c, Claim)
    state = "live" if c.live() else "stale"
    return f"{c.vm:<20} {state:<6} {c.describe()}"


def cmd_claim(args: argparse.Namespace) -> int:
    from ltvm_pkg import vm_claim
    from ltvm_pkg.vm_state import VMInfo, nodes_of

    use_json = args.json
    if not args.names:
        claims = vm_claim.all_claims()
        if use_json:
            _output({"claims": [c.to_json() for c in claims.values()]}, True)
        elif not claims:
            print("no VMs claimed")
        else:
            for c in claims.values():
                print(_claim_line(c))
        return EXIT_OK

    try:
        ttl = vm_claim.parse_ttl(args.ttl) if args.ttl else None
    except ValueError as e:
        return _error(str(e), use_json)
    known = {*VMInfo.all_names(), *VMInfo.remote_names()}
    tree = str(Path(args.tree).expanduser().resolve()) if args.tree else None
    results = []
    rc = EXIT_OK
    for name in nodes_of(args.names):
        if name not in known:
            rc = _error(f"VM '{name}' not found", use_json)
            continue
        try:
            new, replaced = vm_claim.claim(
                name,
                owner=args.owner,
                pid=args.pid,
                ttl=ttl,
                tree=tree,
                force=args.force,
            )
        except (vm_claim.ClaimError, ValueError) as e:
            rc = _error(str(e), use_json)
            continue
        results.append(new.to_json())
        if not use_json:
            if replaced is not None:
                how = (
                    "broke"
                    if args.force and replaced.live()
                    else "took over stale"
                )
                print(f"{name}: {how} claim of {replaced.owner}")
            print(f"claimed {name} ({new.describe()})")
    if use_json:
        _output({"claims": results}, True)
    return rc


def cmd_release(args: argparse.Namespace) -> int:
    from ltvm_pkg import vm_claim
    from ltvm_pkg.vm_state import nodes_of

    use_json = args.json
    rc = EXIT_OK
    released = []
    for name in nodes_of(args.names):
        try:
            prev = vm_claim.release(name, owner=args.owner, force=args.force)
        except (vm_claim.ClaimError, ValueError) as e:
            rc = _error(str(e), use_json)
            continue
        if prev is None:
            if not use_json:
                print(f"{name}: not claimed")
            continue
        released.append(name)
        if not use_json:
            held = time.time() - prev.since
            print(
                f"released {name} (held by {prev.owner} for {held / 60:.0f}m)"
            )
    if use_json:
        _output({"released": released}, True)
    return rc if rc == EXIT_OK else EXIT_ERROR


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm claim`` and ``release``: which session is using a
    VM (ltvm_pkg.vm_claim)."""
    sp = sub.add_parser(
        "claim",
        parents=[common],
        help="Claim VMs for this session, or list claims",
        description=(
            "Claim VMs so other sessions leave them alone: deploy-lustre, "
            "llmount, start/stop/destroy, vm snapshot/restore/nmi/set and "
            "the cluster commands refuse a VM that another live session has "
            "claimed.  The claimant is --owner, $LTVM_OWNER_ID or the "
            "Claude Code session, else the user; the claim ends when "
            "--pid ($LTVM_OWNER_PID, or the Claude Code process) exits, "
            "after --ttl, or on `ltvm release`.  With no VM, list claims."
        ),
    )
    _claim_names = sp.add_argument(
        "names", nargs="*", help="VM or cluster name(s)"
    )
    _claim_names.completer = complete_any  # type: ignore[attr-defined]
    sp.add_argument(
        "--ttl", help="end the claim after this long (90, 30m, 4h, 2d)"
    )
    sp.add_argument(
        "--tree", help="Lustre tree the VM is used for (shown to others)"
    )
    sp.add_argument(
        "--owner", help="claimant ID (default $LTVM_OWNER_ID or session)"
    )
    sp.add_argument("--pid", type=int, help="process whose exit ends the claim")
    sp.add_argument(
        "--force", action="store_true", help="take a VM another session claimed"
    )
    sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser(
        "release",
        parents=[common],
        help="Release claimed VMs",
    )
    _release_names = sp.add_argument(
        "names", nargs="+", help="VM or cluster name(s)"
    )
    _release_names.completer = complete_any  # type: ignore[attr-defined]
    sp.add_argument(
        "--owner", help="claimant ID (default $LTVM_OWNER_ID or session)"
    )
    sp.add_argument(
        "--force", action="store_true", help="break another session's claim"
    )
    sp.set_defaults(func=cmd_release)
