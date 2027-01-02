"""--timewarp and other machines: what is refused, and what is warned of."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ltvm_pkg import timewarp_nodes
from ltvm_pkg.vm_state import ClusterInfo, ClusterNotFound, VMInfo
from tests.test_parser_coverage import ltvm

IMPORT = """\
import:
    name: lustre-MDT0000-mdc-ffff9c0e41b5d000
    target: lustre-MDT0000_UUID
    state: FULL
    connection:
       failover_nids: [ "192.168.100.77@tcp" ]
       current_connection: {}
       connection_attempts: 1
"""
EXPORTS = """\
mdt.lustre-MDT0000.exports.0@lo.uuid=
7352620a-9881-4ce9-be7f-2887e009ed4c
lustre-MDT0000-lwp-MDT0000_UUID
mgs.MGS.exports.0@lo.uuid=ee89337e-2111-4c69-afac-6461b6ff30bf
"""
OF_ONE = """\
mgs.MGS.exports.192.168.100.21@tcp.uuid=6251bc54-fe9c-4d11-8485-16954578f5c4
"""
OF_TWO = """\
obdfilter.lustre-OST0000.exports.10.0.0.9@o2ib1.uuid=
83bb3158-a2d0-48cf-9792-a1269b7b36f2
lustre-MDT0000-mdtlov_UUID
"""
GONE = "mdt.lustre-MDT0000.exports.192.168.100.21@tcp.uuid=\n"


@pytest.fixture
def connections(tmp_path: Path) -> object:
    """Runs CONNECTIONS on a node with those NIDs, imports and exports."""

    def run(nids: str, imports: str, exports: str, loaded: bool = True) -> str:
        (tmp_path / "nids").write_text(nids)
        (tmp_path / "imports").write_text(imports)
        (tmp_path / "exports").write_text(exports)
        lctl = tmp_path / "lctl"
        lctl.write_text(
            f"#!/bin/sh\ncd {tmp_path}\n"
            "case $* in\n"
            "list_nids) cat nids ;;\n"
            "'get_param -n *.*.import') cat imports ;;\n"
            "'get_param *.*.exports.*.uuid') cat exports ;;\n"
            '*) echo "no such call: $*" >&2; exit 1 ;;\nesac\n'
        )
        lctl.chmod(0o755)
        if loaded:
            (tmp_path / "lnet").mkdir(exist_ok=True)
        script = timewarp_nodes.CONNECTIONS.replace(
            "/sys/module/lnet", str(tmp_path / "lnet")
        )
        r = subprocess.run(
            ["bash", "-c", f"set -e -o pipefail\n{script}"],
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        )
        assert r.returncode == 0 and not r.stderr, r.stderr
        return r.stdout

    return run


@pytest.mark.parametrize(
    ("imports", "exports", "named"),
    (
        (IMPORT.format('"0@lo"'), EXPORTS, None),
        # Its own NID, as with --real-nids.
        (
            IMPORT.format('"192.168.100.110@tcp"'),
            EXPORTS.replace("0@lo", "192.168.100.110@tcp"),
            None,
        ),
        ("", "", None),
        # A client that has left, one not yet connected.
        (IMPORT.format('"<none>"'), GONE + EXPORTS, None),
        # A client mount whose servers are elsewhere, also as an older
        # Lustre prints it.
        (IMPORT.format('"192.168.100.21@tcp"'), "", "192.168.100.21@tcp"),
        (IMPORT.format("192.168.100.21@tcp"), "", "192.168.100.21@tcp"),
        (IMPORT.format('"fd00::5@tcp"'), "", "fd00::5@tcp"),
        # Servers with clients elsewhere.
        ("", EXPORTS + OF_ONE + GONE, "192.168.100.21@tcp"),
        ("", EXPORTS + OF_TWO + OF_ONE, "10.0.0.9@o2ib1, 192.168.100.21@tcp"),
    ),
)
def test_lustre_elsewhere(
    connections, imports: str, exports: str, named: str | None
) -> None:
    said = connections("192.168.100.110@tcp\n", imports, exports)
    warning = timewarp_nodes.other_machines("co1", said)
    if named is None:
        assert warning is None
    else:
        assert warning
        assert f"Lustre on co1 is connected to another machine ({named})" in (
            warning
        )
        assert timewarp_nodes.INSTEAD in warning


def test_lustre_is_not_loaded(connections) -> None:
    said = connections("", IMPORT.format('"10.0.0.1@tcp"'), "", loaded=False)
    assert said == ""
    assert timewarp_nodes.other_machines("co1", said) is None


def test_many_machines_and_other_output() -> None:
    said = "\n".join(
        ["Welcome to co1", "ltvm-nid own 10.0.0.1@tcp"]
        + [f"ltvm-nid peer 10.0.0.{n}@tcp" for n in (1, 2, 3, 2, 4, 5, 6)]
    )
    warning = timewarp_nodes.other_machines("co1", said)
    assert warning
    assert "(10.0.0.2@tcp, 10.0.0.3@tcp, 10.0.0.4@tcp and 2 more)" in warning


def test_not_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def load(name: str) -> SimpleNamespace:
        if name == "gone":  # destroyed meanwhile
            raise ClusterNotFound(name)
        return SimpleNamespace(
            get_nodes=lambda: [SimpleNamespace(name="co2-mds")]
        )

    monkeypatch.setattr(ClusterInfo, "all_names", lambda: ["gone", "co2"])
    monkeypatch.setattr(ClusterInfo, "load", load)
    assert timewarp_nodes.not_alone(VMInfo("co1", "")) is None
    for vm, what in (
        (VMInfo("co2-mds", ""), "a node of a cluster (co2)"),
        (VMInfo("co1", "", share_disks=True), "a VM that shares its data"),
        (VMInfo("co1", "", disks_from="co3"), "a VM that shares its data"),
    ):
        why = str(timewarp_nodes.not_alone(vm))
        assert why.startswith(f"--timewarp cannot be used on {what}")
        assert timewarp_nodes.WHY in why and timewarp_nodes.INSTEAD in why


@pytest.mark.parametrize("command", ("deploy", "llmount", "llumount"))
def test_a_clusters_commands_say_why(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """They have no such option, and argparse would say only that."""
    with pytest.raises(SystemExit):
        ltvm.parse_cli(
            ltvm.build_parser(), ["cluster", command, "co1", "--timewarp"]
        )
    assert timewarp_nodes.refusal("a cluster") in capsys.readouterr().err
