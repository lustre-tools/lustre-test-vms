"""Header grammar and placement, with the Lustre shell as a reference."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from ltvm_pkg import ltsh_checks as checks
from ltvm_pkg import (
    ltsh_header,
)

_FIELDS = {
    "summary": "check header fields",
    "jira": "LU-1234",
    "commit": """['1ac4b9598ad6 ("LU-1234 dne: description")']""",
    "description": ">\n#   one line\n#   two lines",
    "keywords": "[dne, lmv]",
    "duration": "25",
    "requires": "\n#   ostcount: 2",
    "fills": "[ost]",
    "start": "formatted",
    "end": "unmounted",
    "expect": "must_fail",
    "slow": "true",
    "always_except": "LU-1234",
    "fsck": "each",
    "modifies": "[quota]",
    "observes": "[]",
}

_REQUIREMENTS = {
    "mdtcount": ("2", "'> 2'"),
    "ostcount": ("'<= 4'", "'< 4'"),
    "clientcount": ("1", "'!= 1'"),
    "mdsnodes": ("1", "2"),
    "ossnodes": ("1", "'== 2'"),
    "remote_client": ("false", "true"),
    "remote_mds": ("false", "true"),
    "remote_ost": ("false", "true"),
    "remote_nodes": ("'== 0'", "1"),
    "failover": ("[]", "[mds]"),
    "ipv6": ("false", "true"),
    "memory": ("2097152", "2098m"),
    "target_size": ("1gib", "2g"),
    "mdt_size": ("1024M", "2048M"),
    "ost_size": ("1048576", "1048577"),
    "devices": ("[fs2, t10pi]", "[bad]"),
    "mds1_version": ("v2_17_50_0-300-gabc", "v2_17_51"),
    "ost1_version": ("'<= v2_17_50.255'", "'< 2.17.50.250'"),
    "mgs_version": ("2.17.50", "2.18.0"),
    "client_version": ("'== 2.17.50.255'", "'!= 2.17.50.255'"),
    "linux_version": ("'< 6.12.0'", "'> 5.14.0'"),
    "fstype": ("[zfs, ldiskfs]", "zfs"),
    "mds1_fstype": ("ldiskfs", "zfs"),
    "ost1_fstype": ("ldiskfs", "zfs"),
    "nettype": ("tcp", "o2ib"),
    "security": ("none", "gss"),
    "pagesize": ("'== 04k'", "'!= 4K'"),
    "mds1_pagesize": ("'<= 4096'", "'< 4K'"),
    "ost1_pagesize": ("4096", "64K"),
    "mgs": ("combined", "separate"),
    "tools": ("[printf, fixture_tool]", "fixture_missing_tool"),
    "nics": ("2", "'> 2'"),
    "free_space": ("1M", "2MiB"),
    "free_inodes": ("01KI", "2k"),
    "mdt_free_space": ("1024", "1025"),
    "mdt_free_inodes": ("1KB", "1m"),
    "ost_free_space": ("'<= 1024KI'", "'< 1M'"),
    "ost_free_inodes": ("1KIB", "2KB"),
    "reason": ("a reason", "another reason"),
}


def _file(lines: str, name: str = "1") -> str:
    return (
        f"# ---\n# summary: fixture\n{lines}\n# ...\ntest_{name}() {{ :; }}\n"
    )


def _req(key: str, value: str, name: str = "1") -> str:
    return _file(f"# requires:\n#   {key}: {value}", name)


def _machine() -> checks.Machine:
    version = checks.version_code("2.17.50.255")
    return checks.Machine(
        counts={"mdts": 2, "osts": 4, "clients": 1, "mds": 1, "oss": 1},
        values={
            **dict.fromkeys(checks.PAGES, 4096),
            **dict.fromkeys(checks.FREE, 1024),
            **dict.fromkeys(checks.SIZES, 1048576),
            **dict.fromkeys(checks.VERSIONS, version),
            "linux_version": checks.version_code("5.14.0"),
            "nics": 2,
            "remote_nodes": 0,
            "memory": 2 << 20,
        },
        fstypes={"mds1": "ldiskfs", "ost1": "ldiskfs"},
        tools={"printf", "fixture_tool"},
        pi=True,
        fs2=True,
    )


def _result(
    header: ltsh_header.Header,
    machine: checks.Machine,
    parallel: bool = False,
    *,
    actual: bool = False,
) -> str:
    for f in checks.evaluate(header, machine, parallel=parallel, actual=actual):
        if f.status in {"skip", "skip_env", "error", "pending"}:
            return f.status
    return "run"


@pytest.mark.parametrize("key,value", _FIELDS.items())
def test_every_top_level_field(key: str, value: str) -> None:
    assert set(_FIELDS) == ltsh_header.FIELDS
    h = ltsh_header.parse(Path(), _file(f"# {key}: {value}"))[0]["1"]
    assert h.errors == []
    assert (key in h.values) or key == "requires"
    if key == "start":
        assert h.end == "stopped"
        assert h.state_changes == {"mount", "format"}
        assert h.modifies is None
    elif key == "always_except":
        assert _result(h, _machine()) == "skip"
    elif key == "fills":
        assert h.words("fills") == ["ost"] and not h.hold_order
    elif key == "observes":
        assert h.observes == set()


@pytest.mark.parametrize("key,values", _REQUIREMENTS.items())
def test_every_requires_field(key: str, values: tuple[str, str]) -> None:
    assert set(_REQUIREMENTS) == checks.REQUIRES
    for index, value in enumerate(values):
        h = ltsh_header.parse(Path(), _req(key, value))[0]["1"]
        want = (
            "pending"
            if key in checks.PENDING
            else "run"
            if index == 0 or key == "reason"
            else "error"
            if key == "devices"
            else "run"
            if key == "tools"
            else "skip"
        )
        assert _result(h, _machine()) == want


@pytest.mark.parametrize(
    "suffix,shift",
    [
        ("", 0),
        ("B", 0),
        ("i", 0),
        ("KiB", 10),
        ("mI", 20),
        ("GB", 30),
        ("t", 40),
    ],
)
def test_free_units(suffix: str, shift: int) -> None:
    assert checks.number("02" + suffix, inodes=True) == 2 << shift
    assert checks.number("02" + suffix) == 2 << max(0, shift - 10)


def test_defaults_overrides_and_unknown_lists() -> None:
    text = """\
