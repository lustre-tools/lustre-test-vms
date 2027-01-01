"""Under --json the "error:" line a handler exits on becomes JSON."""

from __future__ import annotations

import argparse
import json
import sys
import threading

import pytest

from ltvm_pkg.cli.util import died_as_error, run_handler
from ltvm_pkg.qemu_run import die
from ltvm_pkg.vm_state import CommandError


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


def test_threads_inside_one_do_not_swap_stderr() -> None:
    """The first to end put back the stderr it had found, and what the
    other one died on was printed."""
    first_in, second_in, first_out = (threading.Event() for _ in range(3))
    said: list[str] = []

    def first() -> None:
        with died_as_error():
            first_in.set()
            second_in.wait(10)
        first_out.set()

    def second() -> None:
        first_in.wait(10)
        try:
            with died_as_error():
                second_in.set()
                first_out.wait(10)
                die("no ssh")
        except CommandError as e:
            said.append(str(e))

    before = sys.stderr
    with died_as_error():
        threads = [threading.Thread(target=f) for f in (first, second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert said == ["no ssh"] and sys.stderr is before
