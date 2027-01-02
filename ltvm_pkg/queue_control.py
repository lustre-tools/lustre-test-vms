"""A suite queue from outside its runner: --status, --set and --stop."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

from . import disk_floor, launch_waits, queue_base, queue_share, suite_shape
from .processes import die
from .queue_base import (
    CONTROL,
    STATE,
    _fmt,
    _lock,
    control_values,
    job_shape,
    paused_seconds,
    proc_start,
    runner_alive,
    runner_info,
    wait_label,
    write_whole,
)
from .queue_job import Job, read_state
from .queue_ops import Ops
from .queue_watch import queue_disk_kinds, queue_disk_paths
from .vm_state import EXIT_ERROR, EXIT_OK

# What --set changes of a queue, with a runner or without, and --resume too.
LIMITS = ("max_vms", "max_clusters", "resource_target", "disk_floor")
# What --resume takes besides, or refuses unless the queue has it.
RESUMED = (
    "weight",
    "hang_minutes",
    "no_fork",
    "require",
    "placed_skips_fail",
    "snapshots",
    "full_results",
    "timewarp",
    "timewarp_budget",
    "timewarp_vcpus",
    "real_nids",
)
# The options that the queue's config has under another name.
_SAVED_AS = {
    "os_target": "target",
    "create_opt": "create_opts",
    "deploy_opt": "deploy_opts",
    "cluster_create_opt": "cluster_create_opts",
    "cluster_deploy_opt": "cluster_deploy_opts",
}


def options_given(args: argparse.Namespace) -> dict[str, tuple[str, Any]]:
    """The options of `suite queue` that the command line has: the flag
    and the value of each."""
    known = getattr(args, "option_defaults", {})
    return {
        dest: (flag, getattr(args, dest))
        for dest, (flag, default) in known.items()
        if getattr(args, dest) != default
    }


def _has(cfg: dict[str, Any], dest: str, value: Any) -> bool:
    """Is *value* of the option *dest* what the queue has anyway?"""
    if dest == "no_keep_mounted":
        return not cfg.get("keep_mounted", True)
    if dest == "image_lustre":
        return bool(cfg.get(dest))
    if dest == "lustre_tree":
        value = os.path.abspath(os.path.expanduser(value))
    return bool(value == cfg.get(_SAVED_AS.get(dest, dest)))


def _note_ignored(why: str, flags: list[str]) -> None:
    if flags:
        print(
            f"note: {why}; ignoring {', '.join(flags)}",
            file=sys.stderr,
            flush=True,
        )


def note_resumed(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    """Name the options that --resume does nothing with, unless they say
    what the queue (*cfg*) has."""
    _note_ignored(
        "--resume keeps the queue's own settings",
        [
            flag
            for dest, (flag, value) in options_given(args).items()
            if dest not in ("resume", *LIMITS, *RESUMED)
            and not _has(cfg, dest, value)
        ],
    )


def queue_status(
    qdir: Path, state: dict[str, Any], t: float | None = None
) -> dict[str, Any]:
    """Where a queue stands, for a scheduler above ltvm: its jobs, its
    machines, the test work left in VM-minutes by the jobs' estimates,
    and when it would finish at the machines it has now."""
    t = queue_base.now() if t is None else t
    cfg = state["config"]
    ops = Ops(cfg, qdir)
    counts = {"total": 0, "done": 0, "running": 0, "waiting": 0, "failed": 0}
    subtests = {"pass": 0, "fail": 0, "skip": 0}
    # Per kind of machine: seconds of work left, and the longest job.
    left: dict[str, float] = {}
    longest: dict[str, float] = {}
    vm_s = 0.0
    jobs: list[Job] = state["jobs"]
    for job in jobs:
        counts["total"] += 1
        st = job.state
        if st == "done":
            counts["done"] += 1
        elif st == "failed":
            counts["failed"] += 1
        elif st in ("running", "assigned"):
            counts["running"] += 1
        else:
            counts["waiting"] += 1
        atts = job.attempts or []
        if st in ("done", "failed") and atts:
            c = atts[-1].get("counts") or {}
            subtests["pass"] += int(c.get("PASS", 0))
            subtests["skip"] += int(c.get("SKIP", 0))
            subtests["fail"] += sum(
                int(v) for k, v in c.items() if k not in ("PASS", "SKIP")
            )
        if st in ("done", "failed"):
            continue
        est = float(job.est or 0)
        if st == "running" and atts and not atts[-1].get("ended"):
            att = atts[-1]
            ran = t - float(att["started"]) - paused_seconds(att, t)
            est = max(0.0, est - ran)
        shape = job_shape(job)
        try:
            spec = ops.spec(shape)
        except (KeyError, ValueError):
            spec = {"kind": suite_shape.SINGLE}
        kind = str(spec.get("kind") or suite_shape.SINGLE)
        try:
            nodes = suite_shape.size(spec)[0]
        except (KeyError, ValueError, TypeError):
            nodes = 1
        left[kind] = left.get(kind, 0.0) + est
        longest[kind] = max(longest.get(kind, 0.0), est)
        vm_s += est * nodes
    machines: dict[str, int] = {}
    vms = 0
    for rec in state.get("vms") or []:
        if rec.get("destroyed") is None and rec.get("booted"):
            kind = str(rec.get("kind") or suite_shape.SINGLE)
            machines[kind] = machines.get(kind, 0) + 1
            vms += int(rec.get("nodes") or 1)
    alive = runner_alive(qdir) and not state.get("finished")
    held: list[dict[str, Any]] = []
    for rec in state.get("vms") or [] if alive else []:
        w = rec.get("waiting")
        if not w or rec.get("destroyed") is not None or rec.get("booted"):
            continue
        reason = str(w["reason"])
        if reason == "create":
            _, inside = launch_waits.read(qdir / "vms" / f"{rec['name']}.waits")
            reason = inside or reason
        held.append(
            {
                "machine": rec["name"],
                "reason": reason,
                "label": wait_label(reason),
                "since": w["since"],
                "held_s": round(t - float(w["since"])),
            }
        )
    eta_s: float | None = 0.0
    for kind, work in left.items():
        have = machines.get(kind, 0)
        if have == 0:
            eta_s = None
            break
        assert eta_s is not None
        eta_s = max(eta_s, longest[kind], work / have)
    target = cfg.get("target_minutes")
    started = state.get("started")
    out: dict[str, Any] = {
        "queue_dir": str(qdir),
        "owner": ops.owner,
        "running": alive,
        "weight": float(cfg.get("weight") or 1.0),
        "target_minutes": target,
        "started": started,
        "finished": state.get("finished"),
        "elapsed_s": round(t - started) if started else None,
        "jobs": counts,
        "subtests": subtests,
        "machines": {
            "single": machines.get(suite_shape.SINGLE, 0),
            "cluster": machines.get(suite_shape.CLUSTER, 0),
            "vms": vms,
        },
        "work_left": {
            "vm_minutes": round(vm_s / 60, 1),
            "single_minutes": round(left.get(suite_shape.SINGLE, 0) / 60, 1),
            "cluster_minutes": round(left.get(suite_shape.CLUSTER, 0) / 60, 1),
        },
        "eta_s": None if eta_s is None or not alive else round(eta_s),
        "eta": None if eta_s is None or not alive else round(t + eta_s),
        "limits": {
            "max_vms": cfg.get("max_vms"),
            "max_clusters": cfg.get("max_clusters"),
            "resource_target": cfg.get("resource_target"),
        },
        "pending_set": pending_control(qdir) if alive else None,
        "held": held,
        "short": (
            {
                "reasons": short["reasons"],
                "since": short["since"],
                "held_s": round(t - float(short["since"])),
            }
            if alive and (short := state.get("short"))
            else None
        ),
        "disk": disk_status(cfg, state),
    }
    if target and started and alive:
        rest = started + float(target) * 60 - t
        out["machines_for_target"] = {
            kind: (
                None if rest <= longest.get(kind, 0) else math.ceil(work / rest)
            )
            for kind, work in left.items()
        }
    return out


def disk_status(cfg: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Free space on the filesystems the queue's disks go on, now, and
    the guests QEMU paused on a write error at the runner's last look."""
    dirs = [
        path
        for kind in sorted(queue_disk_kinds(state))
        for path in queue_disk_paths(cfg, kind)
    ]
    try:
        floor = disk_floor.floor_of(cfg)
    except disk_floor.SizeError:
        floor = disk_floor.DEFAULT_FLOOR
    r = disk_floor.room(floor, [], [], watch=dirs)
    out = r.as_dict()
    del out["ok"], out["reason"]
    out["io_error"] = (state.get("disk") or {}).get("io_error") or {}
    return out