# ---
# requires:
#   ostcount: 2
# keywords: [dne]
# modifies:
#   - quota
# fills: [ost]
# subtests:
#   9a:
#     summary: 'quote '' here'
#     keywords: [pool]
#     modifies: []
#     observes: []
#     fills: []
# ...

test_9a() { :; }

# ---
# summary: next
# start: formatted
# requires:
#   ostcount: '<= 2'
#   mdtcount: 3
# ...
# still attached

test_9b() { :; }
"""
    headers, errors = ltsh_header.parse(Path(), text)
    first, second = headers["9a"], headers["9b"]
    assert not errors and not first.errors and not second.errors
    assert first.values["summary"] == "quote ' here"
    assert first.words("keywords") == ["pool", "dne"]
    assert first.words("fills") == []
    assert first.modifies == {"quota"} and first.observes == set()
    assert second.words("fills") == ["ost"]
    assert (second.start, second.end) == ("formatted", "stopped")
    assert second.modifies == {"quota", "mount", "format"}
    assert second.observes is None


@pytest.fixture(scope="module")
def lustre_tests() -> Path:
    tree = os.environ.get("LTVM_LUSTRE_TEST_TREE")
    if not tree:
        pytest.skip(
            "set LTVM_LUSTRE_TEST_TREE for the real Lustre shell comparison"
        )
    tests = Path(tree) / "lustre" / "tests"
    assert (tests / "ltsh.sh").is_file() and (tests / "ltsh.awk").is_file()
    return tests


def test_awk_parser_matches_reference_files(lustre_tests: Path) -> None:
    for path in sorted((lustre_tests / "sanity-ltsh.d").glob("*.ltsh")):
        awk = subprocess.run(
            ["awk", "-f", str(lustre_tests / "ltsh.awk"), str(path)],
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        pairs = dict(line.split("\t", 1) for line in awk.split("\n") if line)
        fields, errors = ltsh_header.flatten(path.read_text())
        assert fields == {
            k: v for k, v in pairs.items() if not k.startswith("_error")
        }, path
        assert "; ".join(errors) == "; ".join(
            v for k, v in pairs.items() if k.startswith("_error")
        ), path


_STUBS = r"""
log() { :; }
always_except() { ALWAYS_EXCEPT+=" $2"; }
skip() { exit 45; }
error() { exit 46; }
skip_env() { exit 47; }
fixture_tool() { :; }
get_facets() { echo mds1,ost1; }
facets_nodes() { echo server; }
facet_passive_host() { :; }
mdts_nodes() { echo server; }
osts_nodes() { echo server; }
get_node_count() { echo 1; }
remote_node() { [[ $REMOTE == 1 ]]; }
combined_mgs_mds() { [[ $MGS_MODE == combined ]]; }
get_page_size() { echo "$PAGE"; }
facet_fstype() { echo "$FSTYPE"; }
facet_device() { echo /dev/fake; }
is_blkdev() { return 0; }
ltsh_check_device() {
    if [[ $2 == t10pi && $PI == 1 || $2 == size && $3 -le $DISK ]]; then
        return 0
    fi
    echo 'skip: backing device'
    return 1
}
comma_list() { echo fake; }
do_node() {
    if [[ $3 == cat ]]; then
        echo "MemTotal: $MEM kB"
    else
        local n
        for ((n=1; n <= NICS; n++)); do echo "    $n: eth$n"; done
    fi
}
is_mounted() { [[ $MOUNTED == 1 ]]; }
fixture_lfs() { echo "$FREE"; }
LFS=fixture_lfs
LNETCTL=lnetctl
MDSCOUNT=$MDTS
OSTCOUNT=$OSTS
CLIENTCOUNT=1
CLIENT_VERSION=$(version_code 2.17.50.255)
OST1_VERSION=$CLIENT_VERSION
MGS_VERSION=$CLIENT_VERSION
MDS1_VERSION=$CLIENT_VERSION
LINUX_VERSION_CODE=$(version_code "$KERNEL")
if [[ $FS2 == 1 ]]; then
    fs2mds_DEV=/dev/fake2
    fs2ost_DEV=/dev/fake3
