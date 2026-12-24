"""The Lustre part of `ltvm cluster status`."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from ltvm_pkg import cluster_lustre_state
from ltvm_pkg.vm_state import ClusterInfo


class TestParseTargets:
    DL = (
        "  0 UP osd-ldiskfs lustre-OST0000-osd lustre-OST0000-osd_UUID 4\n"
        "  1 UP ost OSS OSS_uuid 3\n"
        "  2 UP obdfilter lustre-OST0000 lustre-OST0000_UUID 5\n"
        "  3 UP obdfilter lustre-OST0001 lustre-OST0001_UUID 5\n"
    )
    RECOVERY = (
        "obdfilter.lustre-OST0000.recovery_status=\n"
        "status: COMPLETE\n"
        "recovery_start: 1792422111\n"
        "recovery_duration: 31\n"
        "completed_clients: 2/2\n"
        "obdfilter.lustre-OST0001.recovery_status=\n"
        "status: RECOVERING\n"
        "time_remaining: 120\n"
        "connected_clients: 1/2\n"
        "completed_clients: 0/2\n"
    )

    def test_each_target_gets_its_own_status(self) -> None:
        t = cluster_lustre_state.parse_targets(self.DL, self.RECOVERY)
        assert t == [
            {
                "target": "lustre-OST0000",
                "status": "COMPLETE",
                "recovery_duration": "31",
                "completed_clients": "2/2",
            },
            {
                "target": "lustre-OST0001",
                "status": "RECOVERING",
                "time_remaining": "120",
                "connected_clients": "1/2",
                "completed_clients": "0/2",
            },
        ]

    def test_a_one_line_status_follows_the_equals(self) -> None:
        t = cluster_lustre_state.parse_targets(
            "  2 UP obdfilter lustre-OST0000 lustre-OST0000_UUID 5\n",
            "obdfilter.lustre-OST0000.recovery_status=status: INACTIVE\n",
        )
        assert t == [{"target": "lustre-OST0000", "status": "INACTIVE"}]

    def test_mgs_has_no_recovery_status(self) -> None:
        t = cluster_lustre_state.parse_targets("  0 UP mgs MGS MGS 7\n", "")
        assert t == [{"target": "MGS"}]


def test_parse_imports_reads_each_block() -> None:
    text = (
        "osc.lustre-OST0000-osc-ffff0001.import=\n"
        "import:\n"
        "    name: lustre-OST0000-osc-ffff0001\n"
        "    target: lustre-OST0000_UUID\n"
        "    state: FULL\n"
        "    connection:\n"
        '       current_connection: "192.168.105.234@tcp"\n'
        "mdc.lustre-MDT0000-mdc-ffff0001.import=\n"
        "import:\n"
        "    target: lustre-MDT0000_UUID\n"
        "    state: DISCONN\n"
    )
    assert cluster_lustre_state.parse_imports(text) == [
        {
            "device": "lustre-OST0000-osc-ffff0001",
            "target": "lustre-OST0000_UUID",
            "state": "FULL",
            "current_connection": "192.168.105.234@tcp",
        },
        {
            "device": "lustre-MDT0000-mdc-ffff0001",
            "target": "lustre-MDT0000_UUID",
            "state": "DISCONN",
        },
    ]


def test_unreachable_nodes_are_not_waited_for() -> None:
    c = ClusterInfo(
        name="g",
        nodes=[
            {
                "name": "g-mds1",
                "roles": ["mgs", "mds"],
                "mdt_disks": 1,
                "ost_disks": 0,
                "ip": "10.0.0.10",
            }
        ],
    )
    with (
        patch.object(cluster_lustre_state.VMInfo, "load"),
        patch.object(cluster_lustre_state, "is_running", return_value=False),
    ):
        assert cluster_lustre_state._probe(c.get_nodes()[0]) == {
            "node": "g-mds1",
            "reachable": False,
        }


def test_a_missing_vm_is_unreachable() -> None:
    node = ClusterInfo(
        name="g",
        nodes=[
            {
                "name": "g-gone",
                "roles": ["oss"],
                "mdt_disks": 0,
                "ost_disks": 1,
                "ip": "10.0.0.11",
            }
        ],
    ).get_nodes()[0]
    with patch.object(
        cluster_lustre_state.VMInfo,
        "load",
        side_effect=cluster_lustre_state.VMNotFound("g-gone"),
    ):
        assert cluster_lustre_state._probe(node) == {
            "node": "g-gone",
            "reachable": False,
        }


def _cluster() -> ClusterInfo:
    """An MGS+MDS, an OSS with one OST and its failover partner, and a
    client."""
    return ClusterInfo(
        name="g",
        nodes=[
            {
                "name": "g-mds1",
                "roles": ["mgs", "mds"],
                "mdt_disks": 1,
                "ip": "10.0.0.10",
            },
            {"name": "g-oss1", "roles": ["oss"], "ost_disks": 1},
            {
                "name": "g-oss1b",
                "roles": ["failover"],
                "failover_for": "g-oss1",
            },
            {"name": "g-c1", "roles": ["client"]},
        ],
    )


def _imp(device: str, target: str, state: str = "FULL") -> dict[str, str]:
    return {"device": device, "target": target, "state": state}


def _rows(
    ost_on: str = "g-oss1",
    ost_status: str = "COMPLETE",
    client_ost: str = "FULL",
    osp_ost: str = "FULL",
) -> list[dict[str, Any]]:
    """Every node answers; the OST is on *ost_on*."""
    done = {"status": "COMPLETE", "completed_clients": "1/1"}
    ost = {"target": "lustre-OST0000", "status": ost_status}
    if ost_status == "COMPLETE":
        ost["completed_clients"] = "1/1"
    rows: list[dict[str, Any]] = [
        {
            "node": "g-mds1",
            "reachable": True,
            "targets": [
                {"target": "MGS"},
                {"target": "lustre-MDT0000", **done},
            ],
            "osp": [
                _imp(
                    "lustre-OST0000-osc-MDT0000", "lustre-OST0000_UUID", osp_ost
                )
            ],
        },
        {"node": "g-oss1", "reachable": True, "targets": [], "osp": []},
        {"node": "g-oss1b", "reachable": True, "targets": [], "osp": []},
        {
            "node": "g-c1",
            "reachable": True,
            "imports": [
                _imp("MGC10.0.0.10@tcp", "MGS"),
                _imp("lustre-MDT0000-mdc-ff", "lustre-MDT0000_UUID"),
                _imp(
                    "lustre-OST0000-osc-ff", "lustre-OST0000_UUID", client_ost
                ),
            ],
        },
    ]
    for r in rows:
        if r["node"] == ost_on:
            r["targets"] = [ost]
    return rows


def _node(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(r for r in rows if r["node"] == name)


class TestNotReady:
    def test_expected_targets_follow_the_failover_pairs(self) -> None:
        assert cluster_lustre_state.expected_targets(_cluster()) == {
            "MGS": ("g-mds1",),
            "lustre-MDT0000": ("g-mds1",),
            "lustre-OST0000": ("g-oss1", "g-oss1b"),
        }

    def test_all_up_and_full_is_ready(self) -> None:
        assert cluster_lustre_state.not_ready(_cluster(), _rows()) == []

    def test_only_server_unreachable_is_not_ready(self) -> None:
        c = ClusterInfo(
            name="g",
            nodes=[{"name": "g-mds1", "roles": ["mgs", "mds"], "mdt_disks": 1}],
        )
        rows = [{"node": "g-mds1", "reachable": False}]
        why = cluster_lustre_state.not_ready(c, rows)
        assert "g-mds1 unreachable" in why
        assert "lustre-MDT0000 not mounted on any node that answers" in why

    def test_recovering_target_is_not_ready(self) -> None:
        why = cluster_lustre_state.not_ready(
            _cluster(), _rows(ost_status="RECOVERING")
        )
        assert why == ["g-oss1 lustre-OST0000 RECOVERING"]

    def test_target_without_recovery_status_is_not_ready(self) -> None:
        rows = _rows()
        del _node(rows, "g-mds1")["targets"][1]["status"]
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "g-mds1 lustre-MDT0000 no recovery_status"
        ]

    def test_complete_without_totals_is_not_ready(self) -> None:
        rows = _rows()
        _node(rows, "g-mds1")["targets"][1]["completed_clients"] = "1"
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "g-mds1 lustre-MDT0000 recovery_status incomplete"
        ]

    def test_client_in_replay_wait_is_not_ready(self) -> None:
        why = cluster_lustre_state.not_ready(
            _cluster(), _rows(client_ost="REPLAY_WAIT")
        )
        assert why == ["g-c1 import of lustre-OST0000 REPLAY_WAIT"]

    def test_idle_client_import_is_ready(self) -> None:
        rows = _rows(client_ost="IDLE")
        assert cluster_lustre_state.not_ready(_cluster(), rows) == []

    def test_evicted_and_missing_imports_are_named(self) -> None:
        rows = _rows(client_ost="EVICTED")
        imports = _node(rows, "g-c1")["imports"]
        imports.pop(1)
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "g-c1 import of lustre-MDT0000 missing",
            "g-c1 import of lustre-OST0000 evicted",
        ]

    def test_unreachable_client_is_not_ready(self) -> None:
        rows = _rows()
        rows[3] = {"node": "g-c1", "reachable": False}
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "g-c1 unreachable"
        ]

    def test_mdt_osp_in_replay_wait_is_not_ready(self) -> None:
        why = cluster_lustre_state.not_ready(
            _cluster(), _rows(osp_ost="REPLAY_WAIT")
        )
        assert why == ["lustre-MDT0000 OSP of lustre-OST0000 REPLAY_WAIT"]

    def test_missing_osp_is_not_ready(self) -> None:
        rows = _rows()
        _node(rows, "g-mds1")["osp"] = []
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "lustre-MDT0000 OSP of lustre-OST0000 missing"
        ]

    def test_failed_primary_is_excused_when_partner_holds_it(self) -> None:
        rows = _rows(ost_on="g-oss1b")
        rows[1] = {"node": "g-oss1", "reachable": False}
        assert cluster_lustre_state.not_ready(_cluster(), rows) == []

    def test_down_standby_partner_is_excused(self) -> None:
        rows = _rows()
        rows[2] = {"node": "g-oss1b", "reachable": False}
        assert cluster_lustre_state.not_ready(_cluster(), rows) == []

    def test_unreachable_primary_without_takeover_is_not_ready(self) -> None:
        rows = _rows()
        rows[1] = {"node": "g-oss1", "reachable": False}
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "lustre-OST0000 not mounted on any node that answers",
            "g-oss1 unreachable",
        ]

    def test_target_on_both_nodes_is_not_ready(self) -> None:
        rows = _rows()
        _node(rows, "g-oss1b")["targets"] = _node(rows, "g-oss1")["targets"]
        assert cluster_lustre_state.not_ready(_cluster(), rows) == [
            "lustre-OST0000 mounted on g-oss1 and g-oss1b"
        ]

    def test_wait_gives_up_with_a_history(self) -> None:
        stuck = _rows(client_ost="REPLAY_WAIT")
        with (
            patch.object(
                cluster_lustre_state, "lustre_state", return_value=stuck
            ),
            patch.object(cluster_lustre_state.time, "sleep"),
        ):
            rows, done, history = cluster_lustre_state.wait_recovery(
                _cluster(), timeout=0
            )
        assert (rows, done) == (stuck, False)
        assert [h["not_ready"] for h in history] == [
            ["g-c1 import of lustre-OST0000 REPLAY_WAIT"]
        ]

    def test_history_records_each_change(self) -> None:
        probes = iter(
            [
                _rows(ost_status="RECOVERING"),
                _rows(ost_status="RECOVERING"),
                _rows(client_ost="REPLAY_WAIT"),
                _rows(),
            ]
        )
        with (
            patch.object(
                cluster_lustre_state,
                "lustre_state",
                side_effect=lambda c: next(probes),
            ),
            patch.object(cluster_lustre_state.time, "sleep"),
        ):
            _, done, history = cluster_lustre_state.wait_recovery(
                _cluster(), timeout=60
            )
        assert done
        assert [h["not_ready"] for h in history] == [
            ["g-oss1 lustre-OST0000 RECOVERING"],
            ["g-c1 import of lustre-OST0000 REPLAY_WAIT"],
            [],
        ]

    def test_wait_probes_again_at_the_deadline(self) -> None:
        stuck = _rows(ost_status="WAITING")
        clock = iter([0.0, 0.0, 1.0, 3.0])
        with (
            patch.object(
                cluster_lustre_state, "lustre_state", return_value=stuck
            ) as probe,
            patch.object(
                cluster_lustre_state.time, "monotonic", lambda: next(clock)
            ),
            patch.object(cluster_lustre_state.time, "sleep") as sleep,
        ):
            cluster_lustre_state.wait_recovery(_cluster(), timeout=2)
        sleep.assert_called_once_with(1.0)
        assert probe.call_count == 2


def test_print_history_shows_time_and_reasons(capsys: Any) -> None:
    cluster_lustre_state.print_history(
        [
            {"time": "10:00:00", "elapsed": 0, "not_ready": list("abcdef")},
            {"time": "10:00:30", "elapsed": 30, "not_ready": []},
        ]
    )
    assert capsys.readouterr().out == (
        "\nnot ready:\n"
        "  10:00:00 +0s  a; b; c; d; and 2 more\n"
        "  10:00:30 +30s  ready\n"
    )
