"""run_record: the inputs.json a suite run leaves beside its results.
ssh is replaced; the guest probe itself runs here against a scratch
Lustre test directory."""

from __future__ import annotations

import gzip
import io
import json
import lzma
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import run_record as rr
from ltvm_pkg import suite_run

FIX = Path(__file__).parent / "fixtures" / "run_record"
LIBDIR = "/usr/lib64/lustre"


def _target(nodes: list[str] | None = None) -> SimpleNamespace:
    nodes = nodes or ["co1-a"]
    return SimpleNamespace(
        name=nodes[0], kind="vm", exec_node=nodes[0], nodes=nodes
    )


def _dest(tmp_path: Path) -> Path:
    dest = tmp_path / "run"
    shutil.copytree(FIX, dest)
    return dest


def _probe_result(lustre: str = "aa" * 20) -> dict[str, Any]:
    return {
        "errors": {},
        "kernel": "5.14.0-611.el9.x86_64",
        "lustre_version": "2.17.90_3_gbf782e1",
        "modules": {
            "lustre": {
                "path": "extra/lustre/fs/lustre.ko",
                "installed": lustre,
                "loaded": lustre,
                "match": True,
            }
        },
        "scripts": {"tree_sha256": "f" * 64, "count": 300},
        "mounts": [],
        "config": {"FSTYPE": "ldiskfs", "MDSCOUNT": "1", "mds1_HOST": "co1-a"},
    }


@pytest.fixture
def no_topology(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "topology", lambda t: {"kind": t.kind, "nodes": {}})


class TestReadOut:
    def test_ordered_tests_with_repeats(self) -> None:
        got = rr.read_out((FIX / "out").read_text())
        assert got["tests"] == [
            ["conf-sanity", "32a"],
            ["conf-sanity", "32b"],
            ["conf-sanity", "32c"],
            ["conf-sanity", "32d"],
            ["conf-sanity", "32d"],
        ]

    def test_t32_images_per_test(self) -> None:
        t32 = rr.read_out((FIX / "out").read_text(), LIBDIR)["t32"]
        assert t32["conf-sanity 32d"] == {
            "images": ["disk2_12-ldiskfs.tar.bz2"],
            "paths": [f"{LIBDIR}/tests/disk2_12-ldiskfs.tar.bz2"],
            "index": 3,
            "of": 5,
            "pin": f"T32IMAGE={LIBDIR}/tests/disk2_12-ldiskfs.tar.bz2",
        }
        assert t32["conf-sanity 32c"] == {"images": [], "index": 2, "of": 5}
        # without the path line, from the image's name and the libdir
        assert t32["conf-sanity 32a"]["pin"] == (
            f"T32IMAGE={LIBDIR}/tests/disk2_7-ldiskfs.tar.bz2"
        )

    def test_reported_seeds(self) -> None:
        seeds = rr.read_out((FIX / "out").read_text())["seeds"]
        assert seeds == [
            {
                "test": "conf-sanity 32d",
                "line": "using random seed 12345 for this run",
            }
        ]


class TestReadCommand:
    def test_env_and_suite(self) -> None:
        got = rr.read_command((FIX / "run.sh").read_text())
        assert got["env"] == {"SLOW": "no", "NAME": "a b"}
        assert got["suite"] == "conf-sanity"
        assert "./auster -k" in got["command"]

    def test_kept_mount_copy_of_auster_is_not_the_command(self) -> None:
        script = (
            "sed -E 's/x/y/' auster > /root/ltvm-suite/r/auster\n"
            "X=1 bash /root/ltvm-suite/r/auster -k -v -H -d /d sanity\n"
        )
        got = rr.read_command(script)
        assert got["env"] == {"X": "1"}
        assert got["suite"] == "sanity"

    @pytest.mark.parametrize("legacy", [False, True])
    def test_timewarp_supervisor_preserves_auster_record(
        self, legacy: bool
    ) -> None:
        args = ("run", LIBDIR, "conf-sanity")
        options = suite_run.RunOptions(
            only="32a", env=["SHARED_KEY=same", "T32IMAGE=/tmp/image"]
        )
        ordinary = rr.read_command(suite_run.run_script(*args, options))
        script = suite_run.run_script(*args, replace(options, timewarp=True))
        if legacy:
            script = script.replace('exec "$timewarp_python"', "exec python3")
        virtual = rr.read_command(script)
        assert ordinary == virtual
        assert ordinary["env"]["SHARED_KEY"] == "same"
        for record in (ordinary, virtual):
            random = rr.random_inputs(
                [["conf-sanity", "32a"]], {}, record["env"], {}
            )
            assert random["T32IMAGE"]["state"] == "pinned"


