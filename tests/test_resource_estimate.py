"""The resource history and the shared pooling arithmetic."""

import json
from pathlib import Path

import pytest

from ltvm_pkg import disk_floor, disk_usage, mem_packing, mem_pool
from ltvm_pkg import resource_estimate as re


def test_time_weighted_jobs_and_intervals(tmp_path: Path) -> None:
    usage = re.summarize(
        [
            {"t": 0, "root": 0, "memory": 300},
            {"t": 10, "root": 100, "data": 70, "memory": 300, "cpu": 2},
            {"t": 30, "root": 100, "memory": 300, "cpu": 0.5},
        ]
    )
    assert usage["root"].mean == pytest.approx(250 / 3)
    assert usage["root"].spread == pytest.approx(50 / 3**0.5)
    assert usage["root"].peak == 100
    assert usage["memory"] == re.Estimate(300, 0, 300)
    assert usage["cpu"] == re.Estimate(1, 0.5**0.5, 2)
    assert "data" not in usage

    path = tmp_path / "timings.disk.json"
    first, second = disk_usage.History(path), disk_usage.History(path)
    first.record_job("shape", "sanity", usage)
    second.record_job("shape", "quota", {"root": re.Estimate(50, 0, 50)})
    forecasts = disk_usage.History(path)
    assert forecasts.forecast("shape", ["sanity"]) == usage
    fallback = forecasts.forecast("shape", ["other"])
    assert fallback["root"].mean == pytest.approx(200 / 3)
    assert fallback["root"].peak == 100
    assert not forecasts.forecast("other", ["sanity"])


def test_memory_history_uses_one_pool() -> None:
    packing = mem_packing.Packing(0.5, 4.0, 5.0, mode="pooled")
    estimate = re.Estimate(320, 30, 430)
    guests = [
        mem_pool.Guest("held", 2048, 420, evictable=True, memory=estimate),
        mem_pool.Guest("short", 2048, 260, evictable=True, memory=estimate),
    ]
    room = mem_pool.plan(
        8192,
        0,
        guests,
        [],
        [(2048, mem_pool.SINGLE, False, True)],
        packing,
        True,
        new_memory=estimate,
    )
    assert room.need == 320
    assert room.growth == 60
    assert room.margin == pytest.approx(
        re.pool_margin([900] * 3, packing.k)
        + mem_pool.RISE_MB_S * packing.react * 3**0.5,
        abs=1,
    )


@pytest.mark.parametrize(
    "invalid", [[], {"shape": []}, {"shape": {"ordinary": []}}]
)
def test_record_job_repairs_invalid_history_groups(
    tmp_path: Path, invalid: object
) -> None:
    path = tmp_path / "history.json"
    path.write_text(
        json.dumps({"shape": [], "resource_samples": invalid, "other": {}})
    )
    history = disk_usage.History(path)
    usage = {"root": re.Estimate(100, 20, 150)}
    history.record_job(
        "shape", "sanity", usage, legacy_peak=disk_floor.Growth(150, 30)
    )

    assert history.forecast("shape", ["sanity"]) == usage
    assert history.estimate("shape", ["sanity"]) is not None
    assert history.samples["other"] == {}
