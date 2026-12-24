"""Random subtest order: `suite run` and `suite queue` --random-order.

A suite script calls run_test once per subtest in file order, and ONLY
only filters, so the order cannot be asked of auster.  Running one
auster per subtest would give any order, but each invocation pays the
suite's own setup again: on a 4 vCPU single VM with Lustre left
mounted, 12 sanity subtests (0a to 6a) took 85 s and 93 s as 12
invocations against 13 s and 6 s as one, about 7 s more per subtest,
or well over an hour on a whole sanity.

So the order is changed inside the one suite process.  run.sh writes
HOOK (below) into the run directory and makes sure the deployed
cfg/local.sh ends with CONFIG_LINE, which sources the hook only when
the auster command line sets LTVM_RANDOM_HOOK; every other run reads
local.sh as before.  test-framework.sh's init_test_env sources the
config after defining run_test and complete_test, so the hook can wrap
them: run_test then only records each subtest (with ERROR_TYPE, which
run_test_must_fail sets), and complete_test, which every suite calls
once at its end, first takes the `.ltsh` subtests not yet run through
ltsh_run_before, then runs everything recorded through the original
run_test, sorted by key().  ONLY, EXCEPT, START_AT and STOP_AT keep
working: the original run_test still filters each one, and the spans
become exclusions from the script's list (testslist_filter) before any
subtest runs.  The user's Lustre tree is never changed.

The order is a sort by sha256 of "SEED:SUITE:NAME" (key), so it does
not depend on which other subtests run with it: the same seed puts any
two subtests of a suite in the same order in a whole run, a narrower
`--only`, a queue job or its retry.  ltvm computes the same order on
the host to plan, record and check it.  File subtests with
fsck or a non-mounted boundary keep their place.  Explicit suite calls
to ltsh_run_before replay each pending stretch as they happen.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import shlex
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .ltsh_header import Header

SEED_LIMIT = 10**9

# Variables on the auster command line of a random-order run.
ENV_SEED = "LTVM_RANDOM_SEED"
ENV_SUITE = "LTVM_RANDOM_SUITE"
ENV_HOOK = "LTVM_RANDOM_HOOK"
ENV_LOG = "LTVM_RANDOM_LOG"

HOOK_FILE = "random-order.sh"
# The subtests in the order the hook ran them, one per line.
ORDER_FILE = "random-order"
# What ltvm planned: seed, suite, the order it expects, the replay.
RECORD_FILE = "random-order.json"

CONFIG_MARK = "# ltvm random order"
CONFIG_LINE = f'[[ -z "${ENV_HOOK}" ]] || . "${ENV_HOOK}" {CONFIG_MARK}'

HOOK = r"""# ltvm --random-order: run the subtests in the order of
# sha256("$LTVM_RANDOM_SEED:$LTVM_RANDOM_SUITE:<subtest>").
if [[ -n "$LTVM_RANDOM_SEED" && "${TESTSUITE:-}" == "$LTVM_RANDOM_SUITE" &&
      -z "${LTVM_RO_HOOKED:-}" ]] &&
   declare -F run_test > /dev/null && declare -F complete_test > /dev/null
then
LTVM_RO_HOOKED=true
LTVM_RO_NAMES=()
LTVM_RO_MSGS=()
LTVM_RO_TYPES=()
eval "ltvm_ro_run_test () $(declare -f run_test | tail -n +2)"
eval "ltvm_ro_complete_test () $(declare -f complete_test | tail -n +2)"
if declare -F ltsh_run_before > /dev/null; then
	eval "ltvm_ro_ltsh_before () $(declare -f ltsh_run_before | tail -n +2)"
	ltsh_run_before() {
		ltvm_ro_ltsh_before "$@"
		ltvm_ro_replay
	}
fi
[[ -z "$LTVM_RANDOM_LOG" ]] || : > "$LTVM_RANDOM_LOG"