class TestRandomInputs:
    def _tests(self, *names: str) -> list[list[str]]:
        return [["conf-sanity", n] for n in names]

    def test_resolved_and_unknown_subtests(self) -> None:
        t32 = rr.read_out((FIX / "out").read_text())["t32"]
        got = rr.random_inputs(self._tests("32c", "32d"), t32, {}, {})
        assert got["T32IMAGE"]["state"] == "partial"
        assert got["T32IMAGE"]["tests"]["conf-sanity 32c"]["state"] == "unknown"
        assert (
            got["T32IMAGE"]["tests"]["conf-sanity 32d"]["state"] == "resolved"
        )
        assert got["RANDOM"]["state"] == "unknown"

    def test_pinned_by_env(self) -> None:
        got = rr.random_inputs(self._tests("32d"), {}, {"T32IMAGE": "x"}, {})
        assert got["T32IMAGE"]["state"] == "pinned"
        assert got["T32IMAGE"]["value"] == "x"

    def test_not_used(self) -> None:
        got = rr.random_inputs([["sanity", "1"]], {}, {}, {})
        assert got["T32IMAGE"] == {"state": "not used"}

    def test_later_upgrade_tests_take_every_image(self) -> None:
        got = rr.random_inputs(self._tests("32e"), {}, {}, {})
        assert got["T32IMAGE"] == {"state": "not used"}


class TestWrite:
    def test_record_fields(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_topology: None,
    ) -> None:
        dest = _dest(tmp_path)
        calls: list[tuple[str, str, bool]] = []

        def probe(node: str, libdir: str, detail: bool) -> dict[str, Any]:
            calls.append((node, libdir, detail))
            return _probe_result()

        monkeypatch.setattr(rr, "_probe", probe)
        rec = rr.write(_target(["co1-c", "co1-s"]), "rid", dest)
        assert rec is not None
        assert json.loads((dest / rr.RECORD).read_text()) == rec
        assert sorted(calls) == [
            ("co1-c", LIBDIR, True),
            ("co1-s", LIBDIR, False),
        ]
        assert rec["suite"] == "conf-sanity"
        assert rec["backend"] == "ldiskfs"
        assert rec["env"] == {"SLOW": "no", "NAME": "a b"}
        assert rec["config"]["MDSCOUNT"] == "1"
        assert "config" not in rec["nodes"]["co1-c"]
        assert rec["nodes"]["co1-s"]["lustre_commit"] == "bf782e1"
        assert len(rec["tests"]) == 5
        assert rec["random_inputs"]["T32IMAGE"]["state"] == "partial"
        assert rec["errors"] == {}

    def test_probe_failure_is_recorded_not_raised(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        no_topology: None,
    ) -> None:
        def probe(node: str, libdir: str, detail: bool) -> dict[str, Any]:
            raise RuntimeError("co1-a: no answer in 30s")

        monkeypatch.setattr(rr, "_probe", probe)
        rec = rr.write(_target(), "rid", _dest(tmp_path))
        assert rec is not None
        assert rec["nodes"]["co1-a"]["errors"]["probe"] == (
            "co1-a: no answer in 30s"
        )
        assert len(rec["tests"]) == 5

    def test_unprobed_and_empty_run(
        self, tmp_path: Path, no_topology: None
    ) -> None:
        dest = tmp_path / "empty"
        rec = rr.write(_target(), "rid", dest, probe_nodes=False)
        assert rec is not None
        assert set(rec["errors"]) >= {"command", "backend", "tests", "nodes"}
        assert rec["tests"] == []
        assert (dest / rr.RECORD).exists()

    def test_a_bug_still_leaves_a_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*a: Any, **k: Any) -> dict[str, Any]:
            raise KeyError("x")

        monkeypatch.setattr(rr, "build", boom)
        rec = rr.write(_target(), "rid", tmp_path)
        assert rec is not None
        assert "record" in rec["errors"]


