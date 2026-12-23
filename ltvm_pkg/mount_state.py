"""Lustre settings a passing job left changed on a kept mount.

The suite queue runs the next job of a suite on the Lustre the last one
left mounted when that job passed.  A passing subtest can still leave a
setting changed (sanity 63c leaves the debug buffer at 512 MB without
DEBUG_SIZE), and every later subtest on the mount inherits it.  So the
queue's copy of auster samples a short list of settings on every node
right after its setup (`state.start`) and again when the suite passes
(`state.end`), and a mount whose settings differ from those sampled
after it was mounted is not reused: the next job cleans up and formats,
as after a failed REUSE_CHECK.  Nothing is written back, since the
changed value may be what a later subtest of the same job expects.

A sample of 118 values on a single VM took 10 to 40 ms on a busy host.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import ltsh_header

# What subtests change most often and leave a later one to trip over:
# debugging, fault injection, timeouts, jobid, the client's RPC, grant,
# checksum, cache and readahead settings, and a few server ones.  Each
# node reads the whole list; a name it lacks is left out of its sample.
# Values that move on their own are left out: ldlm lru_size reads the
# current lock count under LRU resize, cur_grant_bytes the grant held.
PARAMS = (
    "debug",
    "subsystem_debug",
    "debug_mb",
    "fail_loc",
    "fail_val",
    "timeout",
    "at_min",
    "at_max",
    "ldlm_timeout",
    "jobid_var",
    "jobid_name",
    "llite.*.max_read_ahead_mb",
    "llite.*.max_read_ahead_per_file_mb",
    "llite.*.statahead_max",
    "llite.*.fast_read",
    "llite.*.xattr_cache",
    "llite.*.lazystatfs",
    "lmv.*.qos_threshold_rr",
    "mdc.*.max_rpcs_in_flight",
    "mdc.*.max_mod_rpcs_in_flight",
    "mdc.*.checksums",
    "osc.*.checksums",
    "osc.*.checksum_type",
    "osc.*.max_dirty_mb",
    "osc.*.max_rpcs_in_flight",
    "osc.*.max_pages_per_rpc",
    "osc.*.grant_shrink",
    "osc.*.short_io_bytes",
    "osc.*.idle_timeout",
    "osc.*.active",
    "ldlm.namespaces.*.lru_max_age",
    "lod.*.dom_stripesize",
    "mdd.*.atime_diff",
    "obdfilter.*.sync_journal",
)

START = "state.start"
END = "state.end"

# Sourced by the queue's auster copy, which has test-framework loaded:
# $1 is the file to write.  In a subshell, so it leaves auster as it was.
SAMPLE = r"""(
	t0=$(date +%s%N)
	nodes=$(all_nodes 2>/dev/null | tr , ' ')
	for node in ${nodes:-$HOSTNAME}; do
		do_node --quiet $node \
			"$LCTL get_param LTVM_PARAMS 2>/dev/null" |
			sed "s/^/$node /"
	done > "$1.tmp" 2>/dev/null
	echo "# took_ms $((($(date +%s%N) - t0) / 1000000))" >> "$1.tmp"
	mv "$1.tmp" "$1"
) || :
""".replace("LTVM_PARAMS", " ".join(f"'{p}'" for p in PARAMS))

# The client's superblock instance in a device name changes with every
# client mount; a subtest that remounts the client is no change.
_INSTANCE = re.compile(r"-[0-9a-f]{16}(?=\.|$)")
_KEY = re.compile(r"^(\S+) ([A-Za-z0-9_][A-Za-z0-9_.@*-]*)=(.*)$")

# ltsh `modifies:` names that can change a setting sampled here.
HINTS = {"tunables", "debug", "config", "fail_loc", "lnet"}


def parse(text: str) -> tuple[dict[str, str], int | None]:
    """A sample's settings, node and name to value, and its cost in ms.

    Two client mounts of one file system (MOUNT2) give one name after
    the instance is taken out: their values are kept together."""
    values: dict[str, list[str]] = {}
    took = None
    last: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("# took_ms "):
            try:
                took = int(line.split()[2])
            except (IndexError, ValueError):
                pass
            continue
        m = _KEY.match(line)
        if m:
            key = f"{m[1]} {_INSTANCE.sub('-*', m[2])}"
            last = values.setdefault(key, [])
            last.append(m[3].strip())
        elif last is not None and line.strip():
            last[-1] += "\n" + line.split(" ", 1)[-1].strip()
    return {k: " | ".join(sorted(v)) for k, v in values.items()}, took


def read(path: Path) -> tuple[dict[str, str], int | None] | None:
    try:
        return parse(path.read_text(errors="replace"))
    except OSError:
        return None


def compare(base: dict[str, str], end: dict[str, str]) -> dict[str, Any]:
    """What changed between *base* and *end*: settings with another
    value, and those one sample has and the other lacks (a node that did
    not answer, an OST added), which are recorded but are no change."""
    changed = [
        {"name": k, "was": base[k], "now": end[k]}
        for k in sorted(base.keys() & end.keys())
        if base[k] != end[k]
    ]
    return {
        "changed": changed,
        "missing": sorted(base.keys() - end.keys()),
        "added": sorted(end.keys() - base.keys()),
    }


def check(base_file: Path | None, run_dir: Path) -> dict[str, Any]:
    """The record of a passed job's check: ``changed`` empty when the
    mount can be reused.  ``unchecked`` names what was not sampled (an
    auster without the hook, a sample that failed), and leaves reuse as
    it was before the check."""
    end = read(run_dir / END)
    base = read(base_file) if base_file else None
    out: dict[str, Any] = {}
    if not base or not base[0]:
        out["unchecked"] = "no sample after mount"
    elif not end or not end[0]:
        out["unchecked"] = "no sample at end"
    else:
        out.update(compare(base[0], end[0]))
        out["settings"] = len(end[0])
        out["took_ms"] = [t for t in (base[1], end[1]) if t is not None]
    return out


def ltsh_modifies(tree: Path, suite: str) -> dict[str, set[str]]:
    """The declared changes and implicit filesystem state changes."""
    headers, _ = ltsh_header.read(tree, suite)
    return {
        test: declared | header.state_changes
        for test, header in headers.items()
        if (declared := set(header.words("modifies")))
        or header.state_changes
        or "modifies" in header.values
    }


def suspects(
    tree: str | None, suite: str, tests: list[str] | None
) -> list[str]:
    """The subtests of *tests* whose ltsh header says they change a
    setting, as a hint to which one left it."""
    if not tree or not tests:
        return []
    mods = ltsh_modifies(Path(tree), suite)
    return [t for t in tests if mods.get(t, set()) & HINTS]


def describe(rec: dict[str, Any]) -> str:
    parts = [f"{c['name']} {c['was']} to {c['now']}" for c in rec["changed"]]
    return "; ".join(parts)
