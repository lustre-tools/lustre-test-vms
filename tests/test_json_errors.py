"""_json_errors: the "error:" line a handler exits on becomes JSON."""

from __future__ import annotations

import json
import sys

import pytest

from ltvm_pkg.cli.util import _json_errors
from ltvm_pkg.qemu_run import die


def test_only_the_line_the_handler_exits_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc, _json_errors(True):
        print("error: went on after this", file=sys.stderr)
        print("progress", file=sys.stderr)
        die("two\nlines", 3)
    assert exc.value.code == 3
    plain, js = capsys.readouterr().err.split("progress\n")
    assert plain == "error: went on after this\n"
    assert json.loads(js) == {"error": "two\nlines"}


def test_an_error_without_an_exit_stays(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _json_errors(True):
        print("error: last", file=sys.stderr)
    assert capsys.readouterr().err == "error: last\n"


def test_plain_mode_is_untouched(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit), _json_errors(False):
        die("no")
    assert capsys.readouterr().err == "error: no\n"
