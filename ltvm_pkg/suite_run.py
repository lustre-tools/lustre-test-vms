"""ltvm suite: run a Lustre test suite on a VM or cluster, detached.

A suite gives honest results only when started the way CI starts it,
and each part of that recipe was learned from a run that went wrong:

- unmounted (llmountcleanup.sh first): a suite that finds the targets
  mounted takes the raw disks as each target's device instead of the
  dm-flakey mapper, and sanity 39r fails every time.  The suite queue
  reuses a mount its last run of the suite left, with the devices
  auster's setup would have exported (REUSE_CHECK);
- CLEANUP_DM_DEV=false, the framework's own default: true makes every
  stop() drop the mapper behind the framework's back, and the next
  start mounts a path that is gone (sanity 160h, 278);
- `auster -H`, so --only still honours ALWAYS_EXCEPT;
- under `keyctl session`: the ssh login's session keyring is revoked
  at logout, and every encryption test then runs unencrypted.

The run lives in the guest under /root/ltvm-suite/<run-id>/: run.sh, its
pid, the start time, auster's output and logs, and a `done` file holding
auster's exit status.  On a cluster everything happens on the node the
cluster's local.sh treats as local (ClusterInfo.local_node()).

Collected results come back to ./ltvm-suite/<target>/<run-id>/ under the
caller's working directory, unless the caller names another place with
--results-dir.  `status` also finds runs collected to ltvm's state
directory, ``$XDG_STATE_HOME/ltvm/suite/``, briefly the default.  A run
collected once it has ended gets inputs.json there too (run_record):
what it ran and with which build, scripts and inputs.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import (
    ltsh_header,
    ltsh_preflight,
    mount_state,
    power_api,
    random_order,
    run_console,
    run_record,
    suite_require,
    suite_trim,
    suite_watch,
    vm_claim,
    wait_census,
)
from .deploy import UNMOUNT_CLIENTS
from .qemu_run import die, is_running
from .suite_nested import only_var
from .vm_net import (
    SSH_CONNECT_RETRY_DELAYS,
    run_ssh,
    ssh_endpoint,
    ssh_never_connected,
    sshpass_argv,
)
from .vm_state import (
    EXIT_ERROR,
    EXIT_HUNG,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_UNMET,
    EXIT_UNREACHABLE,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
    lustre_libdir,
)

SUITE_ROOT = "/root/ltvm-suite"
CURRENT_TEST = re.compile(r"^== (\S+) test (\S+?):")
# A suite or run id becomes a path component and a shell word in the
# guest, so it is held to characters that need no quoting there.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
# In the run.sh of a run with --slow, or with SLOW=yes in its environment.
_SLOW = re.compile(r"/auster -k -v -s |\bSLOW=yes\b")
POLL_SECONDS = 30
# How long --wait keeps polling a node that does not answer.  A crash,
# dumped and rebooted, is back well inside it; a hung node never is.
LOST_SECONDS = 600
_SSH_EXTRA = ["-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15"]


class Unreachable(RuntimeError):
    def __init__(self, message: str, *, stdout: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout


class TargetNotFound(RuntimeError):
    exit_code = EXIT_NOT_FOUND


@dataclass
class SuiteTarget:
    """A VM, or a cluster run from its local node."""

    name: str
    kind: str
    exec_node: str
    nodes: list[str]


def resolve_target(
    name: str, *, kind: str | None = None, check_vm: bool = True
) -> SuiteTarget:
    """Prefer a cluster unless the caller already knows the machine kind."""
    if kind != "vm":
        try:
            cluster = ClusterInfo.load(name)
        except ClusterNotFound:
            if kind == "cluster":
                raise Unreachable(f"cluster {name} is gone") from None
        else:
            return SuiteTarget(
                name,
                "cluster",
                cluster.local_node().name,
                [n.name for n in cluster.get_nodes()],
            )
    if check_vm:
        try:
            VMInfo.load(name)
        except VMNotFound:
            raise TargetNotFound(f"no VM or cluster named '{name}'") from None
    return SuiteTarget(name, "vm", name, [name])


def _ssh(
    node: str, command: str, *, stdin: str | None = None, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    ip = VMInfo.load(node).ssh_host
    try:
        r: subprocess.CompletedProcess[str] = run_ssh(
            ip,
            command,
            timeout,
            stdin=stdin,
            # A node that does not answer may have crashed, and whoever
            # waits for it asks again.
            retry_connect=False,
            extra_opts=_SSH_EXTRA,
            # Out of the caller's process group: a queue runner's Ctrl-C
            # must not kill its workers' ssh.  A Ctrl-C in the waiting
            # thread still kills the child, as subprocess.run does.
            start_new_session=True,
        )
        return r
    except subprocess.TimeoutExpired as e:
        stdout = (e.stdout or b"").decode(errors="replace")
        raise Unreachable(
            f"{node}: no answer in {timeout}s", stdout=stdout
        ) from e


def check_name(kind: str, value: str) -> None:
    if not _NAME_RE.match(value):
        die(f"bad {kind} {value!r}: use letters, digits and ._+-")


def env_assignments(env: list[str]) -> list[str]:
    """VAR=val words for the auster command line, each value quoted."""
    out = []
    for item in env:
        m = _ENV_RE.match(item)
        if not m:
            die(f"--env wants VAR=value, not {item!r}")
        out.append(f"{m.group(1)}={shlex.quote(m.group(2))}")
    return out


# auster's run_suites() unsets these before each suite and takes them
# only as its own options, so as environment they are silently ignored:
# a split given as START_AT/STOP_AT ran the whole suite on every VM.
SELECTION_VARS = {
    "ONLY": "only",
    "EXCEPT": "except_",
    "START_AT": "start_at",
    "STOP_AT": "stop_at",
}


def split_selection(env: list[str]) -> tuple[list[str], dict[str, str]]:
    """Take ONLY, EXCEPT, START_AT and STOP_AT out of *env*.

    Returns the rest of *env* and {option dest: value} for those found.
    """
    rest: list[str] = []
    sel: dict[str, str] = {}
    for item in env:
        m = _ENV_RE.match(item)
        if m and m.group(1) in SELECTION_VARS:
            if m.group(2):
                sel[SELECTION_VARS[m.group(1)]] = m.group(2)
        else:
            rest.append(item)
    return rest, sel


def run_dir(run_id: str) -> str:
    return f"{SUITE_ROOT}/{run_id}"


# --short-timeouts, for patch-level runs: lock callbacks time out after
# 20 s instead of 100 (ldlm_enqueue_min, set in modprobe.d on every node
# before llmountcleanup reloads the modules), and recovery suites run at
# obd_timeout 5 instead of 10 (RECOVERY_TIMEOUT, set_recovery_timeout()).
# recovery-small 10a..22 ran 35% faster and replay-vbr 1a..7a 20%, all
# passing.  Every start writes or removes the file, so a VM never keeps
# the profile into a run that did not ask for it.
SHORT_TIMEOUTS_CONF = "/etc/modprobe.d/ltvm-short-timeouts.conf"
SHORT_TIMEOUTS_OPTIONS = "options ptlrpc ldlm_enqueue_min=20"
SHORT_TIMEOUTS_ENV = "RECOVERY_TIMEOUT=5"
SHORT_TIMEOUTS_MARK = "# ltvm short timeouts"
SHORT_TIMEOUTS_RC = 3

# Guest seconds a timewarp run may skip between test-framework progress
# lines before the clock returns to ordinary time.
TIMEWARP_BUDGET = 1800


def timeouts_command(short: bool) -> str:
    """Shell that sets the node's module options for the run's profile;
    it exits SHORT_TIMEOUTS_RC if it cannot."""
    if not short:
        return f"rm -f {SHORT_TIMEOUTS_CONF}"
    return (
        f"echo {shlex.quote(SHORT_TIMEOUTS_OPTIONS)} > {SHORT_TIMEOUTS_CONF}"
        f" || exit {SHORT_TIMEOUTS_RC}"
    )


def short_timeouts_env(env: Sequence[str] | None) -> list[str]:
    """*env* with RECOVERY_TIMEOUT=5 added, unless it sets its own."""
    env = list(env or [])
    if not any(e.startswith("RECOVERY_TIMEOUT=") for e in env):
        env.append(SHORT_TIMEOUTS_ENV)
    return env


# --real-nids: a node reaches its own NIDs through their LND (socklnd,
# o2iblnd) instead of 0@lo, so one VM's Lustre traffic runs the network
# code.  The LNet option is set as the short timeouts are.  A Lustre
# without LU-21736, which makes LNetDist() rank 0@lo last, still picks it
# where the MGS shares the node, so every run checks its imports.
REAL_NIDS_CONF = "/etc/modprobe.d/ltvm-real-nids.conf"
REAL_NIDS_OPTIONS = "options lnet local_nid_dist_zero=0"
REAL_NIDS_MARK = "# ltvm real nids"
# Sourced by the run's copy of auster after setup_if_needed.  $1 is the
# file to keep each node's connections in.
REAL_NIDS_HOOK = r"""do_nodes $(comma_list $(all_nodes)) \
	"lctl get_param -n '*.*.import' 2>/dev/null |
		grep -o 'current_connection:.*' | sort | uniq -c" > $1 2>&1 || true
if grep -q '0@lo' $1 || ! grep -q 'current_connection:.*@' $1; then
	echo "ltvm: --real-nids: this Lustre still connects over 0@lo:" >&2
	cat $1 >&2
	echo "ltvm: it needs LU-21736, which ranks 0@lo last when lnet's" \
		"local_nid_dist_zero=0 (docs/REAL_NIDS.md)" >&2
	exit 1
fi
"""


def real_nids_command(real: bool) -> str:
    """Shell that sets or clears the node's LNet option for the run; it
    exits SHORT_TIMEOUTS_RC if it cannot."""
    if not real:
        return f"rm -f {REAL_NIDS_CONF}"
    return (
        f"echo {shlex.quote(REAL_NIDS_OPTIONS)} > {REAL_NIDS_CONF}"
        f" || exit {SHORT_TIMEOUTS_RC}"
    )


def real_nids_run(dest: Path) -> bool:
    """Whether the collected run in *dest* ran with --real-nids."""
    try:
        return REAL_NIDS_MARK in (dest / "run.sh").read_text()
    except OSError:
        return False


# Subtests skipped on clusters until their Lustre fix lands.  The image's
# ssh connection sharing makes remote commands fast enough to expose
# them.  replay-single 20b reads the OST's free space before orphan
# cleanup has freed it (fix: change 73091, LU-14773, on top of 69318).
CLUSTER_RACES = {"replay-single": "20b"}


def cluster_race_env(
    suite: str, env: Sequence[str] | None, only: str | None
) -> list[str]:
    """*env* with <SUITE>_EXCEPT for *suite*'s CLUSTER_RACES, unless *env*
    sets that variable itself or *only* names one of the subtests."""
    env = list(env or [])
    tests = CLUSTER_RACES.get(suite)
    if not tests:
        return env
    var = suite.upper().replace("-", "_") + "_EXCEPT"
    if any(e.startswith(var + "=") for e in env):
        return env
    if only and set(tests.split()) & set(only.replace(",", " ").split()):
        return env
    print(
        f"note: skipping {suite} {tests} on a cluster (known race, see "
        f"suite_run.CLUSTER_RACES); --env {var}= runs it",
        file=sys.stderr,
    )
    return [*env, f"{var}={tests}"]


def short_timeouts_run(dest: Path) -> bool:
    """Whether the collected run in *dest* ran with --short-timeouts."""
    try:
        return SHORT_TIMEOUTS_MARK in (dest / "run.sh").read_text()
    except OSError:
        return False


# Where the run that mounted Lustre leaves what its setup exported.  On
# tmpfs, so that it goes with the mount when the node reboots.
MOUNT_EXPORTS = "/run/ltvm-mount-exports"

# Run in the guest before a suite that reuses the Lustre an earlier run of
# it left mounted.  It fails unless the client is mounted and every
# target answers, and prints the exports auster's own setup would have
# left (export_dm_dev): each ldiskfs target's device is the dm-flakey
# mapper it is mounted through, not the raw disk, which tests that read
# the device behind Lustre's back need (sanity 39r).
REUSE_CHECK = r"""
. ./test-framework.sh
init_test_env >&2
is_mounted $MOUNT || { echo "$MOUNT is not mounted" >&2; exit 1; }
$LFS check servers >&2 || exit 1
# start() names the raw device as a combined MGS's failover device
combined_mgs_mds && mgs= || mgs=mgs
[[ -n $mgs ]] || echo "export mgsfailover_dev=$(facet_device mds1)"
for facet in $(get_facets MDS OST | tr , ' ') $mgs; do
	dm=$(dm_facet_devpath $facet)
	is_dm_dev $facet $dm || continue
	alias=$(facet_device_alias $facet)
	raw=$(facet_device $facet)
	echo "export ${alias}_dev_saved=$raw ${alias}_dev=$dm"
	failover=${alias}failover_dev
	[[ -z ${!failover} || ${!failover} == $raw ]] &&
		echo "export ${failover}_saved=$raw ${failover}=$dm"
done
exit 0
"""


# Sourced by the run's copy of auster around setup_if_needed.  Setup
# exports variables the suite inherits (ost1_FSTRIM, mds1_svc, mgs_dev),
# but only when it mounts, so a run on a kept or forked mount would go
# without them.  $1 is names (before setup), save (after a setup that
# mounted) or load (after one that found Lustre mounted), $2 the file of
# names.  load leaves what the run has set itself.  auster runs set -e.
MOUNT_EXPORTS_HOOK = rf"""case $1 in
names)
	compgen -e > $2 || true
	;;
