"""Whether a suite runs in a guest.

A module of its own, as suite_run.py takes as long to import as a short
command takes in the guest, and every command with --timewarp asks.
"""

from __future__ import annotations

# The runs' directories in the guest.
SUITE_ROOT = "/root/ltvm-suite"


def active_run_check() -> str:
    """Shell that fails while a suite runs on its node.  A suite in the
    guest holds no lock here, so whatever takes down the Lustre under it
    asks the guest."""
    return f"""\
for other in {SUITE_ROOT}/*/pid; do
    [[ -f $other ]] || continue
    read -r other_pid < "$other" || continue
    # Most runs are over, and a grep for each would take 2 ms.
    [[ $other_pid =~ ^[0-9]+$ && -d /proc/$other_pid ]] || continue
    if grep -aqF "${{other%/pid}}/run.sh" "/proc/$other_pid/cmdline" 2>/dev/null; then
        run=${{other%/pid}}
        echo "a suite is running on this VM: ${{run##*/}}" >&2
        echo "  let it finish, or restart the VM" >&2
        exit 125
    fi
done
"""
