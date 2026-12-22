"""``target delete --remote``: which release it resolves to."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import ltvm_pkg.target_config as cfg
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import EXIT_ERROR, EXIT_NOT_FOUND, EXIT_OK, cmd_delete

K7 = "rocky9-x86_64-5.14.0-611.el9_7"
K5 = "rocky9-x86_64-5.14.0-503.el9_5"


@pytest.fixture
def deleted(tmp_targets: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Tags `gh release delete` was asked for; anything else on the
    network fails."""
    tags: list[str] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":  # this ltvm's own version
            return subprocess.CompletedProcess(cmd, 1, "", "")
        assert cmd[:3] == ["gh", "release", "delete"], cmd
        tags.append(cmd[3])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    return tags


def _publish(monkeypatch: pytest.MonkeyPatch, *cores: str) -> None:
    """Releases of these cores, newest first."""
    releases = [
        {
            "tag_name": core,
            "published_at": f"2026-01-{28 - i:02d}T00:00:00Z",
            "assets": [
                {
                    "name": f"manifest-{core}.json",
                    "browser_download_url": f"https://x/releases/download/"
                    f"{core}/manifest-{core}.json",
                }
            ],
        }
        for i, core in enumerate(cores)
    ]
    monkeypatch.setattr(cli_mod, "_gh_api", lambda endpoint: releases)


def _delete(**kw: Any) -> int:
    args = {
        "json": False,
        "target": "rocky9",
        "arch": "x86_64",
        "remote": True,
        "yes": True,
    }
    return cmd_delete(argparse.Namespace(**(args | kw)))


def test_takes_the_default_kernels_release(
    deleted: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(monkeypatch, K5, K7)
    assert _delete() == EXIT_OK
    assert deleted == [K7]


def test_refuses_when_only_another_kernel_is_published(
    deleted: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(monkeypatch, K5)
    assert _delete() == EXIT_ERROR
    assert deleted == []


def test_kernel_and_tag_still_choose_another(
    deleted: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(monkeypatch, K5, K7)
    assert _delete(kernel="5.14-rhel9.5") == EXIT_OK
    assert _delete(tag="retired-release") == EXIT_OK
    assert deleted == [K5, "retired-release"]


@pytest.mark.parametrize("kernel", [None, "stable"])
def test_refuses_a_kernel_no_release_name_shows(
    deleted: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kernel: str | None,
) -> None:
    """mainline's default is a moving alias, so any release would match."""
    targets = yaml.safe_load(cfg.TARGETS_YAML.read_text())
    targets["targets"]["rocky9"]["kernels"].update(
        default="stable", available=["stable", "latest"]
    )
    cfg.TARGETS_YAML.write_text(yaml.dump(targets))
    _publish(monkeypatch, "rocky9-x86_64-7.4.0-rc1")

    assert _delete(kernel=kernel) == EXIT_ERROR
    assert deleted == []
    assert "--tag" in capsys.readouterr().err


def test_retired_target_is_told_to_use_tag(
    deleted: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish(monkeypatch, "rocky7-x86_64-3.10.0-1160.el7")
    assert _delete(target="rocky7") == EXIT_NOT_FOUND
    assert "--tag" in capsys.readouterr().err
    assert _delete(target="rocky7", tag="old-release") == EXIT_OK
    assert deleted == ["old-release"]