save)
	for ltvm_name in $(compgen -e | grep -Fvx -f $2 || true); do
		# an array does not reach a child process
		[[ $(declare -p $ltvm_name) == "declare -"*([!\ ])[aA]* ]] ||
			printf 'export %s=%q\n' $ltvm_name "${{!ltvm_name}}"
	done > {MOUNT_EXPORTS}
	;;
load)
	while IFS= read -r ltvm_line; do
		ltvm_name=${{ltvm_line#export }}
		ltvm_name=${{ltvm_name%%=*}}
		[[ $(declare -p $ltvm_name 2>/dev/null) == "declare -"*([!\ ])x* ]] ||
			eval "$ltvm_line"
	done < {MOUNT_EXPORTS}
	;;
esac
unset ltvm_name ltvm_line
"""


# libcfs's default debug buffer, 5 MB per possible CPU, as DEBUG_SIZE:
# with it empty test-framework restores only the debug flags, so a
# test that sets 512 MB (sanity 63c) leaves it for the rest of the
# run, and for the next run on a kept mount.
DEBUG_SIZE_EXPORT = r"""n=$(awk -F, '{
	for (i = 1; i <= NF; i++) {
		split($i, r, "-")
		n += (r[2] == "") ? 1 : r[2] - r[1] + 1
	}
} END { print n + 0 }' /sys/devices/system/cpu/possible 2>/dev/null)
(( n > 0 )) && export DEBUG_SIZE=$((5 * n))"""


# Sourced by the run's copy of auster after setup_if_needed, before the
# suite: the modules are loaded and Lustre mounted, so the deployed
# files in the page cache are not read again (deploy.DROP_PAGE_CACHE).
# Trim once per boot to reclaim root blocks freed before discard was enabled.
# $1 is the file to write.  It never fails auster, which runs set -e.
DROP_CACHE_HOOK = r"""(
	t0=$(date +%s%N)
	do_nodes $(comma_list $(all_nodes)) \
		"if [[ ! -e /run/ltvm-root-trimmed ]]; then
			timeout 10 fstrim / >/dev/null 2>&1 || true
			touch /run/ltvm-root-trimmed
		fi
		sync -f /; echo 1 > /proc/sys/vm/drop_caches"
	echo "rc=$? ms=$((($(date +%s%N) - t0) / 1000000))"
) > $1 2>&1 || true
"""


def trim_root(vm: VMInfo) -> None:
    """What DROP_CACHE_HOOK does to a guest before it is saved, for one
    that has not mounted Lustre."""
    r = _ssh(
        vm.name,
        "fstrim / && touch /run/ltvm-root-trimmed; "
        "sync -f / && echo 1 > /proc/sys/vm/drop_caches",
        timeout=60,
    )
    if r.returncode:
        raise RuntimeError(f"could not trim {vm.name}: {r.stderr.strip()}")


def check_inherited_mount(vm: VMInfo, env: list[str]) -> str:
    from .vm_commands import _os_family_for_vm

    libdir = lustre_libdir(_os_family_for_vm(vm, "libdir"))
    cmd = " ".join(
        [*env_assignments(env), "bash", "-c", shlex.quote(REUSE_CHECK)]
    )
    command = f"cd {shlex.quote(libdir)}/tests && export LUSTRE={shlex.quote(libdir)} && {cmd}"
    r = _ssh(vm.name, command, timeout=30)
    for delay in SSH_CONNECT_RETRY_DELAYS:
        if not ssh_never_connected(r.returncode, r.stderr):
            break
        print(
            f"{vm.name}: fork SSH not ready, retrying in {delay}s",
            file=sys.stderr,
        )
        time.sleep(delay)
        r = _ssh(vm.name, command, timeout=30)
    if r.returncode:
        raise RuntimeError(
            f"{vm.name}: inherited mount check failed: {r.stderr.strip()}"
        )
    return "".join(
        line
        for line in r.stdout.splitlines(keepends=True)
        if line.startswith("export ")
    )


@dataclass(frozen=True, kw_only=True)
class RunOptions:
    """How a suite is run, as the caller of start() asks for it.

    What start() finds out about the target, such as its disks, is not
    in here: run_script() takes that beside it.
    """

    # The subtests to run, each as auster's option of that name takes it.
    only: str | None = None
    except_: str | None = None
    start_at: str | None = None
    stop_at: str | None = None
    # A suite and its subtest that runs this suite: the subtests are run
    # from inside that one.
    outer: tuple[str, str] | None = None
    # Run the subtests in this seed's order (random_order), and keep the
    # record beside the results as random_order.RECORD_FILE.
    random_seed: int | None = None
    random_record: dict[str, Any] | None = None
    # What the queue's plan expects of each subtest's ltsh header, for
    # the guest to check before the suite (ltsh_preflight).
    header_checks: dict[str, dict[str, str]] | None = None
    # The subtests whose failure stops the suite.
    stop_on_error: str | None = None

    # VAR=value words for auster.
    env: Sequence[str] = ()
    slow: bool = False
    short_timeouts: bool = False
    real_nids: bool = False
    # Log every node's waits (wait_census).
    census: bool = False
    # Skip idle guest time.  No budget means TIMEWARP_BUDGET.
    timewarp: bool = False
    timewarp_budget: int | None = None

    # Format before the suite, and after one that fills the targets.
    reformat: bool = True
    reformat_after: bool = False
    # Leave Lustre mounted when the suite passes, for the next run of the
    # same suite to *reuse*, as Autotest runs a whole suite on one setup.
    keep_mounted: bool = False
    reuse: bool = False
    # The exports of the mount a fork took over from its template
    # (check_inherited_mount).  The suite runs on that mount.
    fork_mount: str | None = None
    # Stop auster right after its setup has formatted and mounted Lustre
    # and the settings are sampled, running no suite: the mount the suite
    # queue snapshots.  For a fork template, *fresh_mount* leaves out the
    # unmount before it, as nothing is mounted yet, and the sample.
    mount_only: bool = False
    fresh_mount: bool = False


def _auster_argv(
    d: str, suite: str, options: RunOptions
) -> tuple[list[str], list[str]]:
    """auster's own command line, and the variables that select subtests
    where its options cannot."""
    auster = [f"{d}/auster", "-k", "-v"]
    if options.slow:
        # auster's -s is SLOW=yes; the suite is a positional.
        auster.append("-s")
    if options.reformat:
        auster.append("-r")
    auster += [
        "-H",
        "-d",
        f"{d}/logs",
        options.outer[0] if options.outer else suite,
    ]
    selected = []
    if options.outer:
        # Both selections go in the suites' own ONLY variables, since
        # auster's --only would reach both.
        selected.append(f"{only_var(options.outer[0])}={options.outer[1]}")
        if options.only:
            selected.append(f"{only_var(suite)}={options.only}")
    elif options.only:
        auster += ["--only", options.only]
    if options.except_:
        auster += ["--except", options.except_]
    if options.start_at:
        auster += ["--start-at", options.start_at]
    if options.stop_at:
        auster += ["--stop-at", options.stop_at]
    if options.stop_on_error:
        # The suite exits at once, without cleanup, when one of these
        # fails (auster's STOP_NOW_RC): the state stays for debugging.
        auster += ["--stop-on-error", options.stop_on_error]
    return auster, selected


def _timewarp_lines(d: str, options: RunOptions, layout: str) -> list[str]:
    """The lines that take the guest's timewarp lock and reset its clock,
    then make the changes start() makes over ssh for an ordinary run."""
    # A snapshot may include a supervisor and its still running suite.
    return [
        "timewarp_python=",
        "for candidate in python3 python3.11; do",
        '  if "$candidate" -c \'import sys; '
        "sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then",
        '    timewarp_python="$candidate"',
        "    break",
        "  fi",
        "done",
        "[[ -n $timewarp_python ]] || { "
        "echo 'timewarp needs Python 3.9 or newer in the guest' >&2; "
        f"echo rc=125 > {d}/done; exit 125; }}",
        "exec 9>/run/ltvm-timewarp.lock",
        "flock -n 9 || { echo 'another timewarp run is active' >&2; "
        f"echo rc=125 > {d}/done; exit 125; }}",
        "touch /run/ltvm-timewarp.active",
        "(",
        "set -e",
        f'"$timewarp_python" {d}/guest.py --reset --keep-active',
        layout,
        timeouts_command(options.short_timeouts),
        real_nids_command(options.real_nids),
        ")",
        f'(( $? == 0 )) || {{ "$timewarp_python" {d}/guest.py --reset; '
        f"echo rc=125 > {d}/done; exit 125; }}",
    ]


def _mount_lines(d: str, options: RunOptions, assigns: list[str]) -> list[str]:
    """The lines that take over the mount the suite is to run on, or
    unmount, so that auster makes a new one."""
    cleanup = (
        f"{{ {UNMOUNT_CLIENTS}; bash llmountcleanup.sh; }} "
        f"> {d}/cleanup.log 2>&1"
    )
    if options.fork_mount is not None:
        return [
            f"[[ -r {MOUNT_EXPORTS} ]] &&",
            f"\tprintf '%s' {shlex.quote(options.fork_mount)} > {d}/mounted.env &&",
            f"\t. {d}/mounted.env && echo yes > {d}/reused ||",
            f"\t{{ echo rc=1 > {d}/done; exit 1; }}",
        ]
    if options.reuse:
        return [
            f"[[ -r {MOUNT_EXPORTS} ]] &&",
            "\t"
            + " ".join([*assigns, "bash", "-c", shlex.quote(REUSE_CHECK)])
            + f" > {d}/mounted.env 2> {d}/reuse.log &&",
            f"\t. {d}/mounted.env && echo yes > {d}/reused ||",
            f"\t{{ echo no > {d}/reused; {cleanup}; }}",
        ]
    return [] if options.fresh_mount else [cleanup]


def _auster_copy_lines(
    d: str, options: RunOptions, check_pi: bool
) -> list[str]:
    """The lines that write the run's copy of auster, which has hooks
    around its setup and in place of its cleanup, and the files the hooks
    source."""
    lines = []
    setup_hooks = []
    if check_pi:
        from . import nvme_pi

        lines += [
            f"cat > {d}/check-pi.sh <<'LTVM_PI'",
            nvme_pi.mount_check().rstrip("\n"),
            "LTVM_PI",
        ]
        setup_hooks.append(f". {d}/check-pi.sh")
    if options.real_nids:
        lines += [
            f"cat > {d}/real-nids.sh <<'LTVM_NIDS'",
            REAL_NIDS_HOOK.rstrip("\n"),
            "LTVM_NIDS",
        ]
        setup_hooks.append(f". {d}/real-nids.sh {d}/real-nids")
    cleanup_hook = ""
    if options.keep_mounted and not options.fresh_mount:
        # Sample the mount settings after setup and before cleanup so
        # mount_state can tell whether another run may reuse the mount.
        start, end = f"{d}/{mount_state.START}", f"{d}/{mount_state.END}"
        lines += [
            f"cat > {d}/state.sh <<'LTVM_STATE'",
            mount_state.SAMPLE.rstrip("\n"),
            "LTVM_STATE",
        ]
        setup_hooks.append(f". {d}/state.sh {start}")
        cleanup_hook = (
            " -e 's|^([[:space:]]*)cleanup_if_needed[[:space:]]*$|"
            f"\\1. {d}/state.sh {end}|'"
        )
    lines += [
        f"cat > {d}/drop-cache.sh <<'LTVM_DROP'",
        DROP_CACHE_HOOK.rstrip("\n"),
        "LTVM_DROP",
    ]
    before_setup = ""
    if options.keep_mounted or options.reuse or options.fork_mount is not None:
        lines += [
            f"cat > {d}/exports.sh <<'LTVM_EXPORTS'",
            MOUNT_EXPORTS_HOOK.rstrip("\n"),
            "LTVM_EXPORTS",
        ]
        before_setup = f". {d}/exports.sh names {d}/exports.names; "
        setup_hooks.append(
            f"if grep -qsx yes {d}/reused; then . {d}/exports.sh load; "
            f"else . {d}/exports.sh save {d}/exports.names; fi"
        )
    setup_hooks.append(f". {d}/drop-cache.sh {d}/drop-cache")
    if options.mount_only:
        setup_hooks.append("exit 0")
    post_format = ""
    if options.reformat_after:
        post_format = (
            # The suite may have removed its dm-flakey devices in its own shell,
            # which leaves their names in auster's: go back to the real ones.
            r""" -e '/^echo "Finished at /i\ if declare -F unexport_dm_dev """
            r""">/dev/null; then facets=$(get_facets); """
            r"""for facet in ${facets//,/ }; do unexport_dm_dev $facet; done; fi; """
            r"""if ! CLEANUP_DM_DEV=true formatall; then """
            """echo "ltvm: unable to reformat filled targets" >&2; """
            f""": > {d}/reformat-error; (( RC )) || RC=1; fi'"""
        )
    lines.append(
        f"sed -E -e 's|^setup_if_needed[[:space:]]*$|{before_setup}&; "
        + "; ".join(setup_hooks)
        + f"|'{cleanup_hook}{post_format} auster > {d}/auster"
    )
    if check_pi:
        lines.append(
            f"grep -qF '. {d}/check-pi.sh' {d}/auster || "
            f"{{ echo 'NVMe PI: cannot install auster mount check' >&2; "
            f"echo rc=1 > {d}/done; exit 1; }}"
        )
    if options.real_nids:
        lines.append(
            f"grep -qF '. {d}/real-nids.sh' {d}/auster || "
            f"{{ echo 'ltvm: cannot install the --real-nids check' >&2; "
            f"echo rc=1 > {d}/done; exit 1; }}"
        )
    return lines


def run_script(
    run_id: str,
    libdir: str,
    suite: str,
    options: RunOptions = RunOptions(),
    *,
    layout: str = "",
    check_pi: bool = False,
    trim_targets: bool = False,
) -> str:
    """The run.sh a suite run executes in the guest.

    The rest is what start() found out about the target.  *layout* is the
    shell that writes its disks into cfg/local.sh, which a timewarp run
    does under its own lock.  *check_pi* checks the mount for NVMe PI.
    *trim_targets* trims the targets after the subtests that fill them.
    """
    if options.mount_only and not options.keep_mounted:
        raise ValueError("mount_only needs keep_mounted")
    if options.mount_only and options.random_seed is not None:
        raise ValueError("mount_only runs no subtest to order")
    if options.census and options.timewarp:
        raise ValueError("the wait census cannot time a timewarp run")
    d = run_dir(run_id)
    auster, selected = _auster_argv(d, suite, options)
    lines = [
        "#!/bin/bash",
        *([SHORT_TIMEOUTS_MARK] if options.short_timeouts else []),
        *([REAL_NIDS_MARK] if options.real_nids else []),
        f"echo $$ > {d}/pid",
    ]
    if options.timewarp:
        lines += _timewarp_lines(d, options, layout)
    lines += [
        f"cd {libdir}/tests || {{ echo rc=127 > {d}/done; exit 127; }}",
        f"export LUSTRE={libdir}",
        "sed -i -E 's/^(export +)?CLEANUP_DM_DEV=.*/CLEANUP_DM_DEV=false/'"
        " cfg/local.sh",
        # For the timing store: ldiskfs and ZFS durations differ.
        "grep -o 'FSTYPE:-[a-z0-9]*' cfg/local.sh 2>/dev/null | tail -1 |"
        f" cut -d- -f2 > {d}/fstype",
        DEBUG_SIZE_EXPORT,
    ]
    if options.random_seed is not None:
        lines += random_order.run_lines(d, options.random_record)
    assigns = env_assignments([*options.env, *selected])
    if options.header_checks:
        lines += ltsh_preflight.install(d, options.header_checks)
        assigns += ltsh_preflight.env(d)
    lines += _mount_lines(d, options, assigns)
    lines += _auster_copy_lines(d, options, check_pi)
    if (
        trim_targets
        and not options.mount_only
        and suite_trim.enabled(suite, options.only)
    ):
        lines += suite_trim.install_lines()
        assigns.append(f"{suite_trim.ENV}=1")
    if options.random_seed is not None:
        assigns += random_order.env(options.random_seed, suite, d)
    run = " ".join([*assigns, shlex.join(["bash", *auster])])
    if options.timewarp:
        budget = options.timewarp_budget
        if budget is None:
            budget = TIMEWARP_BUDGET
        lines.append(
            f'exec "$timewarp_python" {d}/guest.py --budget {int(budget)} '
            f"{d}/run.sh env {run}"
        )
    elif options.census:
        lines += [
            *wait_census.run_lines(run_id),
            run,
            "rc=$?",
            f": > {wait_census.run_dir(run_id)}/stop",
            f"echo rc=$rc > {d}/done",
        ]
    else:
        lines += [run, f"echo rc=$? > {d}/done"]
    return "\n".join(lines) + "\n"


def launch_command(
    run_id: str,
    boots: dict[str, str] | None = None,
    *,
    timewarp: bool = False,
) -> str:
    """Install run.sh from stdin and start it detached.

    ``boots`` is each node's boot_id as the run starts, kept in the run
    so status can tell a node that rebooted under it.

    Returns once run.sh has written its pid, so a status straight after
    never finds a run that has not started yet.
    """
    d = run_dir(run_id)
    keep = (
        [
            f"printf '%s\\n' {' '.join(shlex.quote(f'{n}={b}') for n, b in boots.items())}"
            f" > {d}/boots"
        ]
        if boots
        else []
    )
    return "\n".join(
        [
            "set -e",
            f"mkdir -p {SUITE_ROOT}",
            *(active_run_check().splitlines() if timewarp else []),
            f"mkdir {d}",
            f"base64 -d | tar -xz -C {d}\necho {run_id} > {d}/timewarp-requested"
            if timewarp
            else f"cat > {d}/run.sh",
            f"date +%s > {d}/started",
            *keep,
            f"setsid nohup keyctl session - bash {d}/run.sh"
            f" > {d}/out 2>&1 < /dev/null &",
            "for ((i = 0; i < 100; i++)); do",
            f"\t[[ -s {d}/pid ]] && exit 0",
            "\tsleep 0.1",
            "done",
            f"echo 'run.sh did not start; see {d}/out' >&2",
            "exit 1",
        ]
    )


def probe_script(run_id: str | None, *, timewarp: bool = False) -> str:
    """Shell that reports the node's clock, uptime and boot_id, then one
    tab-separated line per run: id, rc (empty until done), whether
    run.sh is alive, start time, the last `== test` line, and the
    nodes' boot_ids at the run's start.  Then one with when that line
    was printed, when the run ended, how many subtests passed and were
    skipped, and those that failed, each with its duration."""
    ids = run_id if run_id else "*"
    exists = (
        "[[ -e $id/started || -e $id/run.sh || -e $id/pid || -e $id/done ]]"
        if timewarp
        else "[[ -d $id ]]"
    )
    stopped = (
        "stopped=0\n\t[[ -e $id/clock-stopped ]] && stopped=1\n\t"
        if timewarp
        else ""
    )
    fmt = (
        "run\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n"
        if timewarp
        else "run\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n"
    )
    ack = ' "$stopped"' if timewarp else ""
    return f"""\
printf 'node\\t%s\\t%s\\t%s\\n' "$(date +%s)" "$(cut -d. -f1 /proc/uptime)" \\
	"$(cat {BOOT_ID} 2>/dev/null)"
cd {SUITE_ROOT} 2>/dev/null || exit 0
[[ -f power ]] && awk '{{print "power\t" $1 "\t" $2 "\t" $3}}' power
for id in {ids}; do
	{exists} || continue
	rc=$(cat "$id/done" 2>/dev/null)
	pid=$(cat "$id/pid" 2>/dev/null)
	alive=0
	[[ -n $pid ]] && grep -aqF "/$id/run.sh" "/proc/$pid/cmdline" \\
		2>/dev/null && alive=1
	# run.sh may have written done and exited since rc was read
	(( alive )) || rc=$(cat "$id/done" 2>/dev/null)
	line=$(grep -a '^== ' "$id/out" 2>/dev/null | tail -1 | tr '\\t' ' ')
	cur=${{line:0:100}}
	at=${{line##*(}}
	printf 'progress\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$id" "${{at%)}}" \\
		"$(stat -c %Y "$id/done" 2>/dev/null)" \\
		"$(grep -acE '^PASS [^ ]+ \\([0-9]+s\\)' "$id/out" 2>/dev/null)" \\
		"$(grep -acE '^SKIP [^ ]+ \\([0-9]+s\\)' "$id/out" 2>/dev/null)" \\
		"$(grep -aoE '^FAIL [^ ]+ \\([0-9]+s\\)' "$id/out" 2>/dev/null |
			tail -200 | cut -d' ' -f2- | tr '\\n' ',')"
	{stopped}printf '{fmt}' "$id" "${{rc#rc=}}" \\
		"$alive" "$(cat "$id/started" 2>/dev/null)" "$cur" \\
		"$(tr '\\n' ' ' < "$id/boots" 2>/dev/null)"{ack}
done
"""


BOOT_ID = "/proc/sys/kernel/random/boot_id"
TIMEWARP_RUN_SUFFIX = "-timewarp"


def is_timewarp_run_id(run_id: str) -> bool:
    return run_id.endswith(TIMEWARP_RUN_SUFFIX)


def _int(text: str) -> int | None:
    try:
        return int(text.strip())
    except ValueError:
        return None


def parse_probe(text: str) -> tuple[int | None, int | None, list[dict]]:
    now = uptime = None
    runs: list[dict] = []
    power: list[tuple[int, str, str]] = []
    progress: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        f = line.split("\t")
        if f[0] == "node" and len(f) >= 3:
            now, uptime = _int(f[1]), _int(f[2])
        elif f[0] == "power" and len(f) >= 3:
            when = _int(f[1])
            if when is not None:
                how = f[3].strip() if len(f) > 3 else ""
                power.append((when, f[2].strip(), how))
        elif f[0] == "progress" and len(f) >= 7:
            progress[f[1]] = {
                "test_started": _int(f[2]),
                "ended": _int(f[3]),
                "passed": _int(f[4]) or 0,
                "skipped": _int(f[5]) or 0,
                "failed": [x.strip() for x in f[6].split(",") if x.strip()],
            }
        elif f[0] == "run" and len(f) >= 6:
            runs.append(
                {
                    "id": f[1],
                    "rc": f[2].strip(),
                    "alive": f[3].strip() == "1",
                    "started": _int(f[4]),
                    "current": f[5].strip(),
                    "boots": dict(
                        w.split("=", 1)
                        for w in (f[6] if len(f) > 6 else "").split()
                        if "=" in w
                    ),
                    "clock_stopped": len(f) > 7 and f[7].strip() == "1",
                }
            )
    for run in runs:
        started = run["started"]
        during = [
            (n, how)
            for when, n, how in power
            if started is not None and when >= started
        ]
        run["progress"] = progress.get(run["id"], {})
        run["powered"] = {n for n, _ in during}
        run["crashed_off"] = {n for n, how in during if how == "crash"}
    return now, uptime, runs


def probe_boot_id(text: str) -> str | None:
    """The probed node's boot_id, from probe_script's output."""
    for line in text.splitlines():
        f = line.split("\t")
        if f[0] == "node" and len(f) >= 4 and f[3].strip():
            return f[3].strip()
    return None


@dataclass
class RunStatus:
    run_id: str
    state: str
    rc: int | None = None
    age: int | None = None
    current: str = ""
    rebooted: list[str] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)
    clock_stopped: bool = False
    # Nodes that a POWER_DOWN crashed, the host power service being out
    # of reach.
    crashed_off: list[str] = field(default_factory=list)
    # How long the run has gone on, or went on until it was done, and
    # the subtest it is in, by the guest's clock.
    took: int | None = None
    test_took: int | None = None
    # When the guest printed `current`.
    test_started: int | None = None
    # Nodes the run itself powered off, for a hard failover.
    powered: list[str] = field(default_factory=list)
    passed: int = 0
    skipped: int = 0
    # Each as "56x (12s)".
    failed: list[str] = field(default_factory=list)

    def label(self) -> str:
        if self.state == "done":
            return f"done rc={self.rc if self.rc is not None else '?'}"
        return self.state

    def counts(self) -> str:
        """The subtests that ended, in words, or ""."""
        n = (
            (self.passed, "passed"),
            (len(self.failed), "failed"),
            (self.skipped, "skipped"),
        )
        return ", ".join(f"{k} {what}" for k, what in n if k)

    def warnings(self) -> list[str]:
        out = []
        for n in self.rebooted:
            out.append(
                f"{n} rebooted after the run started, so it crashed: "
                f"`ltvm vm crash-collect {n}` collects its vmcore"
            )
        for n in self.unreachable:
            out.append(f"{n} does not answer (stopped, hung or rebooting)")
        for n in self.crashed_off:
            out.append(
                f"{n} was crashed, not powered off, for FAILURE_MODE=HARD: "
                f"it could not reach the host power service (`ltvm cluster "
                f"deploy` sets it up)"
            )
        return out


