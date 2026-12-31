"""`ltvm suite queue --host`: one queue's suites, spread over hosts.

The queue is planned once, here.  Each host then gets whole suites, as a
suite queue of its own, which makes, admits and destroys its VMs there as
any queue does; this host copies it the Lustre trees, starts it detached,
follows its log, and at the end merges what the hosts brought back into
one summary.  A follower that stops leaves the hosts working.

The queue's directory here holds queue.json (the plan, and at the end the
merged state), hosts.json (which host has which jobs, and where), and
hosts/NAME, a copy of each host's queue directory.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    bisect_hosts,
    queue_base,
    queue_command,
    queue_control,
    queue_plan,
    queue_summary,
    suite_queue,
    suite_results,
    suite_schedule,
    suite_shape,
)
from .bisect_hosts import Host, HostError
from .qemu_run import die
from .queue_base import LOG, STATE, _fmt, job_shape
from .vm_state import EXIT_ERROR, EXIT_OK

HOSTS = "hosts.json"
POLL_S = 5.0
# How long a host may be out of reach before it is given up on.
LOST_S = 1800.0
START_GRACE_S = 60.0
MAX_LAUNCHES = 3
_NOT_FOR_QUEUES = ("builds", "repo", "seed")
_MARK = "@ltvm-log@"


class RunnerDied(HostError):
    pass


# -- which hosts ---------------------------------------------------------


def parse_host(text: str) -> Host:
    """``local``, ``[user@]host[:port]`` or bisect's
    ``NAME:ssh=USER@HOST``, each with KEY=VALUE options after it."""
    from .remote_host import check_host

    head, *options = text.split(",")
    if "=" in head or head == bisect_hosts.LOCAL:
        spec = text
        if head == bisect_hosts.LOCAL and options:
            spec = f"{head}:{','.join(options)}"
    else:
        check_host(head)
        dest, _, port = head.partition(":")
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", dest.rpartition("@")[2])
        spec = ",".join(
            [
                f"{name.strip('-')}:ssh={dest}",
                *([f"port={port}"] if port else []),
                *options,
            ]
        )
    given = {w.partition("=")[0] for w in spec.partition(":")[2].split(",")}
    if bad := given & set(_NOT_FOR_QUEUES):
        raise ValueError(f"--host {text!r}: {sorted(bad)[0]}= is for bisects")
    # A queue's own defaults: ltvm on PATH, and the directory and limits
    # the host's own ltvm gives (fill_in).
    rest = spec.partition(":")[2]
    for key, value in (("ltvm", "ltvm"), ("dir", "/")):
        if "ssh=" in rest and key not in given:
            spec += f",{key}={value}"
    h = bisect_hosts.parse_host(spec, 0, "")
    if "dir" not in given:
        h.dir = None
    if "clusters" not in given:
        h.clusters = 0
    return h


def parse_hosts(texts: list[str]) -> list[Host]:
    hosts = []
    for text in texts:
        try:
            hosts.append(parse_host(text))
        except ValueError as e:
            die(str(e) if "--host" in str(e) else f"--host {text!r}: {e}")
    names = [h.name for h in hosts]
    if twice := {n for n in names if names.count(n) > 1}:
        die(
            f"--host: two hosts are named {sorted(twice)[0]}; name them "
            "with NAME:ssh=USER@HOST"
        )
    return hosts


def host_config(h: Host, cfg: dict[str, Any]) -> dict[str, Any]:
    """The queue's config with the limits --host gave *h*."""
    out = copy.deepcopy(cfg)
    # Reported once, for the whole queue, from here.
    out.pop("header_exclusions", None)
    if h.vms:
        out["max_vms"] = h.vms
    if h.clusters:
        out["max_clusters"] = h.clusters
    if h.prefix:
        out["prefix"] = h.prefix
    return out


# -- what a host says of itself ------------------------------------------


def _refusal(fn: Any, *args: Any) -> str | None:
    """What *fn* died saying, or None."""
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            fn(*args)
    except SystemExit:
        return err.getvalue().strip().removeprefix("error: ") or "it failed"
    return None


