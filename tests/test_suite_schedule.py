import math
from pathlib import Path

import pytest

from ltvm_pkg import (
    admission,
    disk_reserve,
    guest_reclaim,
    host_memory,
    mem_packing,
    mem_pool,
    resource_estimate,
    suite_plan,
)
from ltvm_pkg import suite_schedule as sched
from ltvm_pkg.queue_job import Job

# tests/conftest.py stubs it for every test; this is the real one.
_real_host = sched.host


def _job(
    name: str,
    seconds: float,
    mem: int,
    kind: str = "single",
    **resources: float,
) -> sched.Job:
    return sched.Job(
        Job(id=name, suite=name, est=seconds),
        kind,
        sched.Demand(kind, mem, resources.get("cpu", 1), 1),
        0,
    )


def test_a_blocked_cluster_has_an_easy_reservation() -> None:
    host = sched.Host(12, 12, 12, {}, {})
    gang = _job("gang", 100, 10, "cluster")
    long = _job("long", 40, 3)
    short = _job("short", 20, 3)
    active = [sched.Allocation(sched.Demand("single", 6, 1, 1), 30)]
    assert sched.choose([gang, long, short], active, host) is short
    assert sched.choose([gang, long], active, host) is None
    assert sched.choose([gang, long, short], [], host) is gang


def test_backfill_can_overlap_if_the_cluster_keeps_its_room() -> None:
    host = sched.Host(12, 12, 12, {}, {})
    gang = _job("gang", 100, 10, "cluster")
    small = _job("small", 40, 2)
    active = [sched.Allocation(sched.Demand("single", 6, 1, 1), 30)]
    assert sched.choose([gang, small], active, host) is small


def test_a_duration_quantile_can_rule_out_backfill() -> None:
    host = sched.Host(12, 12, 12, {}, {})
    gang = _job("gang", 100, 10, "cluster")
    short = _job("short", 20, 3)
    short.entry.spread = 11
    active = [sched.Allocation(sched.Demand("single", 6, 1, 1), 30)]
    assert sched.choose([gang, short], active, host) is None


def test_nothing_waits_for_an_allocation_without_an_end() -> None:
    """A machine that could not be destroyed: up, with no job to end."""
    left = sched.Allocation(sched.Demand("single", 4, 1, 1), math.inf)
    big = _job("big", 100, 10)
    gang = _job("gang", 50, 7, "cluster")
    host = sched.Host(12, 12, 12, {}, {})
    # Tried alone, as on an empty host, while no cap is reached.
    assert sched.choose([big], [left], host) is big
    host = sched.Host(12, 12, 12, {}, {"single": 1})
    assert sched.choose([big], [left], host) is None
    # What fits beside it still does, and a cluster's room is found at a
    # running job's end with it still there.
    active = [left, sched.Allocation(sched.Demand("cluster", 6, 1, 1), 30)]
    host = sched.Host(12, 12, 12, {}, {})
    one, two = _job("one", 40, 1), _job("two", 40, 2)
    assert sched.choose([gang, two], active, host) is None
    assert sched.choose([gang, two, one], active, host) is one


def test_disk_cpu_and_machine_caps_all_count() -> None:
    host = sched.Host(20, 3, 8, {"/": 10, "/data": 9}, {"cluster": 1})
    c = sched.Demand("cluster", 8, 1, 2, {"/": 6, "/data": 6})
    assert host.fits([c])
    assert not host.fits([c, sched.Demand("single", 2, 3, 1)])
    assert not host.fits([c, sched.Demand("single", 2, 1, 7)])
    assert not host.fits([c, sched.Demand("single", 2, 1, 1, {"/data": 4})])
    assert not host.fits([c, sched.Demand("cluster", 2, 1, 1)])


def test_shared_disk_claims_pool_by_machine_and_filesystem() -> None:
    root, data = Path("/rootfs"), Path("/data")
    estimate = resource_estimate.Estimate(10, 3, 20)
    machine = disk_reserve.Machine(
        "vm", ("vm",), root, 30, data, 2, root_estimate=estimate
    )
    host = sched.Host(
        4096,
        4,
        8,
        {"/": 30, "/data": 4},
        {},
        disk_paths={root: "/", data: "/data"},
        disk_k=2,
    )
    demand = host.demand("single", 1, 1024, 2, False, machine)
    assert demand.disk_mean("/") == 10
    assert host.fits([demand, demand])
    assert not host.fits([demand, demand, demand])


