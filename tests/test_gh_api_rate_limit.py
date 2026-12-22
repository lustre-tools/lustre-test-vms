"""GitHub's rate limit, as ``_gh_api`` and its callers handle it."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import ltvm_pkg.target_config as cfg
from ltvm_pkg import cli as cli_mod
from ltvm_pkg.cli import EXIT_OK, _gh_api, cmd_target_show, cmd_targets
from ltvm_pkg.cli.fetch import _republished_at

LIMITED = (
    22,
    "HTTP/2 403\nx-ratelimit-remaining: 0\n\n",
    "curl: (22) The requested URL returned error: 403",
)
OK = (0, 'HTTP/2 200\nx-ratelimit-remaining: 9\n\n[{"tag_name": "v1"}]', "")
Curl = list[tuple[list[str], "str | None"]]


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str, str]]:
    """What each curl run answers, in order; none reaches the network."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return []


@pytest.fixture
def calls(
    answers: list[tuple[int, str, str]], monkeypatch: pytest.MonkeyPatch
) -> Curl:
    """Each curl run's command and stdin."""
    seen: Curl = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        assert cmd[0] == "curl"
        seen.append((cmd, kwargs.get("input")))
        return subprocess.CompletedProcess(cmd, *answers.pop(0))

    monkeypatch.setattr("subprocess.run", run)
    return seen


def test_error_names_the_limit_and_the_way_out(
    answers: list[tuple[int, str, str]], calls: Curl
) -> None:
    answers += [LIMITED]
    with pytest.raises(RuntimeError, match="rate limit.*\n.*GH_TOKEN"):
        _gh_api("releases")


def test_other_403_is_not_called_a_rate_limit(
    answers: list[tuple[int, str, str]], calls: Curl
) -> None:
    answers += [(22, "HTTP/2 403\nx-ratelimit-remaining: 41\n\n", "403")]
    with pytest.raises(RuntimeError) as e:
        _gh_api("releases")
    assert "rate limit" not in str(e.value)


@pytest.mark.parametrize("var", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_token_is_used_past_the_limit_and_never_in_argv(
    answers: list[tuple[int, str, str]],
    calls: Curl,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
) -> None:
    monkeypatch.setenv(var, "s3cret")
    answers += [LIMITED, OK]
    assert _gh_api("releases") == [{"tag_name": "v1"}]
    assert [stdin for _, stdin in calls] == [
        None,
        "Authorization: Bearer s3cret\n",
    ]
    assert not any("s3cret" in arg for cmd, _ in calls for arg in cmd)


def test_token_is_not_sent_below_the_limit(
    answers: list[tuple[int, str, str]],
    calls: Curl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "s3cret")
    answers += [OK]
    _gh_api("releases")
    assert [stdin for _, stdin in calls] == [None]


def test_rejected_token_is_reported_with_the_limit(
    answers: list[tuple[int, str, str]],
    calls: Curl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "expired")
    answers += [LIMITED, (22, "HTTP/2 401\n\n", "curl: (22) error: 401")]
    with pytest.raises(RuntimeError, match="(?s)rate limit.*GH_TOKEN.*401"):
        _gh_api("releases")


def test_unchecked_republish_is_said(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def limited(endpoint: str) -> None:
        raise RuntimeError("GitHub API rate limit reached")

    monkeypatch.setattr(cli_mod, "_gh_api", limited)
    tag_file = tmp_path / "tag"
    tag_file.write_text("v1\n")
    assert _republished_at("v1", tag_file) == ""
    err = capsys.readouterr().err
    assert "republished" in err
    assert "rate limit" in err


@pytest.mark.parametrize("use_json", [False, True])
@pytest.mark.parametrize("command", [cmd_targets, cmd_target_show])
def test_target_list_and_show_say_why_remote_is_unknown(
    answers: list[tuple[int, str, str]],
    calls: Curl,
    tmp_targets: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: Any,
    use_json: bool,
) -> None:
    monkeypatch.setattr(cfg, "TARGETS_DIR", tmp_targets / "targets")
    monkeypatch.setattr(
        cfg, "TARGETS_YAML", tmp_targets / "targets" / "targets.yaml"
    )
    monkeypatch.setattr(cfg, "ARTIFACTS_DIR", tmp_targets / "artifacts")
    answers += [LIMITED]
    args = argparse.Namespace(json=use_json, target="rocky9", arch="x86_64")
    assert command(args) == EXIT_OK
    out, err = capsys.readouterr()
    assert "rate limit" in err
    assert "GH_TOKEN" in err
    assert "unreachable" not in out
    if use_json:
        assert '"remote_release": "?"' in json.dumps(json.loads(out))