def report(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """What this host has for a queue of *cfg* whose jobs, as {"shape",
    "kind"}, are *jobs*, and what would stop it."""
    from . import rootless
    from .suite_run import state_root

    problems: list[str] = []
    if not rootless.ready():
        why = rootless.readiness().problems or ["this is root"]
        problems.append(f"VMs need root there: {'; '.join(why)}")
    problems += [
        f"it has no {tool}"
        for tool in ("rsync", "flock")
        if shutil.which(tool) is None
    ]
    if cfg.get("image_lustre"):
        ns = argparse.Namespace(
            os_target=cfg.get("target"), kernel=cfg.get("kernel")
        )

        def image() -> None:
            cfg["image_lustre"] = queue_command.image_lustre_from_args(ns)

        if why_not := _refusal(image):
            problems.append(why_not)
    for check in (queue_plan.check_variants, queue_plan.check_rdma):
        if why_not := _refusal(check, cfg, jobs):
            problems.append(why_not)
    if cfg.get("snapshots"):
        from .mem_snapshot import host_problems

        problems += [f"--snapshots: {p}" for p in host_problems()[:1]]
    boots, missing = _boots(cfg, jobs)
    problems += missing
    here = Path(".")
    q = suite_queue.Queue(
        here,
        {"config": cfg, "jobs": jobs, "vms": []},
        suite_queue.Ops(cfg, here),
    )
    if names := queue_command.machines_in_the_way(q):
        problems.append(
            f"it has a VM or cluster {names[0]} already; give the host "
            "another prefix="
        )
    room = suite_schedule.host(
        cfg["resource_target"], None, {}, queue_base.machine_caps(cfg)
    )
    return {
        "problems": problems,
        "mem": room.mem,
        "cpu": room.cpu,
        "vcpus": None if math.isinf(room.vcpus) else room.vcpus,
        "caps": room.caps,
        "boots": boots,
        "dir": str(state_root() / "queue-hosts"),
        "image_lustre": cfg.get("image_lustre"),
    }


def _boots(
    cfg: dict[str, Any], jobs: list[dict[str, Any]]
) -> tuple[dict[str, str], list[str]]:
    """The kernel this host boots for each target, kernel and variant the
    jobs' machines ask for, and which of them it has no image for."""
    from .cli.util import arch_for
    from .vm_state import DEFAULT_TARGET, resolve_os_artifacts

    out: dict[str, str] = {}
    missing: dict[str, None] = {}
    for shape in sorted({job_shape(j) for j in jobs}):
        for guest in suite_shape.guests(cfg, cfg["shapes"][shape]).values():
            target, kernel, variant = guest
            target = target or DEFAULT_TARGET
            try:
                got = resolve_os_artifacts(
                    target,
                    arch=arch_for(target, None),
                    kernel=kernel,
                    variant=variant,
                )
            except (FileNotFoundError, ValueError) as e:
                missing["; ".join(str(e).splitlines())] = None
                continue
            out[f"{target} {kernel or 'default'} {variant}"] = (
                got.kernel.parent.name
            )
    return out, list(missing)


def answer_probe(text: str) -> int:
    """`ltvm suite queue --probe-host JSON`, run on a queue's host."""
    request = json.loads(text)
    print(json.dumps(report(request["config"], request["jobs"])))
    return EXIT_OK


def probe(
    h: Host, cfg: dict[str, Any], jobs: list[dict[str, Any]]
) -> dict[str, Any]:
    """report(), on *h*."""
    used = {job_shape(j) for j in jobs}
    asked = {**host_config(h, cfg), "random_order": None}
    asked["shapes"] = {n: s for n, s in cfg["shapes"].items() if n in used}
    kinds = [{"shape": job_shape(j), "kind": j["kind"]} for j in jobs]
    if not h.remote:
        return report(asked, kinds)
    request = json.dumps({"config": asked, "jobs": kinds})
    p = h.run(
        [
            *h.ltvm_argv(),
            "--no-update",
            "suite",
            "queue",
            "--probe-host",
            request,
        ],
        timeout=300,
    )
    out = p.stdout or ""
    for line in reversed(out.splitlines()):
        with contextlib.suppress(ValueError):
            got = json.loads(line)
            if isinstance(got, dict) and "problems" in got:
                return got
    if "unrecognized arguments" in out:
        raise HostError(
            f"{h.name}: its ltvm is too old for --host; run `ltvm update` there"
        )
    if p.returncode == 127:
        raise HostError(f"{h.name}: no {h.ltvm} there; give ltvm=PATH")
    raise HostError(f"{h.name}: {out.strip()[-500:] or 'no answer'}")


def on_all(hosts: list[Host], fn: Any) -> dict[str, Any]:
    """fn(host) for every host at once; {name: result or HostError}."""
    out: dict[str, Any] = {}

    def one(h: Host) -> None:
        try:
            out[h.name] = fn(h)
        except HostError as e:
            out[h.name] = e
        except Exception as e:  # noqa: BLE001
            out[h.name] = HostError(f"{h.name}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=one, args=(h,)) for h in hosts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def check_hosts(
    hosts: list[Host], cfg: dict[str, Any], jobs: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Each host's report(); dies when one cannot take part, or they
    would not test the same thing."""
    found = on_all(hosts, lambda h: probe(h, cfg, jobs))
    wrong = []
    for h in hosts:
        got = found[h.name]
        if isinstance(got, HostError):
            wrong.append(str(got))
        else:
            wrong += [f"{h.name}: {p}" for p in got["problems"]]
    if wrong:
        die("--host: " + "\n  ".join(wrong))
    for what in sorted({k for got in found.values() for k in got["boots"]}):
        kernels = {n: got["boots"].get(what) for n, got in found.items()}
        if len(set(kernels.values())) > 1:
            die(
                f"--host: the hosts would boot different kernels for {what}: "
                + ", ".join(f"{n} {k}" for n, k in kernels.items())
                + "; give --kernel, or fetch the same one"
            )
    versions = {
        n: (got["image_lustre"] or {}).get("version")
        for n, got in found.items()
    }
    if len(set(versions.values())) > 1:
        die(
            "--host: the hosts' images hold different Lustre: "
            + ", ".join(f"{n} {v}" for n, v in versions.items())
        )
    for h in hosts:
        h.dir = h.dir or found[h.name]["dir"]
    return found


# -- which suites go where -----------------------------------------------


@dataclass
class Share:
    """What one host is given."""

    host: Host
    room: suite_schedule.Host
    jobs: list[dict[str, Any]] = field(default_factory=list)
    work: float = 0.0
    longest: float = 0.0

    def cost(self, j: suite_schedule.Job) -> float | None:
        """The seconds of this whole host that *j* takes; None when its
        machine does not fit the host."""
        d, room = j.demand, self.room
        cap = room.caps.get(d.kind)
        if d.mem > room.mem or d.cpu > room.cpu or cap == 0:
            return None
        part = max(
            d.mem / room.mem,
            d.cpu / room.cpu,
            d.vcpus / room.vcpus,
            1 / cap if cap else 0,
        )
        return j.estimate * min(1.0, part)

    def with_suite(
        self, suite: list[suite_schedule.Job]
    ) -> tuple[float, float] | None:
        costs = [self.cost(j) for j in suite]
        if any(c is None for c in costs):
            return None
        return (
            self.work + sum(c for c in costs if c is not None),
            max([self.longest, *(j.estimate for j in suite)]),
        )

    @property
    def finish(self) -> float:
        return max(self.work, self.longest)


def assign(
    jobs: list[suite_schedule.Job], shares: list[Share]
) -> dict[str, list[dict[str, Any]]]:
    """Give each suite, longest first, to the host that would then finish
    earliest.  A suite is never split."""
    suites: dict[str, list[suite_schedule.Job]] = {}
    for j in jobs:
        suites.setdefault(j.entry.get("tag", j.entry["suite"]), []).append(j)
    for tag, suite in sorted(
        suites.items(), key=lambda kv: -sum(j.estimate for j in kv[1])
    ):
        options = [
            (max(got), got[0], i)
            for i, s in enumerate(shares)
            if (got := s.with_suite(suite)) is not None
        ]
        if not options:
            die(f"--host: no host has room now for a machine of {tag}")
        _, _, i = min(options)
        got = shares[i].with_suite(suite)
        assert got is not None
        shares[i].work, shares[i].longest = got
        shares[i].jobs += [j.entry for j in suite]
    # In the plan's order, which a random order set.
    at = {j.entry["id"]: n for n, j in enumerate(jobs)}
    for s in shares:
        s.jobs.sort(key=lambda e: at[e["id"]])
    return {s.host.name: s.jobs for s in shares}


def plan(
    texts: list[str],
    cfg: dict[str, Any],
    jobs: list[dict[str, Any]],
    planning: suite_queue.Queue,
) -> tuple[list[Share], dict[str, dict[str, Any]]]:
    hosts = parse_hosts(texts)
    try:
        bisect_hosts.check_controller(hosts)
    except HostError as e:
        die(str(e))
    found = check_hosts(hosts, cfg, jobs)
    shares = [
        Share(
            h,
            suite_schedule.Host(
                max(1, int(got["mem"])),
                max(0.1, float(got["cpu"])),
                math.inf if got["vcpus"] is None else max(1, got["vcpus"]),
                {},
                got["caps"],
            ),
        )
        for h in hosts
        for got in (found[h.name],)
    ]
    assign([planning.scheduled_job(j) for j in jobs], shares)
    return shares, found


def share_lines(shares: list[Share]) -> list[str]:
    out = []
    for s in shares:
        tags: dict[str, int] = {}
        for j in s.jobs:
            tag = j.get("tag", j["suite"])
            tags[tag] = tags.get(tag, 0) + 1
        out.append(
            f"host {s.host.name}: "
            + (
                f"{len(s.jobs)} jobs, about {_fmt(s.finish)}: "
                + ", ".join(tags)
                if tags
                else "no suite (there are too few to go round)"
            )
        )
    return out


# -- the trees -----------------------------------------------------------


def _key(what: str) -> str:
    return hashlib.sha256(f"{os.uname().nodename}:{what}".encode()).hexdigest()[
        :8
    ]


def tree_targets(cfg: dict[str, Any], jobs: list[dict[str, Any]]) -> set[str]:
    from .vm_state import DEFAULT_TARGET

    return {
        g[0] or DEFAULT_TARGET
        for shape in {job_shape(j) for j in jobs}
        for g in suite_shape.guests(cfg, cfg["shapes"][shape]).values()
    }


# All of them or none: make takes a .lo or .la without its .o for built.
_OBJECTS = ("*.o", "*.lo", "*.a", "*.la", ".libs/")


def tree_filter(targets: set[str]) -> list[str]:
    """rsync's options for a built Lustre tree: its sources and what
    `ltvm build` staged for *targets*.  The objects are left out, and a
    build there makes them again; .git is not needed, as the build left
    the version in LUSTRE-VERSION-FILE."""
    staged = "/.ltvm-staging/"
    return [
        "--delete",
        f"--include={staged}",
        *(f"--include={staged}{t}/***" for t in sorted(targets)),
        f"--exclude={staged}*",
        "--exclude=/.git",
        "--exclude=/.ltvm-build-lock",
        *(f"--exclude={p}" for p in _OBJECTS),
    ]


def each_tree(cfg: dict[str, Any], fn: Any) -> None:
    """Replace every Lustre tree *cfg* names by fn(tree)."""
    holders = [cfg, *(cfg.get("shapes") or {}).values()]
    for d in [*holders, cfg.get("interop") or {}]:
        for k, v in d.items():
            if v and (k == "lustre_tree" or k.endswith("_tree")):
                d[k] = fn(str(v))


# -- the queue on every host ---------------------------------------------


class Spread:
    """A queue directory whose queue runs on several hosts."""

    def __init__(self, qdir: Path, use_json: bool = False) -> None:
        self.qdir = qdir
        self.use_json = use_json
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.record: dict[str, Any] = {"hosts": {}}
        self.hosts: dict[str, Host] = {}

    @classmethod
    def load(cls, qdir: Path, use_json: bool = False) -> Spread:
        self = cls(qdir, use_json)
        try:
            self.record = json.loads((qdir / HOSTS).read_text())
        except (OSError, ValueError) as e:
            die(f"cannot read {qdir / HOSTS}: {e}")
        self.hosts = {
            n: Host.from_dict(r["host"])
            for n, r in self.record["hosts"].items()
        }
        return self

    def save(self) -> None:
        with self.lock:
            tmp = self.qdir / f".{HOSTS}.tmp"
            tmp.write_text(json.dumps(self.record, indent=1))
            os.replace(tmp, self.qdir / HOSTS)

    def log(self, msg: str, stamp: bool = True) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}" if stamp else msg
        with self.lock:
            print(
                line,
                file=sys.stderr if self.use_json else sys.stdout,
                flush=True,
            )
            with (
                contextlib.suppress(OSError),
                open(self.qdir / LOG, "a") as f,
            ):
                f.write(line + "\n")

    def copy_of(self, name: str) -> Path:
        return self.qdir / "hosts" / name

    def prepare(
        self,
        shares: list[Share],
        found: dict[str, dict[str, Any]],
        cfg: dict[str, Any],
    ) -> None:
        """Write each host's queue, here; start() sends it."""
        for s in shares:
            if not s.jobs:
                continue
            h = s.host
            local = self.copy_of(h.name)
            there = (
                f"{str(h.dir).rstrip('/')}/{self.qdir.name}"
                f"-{_key(str(self.qdir))}"
                if h.remote
                else str(local)
            )
            theirs = host_config(h, cfg)
            theirs["owner"] = f"suite-queue:{there}"
            theirs["image_lustre"] = found[h.name]["image_lustre"]
            trees: dict[str, str] = {}

            def place(
                tree: str, h: Host = h, trees: dict[str, str] = trees
            ) -> str:
                trees[tree] = (
                    f"{str(h.dir).rstrip('/')}/trees/"
                    f"{Path(tree).name}-{_key(tree)}"
                )
                return trees[tree]

            if h.remote:
                each_tree(theirs, place)
            local.mkdir(parents=True, exist_ok=True)
            (local / STATE).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "config": theirs,
                        "jobs": s.jobs,
                        "vms": [],
                        "started": queue_base.now(),
                        "finished": None,
                    },
                    indent=1,
                )
            )
            self.hosts[h.name] = h
            self.record["hosts"][h.name] = {
                "host": h.to_dict(),
                "qdir": there,
                "trees": trees,
                "targets": sorted(tree_targets(cfg, s.jobs)),
                "jobs": [j["id"] for j in s.jobs],
                "sent": False,
                "launches": 0,
                "copied": False,
            }
        self.save()

    def send(self, name: str) -> None:
        """Copy a host its trees and its queue."""
        h, r = self.hosts[name], self.record["hosts"][name]
        if h.remote:
            for tree, there in r["trees"].items():
                began = time.monotonic()
                h.run(["mkdir", "-p", there], timeout=120, check=True)
                h.rsync_to(Path(tree), there, tree_filter(set(r["targets"])))
                self.log(
                    f"{name}: copied {tree} in {_fmt(time.monotonic() - began)}"
                )
            h.run(["mkdir", "-p", r["qdir"]], timeout=120, check=True)
            h.rsync_to(self.copy_of(name) / STATE, f"{r['qdir']}/{STATE}")
        with self.lock:
            r["sent"] = True
            self.save()

    def launch(self, name: str) -> None:
        r = self.record["hosts"][name]
        with self.lock:
            r["launches"] += 1
            r["launched"] = queue_base.now()
            self.save()
        try:
            bisect_hosts.start_queue(self.hosts[name], r["qdir"])
        except HostError as e:
            # It may have started all the same: follow() finds out.
            self.log(str(e))
        with self.lock:
            r["launched"] = queue_base.now()
            self.save()

    def follow(self, name: str) -> None:
        """See a host's queue through to its end, and copy it back."""
        h, r = self.hosts[name], self.record["hosts"][name]
        r.pop("lost", None)
        if r["copied"]:
            return
        if not r["sent"]:
            self.send(name)
        if self.stopping.is_set():
            return
        if not r["launches"]:
            self.launch(name)
        since = queue_base.now()
        while not self.stopping.is_set():
            try:
                state = bisect_hosts.queue_state(h, r["qdir"])
                self.show_log(name)
                if state == "done":
                    h.rsync_from(r["qdir"], self.copy_of(name))
                    break
                if (
                    state == "dead"
                    and queue_base.now() - r["launched"] > START_GRACE_S
                ):
                    if r["launches"] >= MAX_LAUNCHES:
                        raise RunnerDied(
                            f"{name}: its queue's runner died "
                            f"{r['launches']} times; see {r['qdir']}"
                            "/runner.out there"
                        )
                    self.log(f"{name}: its queue's runner is gone; resuming it")
                    self.launch(name)
                since = queue_base.now()
            except HostError as e:
                if queue_base.now() - since > LOST_S or isinstance(
                    e, RunnerDied
                ):
                    raise
                self.log(f"{e}; trying again")
            self.stopping.wait(POLL_S)
        else:
            return
        with self.lock:
            r["copied"] = True
            self.save()

    def show_log(self, name: str) -> None:
        """Pass on what a host's queue has logged since the last time."""
        r = self.record["hosts"][name]
        at = int(r.get("log_at") or 0)
        text = (
            self.hosts[name]
            .sh(
                f"echo {_MARK}; tail -c +{at + 1} "
                f"{shlex.quote(r['qdir'] + '/' + LOG)} 2>/dev/null || true",
                timeout=120,
            )
            .partition(f"{_MARK}\n")[2]
        )
        whole = text[: text.rfind("\n") + 1]
        if not whole:
            return
        for line in whole.splitlines():
            stamp, _, rest = line.partition(" ")
            if re.fullmatch(r"\d\d:\d\d:\d\d", stamp):
                self.log(f"{stamp} {name}: {rest}", stamp=False)
            else:
                self.log(f"         {name}: {line}", stamp=False)
        with self.lock:
            r["log_at"] = at + len(whole.encode())
            self.save()

    def _follow_all(self) -> None:
        def one(name: str) -> None:
            try:
                self.follow(name)
            except Exception as e:  # noqa: BLE001
                said = str(e) if isinstance(e, HostError) else repr(e)
                self.log(f"giving up on {name} for now: {said}")
                with self.lock:
                    self.record["hosts"][name]["lost"] = said
                    self.save()

        threads = [
            threading.Thread(target=one, args=(n,), daemon=True)
            for n in self.hosts
        ]
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(0.5)

    def run(self) -> int:
        """Follow every host's queue to its end; the queue's exit code."""
        import signal

        held = queue_base._lock(self.qdir)
        (self.qdir / suite_results.FILE).unlink(missing_ok=True)
        old = signal.signal(signal.SIGTERM, queue_command._on_sigterm)
        try:
            self._follow_all()
        except KeyboardInterrupt:
            self.stopping.set()
            self.log(
                "stopped following.  The hosts' queues go on; follow them "
                f"with: ltvm suite queue --resume {self.qdir}\n  or stop "
                f"them with: ltvm suite queue --stop {self.qdir}"
            )
            return EXIT_ERROR
        finally:
            signal.signal(signal.SIGTERM, old)
            held.close()
        state = self.merged()
        lost = {
            n: r["lost"]
            for n, r in self.record["hosts"].items()
            if r.get("lost")
        }
        if not lost:
            state["finished"] = queue_base.now()
        tmp = self.qdir / f".{STATE}.tmp"
        tmp.write_text(json.dumps(state, indent=1))
        os.replace(tmp, self.qdir / STATE)
        summary = queue_summary.summarize(self.qdir, state)
        summary["hosts"] = {
            n: {"jobs": r["jobs"], "queue_dir": r["qdir"]}
            | ({"lost": r["lost"]} if r.get("lost") else {})
            for n, r in self.record["hosts"].items()
        }
        (self.qdir / "summary.json").write_text(json.dumps(summary, indent=1))
        if not lost:
            suite_results.write(self.qdir)
        if self.use_json:
            print(json.dumps(summary, indent=2))
        else:
            queue_summary.print_summary(summary)
        for name, why in lost.items():
            print(
                f"error: {name}'s results are not in: {why}\n  try again "
                f"with: ltvm suite queue --resume {self.qdir}",
                file=sys.stderr,
            )
        return EXIT_ERROR if lost else queue_summary.queue_exit(summary)

    # -- one state of all of them

    def merged(self) -> dict[str, Any]:
        """The plan's state with each job as its host left it: paths
        relative to this queue's directory, and machines named
        HOST:NAME."""
        state: dict[str, Any] = json.loads((self.qdir / STATE).read_text())
        ran: dict[str, dict[str, Any]] = {}
        vms: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        for name in self.record["hosts"]:
            try:
                theirs = json.loads((self.copy_of(name) / STATE).read_text())
            except (OSError, ValueError):
                continue
            for job in theirs["jobs"]:
                if job.get("vm"):
                    job["vm"] = f"{name}:{job['vm']}"
                for a in job["attempts"]:
                    a["vm"] = f"{name}:{a['vm']}"
                    for key in ("dest", "diagnostics"):
                        if a.get(key):
                            a[key] = f"hosts/{name}/{a[key]}"
                ran[job["id"]] = job
            for rec in theirs["vms"]:
                vms.append({**rec, "name": f"{name}:{rec['name']}"})
            events += theirs.get("watch_events") or []
        state["jobs"] = [ran.get(j["id"], j) for j in state["jobs"]]
        state["vms"] = vms
        if events:
            state["watch_events"] = events
        return state


