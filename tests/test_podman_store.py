"""Image removals against `podman build` in one image store.  The locks
are real; podman never is."""

from __future__ import annotations

import errno
import os
import resource
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import (
    artifact_lock,
    host_uninstall,
    image_build,
    kernel_build,
    podman_gc,
    podman_store,
    release_build,
    release_package,
)

# conftest stubs it for every test.
real_graph_root = podman_store._graph_root

FAILED = f"Error: {podman_store.LAYER_RACE}\n"


def _free() -> bool:
    with podman_store.removing() as why_not:
        return why_not is None


@pytest.fixture
def other_process() -> Iterator[Callable[[str], subprocess.Popen[str]]]:
    """Runs `with podman_store.<how>():` in a second process, until its
    stdin closes; returns once it holds the lock."""
    procs: list[subprocess.Popen[str]] = []

    def start(how: str) -> subprocess.Popen[str]:
        code = (
            "import sys\n"
            "from ltvm_pkg import podman_store\n"
            "podman_store._graph_root = lambda *a: '/store'\n"
            f"with podman_store.{how}() as got:\n"
            "    print(got, flush=True)\n"
            "    sys.stdin.read()\n"
        )
        p = subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=Path(__file__).parent.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        procs.append(p)
        assert p.stdout is not None and p.stdout.readline()
        return p

    yield start
    for p in procs:
        p.kill()
        p.communicate()


def test_builds_run_together_and_hold_off_removals(
    other_process: Callable[[str], subprocess.Popen[str]],
) -> None:
    p = other_process("building")
    with podman_store.building():
        pass
    t0 = time.monotonic()
    assert not _free()
    assert time.monotonic() - t0 < 5
    p.communicate("")
    assert _free()


