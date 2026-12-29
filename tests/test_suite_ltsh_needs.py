"""Queue placement from the headers in the selected Lustre tree."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, suite_needs, suite_shape
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _script, _tree


def test_header_defaults_and_overrides(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path,
        {
            "sanity.d/test_1.ltsh": """\
# ---
# requires:
#   mdtcount: '>= 2'
#   ostcount: 08
#   memory: 2097152
#   fstype: [ldiskfs, zfs]
# fills: [ost]
# subtests:
#   1a:
#     summary: one
#     requires:
#       mdtcount: '<= 1'
#       remote_client: true
#     fills: []
#   1b: two
# ...
test_1a() { :; }
test_1b() { :; }
""",
            "sanity.d/test_2.ltsh": """\
# ---
# requires:
#   nics: '>= 2'
# ...

# ---
# summary: three
# requires:
#   devices:
#     - pi
#   mdt_size: 1048576
#   ost_size: 512M
#   target_size: 2G
# fills: [mdt]
# ...
# Other comments between the header and function are allowed.

test_2a() { :; }
""",
        },
    )
    needs = suite_needs.read(tree, "sanity")
    assert needs["1a"].counts == {
        "mdts": suite_needs.Count("<=", 1),
        "osts": suite_needs.Count(">=", 8),
    }
    assert needs["1a"].remote
    assert needs["1a"].memory == 2048
    assert needs["1a"].fstype == ["ldiskfs", "zfs"]
    assert needs["1a"].fills == []
    assert needs["1b"].counts["mdts"] == suite_needs.Count(">=", 2)
    assert needs["1b"].fills == ["ost"]
    assert needs["2a"].nics == suite_needs.Count(">=", 2)
    assert needs["2a"].devices == ["pi"]
    assert needs["2a"].sizes == {
        "mdt_size": 1 << 30,
        "ost_size": 512 << 20,
        "target_size": 2 << 30,
    }


def test_queue_reads_needs_and_reports_conflicts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.setattr(suite_shape, "kdump_mem", lambda: 0)
    monkeypatch.setitem(
        suite_shape.SUBTEST_NEEDS,
        "fixture",
        {"1": "mdts>=4", "9": "mdts>=4"},
    )
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": _script(["9"]),
            "fixture.d/test_1.ltsh": """\
# ---
# summary: small cluster
# requires:
#   mdtcount: '== 3'
#   ostcount: '<= 2'
#   mdsnodes: 3
#   ossnodes: '!= 0'
#   clientcount: '> 1'
#   remote_client: true
#   memory: 3G
#   nics: 2
#   mgs: separate
#   fstype: [ldiskfs]
#   ost_size: 2G
# fills: [ost]
# ...
test_1() { :; }
""",
            "fixture.d/test_2.ltsh": """\
# ---
# summary: second filesystem
# requires:
#   devices: [fs2]
#   mdt_size: 1G
# ...
test_2() { :; }
""",
            "fixture.d/test_3.ltsh": """\
# ---
# summary: PI
# requires:
#   devices: [t10pi]
#   target_size: 3G
# ...
test_3() { :; }
""",
            "fixture.d/test_4.ltsh": """\
