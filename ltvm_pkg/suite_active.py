"""Whether a suite runs in a guest.

A module of its own, as suite_run.py takes as long to import as a short
command takes in the guest, and every command with --timewarp asks.
"""

from __future__ import annotations

# The runs' directories in the guest.
SUITE_ROOT = "/root/ltvm-suite"


def runs(pid: str, what: str) -> str:
    """Shell condition: the process *pid* has *what* on its command line.
    Both are words of the shell.

    The command line is empty for a moment while a process execs, as run.sh
    does to become guest.py.  That says nothing yet, so look again."""
    return (
        "(for i in {1..100}; do "
        f"line=$(tr '\\0' ' ' < /proc/{pid}/cmdline); "
        f"[[ $line == *{what}* ]] && exit 0; "
        f"[[ $line || ! -d /proc/{pid} ]] && exit 1; "
        "sleep 0.01; done; exit 1) 2>/dev/null"
    )


def active_run_check() -> str:
    """Shell that fails while a suite runs on its node.  A suite in the
    guest holds no lock here, so whatever takes down the Lustre under it
    asks the guest."""
    return f"""\
for other in {SUITE_ROOT}/*/pid; do
    [[ -f $other ]] || continue
    read -r other_pid < "$other" || continue
    # Most runs are over, and a closer look at each would take 2 ms.
    [[ $other_pid =~ ^[0-9]+$ && -d /proc/$other_pid ]] || continue
    if {runs("$other_pid", '"${other%/pid}/run.sh"')}; then
        run=${{other%/pid}}
        echo "a suite is running on this VM: ${{run##*/}}" >&2
        echo "  let it finish, or restart the VM" >&2
        exit 125
    fi
done
"""