def classify(
    run: dict,
    now: int | None,
    uptimes: dict[str, int | None],
    boot_ids: dict[str, str | None] | None = None,
    report_done: bool = False,
) -> RunStatus:
    """running / done / died for one probed run.

    A node whose boot_id differs from the one the run recorded at its
    start rebooted while the run was going.  A suite reboots a VM only
    through ltvm-power, which logs it, so any other reboot is a crash.
    Not reported for a finished run, which a later restart does not
    concern, unless *report_done* (the queue, which asks as soon as the
    run ends, so a reboot then fell inside it).

    A run from before boot_ids were recorded falls back to comparing
    each node's uptime with the run's age.  That age is the guest's own
    clock, which a time sync can step after boot, and it reported nodes
    booted just before the run as crashed.
    """
    started = run.get("started")
    age = now - started if now is not None and started is not None else None
    if run["rc"]:
        state, rc = "done", _int(run["rc"])
    elif run["alive"]:
        state, rc = "running", None
    else:
        state, rc = "died", None
    rebooted: list[str] = []
    recorded = run.get("boots") or {}
    going = state != "done" or report_done
    if going and recorded:
        now_ids = boot_ids or {}
        rebooted = [
            n for n, b in recorded.items() if now_ids.get(n) and now_ids[n] != b
        ]
    elif going and age is not None:
        rebooted = [n for n, u in uptimes.items() if u is not None and u < age]
    powered = run.get("powered") or set()
    rebooted = [n for n in rebooted if n not in powered]
    progress = run.get("progress") or {}
    took = age if state == "running" else None
    if state == "done" and started is not None and progress.get("ended"):
        took = max(0, progress["ended"] - started)
    test_started = progress.get("test_started")
    return RunStatus(
        run_id=run["id"],
        state=state,
        rc=rc,
        age=age,
        current=run.get("current", ""),
        rebooted=rebooted,
        unreachable=[n for n, u in uptimes.items() if u is None],
        clock_stopped=run.get("clock_stopped", False),
        crashed_off=sorted(run.get("crashed_off") or ()),
        took=took,
        test_took=(
            max(0, now - test_started)
            if state == "running"
            and now is not None
            and test_started is not None
            else None
        ),
        test_started=test_started,
        powered=sorted(powered),
        passed=progress.get("passed", 0),
        skipped=progress.get("skipped", 0),
        failed=progress.get("failed", []),
    )


