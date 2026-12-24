"""ltvm suite --wait-census: log every wait of a suite run in the guest.

Each node of the run gets /var/tmp/ltvm-waits/census.sh (wait-census.sh)
and a directory for the run, /var/tmp/ltvm-waits/<run-id>/, that holds:

- sleeps.log: one line per `sleep` the suite's shells ran (start, end,
  rc, arguments, suite, subtest, pid, call stack, `bash -c` string);
- cpu.log: /proc/stat's cpu line once a second, so waiting that is not
  a sleep (a mount stuck in a timeout, a remote command) shows as idle;
- role: "exec" on the node auster runs on, "node" elsewhere.

run.sh sources census.sh before auster, so every bash under auster
inherits the exported function.  cfg/local.sh sources it too on every
node (a guarded line, harmless without a run), which reaches the
servers' rpc.sh; those shells find the run in /var/tmp/ltvm-waits/active.
Commands pdsh runs straight in `bash -c` on a server are not logged:
their waits show as the client's idle time.

The logs live outside /root, mode 1777, so a test running a shell as
another user can still append.  `collect` copies each node's directory
to <results>/waits/<node>/; wait_report reads them.
"""

from __future__ import annotations

import shlex
from pathlib import Path

ROOT = "/var/tmp/ltvm-waits"
SCRIPT = Path(__file__).parent / "wait-census.sh"
# run.sh carries this line only when the census is on; collect looks for
# it in the collected run.sh.
MARK = "# ltvm wait census"
HOOK = f"if [[ -r {ROOT}/census.sh ]]; then . {ROOT}/census.sh; fi"


def run_dir(run_id: str) -> str:
    return f"{ROOT}/{run_id}"


def script_text() -> str:
    return SCRIPT.read_text()


def setup_command(run_id: str, libdir: str, role: str) -> str:
    """Shell for one node, census.sh on stdin: install it, make the
    run's directory, mark the run active, hook cfg/local.sh and start
    the CPU sampler detached."""
    d = run_dir(run_id)
    cfg = f"{libdir}/tests/cfg/local.sh"
    return "\n".join(
        [
            "set -e",
            f"mkdir -p {ROOT}",
            f"chmod 1777 {ROOT}",
            f"cat > {ROOT}/census.sh",
            f"chmod 644 {ROOT}/census.sh",
            f"mkdir -p {d}",
            f"chmod 1777 {d}",
            f": > {d}/sleeps.log",
            f"chmod 666 {d}/sleeps.log",
            f"echo {role} > {d}/role",
            f"echo {run_id} > {ROOT}/active",
            f"if [[ -f {cfg} ]] && ! grep -qF {shlex.quote(HOOK)} {cfg}; then",
            f"\techo {shlex.quote(HOOK)} >> {cfg}",
            "fi",
            f"setsid nohup bash {ROOT}/census.sh sample {d}"
            " > /dev/null 2>&1 < /dev/null &",
        ]
    )


def run_lines(run_id: str) -> list[str]:
    """run.sh lines before auster: the function for its shells."""
    return [
        MARK,
        f"export LTVM_WAITS_DIR={run_dir(run_id)}",
        f". {ROOT}/census.sh",
    ]


def stop_command(run_id: str) -> str:
    """Stop the run's sampler and take the run off `active`."""
    d = run_dir(run_id)
    return "\n".join(
        [
            f"[[ -d {d} ]] && : > {d}/stop",
            f"[[ $(cat {ROOT}/active 2>/dev/null) == {run_id} ]] &&"
            f" rm -f {ROOT}/active",
            "exit 0",
        ]
    )


def enabled(collected: Path) -> bool:
    """Whether a collected run ran with the census."""
    try:
        return MARK in (collected / "run.sh").read_text()
    except OSError:
        return False