# ---
# summary: ZFS only
# requires:
#   fstype: [zfs]
#   ost_size: 100G
# ...
test_4() { :; }
""",
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "fixture",
            "--lustre-tree",
            str(tree),
            "--dry-run",
            "--no-ci",
            "--disk-size",
            "500M",
            "--json",
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert ".ltsh requirements override for 1 subtest" in captured.err
    shapes = out["config"]["shapes"]
    jobs = {t: j for j in out["jobs"] for t in j["tests"]}
    cluster = shapes[jobs["1"]["shape"]]
    assert cluster["kind"] == "cluster"
    assert cluster["mds"] == 3 and cluster["mdts"] == 1
    assert cluster["oss"] == 1 and cluster["osts"] == 2
    assert cluster["clients"] == 2 and cluster["mem"] >= 3072
    assert cluster["nics"] == 2 and cluster["mgs"] == "separate"
    assert cluster["disk"] == "2048M"
    assert jobs["1"]["fills"] == {"1": ["ost"]}
    fs2 = shapes[jobs["2"]["shape"]]
    assert fs2["fs2"] == 1 and fs2["disk"] == "1024M"
    pi = shapes[jobs["3"]["shape"]]
    assert pi["ost_pi"] == "4096" and pi["disk"] == "3072M"
    assert jobs["4"]["shape"] == "single"
    legacy = shapes[jobs["9"]["shape"]]
    assert legacy["mdts"] == 4 and legacy["osts"] == 4


def test_queue_overrides_only_stated_fields(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.setattr(suite_shape, "kdump_mem", lambda: 0)
    monkeypatch.setitem(suite_shape.SUITE_MEM, "sanity-ec", 3072)
    monkeypatch.setitem(
        suite_shape.SUBTEST_NEEDS,
        "sanity-ec",
        {"4": "mdts>=4,disk>=5G", "7": "remote"},
    )
    tree = _tree(
        tmp_path,
        {
            "sanity-ec.sh": _script(["9"]),
            "sanity-ec.d/test_1.ltsh": """\
# ---
# summary: header lowers OST minimum
# requires:
#   ostcount: 3
# ...
test_1() { :; }
""",
            "sanity-ec.d/test_2.ltsh": """\
# ---
# summary: remote client and two OSS hosts
# requires:
#   remote_client: true
#   ossnodes: 2
# ...
test_2() { :; }
""",
            "sanity-ec.d/test_3.ltsh": """\
# ---
# summary: an OST upper bound overrides the suite minimum
# requires:
#   ostcount: '<= 3'
# ...
test_3() { :; }
""",
            "sanity-ec.d/test_4.ltsh": """\
# ---
# summary: header replaces one legacy field
# requires:
#   mdtcount: 3
# ...
test_4() { :; }
""",
            "sanity-ec.d/test_5.ltsh": """\
# ---
# summary: header leaves both suite floors in effect
# requires:
#   client_version: 2.17.0
# ...
test_5() { :; }
""",
            "sanity-ec.d/test_6.ltsh": """\
# ---
# summary: header lowers the memory minimum
# requires:
#   memory: 2G
# ...
test_6() { :; }
""",
            "sanity-ec.d/test_7.ltsh": """\
# ---
# summary: inherit the legacy remote client and both suite floors
# requires:
#   nics: 2
# ...
test_7() { :; }
""",
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "sanity-ec",
            "--lustre-tree",
            str(tree),
            "--dry-run",
            "--no-fork",
            "-v",
            "--no-ci",
            "--json",
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    shapes = out["config"]["shapes"]
    jobs = {t: j for j in out["jobs"] for t in j["tests"]}
    assert jobs["5"] is jobs["9"]
    base = shapes[jobs["5"]["shape"]]
    assert base["osts"] == 8 and base["mem"] == 3072
    lower_osts = shapes[jobs["1"]["shape"]]
    assert lower_osts["osts"] == 4 and lower_osts["mem"] == 3072
    remote = shapes[jobs["2"]["shape"]]
    assert remote["kind"] == "cluster" and remote["oss"] == 2
    assert remote["oss"] * remote["osts"] >= 8 and remote["mem"] == 3072
    assert shapes[jobs["3"]["shape"]]["osts"] == 3
    legacy = shapes[jobs["4"]["shape"]]
    assert legacy["mdts"] == 3 and legacy["disk"] == "5G"
    lower_mem = shapes[jobs["6"]["shape"]]
    assert lower_mem["osts"] == 8 and lower_mem["mem"] == 2176
    inherited = shapes[jobs["7"]["shape"]]
    assert inherited["kind"] == "cluster" and inherited["nics"] == 2
    assert inherited["osts"] == 8 and inherited["mem"] == 3072
    notes = captured.err.splitlines()
    assert any("requirements override for 4 subtest" in n for n in notes)
    assert any(
        line.lstrip().startswith("sanity-ec 1:") and "ostcount" in line
        for line in notes
    )
    assert any(
        line.lstrip().startswith("sanity-ec 3:") and "ostcount" in line
        for line in notes
    )
    assert any(
        line.lstrip().startswith("sanity-ec 4:") and "mdtcount" in line
        for line in notes
    )
    assert any(
        line.lstrip().startswith("sanity-ec 6:") and "memory" in line
        for line in notes
    )
    assert all("disk" not in line for line in notes)


@pytest.mark.parametrize(
    "expr,have,want",
    [
        ("2", 1, 2),
        ("<= 1", 3, 1),
        ("> 3", 3, 4),
        ("< 3", 3, 2),
        ("== 2", 3, 2),
        ("!= 2", 2, 1),
    ],
)
def test_count_operators(expr: str, have: int, want: int) -> None:
    assert suite_needs.Count.parse("mdtcount", expr).fit(have) == want


def test_bad_header_preserves_the_file_error(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path,
        {
            "fixture.d/test_group.ltsh": """\