def _uptime_and_boot(node: str) -> tuple[int | None, str | None]:
    try:
        r = _ssh(node, f"cut -d. -f1 /proc/uptime; cat {BOOT_ID}", timeout=30)
    except Unreachable:
        return None, None
    if r.returncode != 0:
        return None, None
    lines = (r.stdout or "").split()
    up = _int(lines[0]) if lines else None
    return up, (lines[1] if len(lines) > 1 else None)


def boot_ids(nodes: list[str], before: str = "") -> dict[str, str]:
    """Each node's boot_id, leaving out any that does not answer.

    *before* runs first on each node in the same ssh (timeouts_command,
    real_nids_command);
    RuntimeError if it exits SHORT_TIMEOUTS_RC there."""
    out = {}
    for n in nodes:
        try:
            r = _ssh(
                n,
                f"{before}\ncat {BOOT_ID}" if before else f"cat {BOOT_ID}",
                timeout=30,
            )
        except Unreachable:
            continue
        if r.returncode == SHORT_TIMEOUTS_RC:
            raise RuntimeError(
                f"{n}: cannot write the run's options in /etc/modprobe.d: "
                f"{(r.stderr or '').strip()}"
            )
        if r.returncode == 125 and before:
            raise RuntimeError(f"{n}: {(r.stderr or '').strip()}")
        b = (r.stdout or "").strip()
        if r.returncode == 0 and b:
            out[n] = b
    return out


def _guest_names(nodes: list[str]) -> dict[str, str]:
    """The node each guest hostname belongs to.  A cluster fork's nodes
    keep the names of the template's, and the guests log those."""
    out = {}
    for n in nodes:
        with contextlib.suppress(OSError, ValueError, VMNotFound):
            out[VMInfo.load(n).fork_hostname or n] = n
    return out


def query(
    t: SuiteTarget,
    run_id: str | None = None,
    report_done: bool = False,
    timewarp: bool = False,
) -> list[RunStatus]:
    """The state of one run, or of every run, on the target.
    *report_done* checks a finished run's nodes for a reboot too."""
    r = _ssh(
        t.exec_node,
        probe_script(run_id, timewarp=timewarp),
        timeout=60,
    )
    if r.returncode != 0:
        raise Unreachable(
            f"{t.exec_node}: probe failed (rc={r.returncode}): "
            f"{r.stderr.strip()}"
        )
    now, up, runs = parse_probe(r.stdout)
    uptimes: dict[str, int | None] = {t.exec_node: up}
    ids: dict[str, str | None] = {t.exec_node: probe_boot_id(r.stdout)}
    if report_done or any(not run["rc"] for run in runs):
        for n in t.nodes:
            if n != t.exec_node:
                uptimes[n], ids[n] = _uptime_and_boot(n)
    if any(run["powered"] for run in runs):
        names = _guest_names(t.nodes)
        for run in runs:
            for key in ("powered", "crashed_off"):
                run[key] = {names.get(n, n) for n in run[key]}
    return [classify(run, now, uptimes, ids, report_done) for run in runs]


# -- results.yml --------------------------------------------------------


_SUITE_LINE = re.compile(r"^ {8}(name|status|duration|submission):\s?(.*)")
_SUB_NAME = re.compile(r"^ {12}name:\s?(\S+)")
_SUB_FIELD = re.compile(r"^ {12}(status|duration|return_code|error):\s?(.*)")


# What parse_results needs before the rows of an inner suite's own file.
_INNER_HEAD = "        name: inner\n"


def _clean(value: str) -> str:
    return value.strip().strip("'")


def parse_results(text: str) -> list[dict[str, Any]]:
    """The suites in one auster results.yml, each with its subtests.

    Read line by line rather than with a YAML parser: a suite killed
    mid-run leaves a file that is not valid YAML, and what it did record
    is the part worth reading.  A suite that runs another (sanity-compr's
    test_sanity) writes the inner subtests between the outer test's name
    and its status; a status arriving for a subtest that already has one
    belongs to the outer test still waiting for it.  An inner subtest
    gets "within", the outer one's name.
    """
    suites: list[dict[str, Any]] = []
    suite: dict[str, Any] | None = None
    cur: dict[str, Any] | None = None
    waiting: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = _SUB_NAME.match(line)
        if m and suite is not None:
            if cur is not None and "status" not in cur:
                waiting.append(cur)
            cur = {"name": m.group(1)}
            if waiting:
                cur["within"] = waiting[-1]["name"]
            suite["subtests"].append(cur)
            continue
        m = _SUB_FIELD.match(line)
        if m and cur is not None:
            key, value = m.group(1), _clean(m.group(2))
            if key == "status" and "status" in cur and waiting:
                cur = waiting.pop()
            cur[key] = value
            continue
        m = _SUITE_LINE.match(line)
        if m:
            key, value = m.group(1), _clean(m.group(2))
            if key == "name":
                suite = {"name": value, "subtests": []}
                suites.append(suite)
                cur, waiting = None, []
            elif suite is not None:
                suite[key] = value
    return suites


def read_results(path: Path) -> list[dict[str, Any]]:
    """parse_results of the results.yml at *path*.

    test-framework's run_nested_suite (LU-21643) keeps an inner suite's
    subtests out of results.yml, in SUITE.TEST.INNER.yml beside it: rows
    with no suite around them.  They are put after the outer subtest's
    row, with "within", so a caller sees both forms alike.  A repeated
    outer subtest (ONLY_REPEAT) appends to one file, so its first row
    gets them all.
    """
    suites = parse_results(path.read_text(errors="replace"))
    for s in suites:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for t in s["subtests"]:
            rows.append(t)
            if "within" in t or t["name"] in seen:
                continue
            seen.add(t["name"])
            stem = glob.escape(f"{s['name']}.{t['name']}.")
            for inner in sorted(path.parent.glob(f"{stem}*.yml")):
                text = inner.read_text(errors="replace")
                for block in parse_results(_INNER_HEAD + text):
                    rows += [
                        {**r, "within": t["name"]} for r in block["subtests"]
                    ]
        s["subtests"] = rows
    return suites


def _results_files(root: Path) -> list[Path]:
    return sorted(root.rglob("results.yml"))


_STAGE_PREFIX = ".ltvm-collect-"
_STAGE_MARKER = ".ltvm-stage"
RESULT_CLOCK_MARKER = ".ltvm-timewarp"


def is_stage(path: Path) -> bool:
    """A collection stage that an interrupted transfer left behind."""
    return (
        path.name.startswith(_STAGE_PREFIX) and (path / _STAGE_MARKER).is_file()
    )


def inside_stage(root: Path) -> bool:
    path = Path(os.path.abspath(root))
    return any(is_stage(p) for p in (path, *path.parents))


def prune_stages(directory: str, dirs: list[str]) -> None:
    dirs[:] = [d for d in dirs if not is_stage(Path(directory) / d)]


def _discover_results(root: Path) -> tuple[list[Path], bool]:
    files: list[Path] = []
    warped = False
    for directory, dirs, names in os.walk(root):
        prune_stages(directory, dirs)
        if "results.yml" in names:
            files.append(Path(directory) / "results.yml")
        warped |= "timewarp-requested" in names or "timewarp.json" in names
    return sorted(files), warped


def _clock_present(root: Path) -> bool:
    return (root / "timewarp-requested").exists() or (
        root / "timewarp.json"
    ).exists()


def clock_stats(root: Path, run_id: str | None = None) -> dict[str, Any]:
    counters = (
        "jumps",
        "skipped_ns",
        "longest_ns",
        "vetoes",
        "nudges",
        "wall_ahead_ns",
    )
    try:
        marker = (root / "timewarp-requested").read_text().strip()
        stats = json.loads((root / "timewarp.json").read_text())
        if (
            marker
            and (run_id is None or marker == run_id)
            and isinstance(stats, dict)
            and stats.get("run_id") == marker
            and stats.get("enabled") is True
            and type(stats.get("overflow")) is bool
            and all(
                type(stats.get(k)) is int and stats[k] >= 0 for k in counters
            )
        ):
            return stats
    except (OSError, ValueError):
        pass
    return {"incomplete": True}


def guard_tripped(stats: dict[str, Any]) -> str | None:
    """What the timewarp guard did, when it returned the run to
    ordinary time; None when it did not."""
    guard = stats.get("guard")
    if not isinstance(guard, dict) or not isinstance(
        guard.get("tripped"), dict
    ):
        return None
    tripped = guard["tripped"]
    return (
        f"timewarp stopped in {tripped.get('phase')}: it skipped "
        f"{tripped.get('skipped_ns', 0) / 1e9:.0f}s of guest time without "
        f"test-framework progress (budget {guard.get('budget_ns', 0) / 1e9:.0f}s)"
        "; the rest ran on ordinary time"
    )


def summarize(root: Path, *, timewarp: bool | None = None) -> dict[str, Any]:
    """Counts by status, the failures, and the subtests that never got
    a status (the suite stopped during them), from every results.yml
    under *root*.

    The framework's setup and cleanup rows are counted apart, under
    "framework", so a run of nothing but skips does not show passes;
    a failed setup is still a failure.  A run that saved what it was
    asked for (suite_require.REQUESTED_FILE) gets "requested": each
    requested subtest's result; None otherwise."""
    counts: dict[str, int] = {}
    framework: dict[str, int] = {}
    failures: list[dict[str, Any]] = []
    unfinished: list[dict[str, Any]] = []
    suites: list[dict[str, Any]] = []
    parsed: list[dict[str, Any]] = []
    if timewarp is None:
        timewarp = _clock_present(root)
    if timewarp:
        files = [] if inside_stage(root) else _discover_results(root)[0]
    else:
        files = _results_files(root)
    for path in files:
        for s in read_results(path):
            parsed.append(s)
            suites.append(
                {
                    "name": s["name"],
                    "status": s.get("status"),
                    "duration": s.get("duration"),
                }
            )
            for t in s["subtests"]:
                st = t.get("status")
                row = {"suite": s["name"], **t}
                if not st:
                    unfinished.append(row)
                    continue
                into = (
                    framework
                    if suite_require.is_framework(t["name"])
                    else counts
                )
                into[st] = into.get(st, 0) + 1
                if st not in ("PASS", "SKIP"):
                    failures.append(row)
    requested = suite_require.load(root)
    summary: dict[str, Any] = {
        "counts": counts,
        "framework": framework,
        "suites": suites,
        "failures": failures,
        "unfinished": unfinished,
        "requested": (
            suite_require.judge(requested, parsed) if requested else None
        ),
        "results_files": [str(p) for p in files],
        "random_order": random_order.report(root),
    }
    if timewarp:
        summary["timewarp"] = clock_stats(root)
    return summary


# -- collect ------------------------------------------------------------


DEBUG_LOG_GLOB = "*.debug_log.*"


def rsync_argv(
    t: SuiteTarget, run_id: str, dest: Path, debug_logs: bool = False
) -> list[str]:
    ip, ssh = rsync_transport(t.exec_node)
    exclude = [] if debug_logs else ["--exclude", DEBUG_LOG_GLOB]
    return [
        "rsync",
        "-a",
        *exclude,
        "-e",
        ssh,
        f"root@{ip}:{run_dir(run_id)}/",
        f"{dest}/",
    ]


def count_debug_logs(t: SuiteTarget, run_id: str) -> tuple[int, int] | None:
    """(files, bytes) of the run's Lustre debug logs, or None."""
    cmd = (
        f"find {run_dir(run_id)} -type f -name '{DEBUG_LOG_GLOB}' "
        "-printf '%s\\n'"
    )
    try:
        r = _ssh(t.exec_node, cmd, timeout=60)
    except Unreachable:
        return None
    if r.returncode != 0:
        return None
    sizes = [int(x) for x in r.stdout.split() if x.isdigit()]
    return len(sizes), sum(sizes)


def _publish_results(src: Path, dest: Path) -> None:
    for path in src.iterdir():
        if path.name == _STAGE_MARKER:
            continue
        target = dest / path.name
        if (
            path.is_dir()
            and not path.is_symlink()
            and target.is_dir()
            and not target.is_symlink()
        ):
            _publish_results(path, target)
        else:
            path.replace(target)


def _check_collection(src: Path, dest: Path, run_id: str) -> None:
    incoming = _clock_present(src)
    existing = [p for p in dest.iterdir() if p != src]
    incoming_marker = src / "timewarp-requested"
    if (
        not incoming_marker.is_file()
        or incoming_marker.read_text().strip() != run_id
    ):
        die(f"Collected timewarp results belong to another run, not {run_id}.")
    owner = dest / "ltvm-run-id"
    if owner.is_file():
        if owner.read_text().strip() != run_id:
            die(
                f"{dest} contains results from another run. Use a fresh results directory."
            )
    elif (
        _discover_results(dest)[0]
        and not (dest / "timewarp-requested").is_file()
    ):
        die(f"{dest} contains ordinary results. Use a fresh results directory.")
    if _clock_present(dest):
        marker = dest / "timewarp-requested"
        if (
            not incoming
            or not marker.is_file()
            or marker.read_text().strip() != run_id
        ):
            die(
                f"{dest} contains timewarp results. Use a fresh results directory."
            )
        if any(
            not (src / p.relative_to(dest)).is_file()
            for p in _discover_results(dest)[0]
        ):
            die(
                f"{dest} contains results missing from this run. Use a fresh results directory."
            )
        if clock_stats(src, run_id).get("incomplete") and not clock_stats(
            dest, run_id
        ).get("incomplete"):
            die(
                f"Incomplete timewarp results for {run_id}. Use a fresh results directory."
            )
    elif incoming and owner.is_file() and any(p != owner for p in existing):
        die(f"{dest} contains ordinary results. Use a fresh results directory.")
    if owner.is_file() and any(
        not (src / p.relative_to(dest)).is_file()
        for p in _discover_results(dest)[0]
    ):
        die(
            f"{dest} contains results missing from this run. Use a fresh results directory."
        )
    if incoming and clock_stats(src, run_id).get("incomplete"):
        (src / "timewarp.json").write_text('{"incomplete": true}\n')


