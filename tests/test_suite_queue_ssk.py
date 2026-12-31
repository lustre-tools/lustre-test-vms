"""suite_queue: subtests that need shared keys run on a cluster with
SHARED_KEY=true, and skip with a note when the build has none."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, queue_plan, suite_fork, suite_needs
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_job import Job
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _script, _tree

HEADER = """\
# ---
# summary: shared key only
# requires:
#   security: [ssk]
# ...
test_2() { :; }
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.setattr(ss, "kdump_mem", lambda: 0)
    monkeypatch.setitem(ss.SUBTEST_NEEDS, "fixture", {"3": "ssk"})


def _plan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    header: str = HEADER,
    *options: str,
) -> tuple[dict[str, Any], str]:
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": _script(["1", "3", "4"]),
            "fixture.d/test_2.ltsh": header,
        },
    )
    argv = ["suite", "queue", "fixture", "--lustre-tree", str(tree)]
    args = ltvm.build_parser().parse_args(
        [*argv, *options, "--dry-run", "--json"]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    out, err = capsys.readouterr()
    return json.loads(out), err


def _by_test(plan: dict[str, Any]) -> dict[str, str]:
    return {t: j["shape"] for j in plan["jobs"] for t in j["tests"]}


@pytest.mark.parametrize("security", ["[ssk]", "gss"])
def test_shared_key_subtests_get_a_cluster(
    security: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_plan, "ssk_shape_problem", lambda *_: None)
    plan, err = _plan(tmp_path, capsys, HEADER.replace("[ssk]", security))
    where = _by_test(plan)
    assert where["1"] == where["4"] == "single"
    assert where["3"] == "single-ssk"
    assert where["2"] not in ("single", "cluster")
    assert "will skip" not in err


def test_without_shared_keys_they_stay_and_are_named(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        queue_plan, "ssk_shape_problem", lambda *_: "no keys here"
    )
    plan, err = _plan(tmp_path, capsys, HEADER, "-v")
    assert set(_by_test(plan).values()) == {"single"}
    assert "2 shared key subtests will skip, no keys here" in err
    assert "fixture 2" in err and "fixture 3" in err


@pytest.mark.parametrize("security", ["none", "krb5"])
def test_other_security_gets_no_keys(
    security: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_plan, "ssk_shape_problem", lambda *_: None)
    plan, err = _plan(tmp_path, capsys, HEADER.replace("[ssk]", security), "-v")
    assert _by_test(plan)["2"] == "single"
    assert ("krb5 needs a cluster with a KDC" in err) == (security == "krb5")


def test_the_staged_build_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "staging"
    monkeypatch.setattr(queue_plan, "_own_staging", lambda *_: staging)
    assert queue_plan.ssk_shape_problem({}, {}) is None
    (staging / "usr/sbin").mkdir(parents=True)
    assert "lgss_sk" in str(queue_plan.ssk_shape_problem({}, {}))
    (staging / "usr/sbin/lgss_sk").touch()
    assert queue_plan.ssk_shape_problem({}, {}) is None
    monkeypatch.setattr(queue_plan, "_own_staging", lambda *_: "no build")
    assert queue_plan.ssk_shape_problem({}, {}) == "no build"


def test_only_the_shared_key_machines_have_keys() -> None:
    shapes = ss.shapes_from_args([], {})
    name = ss.fit_need("single", ss.parse_need("ssk"), shapes)
    assert name == "single-ssk"
    c = shapes[name]
    assert (c["kind"], c["servers"], c["clients"]) == (
        ss.CLUSTER,
        "separate",
        1,
    )
    assert "SHARED_KEY=true" in ss.env(c)
    assert not any("SHARED_KEY" in e for e in ss.env(shapes["single"]))
    assert ss.tag(c, {}) != ss.tag({**c, "ssk": 0}, {})
    job = Job(id="1", suite="sanity-sec")
    assert suite_fork.group(c, job) != suite_fork.group({**c, "ssk": 0}, job)


def test_a_header_puts_keys_on_a_plain_cluster(tmp_path: Path) -> None:
    tree = _tree(tmp_path, {"a.d/test_2.ltsh": HEADER})
    needs = suite_needs.read(tree, "a")["2"]
    cfg: dict[str, Any] = {"shapes": ss.shapes_from_args([], {})}
    name = suite_needs.fit("a", "cluster", needs, cfg)
    assert name
    assert cfg["shapes"][name] == {**cfg["shapes"]["cluster"], "ssk": 1}


def test_a_header_replaces_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(
        tmp_path,
        {
            "a.d/test_2.ltsh": HEADER,
            "b.d/test_2.ltsh": HEADER.replace("[ssk]", "none"),
        },
    )
    for suite in ("a", "b"):
        monkeypatch.setitem(ss.SUBTEST_NEEDS, suite, {"2": "ssk"})
    a = suite_needs.read(tree, "a")["2"]
    b = suite_needs.read(tree, "b")["2"]
    assert suite_needs.legacy_items("a", "2", a) == []
    assert suite_needs.differences("a", "2", a) == []
    assert suite_needs.differences("b", "2", b) == ["security (subtest = 1)"]
    assert not suite_needs.wants_ssk("b", "2", b)
