"""Real NIDs: a node reaches itself through its own LND, not 0@lo.

LNet hands a message from a node to itself straight to the receiver, over
0@lo, so on one VM no socklnd or o2iblnd code runs.  With the LNet option
here a node uses its own NID instead.  A Lustre without LU-21736, which
makes LNetDist() rank 0@lo last, still picks it where the MGS shares the
node, so every mount checks its imports.

The setting is a file in the guest and is kept nowhere else.  So it stays
until a command turns it off, a mount by hand uses it, a snapshot or a
fork carries it, and no record can disagree with it.  lustre_mount and
suite_run set it, read it and check it with the shell here.
docs/REAL_NIDS.md says what it covers.
"""

from __future__ import annotations

import shlex

from .vm_options import Option

CONF = "/etc/modprobe.d/ltvm-real-nids.conf"
LNET_OPTIONS = "options lnet local_nid_dist_zero=0"
# What write_command() exits with when it cannot.
CANNOT_WRITE = 3

OPTION = Option(
    ("--real-nids",),
    spelling="tristate",
    help="Send each node's traffic to itself through its LND (socklnd, "
    "o2iblnd) instead of 0@lo, so a single VM tests the network code.  "
    "Kept on the VM until --no-real-nids.  Fails if the deployed Lustre "
    "still uses 0@lo (docs/REAL_NIDS.md)",
)

# Prints SAID where the setting is on.
SAID = "real-nids"
READ = f"[ ! -e {CONF} ] || echo {SAID}"

# Prints the NIDs that a node's imports are connected to, with counts.
IMPORTS = (
    "lctl get_param -n '*.*.import' 2>/dev/null | "
    "grep -o 'current_connection:.*' | sort | uniq -c"
)

NEEDS = (
    "it needs LU-21736 (Gerrit 73312), which ranks 0@lo last when lnet's "
    "local_nid_dist_zero=0 (docs/REAL_NIDS.md)"
)
# For a command that did not ask for it.
KEPT = (
    "real NIDs are on from an earlier command (--real-nids); "
    "--no-real-nids turns them off"
)


def write_command(on: bool) -> str:
    """Shell that turns a node's setting on or off.  It is in effect once
    the modules load again."""
    if not on:
        return f"rm -f {CONF}"
    return f"echo {shlex.quote(LNET_OPTIONS)} > {CONF} || exit {CANNOT_WRITE}"


def connected(imports: str) -> bool:
    """Whether *imports*, as IMPORTS prints them, are on real NIDs alone.
    With none connected nothing is known, and it is not."""
    return "0@lo" not in imports and "@" in imports


def kept(said: dict[str, bool]) -> str:
    """What a command says that did not ask for real NIDs and finds them on,
    by node name, or "" if they are off everywhere.

    They are one setting of a cluster.  A node that was made again, or has
    a new root disk, has lost it, and the command turns it on there.
    """
    if not any(said.values()):
        return ""
    lacking = sorted(name for name, is_on in said.items() if not is_on)
    if not lacking:
        return KEPT
    return f"{KEPT}.  {', '.join(lacking)} did not have them on and now will"
