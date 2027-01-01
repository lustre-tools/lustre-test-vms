"""ltvm cluster krb5: which node is the KDC, and what each node is sent."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from ltvm_pkg import cluster_krb5
from ltvm_pkg.vm_state import ClusterInfo


def _cluster(*nodes: tuple[str, list[str]]) -> ClusterInfo:
    return ClusterInfo(
        name="co9",
        nodes=[{"name": n, "roles": r} for n, r in nodes],
    )


def _passwd(*users: tuple[str, int]) -> str:
    return "".join(
        f"{u}:x:{uid}:{uid}::/home/{u}:/bin/bash\n" for u, uid in users
    )


def test_kdc_is_first_mds() -> None:
    c = _cluster(
        ("co9-mgs", ["mgs"]),
        ("co9-mds1", ["mds"]),
        ("co9-mds2", ["mds"]),
        ("co9-c1", ["client"]),
    )
    assert cluster_krb5.kdc_node(c).name == "co9-mds1"


def test_kdc_falls_back_to_mgs() -> None:
    c = _cluster(("co9-mgs", ["mgs", "oss"]), ("co9-c1", ["client"]))
    assert cluster_krb5.kdc_node(c).name == "co9-mgs"


def test_setup_configures_every_node_then_the_kdc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _cluster(
        ("co9-mds", ["mgs", "mds"]),
        ("co9-oss", ["oss"]),
        ("co9-c1", ["client"]),
    )
    ips = {"co9-mds": "10.0.0.1", "co9-oss": "10.0.0.2", "co9-c1": "10.0.0.3"}
    monkeypatch.setattr(
        cluster_krb5.VMInfo, "load", lambda name: SimpleNamespace(ip=ips[name])
    )
    calls: list[tuple[str, str, object]] = []

    def fake_ssh(ip, command, *, stdin=None, timeout):
        calls.append((ip, command, stdin))
        out = ""
        if command.startswith("base64 /root/krb5-keytabs/"):
            out = "S0VZVEFC"
        elif command == "getent passwd 500 501":
            out = _passwd(("alice", 500), ("bob", 501))
        return subprocess.CompletedProcess([], 0, out, "")

    monkeypatch.setattr(cluster_krb5, "_ssh", fake_ssh)
    cluster_krb5.setup(c, realm="EX.TEST")

    # every node is asked who owns sanity-krb5's uids, before anything
    lookups = [ip for ip, cmd, _ in calls if cmd == "getent passwd 500 501"]
    assert lookups == list(ips.values())
    assert calls[0][1] == "getent passwd 500 501"

    node_runs = [
        x for x in calls if x[2] == cluster_krb5.NODE_SCRIPT.read_text()
    ]
    assert [ip for ip, _, _ in node_runs] == list(ips.values())
    assert all(cmd == "bash -s -- EX.TEST co9-mds" for _, cmd, _ in node_runs)

    kdc_runs = [x for x in calls if x[2] == cluster_krb5.KDC_SCRIPT.read_text()]
    assert len(kdc_runs) == 1
    ip, cmd, _ = kdc_runs[0]
    assert ip == "10.0.0.1"
    assert cmd == "bash -s -- EX.TEST 'alice bob' co9-mds co9-oss co9-c1"

    # each node's keytab comes from the KDC and goes to that node
    installs = [x for x in calls if x[2] == "S0VZVEFC"]
    assert [ip for ip, _, _ in installs] == list(ips.values())
    for (ip, cmd, _), name in zip(installs, ips):
        assert cmd.startswith("base64 -d > /etc/krb5.keytab && ")
        assert f"lustre_root/{name}@EX.TEST" in cmd
        assert "su - alice" in cmd and "su - bob" in cmd


def test_setup_stops_on_a_failing_node(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _cluster(("co9-mds", ["mgs", "mds"]), ("co9-c1", ["client"]))
    monkeypatch.setattr(
        cluster_krb5.VMInfo, "load", lambda name: SimpleNamespace(ip=name)
    )

    def fake_ssh(ip, command, *, stdin=None, timeout):
        if command.startswith("getent passwd"):
            out = _passwd(("sanityusr", 500), ("sanityusr1", 501))
            return subprocess.CompletedProcess([], 0, out, "")
        rc = 1 if ip == "co9-c1" else 0
        return subprocess.CompletedProcess([], rc, "", "reverse lookup")

    monkeypatch.setattr(cluster_krb5, "_ssh", fake_ssh)
    with pytest.raises(SystemExit):
        cluster_krb5.setup(c)


def _lookup_only(monkeypatch, answers: dict[str, str]) -> list[str]:
    asked: list[str] = []

    def fake_ssh(ip, command, *, stdin=None, timeout):
        asked.append(command)
        assert command == "getent passwd 500 501", command
        rc = 0 if answers[ip].count("\n") == 2 else 2
        return subprocess.CompletedProcess([], rc, answers[ip], "")

    monkeypatch.setattr(cluster_krb5, "_ssh", fake_ssh)
    monkeypatch.setattr(
        cluster_krb5.VMInfo, "load", lambda name: SimpleNamespace(ip=name)
    )
    return asked


def test_setup_refuses_a_node_without_a_runas_uid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    c = _cluster(("co9-mds", ["mgs", "mds"]), ("co9-c1", ["client"]))
    asked = _lookup_only(
        monkeypatch,
        {
            "co9-mds": _passwd(("sanityusr", 500), ("sanityusr1", 501)),
            "co9-c1": _passwd(("sanityusr", 500)),
        },
    )
    with pytest.raises(SystemExit):
        cluster_krb5.setup(c)
    assert "co9-c1: no user owns uid 501" in capsys.readouterr().err
    assert all(cmd.startswith("getent") for cmd in asked)


def test_setup_refuses_nodes_that_name_a_uid_differently(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    c = _cluster(("co9-mds", ["mgs", "mds"]), ("co9-c1", ["client"]))
    asked = _lookup_only(
        monkeypatch,
        {
            "co9-mds": _passwd(("sanityusr", 500), ("sanityusr1", 501)),
            "co9-c1": _passwd(("sanityusr", 500), ("other", 501)),
        },
    )
    with pytest.raises(SystemExit):
        cluster_krb5.setup(c)
    err = capsys.readouterr().err
    assert "disagree on who owns uid 501" in err
    assert "co9-mds: sanityusr1" in err and "co9-c1: other" in err
    assert all(cmd.startswith("getent") for cmd in asked)


def _mixed() -> ClusterInfo:
    return _cluster(
        ("co9-mds", ["mgs", "mds"]),
        ("co9-oss", ["oss"]),
        ("co9-c1", ["client"]),
        ("co9-c2", ["client"]),
    )


def _dedicated() -> ClusterInfo:
    return _cluster(
        ("co9-mgs", ["mgs"]),
        ("co9-mds", ["mds"]),
        ("co9-oss", ["oss"]),
        ("co9-c1", ["client"]),
    )


def test_debian_clients_with_rhel_servers_are_accepted() -> None:
    families = {
        "co9-mds": "rhel",
        "co9-oss": "rhel",
        "co9-c1": "debian",
        "co9-c2": "rhel",
    }
    assert cluster_krb5.family_problem(_mixed(), families) == ""


def test_an_all_debian_cluster_is_accepted() -> None:
    families = dict.fromkeys(
        ("co9-mgs", "co9-mds", "co9-oss", "co9-c1"), "debian"
    )
    assert cluster_krb5.family_problem(_dedicated(), families) == ""


def test_a_debian_kdc_with_rhel_nodes_is_accepted() -> None:
    families = {
        "co9-mgs": "rhel",
        "co9-mds": "debian",
        "co9-oss": "rhel",
        "co9-c1": "rhel",
    }
    assert cluster_krb5.family_problem(_dedicated(), families) == ""


def test_every_node_is_checked_and_named_by_role() -> None:
    families = {
        "co9-mgs": "rhel",
        "co9-mds": "suse",
        "co9-oss": "suse",
        "co9-c1": "suse",
    }
    problem = cluster_krb5.family_problem(_dedicated(), families)
    assert "co9-mds (KDC, suse)" in problem
    assert "co9-oss (oss, suse)" in problem
    assert "co9-c1 (client, suse)" in problem
    assert "co9-mgs" not in problem


def test_an_unreachable_node_is_not_a_missing_uid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cluster_krb5.VMInfo, "load", lambda name: SimpleNamespace(ip=name)
    )
    monkeypatch.setattr(
        cluster_krb5,
        "_ssh",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 255, "", "No route to host"
        ),
    )
    with pytest.raises(SystemExit):
        cluster_krb5.setup(_cluster(("co9-mds", ["mgs", "mds"])))
    err = capsys.readouterr().err
    assert "no user owns" not in err
    assert "co9-mds" in err and "No route to host" in err


def test_a_step_that_times_out_is_an_error_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cluster_krb5.VMInfo, "load", lambda name: SimpleNamespace(ip="10.0.0.1")
    )

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(cluster_krb5.subprocess, "run", hang)
    with pytest.raises(SystemExit):
        cluster_krb5.setup(_cluster(("co9-mds", ["mgs", "mds"])), timeout=7)
    err = capsys.readouterr().err
    assert "10.0.0.1" in err and "7 s" in err
