"""``target delete`` without ``--remote``: what it removes, and when."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg.cli import EXIT_ERROR, EXIT_NOT_FOUND, EXIT_OK, cmd_delete


@pytest.fixture
def artifacts(tmp_targets: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Artifacts of two arches and another target; no command may run."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr("subprocess.run", refuse)
    monkeypatch.setattr("subprocess.Popen", refuse)
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    root = tmp_targets / "artifacts"
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", root)
    monkeypatch.setattr(
        "ltvm_pkg.build_volumes.kernel_volumes_under", lambda paths: []
    )
    for d in ("rocky9/x86_64", "rocky9/aarch64", "rocky8/x86_64"):
        f = root / d / "kernels" / "k" / "vmlinuz"
        f.parent.mkdir(parents=True)
        f.write_text("kernel")
    return root


def _left(artifacts: Path) -> list[str]:
    return sorted(
        str(f.relative_to(artifacts).parent.parent.parent)
        for f in artifacts.rglob("vmlinuz")
    )


ALL = ["rocky8/x86_64", "rocky9/aarch64", "rocky9/x86_64"]


def _delete(**kw: Any) -> int:
    args = {"json": False, "target": "rocky9", "arch": "x86_64", "yes": True}
    return cmd_delete(argparse.Namespace(**(args | kw)))


def test_removes_one_arch_of_one_target(artifacts: Path) -> None:
    assert _delete() == EXIT_OK
    assert _left(artifacts) == ["rocky8/x86_64", "rocky9/aarch64"]


def test_all_arches_removes_the_target_only(artifacts: Path) -> None:
    assert _delete(arch=None, all_arches=True) == EXIT_OK
    assert _left(artifacts) == ["rocky8/x86_64"]


@pytest.mark.parametrize(
    "bad,rc",
    [({"all_arches": True}, EXIT_ERROR), ({"target": "nope"}, EXIT_NOT_FOUND)],
)
def test_bad_arguments_remove_nothing(
    artifacts: Path, bad: dict[str, Any], rc: int
) -> None:
    assert _delete(**bad) == rc
    assert _left(artifacts) == ALL


@pytest.mark.parametrize("reply", ["", "n", "yess", None])
def test_anything_but_yes_removes_nothing(
    artifacts: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reply: str | None,
) -> None:
    def answer(prompt: str) -> str:
        if reply is None:
            raise EOFError
        return reply

    monkeypatch.setattr("builtins.input", answer)
    assert _delete(yes=False) == EXIT_ERROR
    assert _left(artifacts) == ALL
    # What it asked about.
    assert str(artifacts / "rocky9" / "x86_64") in capsys.readouterr().out


def test_yes_at_the_prompt_removes(
    artifacts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("builtins.input", lambda prompt: "Y")
    assert _delete(yes=False) == EXIT_OK
    assert _left(artifacts) == ["rocky8/x86_64", "rocky9/aarch64"]


def test_json_needs_yes_and_never_prompts(
    artifacts: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("builtins.input", None)
    assert _delete(json=True, yes=False) == EXIT_ERROR
    assert _left(artifacts) == ALL
    capsys.readouterr()

    assert _delete(json=True) == EXIT_OK
    (wiped,) = json.loads(capsys.readouterr().out)["wiped"]
    assert wiped["path"] == str(artifacts / "rocky9" / "x86_64")
    assert wiped["removed"] is True


def test_nothing_there_is_no_error_and_asks_nothing(
    artifacts: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _delete() == EXIT_OK
    monkeypatch.setattr("builtins.input", None)
    capsys.readouterr()
    assert _delete(json=True, yes=False) == EXIT_OK
    (wiped,) = json.loads(capsys.readouterr().out)["wiped"]
    assert wiped["removed"] is False