run_test() {
	if [[ -z "$LTSH_RUNNING" && ${#LTSH_QUEUE[@]} -gt 0 ]] &&
		declare -F ltvm_ro_ltsh_before > /dev/null; then
		ltvm_ro_ltsh_before "$1"
	fi
	LTVM_RO_NAMES+=("$1")
	LTVM_RO_MSGS+=("$2")
	LTVM_RO_TYPES+=("${ERROR_TYPE:-}")
	return 0
}

ltvm_ro_rows() {
	local i test group=0

	for ((i = 0; i < ${#LTVM_RO_NAMES[@]}; i++)); do
		test=${LTVM_RO_NAMES[i]}
		if (( ${#LTSH_QUEUE[@]} )) &&
			[[ -n "${LTSH_META[$test:file]}" &&
			( -n "${LTSH_META[$test:fsck]}" ||
				"${LTSH_META[$test:start]:-mounted}" != mounted ||
				"${LTSH_META[$test:end]:-mounted}" != mounted ) ]]; then
			group=$((group + 1))
			printf '%s %s %s\n' "$group" "$i" "$test"
			group=$((group + 1))
		else
			printf '%s %s %s\n' "$group" "$i" "$test"
		fi
	done
}

ltvm_ro_order() {
	ltvm_ro_rows | if command -v python3 > /dev/null; then
		python3 -c '
import hashlib, sys
seed, suite = sys.argv[1:3]
rows = [r.split(" ", 2) for r in sys.stdin.read().splitlines()]
def key(r):
    k = "%s:%s:%s" % (seed, suite, r[2])
    return (int(r[0]), hashlib.sha256(k.encode()).hexdigest(), int(r[1]))
print(" ".join(r[1] for r in sorted(rows, key=key)))
' "$LTVM_RANDOM_SEED" "$LTVM_RANDOM_SUITE"
	else
		while read -r group i name; do
			printf '%s %s %s\n' "$group" $(printf '%s' \
				"$LTVM_RANDOM_SEED:$LTVM_RANDOM_SUITE:$name" |
				sha256sum | cut -c1-64) $i
		done | LC_ALL=C sort -k1,1n -k2,2 -k3,3n | awk '{ print $3 }'
	fi
}

ltvm_ro_one() {
	local ERROR_TYPE=$3

	ltvm_ro_run_test "$1" "$2"
}

ltvm_ro_replay() {
	local ltvm_ro_i ltvm_ro_list

	(( ${#LTVM_RO_NAMES[@]} )) || return 0
	ltvm_ro_list=$(ltvm_ro_order)
	echo "ltvm random order, seed $LTVM_RANDOM_SEED:" \
		"${#LTVM_RO_NAMES[@]} subtests"
	[[ -z "$LTVM_RANDOM_LOG" ]] ||
		for ltvm_ro_i in $ltvm_ro_list; do
			echo ${LTVM_RO_NAMES[ltvm_ro_i]}
		done >> "$LTVM_RANDOM_LOG"
	local LTSH_RUNNING=true
	for ltvm_ro_i in $ltvm_ro_list; do
		ltvm_ro_one "${LTVM_RO_NAMES[ltvm_ro_i]}" \
			"${LTVM_RO_MSGS[ltvm_ro_i]}" \
			"${LTVM_RO_TYPES[ltvm_ro_i]}"
	done
	LTVM_RO_NAMES=()
	LTVM_RO_MSGS=()
	LTVM_RO_TYPES=()
}

# its argument is the seconds before it; the replay is part of them
complete_test() {
	local ltvm_ro_start=$SECONDS

	! declare -F ltvm_ro_ltsh_before > /dev/null || ltvm_ro_ltsh_before
	ltvm_ro_replay
	ltvm_ro_complete_test $((${1:-0} + SECONDS - ltvm_ro_start))
}
fi
"""


def new_seed() -> int:
    return secrets.randbelow(SEED_LIMIT)


def parse_seed(text: str) -> int:
    """argparse type for --random-seed."""
    import argparse

    try:
        value = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a seed: {text!r} (a whole number)"
        ) from None
    if not 0 <= value < SEED_LIMIT:
        raise argparse.ArgumentTypeError(
            f"seed {value} out of range (0 to {SEED_LIMIT - 1})"
        )
    return value


def from_args(args: Any) -> int | None:
    """The run's seed: --random-seed, a new one for --random-order, or
    None for file order."""
    seed = getattr(args, "random_seed", None)
    if seed is not None:
        return int(seed)
    return new_seed() if getattr(args, "random_order", False) else None


def key(seed: int, suite: str, name: str) -> str:
    return hashlib.sha256(f"{seed}:{suite}:{name}".encode()).hexdigest()


def order(seed: int, suite: str, names: Sequence[str]) -> list[str]:
    """*names* in the order the hook runs them; ties (a name given
    twice) keep their order."""
    rows = sorted(
        enumerate(names), key=lambda r: (key(seed, suite, r[1]), r[0])
    )
    return [n for _, n in rows]


def header_order(
    seed: int,
    suite: str,
    natural: Sequence[str],
    headers: Mapping[str, Header],
    boundaries: Collection[str] = (),
) -> list[str]:
    """Use the guest hook's shuffle within each independent span."""
    out: list[str] = []
    batch: list[str] = []
    for name in natural:
        hold = name in headers and headers[name].hold_order
        if name in boundaries or hold:
            out.extend(order(seed, suite, batch))
            batch.clear()
        if hold:
            out.append(name)
        else:
            batch.append(name)
    return out + order(seed, suite, batch)


def env(seed: int, suite: str, run_dir: str) -> list[str]:
    """The assignments for the auster command line."""
    return [
        f"{ENV_SEED}={seed}",
        f"{ENV_SUITE}={suite}",
        f"{ENV_HOOK}={run_dir}/{HOOK_FILE}",
        f"{ENV_LOG}={run_dir}/{ORDER_FILE}",
    ]


def run_lines(run_dir: str, record: dict[str, Any] | None = None) -> list[str]:
    """run.sh lines, in the tests directory, that write the hook (and
    *record*, as RECORD_FILE) and make cfg/local.sh source the hook when
    the hook variable is set."""
    lines = [
        f"cat > {run_dir}/{HOOK_FILE} <<'LTVM_RANDOM_ORDER'",
        HOOK.rstrip("\n"),
        "LTVM_RANDOM_ORDER",
    ]
    if record is not None:
        lines += [
            f"cat > {run_dir}/{RECORD_FILE} <<'LTVM_RANDOM_RECORD'",
            json.dumps(record, indent=1),
            "LTVM_RANDOM_RECORD",
        ]
    return lines + [
        f"grep -qF {shlex.quote(CONFIG_MARK)} cfg/local.sh ||"
        f" echo {shlex.quote(CONFIG_LINE)} >> cfg/local.sh",
    ]


def seed_of(env_: dict[str, str]) -> int | None:
    """The seed a run's auster command line carried, if any."""
    try:
        return int(env_[ENV_SEED])
    except (KeyError, ValueError):
        return None


def check(planned: Sequence[str], ran: Iterable[str]) -> dict[str, Any]:
    """Whether the subtests that ran started in the planned order.

    *ran* is the subtests seen starting, in order (repeats and names not
    planned are ignored): those of *planned* must appear in its order.
    Subtests that did not run (skipped by ONLY, the run ended) are not a
    difference."""
    want = set(planned)
    seen: list[str] = []
    for name in ran:
        if name in want and name not in seen:
            seen.append(name)
    got = set(seen)
    expected = [n for n in dict.fromkeys(planned) if n in got]
    out: dict[str, Any] = {"matches": seen == expected, "checked": len(seen)}
    if seen != expected:
        first = next(
            i for i, (a, b) in enumerate(zip(seen, expected)) if a != b
        )
        out["first_difference"] = {
            "position": first,
            "expected": expected[first],
            "ran": seen[first],
        }
    return out


def replay_command(
    argv: Sequence[str],
    seed: int,
    drop: Sequence[str] = (),
    drop_flags: Sequence[str] = (),
) -> str:
    """*argv* (ltvm's own, without the program) with --random-order and
    any --random-seed replaced by --random-seed SEED.  Options in *drop*
    are left out with their value, and flags in *drop_flags* alone."""
    out: list[str] = []
    skip = False
    takes_value = ("--random-seed", *drop)
    for word in argv:
        if skip:
            skip = False
            continue
        if word == "--random-order" or word in drop_flags:
            continue
        if word in takes_value:
            skip = True
            continue
        if any(word.startswith(f"{o}=") for o in takes_value):
            continue
        out.append(word)
    return shlex.join(["ltvm", *out, "--random-seed", str(seed)])


def record(
    seed: int,
    suite: str,
    planned: Sequence[str] | None,
    replay: str | None,
) -> dict[str, Any]:
    """What a run keeps as RECORD_FILE: *planned* is the order ltvm
    expects (None when it could not list the subtests)."""
    return {
        "seed": seed,
        "suite": suite,
        "planned": list(planned) if planned is not None else None,
        "replay": replay,
    }


def load(root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((root / RECORD_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "seed" in data else None


def report(root: Path) -> dict[str, Any] | None:
    """The random order of the run collected in *root*: its seed and
    replay command, whether the hook ran (it writes ORDER_FILE), and
    whether the subtests the output shows starting followed the planned
    order.  None for a run in file order."""
    from .run_record import read_out

    rec = load(root)
    if rec is None:
        return None
    suite = rec.get("suite")
    planned = rec.get("planned")
    try:
        hooked: list[str] | None = (root / ORDER_FILE).read_text().split()
    except OSError:
        hooked = None
    try:
        out = read_out((root / "out").read_text(errors="replace"))
        started = [t for s, t in out["tests"] if s == suite]
    except OSError:
        started = []
    want = planned if planned is not None else hooked
    rep: dict[str, Any] = {
        "seed": rec.get("seed"),
        "suite": suite,
        "replay": rec.get("replay"),
        "applied": hooked is not None,
        "planned": len(planned) if planned is not None else None,
    }
    if hooked is not None and planned is not None:
        rep["hook"] = check(planned, hooked)
    if want is not None:
        rep["started"] = check(want, started)
    rep["matches"] = rep["applied"] and all(
        rep[k]["matches"] for k in ("hook", "started") if k in rep
    )
    return rep


def describe(rep: dict[str, Any]) -> str:
    """One line for a summary."""
    head = f"random order: seed {rep['seed']}"
    if not rep.get("applied"):
        return (
            f"{head}, NOT applied: the suite ran in file order (no "
            "complete_test, or a suite that runs another's script)"
        )
    started = rep.get("started") or {}
    if rep.get("matches"):
        return f"{head}, {started.get('checked', 0)} subtests started in the planned order"
    diff = (
        started.get("first_difference")
        or (rep.get("hook") or {}).get("first_difference")
        or {}
    )
    return (
        f"{head}, ORDER DIFFERS from the plan at position "
        f"{diff.get('position')}: expected {diff.get('expected')}, "
        f"ran {diff.get('ran')}"
    )