class TestDiff:
    def _rec(self, **kw: Any) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "ltvm": "0.5.1+abc",
            "backend": "ldiskfs",
            "env": {"SLOW": "no"},
            "config": {"MDSCOUNT": "1"},
            "nodes": {"co1-a": _probe_result()},
            "random_inputs": {
                "T32IMAGE": {
                    "tests": {"conf-sanity 32d": {"images": ["disk2_12"]}}
                }
            },
        }
        rec.update(kw)
        return rec

    def test_same_inputs(self) -> None:
        assert rr.diff(self._rec(), self._rec()) == []

    def test_differences(self) -> None:
        new = self._rec(
            env={"SLOW": "yes"},
            nodes={"co1-a": _probe_result("bb" * 20)},
            random_inputs={
                "T32IMAGE": {
                    "tests": {"conf-sanity 32d": {"images": ["disk2_7"]}}
                }
            },
        )
        assert rr.diff(self._rec(), new) == [
            "T32IMAGE.conf-sanity 32d: disk2_12 -> disk2_7",
            "env.SLOW: no -> yes",
            "module build ids differ: 1 (lustre)",
        ]

    def test_a_retry_of_fewer_subtests_is_not_a_difference(self) -> None:
        new = self._rec(random_inputs={"T32IMAGE": {"tests": {}}})
        assert rr.diff(self._rec(), new) == []


class TestStaging:
    def test_staged_modules_compared(self, tmp_path: Path) -> None:
        cc = shutil.which("cc") or shutil.which("gcc")
        if not cc:
            pytest.skip("no C compiler to make an ELF with a build ID")
        kver = "5.14.0-611.el9.x86_64"
        d = tmp_path / ".ltvm-staging/rocky9/x86_64/k/lib/modules" / kver
        d = d / "extra/lustre/fs"
        d.mkdir(parents=True)
        src = tmp_path / "m.c"
        src.write_text("int x;\n")
        ko = d / "lustre.ko"
        subprocess.run(
            [cc, "-c", "-Wl,--build-id", str(src), "-o", str(ko)], check=True
        )
        if ko.read_bytes()[:4] != b"\x7fELF":
            pytest.skip("the C compiler does not make ELF objects (macOS)")
        from ltvm_pkg.lustre_build import elf_build_id

        bid = elf_build_id(ko)
        if not bid:
            # an object file carries no build ID; link a shared one
            subprocess.run(
                [cc, "-shared", "-Wl,--build-id", str(src), "-o", str(ko)],
                check=True,
            )
            bid = elf_build_id(ko)
        assert bid
        probe = {"kernel": kver, "modules": {"lustre": {"loaded": bid}}}
        got = rr.compare_staging(probe, {"build_path": str(tmp_path)})
        assert got == {
            "build_path": str(tmp_path),
            "same": 1,
            "differ": [],
            "tree": None,
        }
        probe["modules"]["lustre"]["loaded"] = "00"
        got = rr.compare_staging(probe, {"build_path": str(tmp_path)})
        assert got is not None and got["differ"] == ["lustre"]


