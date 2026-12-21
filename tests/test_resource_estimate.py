"""The resource history and the shared pooling arithmetic."""

import json
from pathlib import Path

import pytest

from ltvm_pkg import disk_floor, disk_usage, mem_packing, mem_pool, mem_watch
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


def test_fork_history_keeps_memory_cpu_and_disk_apart(tmp_path: Path) -> None:
    history = disk_usage.History(tmp_path / "timings.disk.json")
    ordinary = {
        "memory": re.Estimate(600, 20, 640),
        "cpu": re.Estimate(1.1, 0.1, 1.4),
        "data": re.Estimate(700, 40, 800),
    }
    fork = {
        "memory": re.Estimate(340, 20, 390),
        "cpu": re.Estimate(0.6, 0.1, 0.8),
        "data": re.Estimate(60, 5, 70),
    }
    history.record_job("shape", "sanity", ordinary)
    assert history.forecast("shape", ["sanity"], kind="fork") == {}
    history.record_job("shape", "sanity", fork, kind="fork")
    assert history.forecast("shape", ["sanity"]) == ordinary
    assert history.forecast("shape", ["quota"], kind="fork") == fork


@pytest.mark.parametrize(
    "key, path, forked",
    [
        ("digest", "/cache/digest", True),
        ("digest", "cache/digest", False),
        ("different", "/cache/digest", False),
    ],
)
def test_memory_forecast_validates_fork_identity(
    tmp_path: Path, key: str, path: str, forked: bool
) -> None:
    rec = {
        "name": "vm",
        "resource_forecast": {"memory": [340, 20, 390]},
        "fork_key": key,
        "fork_path": path,
    }
    (tmp_path / "queue.json").write_text(json.dumps({"vms": [rec]}))
    forecast = mem_watch.forecasts(f"suite-queue:{tmp_path}")["vm"]

    assert forecast.forked is forked
    assert forecast.memory == re.Estimate(340, 20, 390)
