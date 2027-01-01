"""Subtests' byte ranges in consoles and suite logs (log_cuts), and the
cause of a panic in a kernel log (crash_text)."""

from __future__ import annotations

import re

from ltvm_pkg import crash_text, log_cuts

# What test-framework.sh's banner(), log() and complete_test() printed
# when run by hand, on the console as `lctl mark` puts it there.
CONSOLE = "\r\n".join(
    [
        "[    1.000001] Linux version 5.14.0",
        *(
            f"[   60.000001] Lustre: DEBUG MARKER: {line}"
            for line in (
                "-----============= acceptance-small: sanity ============----- "
                "Thu Dec 31 04:18:25 UTC 2026",
                "=== sanity: start setup 04:18:25 (1798690705) ===",
                "=== sanity: finish setup 04:18:25 (1798690705) ===",
                "== sanity test 0a: touch; rm (it's a *test*) <a|b> /mnt/x "
                "==================== 04:18:25 (1798690705)",
                "== sanity test 24H: longer than fifty six characters ==== "
                "04:18:26 (1798690706)",
                "SKIP: sanity test_24H needs different host for mdt1 mdt2",
                "SKIP: sanity test_42a skipping excluded test 42a",
                "== sanity test 42b: sync flush ==== 04:18:27 (1798690707)",
                "== sanity test 42b: sync flush (repeat 2/10 iter, 1/0 min) "
                "==== 04:18:28 (1798690708)",
                "=== sanity: start cleanup 04:18:29 (1798690709) ===",
                "=== sanity: finish cleanup 04:18:30 (1798690710) ===",
                "== sanity test complete, duration 12 sec ==== 04:18:31 "
                "(1798690711)",
            )
        ),
        "[   61.000001] reboot: Restarting system",
        "",
    ]
).encode()


def lines(data: bytes, cut: log_cuts.Cut) -> list[str]:
    return [
        re.sub(r"^\[[ .\d]+\] (Lustre: DEBUG MARKER: )?", "", x)
        for x in data[cut.start : cut.end].decode().splitlines()
    ]


class TestScan:
    def test_what_the_framework_prints(self) -> None:
        got = log_cuts.scan(CONSOLE, console=True)
        assert [(c.test, c.iteration, c.epoch) for c in got.cuts] == [
            ("setup", 1, 1798690705),
            ("0a", 1, 1798690705),
            ("24H", 1, 1798690706),
            ("42a", 1, None),
            ("42b", 1, 1798690707),
            ("42b", 2, 1798690708),
            ("cleanup", 1, 1798690709),
        ]
        assert not any(c.open for c in got.cuts)
        texts = [lines(CONSOLE, c) for c in got.cuts]
        assert len(texts[0]) == 2 and "finish setup" in texts[0][1]
        assert len(texts[1]) == 1
        # Its own skip is in its cut; one the run left out is a line.
        assert texts[2][1].startswith("SKIP: sanity test_24H needs")
        assert texts[3] == ["SKIP: sanity test_42a skipping excluded test 42a"]
        assert "finish cleanup" in texts[-1][-1]

    def test_cuts_do_not_overlap_and_keep_other_lines(self) -> None:
        cuts = log_cuts.scan(CONSOLE, console=True).cuts
        for a, b in zip(cuts, cuts[1:], strict=False):
            assert a.end <= b.start
            assert CONSOLE[a.start - 1 : a.start] == b"\n"

    def test_the_last_one_before_a_crash_is_open(self) -> None:
        data = (
            b"[ 1.0] Lustre: DEBUG MARKER: == sanity test 1: a == 1 (1798690705)\r\n"
            b"[ 2.0] Lustre: DEBUG MARKER: == sanity test 2: b == 1 (1798690706)\r\n"
            b"[ 3.0] Kernel panic - not syncing: LBUG\r\n[ 0.0] Linux ver"
        )
        got = log_cuts.scan(data, console=True)
        last = got.cuts[-1]
        assert (last.test, last.end) == ("2", len(data))
        assert last.open and not got.cuts[0].open

    def test_a_suite_inside_a_subtest(self) -> None:
        text = "\n".join(
            [
                "== sanity-compr test sanity: run sanity == 1 (1798690705)",
                "== sanity test 0a: x == 1 (1798690706)",
                "== sanity test 1: y == 1 (1798690707)",
                "== sanity test complete, duration 2 sec == 1 (1798690708)",
                "outer goes on",
                "== sanity-compr test 5: z == 1 (1798690709)",
                "of 5",
                "",
            ]
        ).encode()
        got = log_cuts.scan(text, console=False)
        (outer,) = got.find("sanity-compr", "sanity")
        (one,) = got.find("sanity", "1")
        (five,) = got.find("sanity-compr", "5")
        assert outer.start == 0 and outer.end == five.start
        assert text[one.start : one.end].count(b"\n") == 1
        assert outer.start < one.start < one.end < outer.end
        assert five.open and not outer.open

    def test_an_outer_subtest_that_crashed_in_the_inner_one(self) -> None:
        text = (
            b"== sanity-compr test sanity: run == 1 (1798690705)\n"
            b"== sanity test 0a: x == 1 (1798690706)\n"
        )
        got = log_cuts.scan(text, console=False)
        assert [(c.test, c.open) for c in got.cuts] == [
            ("sanity", True),
            ("0a", True),
        ]

    def test_a_suite_that_prints_another_ones_name(self) -> None:
        text = b"== parallel-scale-nfs test iorssf: x == 1 (1798690705)\n"
        got = log_cuts.scan(text, console=False)
        assert got.find("parallel-scale-nfsv3", "iorssf")
        both = log_cuts.scan(
            text + b"== sanity test 1: x == 1 (1798690705)\n", console=False
        )
        assert not both.find("parallel-scale-nfsv3", "iorssf")

    def test_no_markers(self) -> None:
        got = log_cuts.scan(b"[ 1.0] Lustre: mounted\n" * 3, console=True)
        assert not got.cuts and not got.find("sanity", "1")
        assert not log_cuts.scan(b"", console=True).cuts

    def test_a_console_cut_off_in_a_marker(self) -> None:
        data = b"[ 1.0] Lustre: DEBUG MARKER: == sanity test 1: a ==="
        assert log_cuts.scan(data, console=True).cuts[0].end == len(data)
        half = b"[ 1.0] Lustre: DEBUG MARKER: == sanity te"
        assert not log_cuts.scan(half, console=True).cuts