def print_status(st: dict[str, Any]) -> None:
    j = st["jobs"]
    m = st["machines"]
    w = st["work_left"]
    state = (
        "running"
        if st["running"]
        else ("finished" if st["finished"] else "stopped")
    )
    eta = (
        f", done in about {_fmt(st['eta_s'])} at this many machines"
        if st["eta_s"] is not None
        else ""
    )
    print(
        f"{st['queue_dir']}: {state}, weight {st['weight']:g}"
        + (
            f", target {st['target_minutes']:g} min"
            if st["target_minutes"]
            else ""
        )
    )
    print(
        f"  jobs: {j['done']} done, {j['running']} running, "
        f"{j['waiting']} waiting, {j['failed']} failed (of {j['total']})"
    )
    print(
        f"  machines: {m['single']} VMs, {m['cluster']} clusters "
        f"({m['vms']} VMs in all)"
    )
    print(f"  work left: {w['vm_minutes']:g} VM-minutes{eta}")
    for h in st.get("held") or []:
        print(
            f"  {h['machine']} held {_fmt(h['held_s'])} for {h['label']}"
            + (", not yet booted" if h["reason"] == "create" else "")
        )
    if short := st.get("short"):
        print(f"  no room for another machine for {_fmt(short['held_s'])}:")
        for reason, detail in short["reasons"].items():
            print(f"    {wait_label(reason)}: {detail}")
    lim = st.get("limits") or {}
    if lim:
        single = lim["max_vms"] if lim["max_vms"] is not None else "uncapped"
        cluster = (
            lim["max_clusters"]
            if lim["max_clusters"] is not None
            else "uncapped"
        )
        line = f"  limits: --max-vms {single}, --max-clusters {cluster}"
        if lim.get("resource_target") is not None:
            line += f", --resource-target {lim['resource_target']:g}%"
        pend = st.get("pending_set")
        if pend:
            asked = ", ".join(f"{k} {v}" for k, v in pend.items() if k != "at")
            line += f" (asked, not yet taken: {asked})"
        print(line)
    disk = st.get("disk") or {}
    for f in disk.get("filesystems") or []:
        print(
            f"  disk: {f['path']} {disk_floor.fmt(f['free'])} free, floor "
            f"{disk_floor.fmt(disk['floor'])}"
            + ("  BELOW THE FLOOR: no new machines" if f["low"] else "")
        )
    for vm, nodes in (disk.get("io_error") or {}).items():
        print(
            f"  {vm}: QEMU paused {', '.join(nodes)} on a disk write error "
            "(io-error)"
        )
    need = st.get("machines_for_target")
    if need:
        parts = [f"{k} {'cannot' if v is None else v}" for k, v in need.items()]
        print(f"  machines for the target: {', '.join(parts)}")