class TestGuestProbe:
    """The probe script, run with this host's python3 against a scratch
    Lustre test directory."""

    def test_scripts_and_config(self, tmp_path: Path) -> None:
        tests = tmp_path / "tests"
        (tests / "cfg").mkdir(parents=True)
        (tests / "sanity.sh").write_text("echo sanity\n")
        (tests / "conf-sanity.d").mkdir()
        (tests / "conf-sanity.d" / "32a.ltsh").write_text("x\n")
        (tests / "cfg" / "local.sh").write_text(
            "FSTYPE=${FSTYPE:-ldiskfs}\nMDSCOUNT=2\nmds1_HOST=co1-s\n"
            "MDSDEV1=/dev/vdb\nUNRELATED=1\n"
        )
        argv = [
            str(tmp_path),
            "1",
            " ".join(rr.ENV_ALLOWLIST),
            rr.DEVICE_VARS,
            str(tmp_path / "deployed-files"),
        ]
        r = subprocess.run(
            [sys.executable, "-", *argv],
            input=rr.GUEST_PROBE,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        out = json.loads(r.stdout)
        assert out["scripts"]["count"] == 3
        assert set(out["scripts"]["files"]) == {
            "sanity.sh",
            "conf-sanity.d/32a.ltsh",
            "cfg/local.sh",
        }
        assert out["config"] == {
            "FSTYPE": "ldiskfs",
            "MDSCOUNT": "2",
            "mds1_HOST": "co1-s",
            "MDSDEV1": "/dev/vdb",
        }
        assert "kernel" in out
        assert isinstance(out.get("modules"), dict)
        assert out["deployed"] is False
        (tmp_path / "deployed-files").write_text("/usr/sbin/lctl\n")
        r = subprocess.run(
            [sys.executable, "-", *argv],
            input=rr.GUEST_PROBE,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert json.loads(r.stdout)["deployed"] is True


def _probe_file_id() -> tuple[Any, list[tuple[Any, ...]], list[int]]:
    """The probe's file_id, with posix_fadvise recorded and the bytes
    each read returned counted."""
    text = rr.GUEST_PROBE
    body = text[text.index("BUILD_ID =") : text.index("try:\n    out[")]
    advised: list[tuple[Any, ...]] = []
    read: list[int] = []

    class Counted(io.BufferedReader):
        def read(self, n: int | None = -1) -> bytes:
            got = super().read(n)
            read.append(len(got))
            return got

    def counted_open(path: str, mode: str = "r") -> Any:
        return Counted(io.FileIO(path, mode))

    fake_os = SimpleNamespace(
        posix_fadvise=lambda *a: advised.append(a),
        POSIX_FADV_DONTNEED=4,  # Linux value; macOS has no constant
    )
    ns: dict[str, Any] = {
        "gzip": gzip,
        "lzma": lzma,
        "re": re,
        "os": fake_os,
        "open": counted_open,
    }
    exec(body, ns)
    return ns["file_id"], advised, read


_NOTE = (
    (4).to_bytes(4, "little")
    + (20).to_bytes(4, "little")
    + (3).to_bytes(4, "little")
    + b"GNU\0"
    + bytes(range(20))
)


class TestProbeFileId:
    """The probe reads a module's build id from the head of the file,
    and evicts the file from the page cache once read."""

    def test_reads_the_head_only(self, tmp_path: Path) -> None:
        ko = tmp_path / "ptlrpc.ko"
        ko.write_bytes(b"\0" * 0x40 + _NOTE + b"\1" * (1 << 20))
        file_id, advised, read = _probe_file_id()
        assert file_id(str(ko)) == bytes(range(20)).hex()
        assert sum(read) <= 65536
        assert [a[1:] for a in advised] == [(0, 0, 4)]

    def test_note_past_the_head_reads_the_rest(self, tmp_path: Path) -> None:
        ko = tmp_path / "late.ko"
        ko.write_bytes(b"\0" * 100_000 + _NOTE + b"\0" * 10)
        file_id, advised, _ = _probe_file_id()
        assert file_id(str(ko)) == bytes(range(20)).hex()
        assert len(advised) == 1

    def test_no_note_and_compressed(self, tmp_path: Path) -> None:
        bare = tmp_path / "bare.ko"
        bare.write_bytes(b"\0" * 70_000)
        gz = tmp_path / "mod.ko.gz"
        gz.write_bytes(gzip.compress(b"\0" * 0x40 + _NOTE))
        file_id, advised, _ = _probe_file_id()
        assert file_id(str(bare)) == ""
        assert file_id(str(gz)) == bytes(range(20)).hex()
        assert file_id(str(tmp_path / "x.ko.zst")) == "unknown (zstd)"
        assert len(advised) == 2


def test_commit_from_the_build_tree_when_the_version_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_topology: None
) -> None:
    """A build at a tag reports a bare version; modules that match the
    staging of the deployed tree take its HEAD as their commit."""
    probe = {**_probe_result(), "lustre_version": "2.17.90"}
    monkeypatch.setattr(rr, "_probe", lambda n, lib, d: dict(probe))
    staged = {
        "same": 36,
        "differ": [],
        "tree": {"head": "bf78", "dirty": False},
    }
    monkeypatch.setattr(rr, "compare_staging", lambda p, t: staged)
    rec = rr.write(_target(), "rid", _dest(tmp_path))
    assert rec is not None
    node = rec["nodes"]["co1-a"]
    assert node["lustre_commit"] == "bf78"
    assert node["lustre_commit_from"] == "build tree HEAD at record time"
    staged["differ"] = ["lustre"]
    rec = rr.write(_target(), "rid", _dest(tmp_path / "2"))
    assert rec is not None
    assert rec["nodes"]["co1-a"]["lustre_commit"] is None
