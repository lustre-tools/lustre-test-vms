"""Under --json the "error:" line a handler exits on becomes JSON."""

from __future__ import annotations

import argparse
import json
import sys

import pytest

from ltvm_pkg.cli.util import run_handler
from ltvm_pkg.qemu_run import die


def test_only_the_line_the_handler_exits_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handler(_args: argparse.Namespace) -> None:
        print("error: went on after this", file=sys.stderr)
        print("progress", file=sys.stderr)
        die("two\nlines", 3)

    assert run_handler(handler, argparse.Namespace(), True) == 3
    plain, js = capsys.readouterr().err.split("progress\n")
    assert plain == "error: went on after this\n"
    assert json.loads(js) == {"error": "two\nlines"}


def test_an_error_without_an_exit_stays(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handler(_args: argparse.Namespace) -> None:
        print("error: last", file=sys.stderr)

    assert run_handler(handler, argparse.Namespace(), True) == 0
    assert capsys.readouterr().err == "error: last\n"


def test_plain_mode_is_untouched(capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace()
    assert run_handler(lambda _args: die("no"), args, False) == 1
    assert capsys.readouterr().err == "error: no\n"
