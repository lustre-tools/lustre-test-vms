"""suite_queue: a suite that needs more OSTs than its shape has gets a
copy of the shape with them (suite_shape.fit)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from tests.test_suite_plan import _script, _tree

CFG: dict[str, Any] = {"vcpus": 4, "mem": 2560, "mdt_disks": 1, "ost_disks": 2}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


class TestFit:
    def test_other_suites_keep_their_shape(self) -> None:
        shapes = ss.shapes_from_args([], CFG)
        assert ss.fit("sanity", "single", shapes) == "single"
        assert set(shapes) == {"single", "cluster"}

    def test_sanity_ec_gets_eight_osts(self) -> None:
        shapes = ss.shapes_from_args([], CFG)
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"
        s = shapes["single-osts8"]
        assert s == {**shapes["single"], "osts": 8}
        # Its timings are its own, not the 2-OST VM's.
        assert ss.tag(s, CFG) == "single:osts=8"
        ops = sq.Ops({**CFG, "shapes": shapes}, Path("/q"))
        argv = ops.create_argv("v", "single-osts8")
        assert argv[argv.index("--ost-disks") + 1] == "8"
        # Asked again, the same shape.
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"

    def test_a_cluster_spreads_them_over_its_oss_hosts(self) -> None:
        shapes = ss.shapes_from_args(
            ["two=cluster:oss=2", "three=cluster:oss=3"], CFG
        )
        assert ss.fit("sanity-ec", "cluster", shapes) == "cluster-osts8"
        assert shapes["cluster-osts8"]["osts"] == 8
        assert ss.fit("sanity-ec", "two", shapes) == "two"
        assert ss.fit("sanity-ec", "three", shapes) == "three"
        shapes = ss.shapes_from_args(["three=cluster:oss=3,osts=2"], CFG)
        assert ss.fit("sanity-ec", "three", shapes) == "three-osts3"

    def test_a_shape_with_enough_is_used_as_it_is(self) -> None:
        shapes = ss.shapes_from_args(["big=single:osts=10"], CFG)
        assert ss.fit("sanity-ec", "big", shapes) == "big"

    def test_a_name_taken_by_another_shape(self) -> None:
        shapes = ss.shapes_from_args(["single-osts8=single:osts=8"], CFG)
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"
        shapes = ss.shapes_from_args(["single-osts8=single:mdts=2"], CFG)
        with pytest.raises(ss.ShapeError):
            ss.fit("sanity-ec", "single", shapes)


class TestQueue:
    def _run(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        *extra: str,
    ) -> dict[str, Any]:
        tree = _tree(
            tmp_path,
            {
                "sanity-ec.sh": _script(["1a", "1b", "41q"]),
                "sanity.sh": _script(["1", "2"]),
            },
        )
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "--lustre-tree",
                str(tree),
                "--dry-run",
                "--no-ci",
                "--json",
                *extra,
            ]
        )
        assert sq.cmd_suite_queue(args) == 0
        return json.loads(capsys.readouterr().out)

    def test_sanity_ec_runs_on_eight_osts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "sanity-ec", "sanity")
        by = {j["suite"]: j["shape"] for j in out["jobs"]}
        assert by == {"sanity-ec": "single-osts8", "sanity": "single"}
        assert out["config"]["shapes"]["single-osts8"]["osts"] == 8
        assert out["config"]["shapes"]["single"]["osts"] == 2

    def test_on_a_named_shape_and_split(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "subsets.json"
        f.write_text(
            json.dumps({"sanity-ec": {"single": ["1a", "1b"], "cluster": []}})
        )
        out = self._run(
            tmp_path,
            capsys,
            "sanity-ec",
            "--subtests-file",
            str(f),
            "--subtests-key",
            "split",
        )
        jobs = {j["shape"]: j["tests"] for j in out["jobs"]}
        assert jobs == {"single-osts8": ["1a", "1b"], "cluster-osts8": ["41q"]}
        assert out["config"]["shapes"]["cluster-osts8"]["osts"] == 8
        # The subtest in no list is still reported against the cluster.
        assert out["unclassified"] == {"sanity-ec": ["41q"]}

    def test_a_clash_is_refused(self, tmp_path: Path) -> None:
        shapes = ss.shapes_from_args(["single-osts8=single:mdts=2"], CFG)
        specs = [sp.SuiteSpec("sanity-ec", [], "single", "single")]
        with pytest.raises(sp.PlanError):
            sq.fit_shapes(specs, {"shapes": shapes, "default_shape": "single"})