def test_a_build_waits_for_a_removal_and_says_so(
    other_process: Callable[[str], subprocess.Popen[str]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = other_process("removing")
    waiting, ran = threading.Event(), threading.Event()
    real = artifact_lock._holders

    def holders(st: os.stat_result) -> list[str]:
        waiting.set()
        return real(st)

    monkeypatch.setattr(artifact_lock, "_holders", holders)
    t = threading.Thread(
        target=podman_store.build, args=(lambda *a, **k: ran.set(), [])
    )
    t.start()
    assert waiting.wait(30)
    assert not ran.wait(0.2)
    p.communicate("")
    t.join(30)
    assert ran.is_set()
    assert "waiting for ltvm to finish removing" in capsys.readouterr().err


def test_a_dead_builds_lock_goes_with_it(
    other_process: Callable[[str], subprocess.Popen[str]],
) -> None:
    p = other_process("building")
    assert not _free()
    p.kill()
    p.wait()
    assert _free()


def test_separate_storage_does_not_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The lock goes by the graph root, however it was configured."""
    roots = {"a.conf": "one", "b.conf": "two", "c.conf": "one"}
    for d in ("one", "two"):
        (tmp_path / d).mkdir()

    def store() -> Path:
        return tmp_path / roots[os.environ["CONTAINERS_STORAGE_CONF"]]

    monkeypatch.setattr(podman_store, "_graph_root", real_graph_root)
    monkeypatch.setattr(release_build, "ask_podman_store", store)
    real_graph_root.cache_clear()
    try:
        monkeypatch.setenv("CONTAINERS_STORAGE_CONF", "a.conf")
        with podman_store.building():
            assert not _free()
            monkeypatch.setenv("CONTAINERS_STORAGE_CONF", "b.conf")
            assert _free()
            monkeypatch.setenv("CONTAINERS_STORAGE_CONF", "c.conf")
            monkeypatch.setenv("TMPDIR", str(tmp_path))
            monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
            assert not _free()
    finally:
        real_graph_root.cache_clear()


def test_a_state_directory_that_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(
        host_uninstall, "state_dir", lambda: tmp_path / "file" / "ltvm"
    )
    rmi = MagicMock(return_value="")
    monkeypatch.setattr(podman_gc, "_podman", rmi)
    with podman_store.building():
        assert _free()
    podman_gc.discard("ltvm-image-rocky9-final-0123abcd")
    rmi.assert_called_once_with("rmi", "ltvm-image-rocky9-final-0123abcd")
    assert "going on without" in capsys.readouterr().err


@pytest.mark.parametrize("err", [errno.EACCES, errno.EROFS])
def test_a_read_only_state_directory_is_said_once(
    err: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = host_uninstall.state_dir()
    real_open, real_access = os.open, os.access

    def no_open(path: Any, *a: Any, **k: Any) -> int:
        if str(path).startswith(str(state)):
            raise OSError(err, os.strerror(err))
        return real_open(path, *a, **k)

    def access(path: Any, mode: int) -> bool:
        if str(path).startswith(str(state)):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(os, "open", no_open)
    monkeypatch.setattr(os, "access", access)
    monkeypatch.setattr(podman_gc, "_podman", MagicMock(return_value=""))
    for _ in range(2):
        with podman_store.building():
            assert _free()
        podman_gc.discard("ltvm-image-rocky9-final-0123abcd")
    text = capsys.readouterr().err
    assert text.count("warning:") == 1
    assert os.strerror(err) in text


class TestPodmanInfo:
    """What `podman info` says about the store, and when it does not."""

    @pytest.fixture(autouse=True)
    def _real(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        monkeypatch.setattr(podman_store, "_graph_root", real_graph_root)
        monkeypatch.setattr(release_build, "_platform", lambda: "linux")
        real_graph_root.cache_clear()
        yield
        real_graph_root.cache_clear()

    @staticmethod
    def _answer(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
        """Make this a new process whose podman info ends as *how*."""

        def run(cmd: list[str], **kw: Any) -> Any:
            assert cmd[:2] == ["podman", "info"]
            if how == "timeout":
                raise subprocess.TimeoutExpired(cmd, 60)
            if how == "missing":
                raise FileNotFoundError(2, "No such file or directory")
            if how == "exit 125":
                return subprocess.CompletedProcess(cmd, 125, "", "Error\n")
            return subprocess.CompletedProcess(cmd, 0, f"false {how}\n", "")

        monkeypatch.setattr(release_build.subprocess, "run", run)
        real_graph_root.cache_clear()

    @pytest.mark.parametrize("how", ["timeout", "exit 125", "missing"])
    def test_the_last_answer_stands(
        self,
        how: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._answer(monkeypatch, "/data/storage")
        with podman_store.building():
            lock = podman_store.lock_path()
            podman_store.update_pending(add=["left"])
            self._answer(monkeypatch, how)
            assert podman_store.lock_path() == lock
            assert not _free()
            assert podman_store.update_pending() == ["left"]
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("how", ["timeout", "exit 125", "missing"])
    def test_without_one_nothing_is_removed(
        self,
        how: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._answer(monkeypatch, how)
        rmi = MagicMock(return_value="")
        monkeypatch.setattr(podman_gc, "_podman", rmi)
        podman_gc.discard("ltvm-image-rocky9-final-0123abcd")
        with podman_store.removing() as why_not:
            assert why_not == podman_store.UNKNOWN
        assert podman_store.build(lambda *a, **k: "built", []) == "built"
        rmi.assert_not_called()
        assert not podman_store.any_pending()
        assert capsys.readouterr().err.count("warning:") == 1

    @pytest.mark.parametrize(
        "var",
        ["HOME", "XDG_DATA_HOME", "CONTAINERS_STORAGE_CONF", "CONTAINER_HOST"],
    )
    def test_an_answer_for_another_environment_does_not_count(
        self, var: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        state = host_uninstall.state_dir()
        monkeypatch.setattr(host_uninstall, "state_dir", lambda: state)
        self._answer(monkeypatch, "/data/storage")
        assert podman_store.lock_path() is not None
        monkeypatch.setenv(var, str(tmp_path / "other"))
        self._answer(monkeypatch, "timeout")
        assert podman_store.lock_path() is None


def test_a_full_disk_keeps_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    podman_store.update_pending(add=["a", "b"])
    old = resource.getrlimit(resource.RLIMIT_FSIZE)
    # Past it a write fails (EFBIG), as one on a full disk does.
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, old[1]))
    try:
        assert podman_store.update_pending(add=["c"]) == ["a", "b", "c"]
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, old)
        signal.signal(signal.SIGXFSZ, handler)
    assert podman_store.update_pending() == ["a", "b"]
    lock = podman_store.lock_path()
    assert lock is not None
    assert not list(lock.parent.glob("*.tmp"))


def test_a_kill_while_writing_keeps_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    podman_store.update_pending(add=["a", "b"])

    def killed(*_a: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        for f in ("replace", "pwrite"):
            m.setattr(os, f, killed)
        with pytest.raises(KeyboardInterrupt):
            podman_store.update_pending(add=["c"])
    assert podman_store.update_pending() == ["a", "b"]


def test_a_waiting_build_gets_in_between_two_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal pauses without the lock, for the build to wake up."""
    events: list[str] = []
    waiting = threading.Event()
    built = threading.Event()
    real = artifact_lock._holders

    def holders(st: os.stat_result) -> list[str]:
        waiting.set()
        return real(st)

    def build(*_a: Any, **_k: Any) -> None:
        events.append("build")
        built.set()

    monkeypatch.setattr(artifact_lock, "_holders", holders)
    # As long as a loaded host needs.
    monkeypatch.setattr(podman_store.time, "sleep", lambda _s: built.wait(30))
    t = threading.Thread(target=podman_store.build, args=(build, []))

    def remove(ref: str) -> bool:
        if not events:
            t.start()
            assert waiting.wait(30)
        events.append(ref)
        return True

    monkeypatch.setattr(podman_gc, "remove_tag", remove)
    podman_gc.discard("a", "b", "c")
    t.join(30)
    assert built.is_set()
    assert events[:2] == ["a", "build"]


def test_what_another_removal_left_goes_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed: list[str] = []

    def podman(*args: str) -> str:
        if args == ("rmi", "a"):
            podman_gc.discard("b")
            assert removed == []
        removed.append(args[1])
        return ""

    monkeypatch.setattr(podman_gc, "_podman", podman)
    podman_gc.discard("a")
    assert removed == ["a", "b"]
    assert podman_store.update_pending() == []


@pytest.mark.parametrize("how", ["building", "removing"])
def test_why_not_is_true_of_every_holder(
    how: str, other_process: Callable[[str], subprocess.Popen[str]]
) -> None:
    other_process(how)
    with podman_store.removing() as why_not:
        assert why_not is not None
        assert "building, loading or removing" in why_not


def test_a_list_edited_by_many_loses_nothing() -> None:
    def add(n: int) -> None:
        for i in range(20):
            podman_store.update_pending(add=[f"{n}-{i}", "gone"])
            podman_store.update_pending(drop=["gone"])

    ts = [threading.Thread(target=add, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(podman_store.update_pending()) == 80


class Podman:
    """subprocess.run for a build that fails as told, then works."""

    def __init__(self, *errors: str) -> None:
        self.errors = list(errors)
        self.calls = 0

    def __call__(self, cmd: list[str], **kw: Any) -> str:
        self.calls += 1
        assert not _free()
        if not self.errors:
            return "built"
        text = self.errors.pop(0)
        os.write(kw.get("stderr", 2), text.encode())
        raise subprocess.CalledProcessError(125, cmd)


def test_a_lost_layer_is_tried_once_more(
    capfd: pytest.CaptureFixture[str],
) -> None:
    podman = Podman("STEP 30/33\n" + FAILED)
    assert podman_store.build(podman, ["podman", "build"]) == "built"
    assert podman.calls == 2
    err = capfd.readouterr().err
    assert FAILED in err
    assert "running it once more" in err


def test_but_only_once() -> None:
    podman = Podman(FAILED, FAILED, FAILED)
    with pytest.raises(subprocess.CalledProcessError):
        podman_store.build(podman, ["podman", "build"])
    assert podman.calls == 2


@pytest.mark.parametrize(
    "text",
    ["Error: building at STEP 3: exit status 1\n", "Error: layer not known\n"],
)
def test_no_other_failure_is(
    text: str, capfd: pytest.CaptureFixture[str]
) -> None:
    podman = Podman(text)
    with pytest.raises(subprocess.CalledProcessError):
        podman_store.build(podman, ["podman", "build"])
    assert podman.calls == 1
    assert capfd.readouterr().err == text


def test_a_real_child_keeps_its_output_and_status(
    capfd: pytest.CaptureFixture[str],
) -> None:
    cmd = ["sh", "-c", "echo out; echo err >&2"]
    r = podman_store.build(subprocess.run, cmd, check=True)
    assert r.returncode == 0
    assert capfd.readouterr() == ("out\n", "err\n")


class TestWhatTakesIt:
    """Every podman build and load of ltvm's, seen from its command."""

    @pytest.fixture
    def commands(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
        """Each podman build or load: whether removals were held off."""
        seen: dict[str, bool] = {}

        def run(cmd: list[str], **_kw: Any) -> Any:
            if cmd[:2] in (["podman", "build"], ["podman", "load"]):
                name = cmd[cmd.index("-t") + 1] if "-t" in cmd else cmd[1]
                seen[name] = not _free()
            return MagicMock(returncode=0, stdout="Loaded image: x", stderr="")

        monkeypatch.setattr(subprocess, "run", run)
        return seen

    def _config(self, tmp_path: Path) -> MagicMock:
        tc = MagicMock(
            arch="x86_64",
            container_image="rockylinux:9",
            kernel_deb_source=None,
            variant_name="mofed",
            container_tag="ltvm-build-rocky9-mofed",
            target_dir=tmp_path,
        )
        tc.name = "rocky9"
        overlay = tmp_path / "overlay.Dockerfile"
        overlay.write_text("FROM x\n")
        (tmp_path / "image.Dockerfile").write_text("FROM x\n")
        tc.variant.return_value = MagicMock(
            container_overlay=overlay, image_overlay=overlay, params={}
        )
        return tc

    def test_containers(
        self, tmp_path: Path, commands: dict[str, bool]
    ) -> None:
        kernel_build._ensure_container_image(self._config(tmp_path))
        assert commands == {
            "ltvm-build-rocky9": True,
            "ltvm-build-rocky9-mofed": True,
        }

    def test_image_layers(
        self,
        tmp_path: Path,
        commands: dict[str, bool],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(image_build, "_is_cross_build", lambda tc: False)
        image_build._build_base_layers(
            self._config(tmp_path), tmp_path, podman_gc.Superseded()
        )
        assert commands == {
            "ltvm-image-rocky9": True,
            "ltvm-image-rocky9-mofed": True,
        }

    def test_load(self, tmp_path: Path, commands: dict[str, bool]) -> None:
        archive = tmp_path / "image.tar"
        archive.write_bytes(b"")
        assert release_package._podman_load(archive) == "x"
        assert commands == {"load": True}

    def test_no_build_goes_around_it(self) -> None:
        """A new `podman build` has to go through podman_store.build."""
        import re

        for f in sorted(Path(podman_store.__file__).parent.rglob("*.py")):
            text = f.read_text()
            builds = len(re.findall(r'"podman",\s*"build"', text))
            assert text.count("podman_store.build(") == builds, f