# ---
# subtests:
#   1: valid subtest
# ...
test_1() { :; }
# ---
# requires:
#   mdtcount: [3
# ...
test_2() { :; }
"""
        },
    )
    needs = suite_needs.read(tree, "fixture")
    assert set(needs) == {"1", "2"}
    for entry in needs.values():
        assert entry.header is not None
        assert any("unsupported flow value" in e for e in entry.header.errors)


def test_queue_rejects_invalid_fitted_pi_layout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        suite_shape.PRESETS, suite_shape.PI, "single:osts=2,ost_pi=mixed"
    )
    tree = _tree(
        tmp_path,
        {
            "sanity.sh": _script([]),
            "sanity.d/test_77a.ltsh": """\
# ---
# summary: one OST does not make a mixed PI layout
# requires:
#   ostcount: '<= 1'
# ...
test_77a() { :; }
""",
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "sanity",
            "--lustre-tree",
            str(tree),
            "--dry-run",
            "--no-ci",
            "--json",
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["jobs"] == []
    assert out["excluded"][0]["status"] == "SKIP"
    assert "requires at least two OSTs" in out["excluded"][0]["reason"]


def test_header_replaces_only_stated_cluster_settings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        suite_shape.SUBTEST_NEEDS,
        "fixture",
        {
            "1": "cluster:mds=2,oss=3,clients=4",
            "2": "cluster:mds=2,oss=3,clients=4",
        },
    )
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": _script([]),
            "fixture.d/test_1.ltsh": """\
# ---
# requires:
#   mdsnodes: 1
# summary: one MDS node
# ...
test_1() { :; }
""",
            "fixture.d/test_2.ltsh": """\