fi
ltsh_init
for id in "${LTSH_QUEUE[@]}"; do
    case " $ALWAYS_EXCEPT $EXCEPT_SLOW " in
        *" $id "*) printf '%s skip\n' "$id"; continue ;;
    esac
    why=$(ltsh_check_static "$id")
    if [[ -n $why ]]; then
        printf '%s %s\n' "$id" "${why%%:*}"
        continue
    fi
    (
        ltsh_check_nics "$id"
        if [[ ${LTSH_META[$id:start]} != mounted ]]; then MOUNTED=0; fi
        ltsh_check_space "$id"
    )
    case $? in
        45) state=skip ;;
        46) state=error ;;
        47) state=skip_env ;;
        *) state=run ;;
    esac
    printf '%s %s\n' "$id" "$state"
done
"""


@pytest.mark.parametrize(
    "alternate,parallel", [(False, False), (True, False), (False, True)]
)
def test_matches_real_shell(
    tmp_path: Path, lustre_tests: Path, alternate: bool, parallel: bool
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "ltsh.awk").symlink_to(lustre_tests / "ltsh.awk")
    fragments = tests / "fixture.d"
    fragments.mkdir()
    headers = {}
    for key, values in _REQUIREMENTS.items():
        if key in checks.PENDING:
            continue
        for value in values:
            name = str(len(headers) + 1)
            text = _req(key, value, name)
            path = fragments / f"test_{name}.ltsh"
            path.write_text(text)
            headers.update(ltsh_header.parse(path, text)[0])
    for fields in (
        "# modifies: []\n# observes: []",
        "# modifies: []",
        "# modifies: []\n# observes: []\n# start: formatted",
        "# modifies: []\n# observes: []\n# end: unmounted",
        "# modifies: []\n# observes: []\n# fsck: last",
        "# always_except: LU-1234",
        "# expect: must_fail",
        "# requires:\n#   free_inodes: 20\n# start: stopped",
        "# requires:\n#   nics: 2\n# start: stopped",
    ):
        name = str(len(headers) + 1)
        text = _file(fields, name)
        path = fragments / f"test_{name}.ltsh"
        path.write_text(text)
        headers.update(ltsh_header.parse(path, text)[0])
    framework = (lustre_tests / "test-framework.sh").read_text()
    version_code = re.search(r"(?ms)^version_code\(\) \{.*?^}", framework)
    assert version_code
    m = _machine()
    if alternate:
        m = replace(
            m,
            counts=m.counts | {"mdts": 4},
            values=m.values
            | dict.fromkeys(checks.PAGES, 65536)
            | dict.fromkeys(checks.FREE, 4096)
            | {
                "memory": 1048576,
                "nics": 1,
                "linux_version": checks.version_code("6.12.0"),
            },
            remote=True,
            pi=False,
            fs2=False,
            fstypes={"mds1": "zfs", "ost1": "zfs"},
        )
    env = {
        **os.environ,
        "LUSTRE": str(tmp_path),
        "TESTSUITE": "fixture",
        "PARALLEL": "yes" if parallel else "no",
        "REMOTE": str(int(m.remote)),
        "PAGE": str(m.values["pagesize"]),
        "FSTYPE": m.fstypes["mds1"],
        "PI": str(int(m.pi)),
        "FS2": str(int(m.fs2)),
        "DISK": str(m.values["target_size"]),
        "MEM": str(m.values["memory"]),
        "NICS": str(m.values["nics"]),
        "FREE": str(m.values["free_space"]),
        "MOUNTED": "1",
        "OSTS": str(m.counts["osts"]),
        "MDTS": str(m.counts["mdts"]),
        "KERNEL": "6.12.0" if alternate else "5.14.0",
    }
    result = subprocess.run(
        [
            "bash",
            "-c",
            '. "$1"\n' + version_code[0] + "\n" + _STUBS,
            "stub",
            str(lustre_tests / "ltsh.sh"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    actual = dict(line.split() for line in result.stdout.splitlines())
    assert actual == {
        name: _result(h, m, parallel, actual=True)
        for name, h in headers.items()
    }