def cmd_queue_status(where: str, use_json: bool) -> int:
    """``--status DIR``: one queue; ``--status`` alone: every queue in
    the host's registry."""
    from . import queue_hosts

    if queue_hosts.is_spread(where):
        return queue_hosts.status(where, use_json)
    if where:
        dirs = [Path(os.path.abspath(os.path.expanduser(where)))]
    else:
        dirs = [
            Path(str(q.info["queue_dir"]))
            for q in queue_share.running()
            if q.info.get("queue_dir")
        ]
    out = []
    for qdir in dirs:
        try:
            state = read_state(qdir / STATE)
        except (OSError, ValueError) as e:
            if where:
                die(f"cannot read {qdir / STATE}: {e}")
            continue
        out.append(queue_status(qdir, state))
    if use_json:
        print(json.dumps(out[0] if where else out, indent=2))
    else:
        if not out:
            print("no suite queue is running on this host")
        for st in out:
            print_status(st)
    return EXIT_OK


def _qdir_of(where: str) -> Path:
    qdir = Path(os.path.abspath(os.path.expanduser(where)))
    if not (qdir / STATE).is_file():
        die(f"{qdir}: no {STATE} there; not a suite queue directory")
    return qdir


def pending_control(qdir: Path) -> dict[str, Any] | None:
    """What `--set` asked that the runner has not applied yet."""
    try:
        want = json.loads((qdir / CONTROL).read_text())
    except (OSError, ValueError):
        return None
    return want if isinstance(want, dict) else None