def test_projection_reuses_machines_and_shifts_room_to_clusters() -> None:
    host = sched.Host(12, 12, 12, {}, {})
    cluster = _job("cluster", 100, 8, "cluster")
    single = _job("single", 60, 4)
    short = _job("short", 10, 4)
    short.setup = 100
    tail = _job("tail", 45, 6, "cluster")
    result = sched.project([single, short, cluster, tail], host, 0)
    assert result == {
        "finish_s": 145,
        "timeline": [
            {"at_s": 0, "shapes": {"cluster": 1, "single": 1}},
            {"at_s": 70, "shapes": {"cluster": 1}},
            {"at_s": 145, "shapes": {}},
        ],
    }


def test_projection_keeps_an_idle_machine_until_another_job_finishes() -> None:
    host = sched.Host(12, 12, 12, {}, {})
    resident = _job("resident", 60, 2)
    blocker = _job("blocker", 100, 8, "cluster")
    tail = _job("tail", 15, 8)
    tail.setup = 100
    assert sched.project([resident, blocker, tail], host, 0) == {
        "finish_s": 115,
        "timeline": [
            {"at_s": 0, "shapes": {"cluster": 1, "single": 1}},
            {"at_s": 100, "shapes": {"single": 1}},
            {"at_s": 115, "shapes": {}},
        ],
    }


def test_timewarp_rates_survive_timing_updates(tmp_path: Path) -> None:
    path = tmp_path / "timings.json"
    store = suite_plan.TimingStore(path)
    store.record_timewarp_rate("suite", 2.125)
    store.record(
        "ldiskfs",
        [
            {
                "name": "sanity",
                "subtests": [
                    {"name": "test_1", "status": "PASS", "duration": 9}
                ],
            },
        ],
    )
    suite_plan.TimingStore(path).record_timewarp_rate("suite", 1.25)
    assert store.durations("ldiskfs", "sanity") == {"1": [9]}
    assert store.timewarp_rates() == {"suite": [2.125, 1.25]}


def test_host_uses_observed_working_sets_for_its_own_guests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packing = mem_packing.Packing(0.5, 4, 5, mode="pooled")
    monkeypatch.setattr(
        host_memory,
        "guest_memory_budget",
        lambda: host_memory.MemoryBudget(32768, "MemTotal", 4096, 4, packing),
    )
    monkeypatch.setattr(
        host_memory, "live_memory", lambda: host_memory.LiveMemory(16384)
    )
    # macOS also caps the room at a share of all of the host's memory
    monkeypatch.setattr(host_memory, "_read_meminfo_mb", lambda key: 32768)
    monkeypatch.setattr(host_memory, "watch_reserve", lambda total: 4096)
    monkeypatch.setattr(admission, "_running_vms", lambda: [])
    monkeypatch.setattr(mem_packing, "cpu_busy", lambda window: 0.0)
    monkeypatch.setattr(guest_reclaim, "site_default", lambda: True)
    guests = [
        mem_pool.Guest(
            f"vm{i}",
            2048,
            1024,
            "single",
            True,
            False,
            600,
            owner="this queue",
            reclaim=True,
        )
        for i in range(3)
    ]
    monkeypatch.setattr(
        admission, "pooled_inputs", lambda packing: (guests, [], True)
    )

    cap = _real_host(85, "this queue", {}, {})

    assert cap.mem == int((16384 + 3 * 1024 - 4096) * 0.85)
    assert cap.demand("single", 1, 2048, 4, False, None).mem == 1024


def test_what_the_host_lacks_is_named() -> None:
    host = sched.Host(10, 2, 8, {"/d": 5}, {"cluster": 1})
    one = sched.Demand("cluster", 6, 1, 4, {"/d": 3})
    assert host.lacks([one]) == {}
    assert set(host.lacks([one, one])) == {"limit", "memory", "disk"}
    assert set(host.lacks([one, one, one])) == {
        "limit",
        "memory",
        "cpu",
        "disk",
    }