class TerminalChanged(Exception):
    """The run changed between its terminal probe and collection."""


class CollectionRejected(SystemExit):
    """An ordinary collection found timewarp results at its destination."""


def _rsync(
    t: SuiteTarget,
    run_id: str,
    dest: Path,
    debug_logs: bool,
    timeout: float | None,
) -> None:
    _run_rsync(rsync_argv(t, run_id, dest, debug_logs), t.exec_node, timeout)


def _run_rsync(argv: list[str], node: str, timeout: float | None) -> None:
    # An I/O timeout only: a stalled guest fails the copy, a long one does not.
    argv.insert(1, "--timeout=300")
    try:
        r = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            start_new_session=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        die("rsync is not installed on this host")
    # 24: files vanished while copying, which a running suite does.
    if r.returncode not in (0, 24):
        die(f"rsync from {node} failed (rc={r.returncode}): {r.stderr.strip()}")


def rsync_transport(node: str) -> tuple[str, str]:
    ip, opts = ssh_endpoint(VMInfo.load(node).ssh_host)
    return ip, shlex.join([*sshpass_argv(), "ssh", *opts, *_SSH_EXTRA])


def census_rsync_argv(node: str, run_id: str, dest: Path) -> list[str]:
    ip, ssh = rsync_transport(node)
    return [
        "rsync",
        "-a",
        "-e",
        ssh,
        f"root@{ip}:{wait_census.run_dir(run_id)}/",
        f"{dest}/waits/{node}/",
    ]


def collect_census(
    t: SuiteTarget,
    run_id: str,
    dest: Path,
    final: bool = True,
    timeout: float | None = None,
) -> None:
    """Copy each node's wait census into dest/waits/<node>/; when the
    run is over (*final*), stop its samplers first."""
    for node in t.nodes:
        if final:
            try:
                _ssh(node, wait_census.stop_command(run_id), timeout=30)
            except Unreachable:
                continue
        (dest / "waits" / node).mkdir(parents=True, exist_ok=True)
        _run_rsync(census_rsync_argv(node, run_id, dest), node, timeout)


def collect(
    t: SuiteTarget,
    run_id: str,
    dest: Path,
    debug_logs: bool = False,
    timeout: float | None = None,
    terminal: RunStatus | None = None,
    timewarp: bool = False,
    final: bool = True,
    count: bool = True,
) -> tuple[int, int] | None:
    """Copy the run back; returns the debug logs left behind, if any
    were and they could be counted (*count*: one more ssh, for callers
    that report them).  rsync gives up after 5 minutes without I/O,
    and with *timeout* after that long (subprocess.TimeoutExpired).
    A run with the wait census brings each node's back too; *final*
    (the run is over) stops its samplers."""
    dest.mkdir(parents=True, exist_ok=True)
    if not timewarp:
        if (dest / "timewarp-requested").is_file():
            print(
                f"error: {dest} contains timewarp results. "
                "Use a fresh results directory.",
                file=sys.stderr,
            )
            raise CollectionRejected(EXIT_ERROR)
        _rsync(t, run_id, dest, debug_logs, timeout)
        if wait_census.enabled(dest):
            collect_census(t, run_id, dest, final, timeout)
        if debug_logs or not count:
            return None
        skipped = count_debug_logs(t, run_id)
        return skipped if skipped and skipped[0] else None
    with tempfile.TemporaryDirectory(prefix=_STAGE_PREFIX, dir=dest) as tmp:
        src = Path(tmp)
        (src / _STAGE_MARKER).touch()
        _rsync(t, run_id, src, debug_logs, timeout)
        if terminal is not None:
            done = src / "done"
            if (
                not done.is_file()
                or done.read_text().strip() != f"rc={terminal.rc}"
                or (
                    terminal.clock_stopped
                    and not (src / "clock-stopped").is_file()
                )
            ):
                raise TerminalChanged(run_id)
        for path in _discover_results(src)[0]:
            (path.parent / RESULT_CLOCK_MARKER).write_text(run_id + "\n")
        _check_collection(src, dest, run_id)
        _publish_results(src, dest)
        (dest / "ltvm-run-id").write_text(run_id + "\n")
    if debug_logs or not count:
        return None
    skipped = count_debug_logs(t, run_id)
    return skipped if skipped and skipped[0] else None


def _cwd_root() -> Path | None:
    try:
        return Path.cwd() / "ltvm-suite"
    except OSError:
        return None  # the working directory is gone


def results_root() -> Path:
    """Where collected runs go by default: ./ltvm-suite under the working
    directory, keyed below it by target and run id."""
    root = _cwd_root()
    if root is None:
        die("the working directory is gone; cd elsewhere or give --results-dir")
    return root


def state_root() -> Path:
    """ltvm's state directory, where collects put runs for a while."""
    base = os.environ.get("XDG_STATE_HOME") or str(
        Path.home() / ".local" / "state"
    )
    return Path(base) / "ltvm" / "suite"


def default_dest(target: str, run_id: str) -> Path:
    return results_root() / target / run_id


def results_dest(explicit: str | None, target: str, run_id: str) -> Path:
    """The --results-dir given, made absolute, else default_dest()."""
    if explicit:
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    return default_dest(target, run_id)


def collected_dir(target: str, run_id: str) -> Path | None:
    """Where this run's results were collected to, if anywhere ltvm
    knows to look: the working directory, then the state directory."""
    for root in (_cwd_root(), state_root()):
        if root is not None and (root / target / run_id).is_dir():
            return root / target / run_id
    return None


def check_dest(
    dest: Path,
    run_id: str | None = None,
    timewarp: bool = False,
    *,
    check_marker: bool = True,
) -> None:
    """Fail now, not after the suite, when *dest* cannot be written."""
    d = dest
    while not d.exists():
        d = d.parent
    if not d.is_dir():
        die(f"results dir {dest}: {d} is not a directory")
    if not os.access(d, os.W_OK | os.X_OK):
        die(f"results dir {dest}: {d} is not writable")
    if d != dest:
        return
    if not timewarp:
        if check_marker and (dest / "timewarp-requested").is_file():
            die(
                f"{dest} contains timewarp results. Use a fresh results directory."
            )
        return
    if run_id is None:
        return
    owner = dest / "ltvm-run-id"
    if owner.is_file() and owner.read_text().strip() != run_id:
        die(
            f"{dest} contains results from another run. Use a fresh results directory."
        )
    if _discover_results(dest)[0] and not _clock_present(dest):
        die(f"{dest} contains ordinary results. Use a fresh results directory.")
    if _clock_present(dest):
        marker = dest / "timewarp-requested"
        if not marker.is_file() or marker.read_text().strip() != run_id:
            die(
                f"{dest} contains results from another run. Use a fresh results directory."
            )


def _note(msg: str, use_json: bool) -> None:
    """A progress line: stdout, or stderr when stdout carries JSON."""
    print(msg, file=sys.stderr if use_json else sys.stdout, flush=True)


def print_summary(
    status: RunStatus,
    summary: dict[str, Any],
    dest: Path,
    skipped: tuple[int, int] | None = None,
) -> None:
    print(f"{status.run_id}: {status.label()}, results in {dest}")
    for w in status.warnings():
        print(f"  warning: {w}")
    clock = summary.get("timewarp")
    if clock is not None:
        if "skipped_ns" in clock:
            print(
                f"  timewarp skipped {clock['skipped_ns'] / 1e9:.3f}s "
                f"in {clock['jumps']} jumps"
            )
            if clock.get("overflow"):
                print(
                    "  warning: clock stopped skipping after an I/O tracking allocation failed"
                )
            if tripped := guard_tripped(clock):
                print(f"  warning: {tripped}")
        else:
            print("  timewarp statistics incomplete")
    c = summary["counts"]
    other = sum(n for s, n in c.items() if s not in ("PASS", "SKIP"))
    print(f"  {c.get('PASS', 0)} pass, {other} fail, {c.get('SKIP', 0)} skip")
    rec = run_record.load(dest)
    lustre = run_record.describe_lustre(rec) if rec else None
    if lustre:
        print(f"  {lustre}")
    for f in summary["failures"]:
        print(
            f"  {f['status']} {f['suite']} {f['name']} "
            f"({f.get('duration', '?')}s): {f.get('error', '')}"
        )
    for u in summary["unfinished"]:
        print(f"  unfinished {u['suite']} {u['name']}")
    req = summary.get("requested")
    if req:
        c = req["counts"]
        total = sum(c.values())
        print(
            f"  requested: {c['passed']} of {total} passed ({req['selection']})"
        )
        if req["not_passed"]:
            print(
                f"  warning: {total - c['passed']} requested subtest(s) "
                "did not pass:"
            )
        for t in req["not_passed"]:
            print(f"    {suite_require.describe(t)}")
    order = summary.get("random_order")
    if order:
        warn = "" if order["matches"] else "warning: "
        print(f"  {warn}{random_order.describe(order)}")
        if order.get("replay"):
            print(f"  replay this order: {order['replay']}")
    if not summary["results_files"]:
        print(
            "  no results.yml: the suite never started a subtest; "
            f"see {dest}/out and {dest}/cleanup.log"
        )
    if skipped:
        print(
            f"  {skipped[0]} debug log(s) ({skipped[1] / 2**20:.0f} MiB) "
            "not copied; --debug-logs copies them"
        )


def failed(status: RunStatus, summary: dict[str, Any]) -> bool:
    return (
        status.state != "done"
        or status.rc != 0
        or bool(summary["failures"])
        or bool(summary["unfinished"])
    )


# -- commands -----------------------------------------------------------


def nodes_down(nodes: list[str], *, confirmed: bool = False) -> list[str]:
    """A host that does not answer cannot confirm a guest is gone."""
    from . import remote_host

    down = []
    for name in nodes:
        try:
            vm = VMInfo.load(name)
            if remote_host.host_of(vm):
                gone = (
                    remote_host.node_gone(vm)
                    if confirmed
                    else not remote_host.node_up(vm)
                )
            else:
                gone = not is_running(vm)
        except VMNotFound:
            gone = True
        if gone:
            down.append(name)
    return down


def _require_up(t: SuiteTarget, nodes: list[str]) -> None:
    down = nodes_down(nodes)
    if not down:
        return
    if t.kind == "cluster":
        die(
            f"cluster '{t.name}' has nodes not running: {', '.join(down)}\n"
            f"  start them with: ltvm cluster start {t.name}",
            EXIT_UNREACHABLE,
        )
    die(f"VM '{t.name}' not running", EXIT_UNREACHABLE)


def require_free(
    t: SuiteTarget, suite: str, env: list[str], timewarp: bool = False
) -> None:
    """Exit unless *suite* may start on a machine that the caller did not
    make: no other session's claim is on it, its nodes are up, and no
    suite runs there (which a --timewarp run looks for itself)."""
    vm_claim.require_all(t.nodes, "run a suite on")
    _require_up(t, t.nodes)
    if not timewarp:
        try:
            busy = [s for s in query(t) if s.state == "running"]
        except Unreachable as e:
            die(str(e), EXIT_UNREACHABLE)
        if busy:
            die(
                f"{busy[0].run_id} is still running on {t.exec_node}; two "
                "suites on one filesystem break each other\n"
                f"  ltvm suite status {t.name} {busy[0].run_id}"
            )
    if note := mdt_skip_note(t, suite, env):
        print(f"note: {note}", file=sys.stderr, flush=True)


def _emit(data: dict[str, Any]) -> None:
    print(json.dumps(data, indent=2))


_CHECK_CLOCK = """\
if [[ -e /run/ltvm-timewarp.json || -e /run/ltvm-timewarp.active ]]; then
    echo 'Timewarp active or unrecovered.' >&2
    echo 'Wait for the suite to exit, then use --timewarp to recover or recreate the VM.' >&2
    exit 125
fi
"""


def active_run_check() -> str:
    return f"""\
for other in {SUITE_ROOT}/*/pid; do
    [[ -f $other ]] || continue
    read -r other_pid < "$other" || continue
    [[ $other_pid =~ ^[0-9]+$ ]] || continue
    if grep -aqF "${{other%/pid}}/run.sh" "/proc/$other_pid/cmdline" 2>/dev/null; then
        echo 'another suite is running on this VM' >&2
        exit 125
    fi
done
"""


def _ensure_layout(
    t: SuiteTarget, exec_vm: VMInfo, os_family: str, libdir: str
) -> None:
    """Make cfg/local.sh describe the target's disks before the run.

    Only deploy writes them, so a VM booted from a fetched image would
    otherwise format the framework's defaults -- one ~120 MB MDT, two
    OSTs, 100k inodes -- and fail the larger tests with ENOSPC.  A VM
    gets its disk block here, as `ltvm llmount` does; a cluster's block
    names every node's role, which only `cluster deploy` writes.
    """
    if t.kind == "vm":
        from .deploy import configure_test_disks

        try:
            configure_test_disks(
                exec_vm.ssh_host,
                exec_vm.mdt_disks,
                exec_vm.ost_disks,
                disk_size_bytes=exec_vm.disk_size,
                before=_CHECK_CLOCK,
                os_family=os_family,
                pi_vm=exec_vm if exec_vm.ost_pi else None,
            )
        except RuntimeError as e:
            die(str(e))
        return
    from .vm_cluster import CLUSTER_BLOCK_BEGIN

    cfg = f"{libdir}/tests/cfg/local.sh"
    r = _ssh(
        t.exec_node,
        f"grep -qF {shlex.quote(CLUSTER_BLOCK_BEGIN)} {cfg}",
        timeout=30,
    )
    if r.returncode == 255:
        die(
            f"{t.exec_node} is unreachable: {r.stderr.strip()}",
            EXIT_UNREACHABLE,
        )
    if r.returncode != 0:
        die(
            f"{t.exec_node}'s {cfg} has no cluster block, so the suite "
            "would format one node's defaults\n"
            f"  ltvm cluster deploy {t.name} --build <tree>   (or "
            "--image-lustre to run the images' Lustre)"
        )