# ---
# requires:
#   ossnodes: '== 2'
# summary: two OSS nodes
# ...
test_2() { :; }
""",
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "fixture",
            "--lustre-tree",
            str(tree),
            "--dry-run",
            "--no-fork",
            "--no-ci",
            "--json",
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    placed = {
        test: out["config"]["shapes"][job["shape"]]
        for job in out["jobs"]
        for test in job["tests"]
    }
    assert tuple(placed["1"][k] for k in ("mds", "oss", "clients")) == (1, 3, 4)
    assert tuple(placed["2"][k] for k in ("mds", "oss", "clients")) == (2, 2, 4)
    assert captured.err.splitlines() == [
        "note: .ltsh requirements override for 2 subtest(s)",
    ]


@pytest.mark.parametrize(
    "sizes,overrides,fields",
    [
        ({"mdt_size": 1 << 30}, False, ""),
        ({"ost_size": 5 << 30}, False, ""),
        ({"target_size": 5 << 30}, True, ""),
        ({"target_size": 1 << 30}, True, "target_size"),
        ({"mdt_size": 1 << 30, "ost_size": 2 << 30}, True, "mdt_size/ost_size"),
    ],
)
def test_disk_reports_follow_legacy_bound_replacement(
    monkeypatch: pytest.MonkeyPatch,
    sizes: dict[str, int],
    overrides: bool,
    fields: str,
) -> None:
    monkeypatch.setitem(suite_shape.SUBTEST_NEEDS, "fixture", {"1": "disk>=5G"})
    needs = suite_needs.Needs(sizes=sizes, fields=frozenset(sizes))
    assert suite_needs.legacy_items("fixture", "1", needs) == (
        [] if overrides else [("disk", ">=", "5G")]
    )
    assert suite_needs.differences("fixture", "1", needs) == (
        [f"{fields} (subtest >= 5G)"] if fields else []
    )


@pytest.mark.parametrize("kdump", [0, 512])
def test_memory_reports_compare_vm_ram(
    monkeypatch: pytest.MonkeyPatch, kdump: int
) -> None:
    monkeypatch.setattr(suite_shape, "kdump_mem", lambda: kdump)
    monkeypatch.setitem(
        suite_shape.SUBTEST_NEEDS, "fixture", {"1": "mem>=2560"}
    )
    monkeypatch.setitem(suite_shape.SUITE_MEM, "fixture", 2560)
    needs = suite_needs.Needs(memory=2432, fields=frozenset({"memory"}))
    assert suite_needs.differences("fixture", "1", needs) == []
    needs.memory = 2560
    assert len(suite_needs.differences("fixture", "1", needs)) == 2


def _fit(
    spec: str, requires: dict[str, object], **cfg: object
) -> dict[str, Any]:
    needs = suite_needs._needs({"requires": requires}, {})
    base = {"kind": "single", **suite_shape.single_default({})}
    if spec:
        base = suite_shape.parse(spec, {})
    config = {"shapes": {"base": base}, **cfg}
    name = suite_needs.fit("sanity-lnet", "base", needs, config)
    return config["shapes"][name or "base"]


@pytest.mark.parametrize("key", ["remote_mds", "remote_ost", "remote_client"])
def test_a_remote_server_makes_a_cluster(key: str) -> None:
    assert _fit("", {key: "true"})["kind"] == "cluster"
    assert _fit("", {key: "false"})["kind"] == "single"
    with pytest.raises(ValueError, match=key):
        _fit("", {key: "1"})


@pytest.mark.parametrize(
    ("spec", "count", "clients"),
    [
        ("", "1", 1),
        ("", "2", 2),
        ("", "3", 3),
        ("", "== 2", 2),
        ("cluster:clients=1", "2", 1),
        ("cluster:clients=1", "3", 2),
        ("cluster:clients=1,mgs=separate", "3", 1),
        ("cluster:clients=3", "2", 3),
        ("cluster:clients=3", "== 2", 1),
    ],
)
def test_remote_nodes_counts_servers_and_other_clients(
    spec: str, count: str, clients: int
) -> None:
    got = _fit(spec, {"remote_nodes": count})
    assert (got["kind"], got["clients"]) == ("cluster", clients)


def test_remote_nodes_that_no_machine_has_are_refused() -> None:
    assert _fit("", {"remote_nodes": "== 0"})["kind"] == "single"
    with pytest.raises(suite_shape.ShapeError, match="remote_nodes"):
        _fit("cluster:clients=1", {"remote_nodes": "== 1"})
    with pytest.raises(suite_shape.ShapeError, match="remote_nodes"):
        _fit("", {"remote_nodes": "3", "clientcount": "== 1"})


@pytest.mark.parametrize(
    ("spec", "kinds", "failover"),
    [
        ("", ["mds", "ost"], "mds+oss"),
        ("", ["mds"], "mds"),
        ("cluster:failover=mds", ["ost"], "mds+oss"),
    ],
)
def test_failover_gives_the_named_servers_a_partner(
    spec: str, kinds: list[str], failover: str
) -> None:
    got = _fit(spec, {"failover": kinds})
    assert got["failover"] == failover and got["servers"] == "separate"
    with pytest.raises(ValueError, match="failover"):
        _fit("", {"failover": ["oss"]})


def test_ipv6_takes_the_nics_that_have_an_address() -> None:
    got = _fit("", {"ipv6": "true", "nettype": ["tcp"]})
    assert (got["kind"], got["nics"]) == ("single", 2)
    assert _fit("", {"ipv6": "false"})["nics"] == 1