def cmd_queue_set(args: argparse.Namespace) -> int:
    """``--set DIR``: change the limits of a queue.  With a runner, ask
    it through CONTROL (it applies them within a second); without one,
    write them into queue.json under the runner lock, for --resume."""
    from . import queue_hosts

    qdir = _qdir_of(args.set_dir)
    want = {k: getattr(args, k, None) for k in LIMITS}
    try:
        new = control_values(want)
    except ValueError as e:
        die(f"--set: {e}")
    if new:
        _note_ignored(
            "--set changes the limits of a queue alone",
            [
                flag
                for dest, (flag, _value) in options_given(args).items()
                if dest not in ("set_dir", *LIMITS)
            ],
        )
    if new and queue_hosts.is_spread(args.set_dir):
        return queue_hosts.set_limits(
            args.set_dir,
            [
                w
                for k, v in want.items()
                if v is not None
                for w in (f"--{k.replace('_', '-')}", str(v))
            ],
        )
    if not new:
        die(
            "--set: give --max-vms, --max-clusters, --resource-target or --disk-floor"
        )
    said = ", ".join(f"{k} {v}" for k, v in new.items())
    if runner_alive(qdir):
        merged = {
            **(pending_control(qdir) or {}),
            **new,
            "at": queue_base.now(),
        }
        try:
            write_whole(qdir / CONTROL, json.dumps(merged) + "\n")
        except OSError as e:
            die(f"cannot write {qdir / CONTROL}: {e.strerror}")
        info = runner_info(qdir) or {}
        print(
            f"asked the runner{' (pid ' + str(info['pid']) + ')' if info.get('pid') else ''} "
            f"for {said}; queue.log says when it took them"
        )
        return EXIT_OK
    held = _lock(qdir)
    try:
        state = json.loads((qdir / STATE).read_text())
        state["config"].update(new)
        write_whole(qdir / STATE, json.dumps(state, indent=1))
        (qdir / CONTROL).unlink(missing_ok=True)
    except (OSError, ValueError, KeyError) as e:
        die(f"cannot update {qdir / STATE}: {e}")
    finally:
        held.close()
    print(f"no runner on {qdir}; set {said} for --resume")
    return EXIT_OK


def cmd_queue_stop(where: str, wait: float = 60) -> int:
    """``--stop DIR``: SIGTERM the queue's runner, found by the pid it
    wrote into its lock (checked against the process's start time and
    the host), and wait for it to let the lock go.  The runner stops as
    on Ctrl-C: runs in the guests go on and --resume follows them."""
    from . import queue_hosts

    if queue_hosts.is_spread(where):
        return queue_hosts.stop(where, wait)
    return stop_runner(_qdir_of(where), wait)


def stop_runner(qdir: Path, wait: float) -> int:
    if not runner_alive(qdir):
        print(f"no runner is working on {qdir}")
        return EXIT_OK
    info = runner_info(qdir) or {}
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        die(
            f"the runner of {qdir} did not record its pid (an older ltvm); "
            "stop it with Ctrl-C or kill it by its pid"
        )
    host = os.uname().nodename
    if info.get("host") and info["host"] != host:
        die(f"the runner of {qdir} runs on {info['host']}, not here")
    if info.get("start") is None or proc_start(pid) != info["start"]:
        die(
            f"pid {pid} is no longer the runner of {qdir} (or its start "
            "time cannot be read); not signalling it"
        )
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"the runner of {qdir} has just ended")
        return EXIT_OK
    except PermissionError:
        die(f"not allowed to signal the runner of {qdir} (pid {pid})")
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not runner_alive(qdir):
            print(
                f"stopped the runner of {qdir} (pid {pid}).  Runs in the "
                f"guests go on; continue with: ltvm suite queue --resume "
                f"{qdir}"
            )
            return EXIT_OK
        time.sleep(0.2)
    print(
        f"sent SIGTERM to the runner of {qdir} (pid {pid}); it still holds "
        f"its lock after {wait:.0f}s",
        file=sys.stderr,
    )
    return EXIT_ERROR