_Start = Callable[[SuiteTarget, str, str, RunOptions], None]


def _timewarp_locked(fn: _Start) -> _Start:
    """*fn* under the VM's deploy lock when it starts a timewarp run."""

    @functools.wraps(fn)
    def locked(
        t: SuiteTarget, run_id: str, suite: str, options: RunOptions
    ) -> None:
        lock = (
            vm_claim.deploy_lock(t.exec_node, required=True)
            if options.timewarp
            else contextlib.nullcontext()
        )
        with lock:
            fn(t, run_id, suite, options)

    return locked


@_timewarp_locked
def start(t: SuiteTarget, run_id: str, suite: str, options: RunOptions) -> None:
    """Write run.sh for *suite* and start it detached on the target.

    Raises Unreachable when the node does not answer and RuntimeError
    when the launch fails; a bad layout still dies, as for `suite run`.
    """
    from .vm_commands import _os_family_for_vm

    if options.timewarp and (t.kind != "vm" or t.nodes != [t.exec_node]):
        raise RuntimeError("--timewarp requires a single VM, not a cluster")
    if options.census and options.timewarp:
        raise RuntimeError("--wait-census cannot be used with --timewarp")
    exec_vm = VMInfo.load(t.exec_node)
    vms = {t.exec_node: exec_vm}
    if t.kind == "cluster":
        vms.update((n, VMInfo.load(n)) for n in t.nodes if n != t.exec_node)
    check_pi = any(vm.ost_pi for vm in vms.values())
    if check_pi:
        from . import nvme_pi

        if problem := nvme_pi.suite_problem(suite):
            raise RuntimeError(problem)
        if options.timewarp:
            raise RuntimeError("--timewarp cannot be used on NVMe PI shapes")
        if any(e == "FSTYPE=zfs" for e in options.env):
            raise RuntimeError("NVMe PI shapes require ldiskfs")
    if options.timewarp:
        from .timewarp import check_guest, payload

        check_guest(exec_vm)
    os_family = _os_family_for_vm(exec_vm, "libdir")
    libdir = lustre_libdir(os_family)
    boots = {}
    if options.timewarp:
        boots = boot_ids(
            t.nodes,
            before=active_run_check() + run_console.note_command(run_id),
        )
    layout = ""
    # A fork inherits the layout its template mounted.
    if options.timewarp and options.fork_mount is None:
        from .deploy import test_disks_script

        layout = test_disks_script(
            exec_vm.mdt_disks, exec_vm.ost_disks, exec_vm.disk_size, os_family
        )
    elif not options.timewarp and options.fork_mount is None:
        _ensure_layout(t, exec_vm, os_family, libdir)
    if t.kind == "cluster":
        from .cluster_failover import require_no_moved_facets

        require_no_moved_facets(ClusterInfo.load(t.name), "start a suite")
        power_api.refresh([t.name])
    trim_targets = not any(vm.disk_prealloc for vm in vms.values())
    if t.kind == "cluster":
        options = replace(
            options, env=cluster_race_env(suite, options.env, options.only)
        )
        if (
            trim_targets
            and not options.mount_only
            and suite_trim.enabled(suite, options.only)
        ):
            for node, vm in vms.items():
                if node == t.exec_node:
                    continue
                family = _os_family_for_vm(vm, "libdir")
                tests = shlex.quote(f"{lustre_libdir(family)}/tests")
                hook = "\n".join(suite_trim.install_lines())
                r = _ssh(
                    node, f"{_CHECK_CLOCK}\ncd {tests} &&\n{hook}", timeout=30
                )
                if r.returncode:
                    raise RuntimeError(
                        f"could not install trim hook on {node}: {r.stderr.strip()}"
                    )
    if options.short_timeouts:
        options = replace(options, env=short_timeouts_env(options.env))
    script = run_script(
        run_id,
        libdir,
        suite,
        options,
        layout=layout,
        check_pi=check_pi,
        trim_targets=trim_targets,
    )
    if options.census:
        start_census(t, run_id, libdir)
    if t.kind == "cluster" and not (
        options.reuse or options.fork_mount is not None or options.fresh_mount
    ):
        # run.sh takes the mount down, but reaches only its own node's
        # clients before the servers go.
        from .deploy import unmount_clients

        unmount_clients(t.nodes)
    if options.timewarp:
        script = payload(exec_vm, script)
    else:
        boots = boot_ids(
            t.nodes,
            before=(_CHECK_CLOCK if t.kind == "cluster" else "")
            + timeouts_command(options.short_timeouts)
            + "\n"
            + real_nids_command(options.real_nids)
            + "\n"
            + run_console.note_command(run_id),
        )
    r = _ssh(
        t.exec_node,
        launch_command(run_id, boots, timewarp=options.timewarp),
        stdin=script,
        timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"could not start {run_id} on {t.exec_node}: {r.stderr.strip()}"
        )


def start_census(t: SuiteTarget, run_id: str, libdir: str) -> None:
    """Install the wait census on every node and start its samplers."""
    text = wait_census.script_text()
    for node in t.nodes:
        role = "exec" if node == t.exec_node else "node"
        r = _ssh(
            node,
            wait_census.setup_command(run_id, libdir, role),
            stdin=text,
            timeout=60,
        )
        if r.returncode != 0:
            raise RuntimeError(
                f"could not set up the wait census on {node}: "
                f"{r.stderr.strip()}"
            )


_SCRIPT_MARK = "@@ltvm-script"
_SCRIPT_PATH = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._+-]*(\.d/[A-Za-z0-9][A-Za-z0-9._+-]*\.ltsh)?$"
)


def scripts_command(libdir: str, suite: str) -> str:
    """Print the suite's script and its .ltsh files, each after a
    `_SCRIPT_MARK path` line."""
    q = shlex.quote(suite)
    return "\n".join(
        [
            f"cd {libdir}/tests || exit 1",
            f"for f in {q}.sh {q} {q}.d/*.ltsh; do",
            "\t[[ -f $f ]] || continue",
            f"\tprintf '\\n{_SCRIPT_MARK} %s\\n' \"$f\"",
            '\tcat -- "$f"',
            "done",
            "exit 0",
        ]
    )


def parse_scripts(text: str, tests_dir: Path) -> int:
    """Write the files scripts_command printed under *tests_dir*;
    returns how many."""
    files: dict[str, list[str]] = {}
    cur: list[str] | None = None
    for line in text.splitlines():
        if line.startswith(_SCRIPT_MARK + " "):
            name = line[len(_SCRIPT_MARK) + 1 :]
            cur = (
                files.setdefault(name, []) if _SCRIPT_PATH.match(name) else None
            )
            continue
        if cur is not None:
            cur.append(line)
    for name, lines in files.items():
        path = tests_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
    return len(files)


def deployed_subtests(
    t: SuiteTarget,
    suite: str,
    headers: dict[str, ltsh_header.Header] | None = None,
    boundaries: set[str] | None = None,
) -> list[str] | None:
    """The suite's subtests in run order, read from the test scripts
    deployed on the target (suite_plan.list_subtests), or None when they
    cannot be read or listed."""
    import tempfile

    from . import suite_plan
    from .vm_commands import _os_family_for_vm

    libdir = lustre_libdir(
        _os_family_for_vm(VMInfo.load(t.exec_node), "libdir")
    )
    with tempfile.TemporaryDirectory(prefix="ltvm-scripts-") as d:
        tree = Path(d)
        tests_dir = tree / "lustre" / "tests"
        tests_dir.mkdir(parents=True)
        name: str | None = suite
        seen: set[str] = set()
        # A suite that runs another's script lists that one's subtests.
        while name and name not in seen and len(seen) < 3:
            seen.add(name)
            try:
                r = _ssh(t.exec_node, scripts_command(libdir, name))
            except Unreachable:
                return None
            if r.returncode != 0:
                return None
            parse_scripts(r.stdout, tests_dir)
            if headers is not None and not headers:
                headers.update(ltsh_header.read(tree, name)[0])
            if boundaries is not None:
                path = suite_plan.suite_script(tree, name)
                if path:
                    boundaries.update(
                        ltsh_header.script_boundaries(
                            path.read_text(errors="replace")
                        )
                    )
            name = suite_plan.wrapped_suite(tree, name)
        return suite_plan.list_subtests(tree, suite)


# A line in a suite script that skips when there are too few MDTs:
# `[ $MDSCOUNT -lt 2 ] && skip "needs >= 2 MDTs"`.
_MDT_SKIP = r"MDSCOUNT.*skip(_env)? +.needs"


def mdt_skip_note(t: SuiteTarget, suite: str, env: list[str]) -> str | None:
    """A note for a run on a single VM with one MDT, whose suite has
    subtests that skip without more; None otherwise, or when the
    scripts cannot be read."""
    from .vm_commands import _os_family_for_vm

    if t.kind != "vm" or any(e.startswith("MDSCOUNT=") for e in env):
        return None
    try:
        vm = VMInfo.load(t.exec_node)
    except VMNotFound:
        return None
    if vm.mdt_disks >= 2:
        return None
    libdir = lustre_libdir(_os_family_for_vm(vm, "libdir"))
    q = shlex.quote(suite)
    try:
        r = _ssh(
            t.exec_node,
            f"cd {libdir}/tests || exit 1\n"
            f"set -- {q}.d/*.ltsh\n"
            "if [[ -f $1 ]]; then\n"
            + scripts_command(libdir, suite)
            + "\nelse\n"
            f"grep -cE {shlex.quote(_MDT_SKIP)} {q}.sh\n"
            "fi",
            timeout=20,
        )
    except (Unreachable, OSError):
        return None
    n = _int(r.stdout.strip())
    if r.stdout.lstrip().startswith(_SCRIPT_MARK):
        import tempfile

        from .ltsh_checks import OPS, require_value
        from .suite_mdts import script_needs

        with tempfile.TemporaryDirectory(prefix="ltvm-mdts-") as d:
            tree = Path(d)
            tests = tree / "lustre" / "tests"
            tests.mkdir(parents=True)
            parse_scripts(r.stdout, tests)
            headers, _ = ltsh_header.read(tree, suite)
            script = tests / f"{suite}.sh"
            n = sum(
                need > vm.mdt_disks
                for need in script_needs(
                    script.read_text(errors="replace")
                    if script.is_file()
                    else ""
                ).values()
            )
            for header in headers.values():
                if header.errors or not (
                    value := header.values.get("requires.mdtcount")
                ):
                    continue
                try:
                    bound = require_value("mdtcount", value)
                except ValueError:
                    continue
                assert isinstance(bound, tuple)
                op, count = bound
                n += not OPS[op](vm.mdt_disks, count)
    if not n:
        return None
    return (
        f"{t.name} has {vm.mdt_disks} MDT{'' if vm.mdt_disks == 1 else 's'}"
        f": about {n} of {suite}'s subtests skip without more.  `ltvm suite "
        "queue` makes its VMs with 2 MDTs, and 4 for the subtests that "
        "need them; a VM of your own wants `ltvm create --mdt-disks 2` "
        "(or 4)."
    )


def progress_command(run_id: str) -> str:
    """Shell printing the iterations a running batch has recorded and
    how many of them failed, framework steps left out."""
    d = run_dir(run_id)
    pad = " " * 12
    prog = (
        f'/^{pad}name:/ {{ n = $2; sub(/^test_/, "", n) }}\n'
        f"/^{pad}status:/ {{\n"
        '\ts = $2; gsub(/\'/, "", s)\n'
        '\tif (n == "setup" || n == "cleanup" || s == "SKIP") next\n'
        "\ti++\n"
        '\tif (s != "PASS") b++\n'
        "}\n"
        "END { print i + 0, b + 0 }"
    )
    return (
        f"f=$(ls {d}/logs/*/*/results.yml 2>/dev/null | head -1); "
        '[[ -n $f ]] || { echo "0 0"; exit 0; }; '
        f'awk {shlex.quote(prog)} "$f"'
    )


def _live_run(run_id: str) -> str:
    script = shlex.quote(f"/{run_id}/run.sh")
    return (
        f'[[ -n $pid ]] && grep -aqF {script} "/proc/$pid/cmdline" 2>/dev/null'
    )


def kill_command(run_id: str) -> str:
    """Shell that stops a batch's run.sh and everything in its session,
    and leaves a done file.  It signals only a live run.sh of this run,
    and nothing once the run wrote its own done."""
    d = run_dir(run_id)
    return (
        f"[[ -s {d}/done ]] && exit 0; "
        f"pid=$(cat {d}/pid 2>/dev/null); sid=; "
        f"{_live_run(run_id)} && "
        'sid=$(ps -o sid= -p "$pid" | tr -d " "); '
        'if [[ -n $sid ]]; then pkill -TERM -s "$sid"; sleep 3; '
        'pkill -KILL -s "$sid"; fi; '
        f"[[ -s {d}/done ]] || echo rc=stopped > {d}/done; exit 0"
    )


def stop_run(t: SuiteTarget, run_id: str) -> bool:
    return _ssh(t.exec_node, kill_command(run_id), timeout=60).returncode == 0