# -- the command ---------------------------------------------------------


def is_spread(where: str | None) -> bool:
    return bool(where) and (Path(str(where)).expanduser() / HOSTS).is_file()


def start(
    shares: list[Share],
    found: dict[str, dict[str, Any]],
    state: dict[str, Any],
    qdir: Path,
    use_json: bool,
) -> int:
    """Run the planned queue *state*, in *qdir*, on its hosts."""
    spread = Spread(qdir, use_json)
    (qdir / STATE).write_text(json.dumps(state, indent=1))
    spread.prepare(shares, found, state["config"])
    spread.log(f"queue in {qdir}")
    return spread.run()


def _qdir(where: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(where)))


def resume(where: str, use_json: bool) -> int:
    spread = Spread.load(_qdir(where), use_json)
    if queue_base.runner_alive(spread.qdir):
        die(f"another runner is working on {spread.qdir}")
    for r in spread.record["hosts"].values():
        # Its runner may have been stopped: start it again at once.
        if r["launches"]:
            r.update(launches=1, launched=0.0)
    spread.log(f"resuming {spread.qdir}")
    return spread.run()


def _ask(spread: Spread, options: list[str], timeout: float = 180) -> Any:
    """`ltvm suite queue OPTIONS` about each host's queue; {name:
    CompletedProcess or HostError}.  QDIR in *options* is that queue."""

    def one(h: Host) -> Any:
        r = spread.record["hosts"][h.name]
        argv = [r["qdir"] if w == "QDIR" else w for w in options]
        return h.run(
            [*h.ltvm_argv(), "--no-update", "suite", "queue", *argv],
            timeout=timeout,
        )

    return on_all(list(spread.hosts.values()), one)


