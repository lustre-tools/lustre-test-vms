"""What a node says of the Lustre on it once a mount is done.

lustre_mount asks every node over ssh, and a suite run's auster asks them
all through do_nodes before the suite (suite_run).  Both send script()
and believe a node only if its answer is whole.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from . import real_nids

# A node's targets and clients: a client's device is NID:/FSNAME.
_COUNT = (
    'awk \'$3 == "lustre" || $3 == "lustre_tgt" '
    '{ if (index($1, ":/")) c++; else t++ } '
    "END { print t + 0, c + 0 }' /proc/mounts"
)
_DIST = "/sys/module/lnet/parameters/local_nid_dist_zero"
# The last line, so that an answer that was cut short shows.
DONE = "ltvm: asked"
PROBLEM = "ltvm: problem:"

# With real NIDs on, LNet must have loaded with them wherever it is, and
# no import may be on 0@lo.  A node that has nothing mounted, such as a
# failover partner that waits, need have no import, or no LNet.
_REAL_NIDS = f"""
dist=$(cat {_DIST} 2>/dev/null)
nids=$(lctl get_param -n '*.*.import' 2>/dev/null |
	grep -o 'current_connection:.*' | sort | uniq -c)
echo "$nids"
idle=
[[ $mounts != '0 0' ]] || idle=yes
[[ $dist == 0 || $idle$dist == yes ]] ||
	echo {shlex.quote(f"{PROBLEM} LNet loaded without {real_nids.CONF}")}
if [[ $nids == *0@lo* ]]; then
	echo {shlex.quote(f"{PROBLEM} this Lustre still connects over 0@lo: {real_nids.NEEDS}")}
elif [[ $nids != *@* && ! $idle ]]; then
	echo "{PROBLEM} no import is connected"
fi
"""


# Run once the modules are loaded and Lustre is mounted: nothing reads
# the deployed files again, and guest reclaim returns them to the host
# only once they are dropped.  Root's filesystem alone is synced, since
# a whole sync on a Lustre client can hang.
DROP_PAGE_CACHE = "sync -f /; echo 1 > /proc/sys/vm/drop_caches"
# To follow script(), whose answer must not wait for a slow disk.  Nothing
# ends a sync that hangs, so it is left behind, with no file of ssh's open.
TRY_DROP_PAGE_CACHE = f"""
read -rt 30 said < <(exec 2>&1; {DROP_PAGE_CACHE} && echo dropped)
[[ $said == dropped ]] || {{ echo "${{said:-not done in 30s}}" >&2; exit 1; }}
"""


def script(real: bool) -> str:
    """Shell that prints what is mounted on a node, and with *real* what
    is wrong with its real NIDs."""
    asked = _REAL_NIDS if real else "\n"
    return f'mounts=$({_COUNT})\necho "mounts $mounts"{asked}echo "{DONE}"\n'


@dataclass(frozen=True)
class Answer:
    targets: int
    clients: int
    problems: list[str]


def read(text: str) -> Answer | None:
    """What script() printed, or None if that is not all of it."""
    counts = re.search(r"^mounts (\d+) (\d+)$", text, re.M)
    if not counts or DONE not in text.splitlines():
        return None
    problems = re.findall(rf"^{PROBLEM} (.*)$", text, re.M)
    return Answer(int(counts[1]), int(counts[2]), problems)