def iteration_counts(t: SuiteTarget, run_id: str) -> tuple[int, int]:
    r = _ssh(t.exec_node, progress_command(run_id), timeout=30)
    total, failed = (int(x) for x in r.stdout.split()[:2])
    return total, failed


def wait_command(run_id: str, seconds: int, *, progress: bool = False) -> str:
    """Shell that returns when the run ends, or after *seconds*.

    It looks every 2 seconds, in the guest, so the caller learns of the
    end at once without an ssh per look.
    """
    d = run_dir(run_id)
    if progress:
        return (
            f"pid=$(cat {d}/pid 2>/dev/null)\n"
            "[[ -n $pid ]] || exit 0\n"
            f'timeout {int(seconds)} tail --pid="$pid" -n +1 -f {d}/out | '
            # Whole lines: the time is at the end.
            "awk '/^(== [^ ]+ test [^ ]+:|=== [^ ]+: start cleanup)/ "
            "{ print; fflush() }'"
        )
    return "\n".join(
        [
            f"pid=$(cat {d}/pid 2>/dev/null)",
            f"end=$((SECONDS + {int(seconds)}))",
            "while ((SECONDS < end)); do",
            f"\t[[ -s {d}/done ]] && exit 0",
            f"\t{_live_run(run_id)} || exit 0",
            "\tsleep 2",
            "done",
        ]
    )


def wait_for(
    t: SuiteTarget, run_id: str, seconds: int, *, progress: bool = False
) -> str:
    """Block until the run ends or *seconds* pass.  Raises Unreachable
    when the node stops answering, with any progress already received."""
    cmd = wait_command(run_id, seconds, progress=progress)
    r = _ssh(t.exec_node, cmd, timeout=seconds + 60)
    if r.returncode != 0:
        raise Unreachable(
            f"{t.exec_node}: wait failed (rc={r.returncode}): {r.stderr.strip()}",
            stdout=r.stdout,
        )
    return r.stdout


def _pause(t: SuiteTarget, run_id: str, seconds: int) -> None:
    try:
        wait_for(t, run_id, seconds)
    except Unreachable:
        time.sleep(seconds)


def run_shape(t: SuiteTarget, dest: Path) -> dict[str, Any] | None:
    """The shape (suite_shape) that the collected run in *dest* had, None
    on a cluster, which may be given by the name of the node that the run
    was on: nothing says what `ltvm cluster create` gave it."""

    def text(name: str) -> str:
        try:
            return (dest / name).read_text()
        except OSError:
            return ""

    if t.kind != "vm" or len(text("boots").split()) > 1:
        return None
    return {"kind": "single", "slow": int(bool(_SLOW.search(text("run.sh"))))}


def learn(
    dest: Path,
    shape: dict[str, Any] | None,
    cfg: dict[str, Any] | None = None,
    *,
    skip: set[str] | None = None,
    timewarp: bool | None = None,
) -> int:
    """Add the durations in a collected run to the timing store.

    They go under the *shape* the run had, in a queue of *cfg*
    (suite_shape.timings_key); with None, for a shape that is not known,
    nothing is added.  Subtests in *skip*
    (siblings the run excluded, recorded as 0 s skips) are left out.
    Returns the subtests recorded; a store that cannot be written is
    warned about, not fatal.
    """
    from .suite_plan import TimingStore
    from .suite_shape import timings_key

    if shape is None or short_timeouts_run(dest) or real_nids_run(dest):
        return 0
    if timewarp is None:
        timewarp = (dest / "timewarp-requested").is_file()
    if timewarp:
        # Keep the timing store on the default profile.
        return 0
    files = _results_files(dest)
    try:
        fstype = (dest / "fstype").read_text().strip()
    except OSError:
        fstype = ""
    suites = [s for path in files for s in read_results(path)]
    if skip:
        suites = [
            {
                **s,
                "subtests": [
                    t
                    for t in s["subtests"]
                    if t["name"].removeprefix("test_") not in skip
                ],
            }
            for s in suites
        ]
    if not suites:
        return 0
    try:
        return TimingStore().record(
            timings_key(shape, cfg or {}, fstype), suites
        )
    except (OSError, ValueError) as e:
        print(f"warning: timing store not updated: {e}", file=sys.stderr)
        return 0


def cmd_suite_run(args: argparse.Namespace) -> int:
    if not getattr(args, "timewarp", False):
        return _run_suite(args)
    # An external timeout sends TERM. Stop the clock as on Ctrl-C.
    old_term = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return _run_suite(args)
    finally:
        signal.signal(signal.SIGTERM, old_term)


def _run_suite(args: argparse.Namespace) -> int:
    check_name("suite", args.suite)
    if args.timeout is not None and not args.wait:
        die("--timeout only applies with --wait")
    results_dir = getattr(args, "results_dir", None)
    if results_dir and not args.wait:
        die(
            "--results-dir only applies with --wait; without it, give "
            "it to `ltvm suite collect`"
        )
    if getattr(args, "debug_logs", False) and not args.wait:
        die(
            "--debug-logs only applies with --wait; without it, give "
            "it to `ltvm suite collect`"
        )
    if getattr(args, "full_results", False) and not args.wait:
        die(
            "--full-results only applies with --wait; without it, give "
            "it to `ltvm suite collect`"
        )
    hang_minutes = getattr(args, "hang_minutes", None)
    if hang_minutes is not None and not args.wait:
        die("--hang-minutes only applies with --wait")
    # None is the default: "pass" for a run with an explicit selection.
    asked = getattr(args, "require", None)
    if asked not in (None, "none") and not args.wait:
        die("--require only applies with --wait")
    chosen = {
        "only": " ".join(args.only) if args.only else None,
        "except_": " ".join(getattr(args, "except_", None) or []) or None,
        "start_at": getattr(args, "start_at", None),
        "stop_at": getattr(args, "stop_at", None),
    }
    env = list(args.env or [])
    env_assignments(env)
    env, from_env = split_selection(env)
    for key, value in from_env.items():
        var = key.rstrip("_").upper()
        flag = "--" + key.rstrip("_").replace("_", "-")
        if chosen[key]:
            die(f"{flag} and --env {var}= both given")
        _note(
            f"--env {var}= passed to auster as {flag}: auster clears "
            f"{var} before each suite",
            getattr(args, "json", False),
        )
        chosen[key] = value
    sel = suite_require.selection(
        args.suite,
        chosen["only"],
        chosen["except_"],
        chosen["start_at"],
        chosen["stop_at"],
        env,
    )
    if asked not in (None, "none") and sel is None:
        die(
            f"--require needs subtests to require: --only, or ONLY= or "
            f"{args.suite.replace('-', '_')}_ONLY= in --env"
        )
    require = (asked or suite_require.DEFAULT_MODE) if sel else None

    t = resolve_target(args.target)
    timewarp = getattr(args, "timewarp", False)
    budget = getattr(args, "timewarp_budget", None)
    if budget is not None and not timewarp:
        die("--timewarp-budget needs --timewarp")
    if timewarp and t.kind != "vm":
        die("--timewarp requires a single VM, not a cluster")
    census = getattr(args, "wait_census", False)
    if census and timewarp:
        die("--wait-census cannot be used with --timewarp")
    require_free(t, args.suite, env, timewarp)
    run_id = time.strftime(f"{args.suite}-%Y%m%d-%H%M%S")
    if timewarp:
        run_id += TIMEWARP_RUN_SUFFIX
    dest = results_dest(results_dir, t.name, run_id)
    if args.wait:
        if timewarp:
            check_dest(dest, run_id, timewarp)
        else:
            check_dest(dest, run_id, check_marker=False)
    seed = random_order.from_args(args)
    # auster also accepts patterns and uses 0 as the default start.
    bounds = {
        key: bound
        for key in ("start_at", "stop_at")
        if (bound := chosen[key])
        and bound != "0"
        and ltsh_header.SUBTEST.fullmatch(bound)
        and not suite_require.suite_vars(env, args.suite, key.upper())
    }
    headers: dict[str, ltsh_header.Header] = {}
    boundaries: set[str] = set()
    listed = (
        deployed_subtests(t, args.suite, headers, boundaries)
        if seed is not None
        else deployed_subtests(t, args.suite)
        if sel or bounds
        else None
    )
    if listed:
        for key, bound in bounds.items():
            if bound not in listed:
                flag = key.replace("_", "-")
                die(f"--{flag} {bound} does not name a subtest in {args.suite}")
    requested = requested_subtests(t, args.suite, sel, listed) if sel else None
    order_rec = None
    if seed is not None:
        names = requested["tests"] if requested else listed
        planned = None
        if names is not None:
            selected = set(names)
            if not listed:
                planned = random_order.order(seed, args.suite, names)
            else:
                planned = [
                    n
                    for n in random_order.header_order(
                        seed, args.suite, listed, headers, boundaries
                    )
                    if n in selected
                ]
        order_rec = random_order.record(
            seed,
            args.suite,
            planned,
            random_order.replay_command(
                sys.argv[1:], seed, drop=("--results-dir", "--dest")
            ),
        )
        # stderr: without --wait, stdout carries only the run id.
        print(
            f"random order, seed {seed}; replay it with: {order_rec['replay']}",
            file=sys.stderr,
            flush=True,
        )
        if names is None:
            _warn(
                f"cannot list {args.suite}'s subtests; the run is ordered "
                "but its order cannot be checked"
            )
    marks = run_console.mark(t.nodes)
    try:
        start(
            t,
            run_id,
            args.suite,
            RunOptions(
                only=chosen["only"],
                except_=chosen["except_"],
                start_at=chosen["start_at"],
                stop_at=chosen["stop_at"],
                env=env,
                reformat=not args.no_reformat,
                slow=args.slow,
                short_timeouts=getattr(args, "short_timeouts", False),
                real_nids=getattr(args, "real_nids", False),
                timewarp=timewarp,
                timewarp_budget=budget,
                random_seed=seed,
                random_record=order_rec,
                census=census,
            ),
        )
    except Unreachable as e:
        die(str(e), EXIT_UNREACHABLE)
    except RuntimeError as e:
        die(str(e))
    except KeyboardInterrupt:
        if timewarp:
            stop_clock(t.exec_node, run_id)
        raise
    if requested:
        save_requested(t, run_id, requested)

    if not args.wait:
        if args.json:
            _emit(
                {
                    "run_id": run_id,
                    "target": t.name,
                    "node": t.exec_node,
                    "dir": run_dir(run_id),
                    "results_dir": str(dest),
                    **(
                        {"random_order": order_rec}
                        if order_rec is not None
                        else {}
                    ),
                }
            )
        else:
            print(run_id)
            print(
                f"started on {t.exec_node}:{run_dir(run_id)}; "
                f"`ltvm suite status {t.name} {run_id}`, then "
                f"`ltvm suite collect {t.name} {run_id}"
                f"{' --timewarp' if timewarp else ''}`, which puts "
                f"the results in {dest}",
                file=sys.stderr,
            )
        return EXIT_OK
    if not args.json:
        print(f"{run_id} started on {t.exec_node}", flush=True)
    _note(f"results will be collected to {dest}", args.json)
    try:
        return _wait_and_collect(
            t,
            run_id,
            args.timeout,
            args.json,
            dest,
            getattr(args, "debug_logs", False),
            requested=requested,
            require=require,
            timewarp=timewarp,
            marks=marks,
            full=getattr(args, "full_results", False),
            watch=suite_watch.Watch(
                t.nodes,
                args.suite,
                env=args.env or (),
                marks=marks,
                minutes=hang_minutes,
            ),
        )
    except KeyboardInterrupt:
        if timewarp:
            stop_clock(t.exec_node, run_id)
        raise


def stop_clock(node: str, run_id: str) -> bool:
    """Wait for final counters without cancelling the detached suite."""
    try:
        path = shlex.quote(run_dir(run_id))
        # If cancellation beat launch, mkdir in launch_command must fail.
        result = _ssh(
            node,
            f"mkdir -p {path} && cd {path} && touch clock-stop || exit 1\n"
            "[[ -e started || -e run.sh ]] || exit 0\n"
            "for ((i=0; i<100; i++)); do\n"
            "    [[ -e clock-stopped ]] && exit 0\n"
            "    sleep 0.1\n"
            "done\n"
            "echo 'no clock stop acknowledgement' >&2; exit 1",
            timeout=15,
        )
        if result.returncode:
            raise RuntimeError(result.stderr)
        return True
    except (OSError, RuntimeError, VMNotFound) as e:
        print(
            f"warning: could not stop timewarp on {node}: {e}",
            file=sys.stderr,
        )
        return False


def _warn(msg: str) -> None:
    """A warning on stderr, which keeps stdout for the run id or JSON."""
    print(f"warning: {msg}", file=sys.stderr, flush=True)


def requested_subtests(
    t: SuiteTarget, suite: str, sel: dict[str, str], listed: list[str] | None
) -> dict[str, Any]:
    """Resolve an explicit selection against the deployed scripts, and
    say at once what names no subtest."""
    requested = suite_require.resolve(suite, sel, listed)
    if listed is None:
        _warn(
            f"cannot list {suite}'s subtests on {t.exec_node}; "
            "requested subtests are matched to results by name",
        )
    if requested["unknown"]:
        _warn(
            f"{suite} has no subtest "
            f"{' '.join(requested['unknown'])}: reported as missing",
        )
    return requested


def save_requested(
    t: SuiteTarget, run_id: str, requested: dict[str, Any]
) -> None:
    """Keep the selection in the run, so a later `suite collect` judges
    it too; a run that cannot keep it still runs."""
    try:
        r = _ssh(
            t.exec_node,
            f"cat > {run_dir(run_id)}/{suite_require.REQUESTED_FILE}",
            stdin=json.dumps(requested, indent=1) + "\n",
        )
        ok = r.returncode == 0
    except Unreachable:
        ok = False
    if not ok:
        _warn(
            f"could not save the requested subtests in "
            f"{run_dir(run_id)}; only `run --wait` will report them",
        )