def _relay(answers: dict[str, Any]) -> int:
    rc = EXIT_OK
    for name, p in answers.items():
        if isinstance(p, HostError):
            print(f"error: {p}", file=sys.stderr)
            rc = EXIT_ERROR
            continue
        for line in (p.stdout or "").splitlines():
            print(f"{name}: {line}")
        if p.returncode:
            rc = EXIT_ERROR
    return rc


def status(where: str, use_json: bool) -> int:
    spread = Spread.load(_qdir(where))
    answers = _ask(spread, ["--status", "QDIR", "--json"])
    hosts: dict[str, Any] = {}
    for name, p in answers.items():
        try:
            if isinstance(p, HostError):
                raise p
            hosts[name] = json.loads(p.stdout[p.stdout.index("{") :])
        except (HostError, ValueError) as e:
            why = str(e) if isinstance(e, HostError) else p.stdout.strip()
            hosts[name] = {"error": why[-500:]}
    following = queue_base.runner_alive(spread.qdir)
    if use_json:
        out = {
            "queue_dir": str(spread.qdir),
            "following": following,
            "hosts": hosts,
        }
        print(json.dumps(out, indent=2))
    else:
        print(
            f"{spread.qdir}: on {len(hosts)} hosts, "
            + ("followed" if following else "not followed")
        )
        for name, st in hosts.items():
            print(f"{name}: ", end="")
            if "error" in st:
                print(st["error"])
            else:
                queue_control.print_status(st)
    bad = any("error" in st for st in hosts.values())
    return EXIT_ERROR if bad else EXIT_OK


def stop(where: str, wait: float) -> int:
    """Stop following the queue, then every host's runner."""
    spread = Spread.load(_qdir(where))
    if queue_base.runner_alive(spread.qdir):
        rc = queue_control.stop_runner(spread.qdir, wait)
        if rc != EXIT_OK:
            return rc
    answers = _ask(spread, ["--stop", "QDIR"], timeout=wait + 120)
    failed = {
        n: p
        for n, p in answers.items()
        if isinstance(p, HostError) or p.returncode
    }
    for name in answers:
        if name not in failed:
            print(f"{name}: stopped")
    if failed:
        return _relay(failed)
    print(
        "Runs in the guests go on; continue with: "
        f"ltvm suite queue --resume {spread.qdir}"
    )
    return EXIT_OK


def set_limits(where: str, options: list[str]) -> int:
    """`--set`: the same limits on every host."""
    return _relay(_ask(Spread.load(_qdir(where)), ["--set", "QDIR", *options]))