def cause(text: str) -> dict[str, str]:
    data = text.replace("\n", "\r\n").encode()
    (at,) = crash_text.panics(data)
    return crash_text.describe(data, at)


class TestCrashText:
    def test_an_assertion(self) -> None:
        got = cause(
            "[  10.1] LustreError: 9:0:(lu_object.c:12:lu_put()) ASSERTION( "
            "x == 0 ) failed: \n"
            "[  10.1] LustreError: 9:0:(lu_object.c:12:lu_put()) LBUG\n"
            "[  10.2] Kernel panic - not syncing: LBUG\n"
        )
        assert got == {
            "kind": "assertion",
            "line": "LustreError: 9:0:(lu_object.c:12:lu_put()) ASSERTION( "
            "x == 0 ) failed:",
            "at": "lu_object.c:12",
            "function": "lu_put",
        }

    def test_an_x86_oops(self) -> None:
        got = cause(
            "[  10.1] BUG: unable to handle page fault for address: 00ff\n"
            "[  10.1] Oops: 0000 [#1] PREEMPT SMP PTI\n"
            "[  10.1] RIP: 0010:ll_foo.isra.0+0x12/0x80 [lustre]\n"
            "[  10.2] Kernel panic - not syncing: Fatal exception\n"
        )
        assert got["kind"] == "oops" and got["function"] == "ll_foo.isra.0"
        assert got["line"].startswith("BUG: unable to handle page fault")

    def test_an_arm64_oops(self) -> None:
        got = cause(
            "[  10.1][  T99] Unable to handle kernel NULL pointer dereference "
            "at virtual address 0000000000000008\n"
            "[  10.1][  T99] Internal error: Oops: 96000004 [#1] SMP\n"
            "[  10.1][  T99] pc : osc_bar+0x1c/0x90 [osc]\n"
            "[  10.2][  T99] Kernel panic - not syncing: Oops: Fatal\n"
        )
        assert got["kind"] == "oops" and got["function"] == "osc_bar"
        assert got["line"].startswith("Unable to handle kernel NULL")

    def test_a_bare_panic(self) -> None:
        got = cause(
            "[ 9.9] Kernel panic - not syncing: sysrq triggered crash\n"
        )
        assert got == {
            "kind": "panic",
            "line": "Kernel panic - not syncing: sysrq triggered crash",
        }

    def test_an_earlier_boots_crash_is_not_this_ones(self) -> None:
        data = (
            b"LustreError: 1:0:(a.c:1:old()) LBUG\n"
            b"Kernel panic - not syncing: LBUG\n"
            b"Linux version 5.14.0\n"
            b"Kernel panic - not syncing: softlockup: hung tasks\n"
        )
        first, second = crash_text.panics(data)
        assert crash_text.describe(data, first)["function"] == "old"
        assert crash_text.describe(data, second) == {
            "kind": "lockup",
            "line": "Kernel panic - not syncing: softlockup: hung tasks",
        }

    def test_a_power_cut_is_no_crash(self) -> None:
        cut = b"ltvm-power: off\nKernel panic - not syncing: sysrq\n"
        assert not crash_text.panics(cut)
        later = cut + b"Linux version 5\nKernel panic - not syncing: LBUG\n"
        assert len(crash_text.panics(later)) == 1