def _wait_and_collect(
    t: SuiteTarget,
    run_id: str,
    timeout: int | None,
    use_json: bool,
    dest: Path,
    debug_logs: bool = False,
    *,
    requested: dict[str, Any] | None = None,
    require: str | None = None,
    timewarp: bool = False,
    marks: dict[str, dict[str, Any]] | None = None,
    full: bool = False,
    watch: suite_watch.Watch | None = None,
) -> int:
    start = time.monotonic()
    lost_since: float | None = None
    silent: dict[str, float] = {}
    shown = ""
    warned: set[str] = set()
    watch = watch or suite_watch.Watch(t.nodes, "", marks=marks)

    def cut_short(status: RunStatus, state: str, why: str, code: int) -> int:
        return _cut_short(
            t,
            replace(status, state=state),
            why,
            code,
            dest,
            use_json,
            debug_logs,
            requested=requested,
            timewarp=timewarp,
            marks=marks,
        )

    while True:
        now = time.monotonic()
        try:
            found = (
                query(t, run_id, timewarp=True)
                if timewarp
                else query(t, run_id)
            )
        except Unreachable as e:
            lost_since = lost_since or now
            if now - lost_since > LOST_SECONDS:
                finish_results(
                    t,
                    RunStatus(run_id, "lost"),
                    dest,
                    full,
                    marks,
                    ["the node stopped answering"],
                )
                print(
                    f"error: {e}; gave up after {LOST_SECONDS}s.  The run "
                    f"may still finish: ltvm suite status {t.name} {run_id}",
                    file=sys.stderr,
                )
                return EXIT_UNREACHABLE
        else:
            lost_since = None
            if not found:
                die(f"{run_id} has gone from {t.exec_node}")
            status = found[0]
            hung = watch.look(status.current, status.test_started)
            if not use_json:
                at = time.strftime("%H:%M:%S")
                for f in status.failed:
                    if f not in warned:
                        warned.add(f)
                        print(f"{at} FAIL {f}", flush=True)
                if status.current and status.current != shown:
                    shown = status.current
                    print(f"{at} {shown}", flush=True)
                for w in status.warnings() + watch.new_reports:
                    if w not in warned:
                        warned.add(w)
                        print(f"warning: {w}", file=sys.stderr, flush=True)
            if status.state != "running":
                break
            if crashed := sorted({*status.rebooted, *watch.panicked}):
                # Of a cluster, whose run is on another node and goes on.
                why = f"{', '.join(crashed)} crashed under the run"
                status = replace(status, rebooted=crashed)
                return cut_short(status, "crash", why, EXIT_ERROR)
            if hung:
                return cut_short(status, "timeout", hung, EXIT_HUNG)
            silent = {
                n: silent.get(n, now)
                for n in status.unreachable
                if n not in status.powered
            }
            if gone := [n for n in silent if now - silent[n] > LOST_SECONDS]:
                why = f"{', '.join(gone)} has not answered for {LOST_SECONDS}s"
                return cut_short(status, "lost", why, EXIT_UNREACHABLE)
        if timeout is not None and now - start > timeout:
            if full:
                # It goes on, but nobody may come back for its end.
                _collect_so_far(t, run_id, dest, debug_logs, timewarp)
                finish_results(
                    t,
                    RunStatus(run_id, "timeout"),
                    dest,
                    full,
                    marks,
                    [f"still running after {timeout}s"],
                )
            print(
                f"error: {run_id} still running after {timeout}s; it was "
                f"left running: ltvm suite status {t.name} {run_id}",
                file=sys.stderr,
            )
            return EXIT_TIMEOUT
        if timewarp:
            # An open SSH connection holds the guest clock.
            time.sleep(10)
        else:
            _pause(t, run_id, POLL_SECONDS)

    if timewarp:
        skipped = collect(t, run_id, dest, debug_logs, timewarp=True)
    else:
        skipped = collect(t, run_id, dest, debug_logs)
    run_record.write(t, run_id, dest)
    if requested:
        suite_require.save(dest, requested)
    if not timewarp:
        learn(dest, run_shape(t, dest), timewarp=False)
    summary = summarize(dest, timewarp=timewarp)
    unmet = (
        suite_require.unmet(summary["requested"], require) if require else []
    )
    finish_results(
        t, status, dest, full, marks, fail_reasons(status, summary, unmet)
    )
    if use_json:
        data = _collect_json(t, status, summary, dest, skipped, timewarp)
        if require and summary["requested"]:
            data["require"] = require
            data["unmet"] = unmet
        _emit(data)
    else:
        print_summary(status, summary, dest, skipped)
        if unmet:
            print(
                f"  --require {require}: {len(unmet)} requested subtest(s) "
                f"not met; exit {EXIT_UNMET}"
            )
    if failed(status, summary):
        return EXIT_ERROR
    return EXIT_UNMET if unmet else EXIT_OK


def _collect_so_far(
    t: SuiteTarget, run_id: str, dest: Path, debug_logs: bool, timewarp: bool
) -> tuple[int, int] | None:
    """Collect a run that goes on; a warning says why when that fails."""
    try:
        skipped = collect(
            t, run_id, dest, debug_logs, timewarp=timewarp, final=False
        )
        run_record.write(t, run_id, dest)
        return skipped
    except (
        SystemExit,
        OSError,
        Unreachable,
        subprocess.SubprocessError,
    ) as e:
        _warn(f"{run_id}'s results were not copied: {e}")
        return None


def _cut_short(
    t: SuiteTarget,
    status: RunStatus,
    why: str,
    code: int,
    dest: Path,
    use_json: bool,
    debug_logs: bool,
    *,
    requested: dict[str, Any] | None,
    timewarp: bool,
    marks: dict[str, dict[str, Any]] | None,
) -> int:
    """End the wait for a run that goes on but will come to nothing: keep
    what every node can still tell, --full-results or not, report, and
    leave the run and its nodes as they are."""
    print(
        f"error: {status.run_id}: {why}; saving every node's stacks and logs",
        file=sys.stderr,
        flush=True,
    )
    skipped = _collect_so_far(t, status.run_id, dest, debug_logs, timewarp)
    if requested:
        suite_require.save(dest, requested)
    finish_results(t, status, dest, True, marks, [why])
    summary = summarize(dest, timewarp=timewarp)
    if use_json:
        data = _collect_json(t, status, summary, dest, skipped, timewarp)
        _emit({**data, "cut_short": why})
    else:
        print_summary(status, summary, dest, skipped)
    kind = "cluster " if t.kind == "cluster" else ""
    print(
        f"The run was left as it is, for a look at {t.name}: "
        f"`ltvm suite status {t.name} {status.run_id}`.  To use it again, "
        f"`ltvm {kind}stop {t.name}` and `ltvm {kind}start {t.name}`.",
        file=sys.stderr,
    )
    return code


def fail_reasons(
    status: RunStatus,
    summary: dict[str, Any],
    unmet: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Why `suite run --wait` exits non-zero; empty when it does not."""
    out = []
    if status.state != "done":
        out.append(f"the run {status.label()}")
    elif status.rc != 0:
        out.append(f"exit status {status.rc}")
    if summary["failures"]:
        out.append("a subtest failed")
    if summary["unfinished"]:
        out.append("a subtest did not finish")
    if unmet and not out:
        out.append("a requested subtest did not pass")
    return out


def finish_results(
    t: SuiteTarget,
    status: RunStatus,
    dest: Path,
    full: bool,
    marks: dict[str, dict[str, Any]] | None = None,
    why: list[str] | None = None,
) -> None:
    """The last steps for a run's results directory: what --full-results
    (*full*) adds when the run failed, every node's console, and
    results.json over it all.  *why* are the fail_reasons()."""
    from . import failure_capture, suite_results

    stuck = status.state != "done"
    if full and (stuck or why):
        failure_capture.capture(
            t, status.run_id, dest, stuck=stuck, rebooted=status.rebooted
        )
    run_console.save(t.nodes, dest, status.run_id, marks)
    suite_results.note_status(
        dest,
        run_id=status.run_id,
        target=t.name,
        state=status.state,
        rc=status.rc,
        rebooted=list(status.rebooted),
        ended=None if status.state == "running" else int(time.time()),
        fail_reasons=why or [],
    )
    suite_results.write(dest)


def _collect_json(
    t: SuiteTarget,
    status: RunStatus,
    summary: dict[str, Any],
    dest: Path,
    skipped: tuple[int, int] | None = None,
    timewarp: bool = False,
) -> dict[str, Any]:
    rec = run_record.load(dest) or {}
    return {
        "target": t.name,
        "node": t.exec_node,
        "dest": str(dest),
        "status": status_json(status, timewarp),
        "debug_logs_skipped": skipped[0] if skipped else 0,
        "lustre_from": rec.get("lustre_from"),
        **summary,
    }


def status_json(status: RunStatus, timewarp: bool = False) -> dict[str, Any]:
    data = asdict(status)
    if not timewarp:
        data.pop("clock_stopped")
    return data


def cmd_suite_status(args: argparse.Namespace) -> int:
    if args.run_id:
        check_name("run id", args.run_id)
    t = resolve_target(args.target)
    _require_up(t, [t.exec_node])
    try:
        found = (
            query(t, args.run_id, timewarp=True)
            if args.run_id and is_timewarp_run_id(args.run_id)
            else query(t, args.run_id)
        )
    except Unreachable as e:
        die(str(e), EXIT_UNREACHABLE)
    if args.run_id and not found:
        die(f"no run {args.run_id} on {t.exec_node}", EXIT_NOT_FOUND)
    collected = {s.run_id: collected_dir(t.name, s.run_id) for s in found}
    root = _cwd_root()
    if args.json:
        _emit(
            {
                "target": t.name,
                "node": t.exec_node,
                "results_root": str(root / t.name) if root else None,
                "runs": [
                    {
                        **status_json(
                            s,
                            is_timewarp_run_id(s.run_id)
                            if args.run_id
                            else False,
                        ),
                        "results_dir": (
                            str(collected[s.run_id])
                            if collected[s.run_id]
                            else None
                        ),
                    }
                    for s in found
                ],
            }
        )
        return EXIT_OK
    if not found:
        print(f"no suite runs on {t.exec_node}")
    for s in found:
        # How long it ran, where the guest says; since it started, else.
        took = s.took if s.took is not None else s.age
        ran = f"{took // 60}m" if took is not None else "?"
        line = f"{s.run_id:<36} {s.label():<10} {ran:>6}"
        if counts := s.counts():
            line += f"  {counts}"
        print(line)
        if s.state == "running" and s.current:
            print(
                f"  {s.current}"
                + (f" (for {s.test_took}s)" if s.test_took is not None else "")
            )
        if s.failed:
            more = f" and {len(s.failed) - 10} more" if s.failed[10:] else ""
            print(f"  failed: {', '.join(s.failed[:10])}{more}")
        for w in s.warnings():
            print(f"  warning: {w}")
        if collected[s.run_id]:
            print(f"  collected to {collected[s.run_id]}")
    return EXIT_OK


def cmd_suite_collect(args: argparse.Namespace) -> int:
    check_name("run id", args.run_id)
    t = resolve_target(args.target)
    _require_up(t, [t.exec_node])
    timewarp = getattr(args, "timewarp", False) or is_timewarp_run_id(
        args.run_id
    )
    try:
        found = (
            query(t, args.run_id, timewarp=True)
            if timewarp
            else query(t, args.run_id)
        )
    except Unreachable as e:
        die(str(e), EXIT_UNREACHABLE)
    if not found:
        die(f"no run {args.run_id} on {t.exec_node}", EXIT_NOT_FOUND)
    status = found[0]
    dest = results_dest(args.results_dir, t.name, args.run_id)
    if timewarp:
        check_dest(dest, args.run_id, timewarp)
    else:
        check_dest(dest, args.run_id, check_marker=False)
    _note(f"collecting {args.run_id} to {dest}", args.json)
    if timewarp:
        skipped = collect(
            t,
            args.run_id,
            dest,
            getattr(args, "debug_logs", False),
            timewarp=True,
        )
    else:
        skipped = collect(
            t,
            args.run_id,
            dest,
            getattr(args, "debug_logs", False),
            final=status.state != "running",
        )
    if status.state != "running":
        run_record.write(t, args.run_id, dest)
        if not timewarp:
            learn(dest, run_shape(t, dest), timewarp=False)
    summary = summarize(dest, timewarp=timewarp)
    finish_results(
        t,
        status,
        dest,
        getattr(args, "full_results", False),
        why=[] if status.state == "running" else fail_reasons(status, summary),
    )
    if args.json:
        _emit(_collect_json(t, status, summary, dest, skipped, timewarp))
    else:
        print_summary(status, summary, dest, skipped)
        if status.state == "running":
            print("  (still running: these results are partial)")
    return EXIT_OK


def cmd_suite_queue(args: argparse.Namespace) -> int:
    from .queue_command import cmd_suite_queue as run

    return run(args)


def cmd_suite_upgrade(args: argparse.Namespace) -> int:
    from . import suite_upgrade

    return suite_upgrade.command(args)


def cmd_suite_flake(args: argparse.Namespace) -> int:
    from .suite_flake import cmd_suite_flake as flake

    return flake(args)


def cmd_suite_timings(args: argparse.Namespace) -> int:
    from .suite_timings import cmd_suite_timings as run

    return run(args)


def cmd_suite_dial(args: argparse.Namespace) -> int:
    from .suite_dial import cmd_suite_dial as run

    return run(args)


def cmd_suite_waits(args: argparse.Namespace) -> int:
    from .wait_report import cmd_suite_waits as run

    return run(args)
