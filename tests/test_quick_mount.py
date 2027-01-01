"""The mount without the test framework: quick_mount.py, quick-mount.sh."""

from __future__ import annotations

import argparse
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import lustre_mount, mount_check, quick_mount
from ltvm_pkg.vm_cluster import OstFilePlan, generate_local_sh
from ltvm_pkg.vm_state import EXIT_ERROR, EXIT_TIMEOUT, ClusterInfo, load_nodes
from tests.fake_guests import NODES, Guests, command, install

_BASH = subprocess.run(
    ["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
).stdout.strip()
pytestmark = pytest.mark.skipif(
    int(_BASH or 0) < 4, reason="the scripts are for the guest's bash"
)

# What the test framework's stock cfg/local.sh sets, as far as it matters.
STOCK = """
FSNAME=${FSNAME:-lustre}
mds_HOST=${mds_HOST:-$(hostname)}
mgs_HOST=${mgs_HOST:-$mds_HOST}
ost_HOST=${ost_HOST:-$(hostname)}
MDSDEVBASE=/tmp/lustre-mdt
OSTDEVBASE=/tmp/lustre-ost
MGSNID=${MGSNID:-$(h2nettype $mgs_HOST)}
FSTYPE=${FSTYPE:-ldiskfs}
TIMEOUT=${TIMEOUT:-20}
MOUNT=/mnt/lustre
MOUNT_OPTS=${MOUNT_OPTS:-"user_xattr,flock"}
"""
VM_DISKS = """
MDSCOUNT=2
MDSDEV1=/dev/vdb
MDSDEV2=/dev/vdc
OSTCOUNT=2
OSTDEV1=/dev/vdd
OSTDEV2=/dev/vde
"""


def _read(cfg: str) -> str:
    """What READ prints for a cfg/local.sh, in the shell _look() gives it."""
    r = subprocess.run(
        ["bash", "-c", f"{STOCK}\n{cfg}\n{quick_mount.READ}"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        check=True,
    )
    return r.stdout


def _layout(cfg: str, only_node: str = "") -> quick_mount.Layout:
    lines = (line.split() for line in _read(cfg).splitlines())
    return quick_mount.parse({w[0]: w[1:] for w in lines}, only_node)


def _vm(cfg: str = "") -> quick_mount.Layout:
    return _layout(VM_DISKS + cfg, "v")


def _cluster(*specs: str, **kw: Any) -> quick_mount.Layout:
    """The layout of a cluster, each node given as ROLES:NAME:DISKS or as
    PARTNER=PRIMARY."""
    nodes: list[dict[str, Any]] = []
    for spec in specs:
        if "=" in spec:
            name, primary = spec.split("=")
            nodes.append({"name": name, "roles": [], "failover_for": primary})
            continue
        roles, name, disks = spec.split(":")
        node = {"name": name, "roles": roles.split("+"), "ip": "10.0.0.1"}
        node["mdt_disks"] = int(disks) if "mds" in roles else 0
        node["ost_disks"] = int(disks) if "oss" in roles else 0
        nodes.append(node)
    return _layout(generate_local_sh(ClusterInfo("c", nodes), **kw))


def _calls(steps: list[dict[str, str]]) -> list[dict[str, list[str]]]:
    """Each node's calls in each step, without the script before them."""
    script = quick_mount.SCRIPT.read_text()
    return [
        {n: s.partition(script)[2].split("\n")[1:] for n, s in step.items()}
        for step in steps
    ]


# === what is mounted where ===


def test_a_vms_targets() -> None:
    layout = _vm("MDSSIZE=100\nOSTSIZE=200")
    assert not layout.own_mgt
    t = layout.named("ost2")
    assert (t.host, t.disk, t.size, t.backend) == (
        "v",
        "/dev/vde",
        "200",
        "ldiskfs",
    )
    assert t.dataset == "lustre-ost2/ost2"
    assert layout.named("mds2").size == "100"
    # Left for the guest to ask its LNet.
    assert layout.settings["MGSNID"] == ""


def test_a_vm_without_disks_has_the_frameworks_files() -> None:
    layout = _layout("", "v")
    assert [t.disk for t in layout.targets if t.kind != "mgs"] == [
        "/tmp/lustre-mdt1",
        "/tmp/lustre-ost1",
        "/tmp/lustre-ost2",
    ]


def test_each_kind_of_target_has_its_backend() -> None:
    layout = _vm("FSTYPE=ldiskfs\nexport OSTFSTYPE=zfs\nmds2_FSTYPE=wbcfs")
    assert {t.name: t.backend for t in layout.targets} == {
        "mgs": "ldiskfs",
        "mds1": "ldiskfs",
        "mds2": "wbcfs",
        "ost1": "zfs",
        "ost2": "zfs",
    }


def test_a_clusters_own_block_is_read() -> None:
    layout = _cluster(
        "mgs+mds:m:2",
        "oss:o:1",
        "client:c:0",
        "m2=m",
        ost_files=OstFilePlan({2: "o"}, 300),
        ost_count=2,
    )
    assert {t.name: (t.host, t.partner) for t in layout.targets} == {
        "mgs": ("m", "m2"),
        "mds1": ("m", "m2"),
        "mds2": ("m", "m2"),
        "ost1": ("o", ""),
        "ost2": ("o", ""),
    }
    assert layout.named("ost2").disk.endswith("/ost2")
    assert layout.settings["MGSNID"] == "10.0.0.1@tcp"
    assert not layout.own_mgt


def test_a_cfg_that_says_nothing_is_an_error() -> None:
    with pytest.raises(RuntimeError, match="cannot read the targets"):
        quick_mount.parse({"up": []})


# === the steps ===


def test_a_vm_does_it_all_in_one_command() -> None:
    (step,) = _calls(quick_mount.steps(_vm(), ["v"]))
    assert step == {
        "v": [
            "load_server ldiskfs",
            "format",
            "start mds1",
            "start mds2",
            "start ost1 ost2",
            "wait_mdts 6",
            "mount_client",
        ]
    }


def test_a_cluster_waits_only_where_it_has_to() -> None:
    layout = _cluster("mgs+mds:m:2", "oss:o:2", "client:c:0", "client:d:0")
    assert _calls(quick_mount.steps(layout, ["c", "d"])) == [
        {
            "m": [
                "load_server ldiskfs",
                "format",
                "start mds1",
                "start mds2",
            ],
            "o": ["load_server ldiskfs", "format"],
            "c": ["load_client"],
            "d": ["load_client"],
        },
        {"o": ["start ost1 ost2"], "m": ["wait_mdts 6"]},
        {"c": ["mount_client"], "d": ["mount_client"]},
    ]


@pytest.mark.parametrize(
    "specs",
    [
        ("mgs+mds+oss+client:a:2",),
        ("mgs+mds:a:1", "mds+oss:b:2", "oss:c:1", "client:d:0"),
        ("mgs+mds:a:2", "mds:b:1", "oss:c:2", "client:d:0"),
        ("mgs:a:0", "mds:b:2", "mds:c:1", "oss:d:3", "client:e:0"),
        ("mgs+mds:a:1", "oss+client:b:1", "b2=b", "a2=a"),
    ],
)
def test_no_target_starts_too_early(specs: tuple[str, ...]) -> None:
    """The MGS first, MDT0000 before the other MDTs, and no OST while an
    MDT registers, which the MGS refuses for good."""
    layout = _cluster(*specs)
    nodes = {s.split(":")[1] for s in specs if "client" in s}
    steps = _calls(quick_mount.steps(layout, sorted(nodes)))

    def ends_before(first: tuple[str, str], then: tuple[str, str]) -> bool:
        """Calls are (node, call); same node in order, or a later step."""

        def at(what: tuple[str, str]) -> tuple[int, int]:
            (found,) = [
                (i, calls.index(call))
                for i, step in enumerate(steps)
                for node, calls in step.items()
                for call in [
                    c for c in calls if node == what[0] and what[1] in c.split()
                ]
            ]
            return found

        a, b = at(first), at(then)
        return a[0] < b[0] or (first[0] == then[0] and a < b)

    used = [t for t in layout.targets if t.kind != "mgs" or layout.own_mgt]
    mgs = used[0] if layout.own_mgt else layout.named("mds1")
    first_mdt = layout.named("mds1")
    osts = layout.of("ost")
    for t in used:
        if t is not mgs:
            assert ends_before((mgs.host, mgs.name), (t.host, t.name))
        if t.kind == "mds" and t is not first_mdt:
            assert ends_before((first_mdt.host, "mds1"), (t.host, t.name))
        if t.kind == "mds":
            for ost in osts:
                assert ends_before((t.host, t.name), (ost.host, ost.name))
        for node in nodes:
            assert ends_before((t.host, t.name), (node, "mount_client"))
    for node in {t.host for t in layout.of("mds")}:
        mine = sum(t.host == node for t in layout.of("mds"))
        want = mine * (len(osts) + len(layout.of("mds")) - 1)
        assert any(f"wait_mdts {want}" in s.get(node, []) for s in steps)


def test_a_partner_loads_the_modules_it_will_need() -> None:
    """Its NIDs are asked while the other formats, and it has no targets."""
    layout = _cluster(
        "mgs+mds:m:1", "oss:o:1", "client:c:0", "o2=o", fstypes={"ost": "zfs"}
    )
    first = quick_mount.steps(layout, ["c"])[0]
    assert _calls([first])[0]["o2"] == ["load_server zfs"]
    assert "PARTNER=([ost1]=o2)" in first["o"]
    assert _calls([first])[0]["m"][0] == "load_server ldiskfs"


def test_servers_alone_and_no_format() -> None:
    layout = _cluster("mgs+mds:m:1", "oss:o:1", "client:c:0")
    steps = _calls(quick_mount.steps(layout, [], no_format=True))
    assert {node for step in steps for node in step} == {"m", "o"}
    assert not any("format" in cs for step in steps for cs in step.values())


@pytest.mark.parametrize(
    ("specs", "want"),
    [
        (
            ("mgs+mds:m:2", "oss:o:1"),
            {
                "mds1": "--mgs --mdt --index=0 --fsname=lustre",
                "mds2": "--mdt --index=1 --fsname=lustre",
                "ost1": "--ost --index=0 --fsname=lustre",
            },
        ),
        (
            ("mgs:g:0", "mds:m:1", "oss:o:1"),
            {
                "mgs": "--mgs",
                "mds1": "--mdt --index=0 --fsname=lustre",
                "ost1": "--ost --index=0 --fsname=lustre",
            },
        ),
    ],
)
def test_what_each_target_is_formatted_as(
    specs: tuple[str, ...], want: dict[str, str]
) -> None:
    script = "\n".join(quick_mount.steps(_cluster(*specs), [])[0].values())
    roles = re.findall(r"\[(\w+)\]='?(--[^']*?)'?(?=[ )]\[|\)$)", script, re.M)
    assert dict(roles) == want


# === the guest script ===

# Every command the script runs in the guest, logged instead.
STUBS = """
exec 3>> "$T/log"
say() { echo "$*" >&3; }
modprobe() { say "modprobe $*"; }
mkdir() { :; }
touch() { say "touch $*"; }
hostid() { echo 0a0b0c0d; }
zgenhostid() { say "zgenhostid $*"; }
zpool() { say "zpool $*"; [[ $1 != list || -n $IMPORTED ]]; }
mkfs.lustre() { say "mkfs $*"; [[ "$*" != *"${BAD:-none}"* ]]; }
mount() { say "mount $*"; }
l_getidentity() { :; }
ssh() { echo 10.0.0.9@tcp; echo 10.0.1.9@o2ib; }
grep() {
	case $* in
	*/proc/filesystems) return 0 ;;
	*) command grep "$@" ;;
	esac
}
lctl() {
	case $* in
	list_nids) echo 10.0.0.1@tcp; echo 10.0.0.2@o2ib ;;
	*osp.*.state*)
		for ((s = 0; s < ${FULL:-99}; s++)); do
			echo "current_state: FULL"
		done ;;
	esac
}
sleep() { :; }
sync() { say sync; }
"""


def _run(
    tmp: Path, layout: quick_mount.Layout, no_format: bool = False, **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run each node's calls here, one node after the other."""
    for step in quick_mount.steps(layout, ["v"], no_format=no_format):
        for script in step.values():
            # Here no disk is a block device.
            assert "[[ ! -b $from ]]" in script
            script = script.replace("! -b $from", "$from != /dev/*")
            r = subprocess.run(
                ["bash", "-c", STUBS + script],
                capture_output=True,
                text=True,
                timeout=60,
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "T": str(tmp)}
                | env,
            )
    log = tmp / "log"
    return r, log.read_text().splitlines() if log.exists() else []


def _mkfs(log: list[str]) -> dict[str, str]:
    return {ln.split()[-1]: ln for ln in log if ln.startswith("mkfs")}


def _mounts(log: list[str]) -> list[str]:
    return [ln for ln in log if ln.startswith("mount")]


def test_a_vm_is_formatted_then_mounted(tmp_path: Path) -> None:
    r, log = _run(tmp_path, _vm("MDSSIZE=100"))
    assert r.returncode == 0, r.stderr
    mkfs = _mkfs(log)
    assert set(mkfs) == {"/dev/vdb", "/dev/vdc", "/dev/vdd", "/dev/vde"}
    assert "--mgsnode" not in mkfs["/dev/vdb"]
    assert "--mgsnode=10.0.0.1@tcp " in mkfs["/dev/vdc"]
    assert "--mgsnode=10.0.0.1@tcp " in mkfs["/dev/vde"]
    for line in mkfs.values():
        assert "--reformat --backfstype=ldiskfs" in line
        assert "--param=sys.timeout=20" in line
        assert "--mkfsoptions=-b 4096" in line
        assert ("--mdt" in line) == ("identity_upcall" in line)
        assert ("--mdt" in line) == ("--device-size=100" in line)
        assert "--failnode" not in line
    mounts = _mounts(log)
    assert mounts[:2] == [
        "mount -t lustre_tgt /dev/vdb /mnt/lustre-mds1",
        "mount -t lustre_tgt /dev/vdc /mnt/lustre-mds2",
    ]
    assert sorted(mounts[2:4]) == [
        "mount -t lustre_tgt /dev/vdd /mnt/lustre-ost1",
        "mount -t lustre_tgt /dev/vde /mnt/lustre-ost2",
    ]
    # On disk before the next step, or a power loss undoes the registration.
    after = [log[i + 1 :] for i, ln in enumerate(log) if ln in mounts[:4]]
    assert all("sync" in rest[: rest.index(mounts[4])] for rest in after)
    assert mounts[4:] == [
        "mount -t lustre -o user_xattr,flock 10.0.0.1@tcp:/lustre /mnt/lustre"
    ]
    assert log.index(mounts[0]) > max(log.index(x) for x in mkfs.values())
    assert not [ln for ln in log if ln.startswith("z")]


def test_zfs_targets_get_the_frameworks_pools(tmp_path: Path) -> None:
    r, log = _run(tmp_path, _vm("OSTFSTYPE=zfs"))
    assert r.returncode == 0, r.stderr
    ost = _mkfs(log)["/dev/vdd"]
    assert "--backfstype=zfs" in ost and "--mkfsoptions" not in ost
    assert ost.endswith(" lustre-ost1/ost1 /dev/vdd")
    for prop in ("cachefile=none", "failmode=panic", "multihost=off"):
        assert f"zpool set {prop} lustre-ost1" in log
        assert f"zpool set {prop} lustre-mdt1" not in log
    assert "mount -t lustre_tgt lustre-ost1/ost1 /mnt/lustre-ost1" in log
    assert "mount -t lustre_tgt /dev/vdb /mnt/lustre-mds1" in log
    assert "zgenhostid 0a0b0c0d" in log


def test_no_format_imports_the_pools(tmp_path: Path) -> None:
    layout = _vm("FSTYPE=zfs\nZPOOL=zpool")
    r, log = _run(tmp_path, layout, no_format=True)
    assert r.returncode == 0, r.stderr
    assert not _mkfs(log)
    assert (
        "zpool import -f -o cachefile=none -o failmode=panic -d /dev "
        "lustre-mdt1"
    ) in log
    # One that is there already is not imported again.
    (tmp_path / "log").unlink()
    r, log = _run(tmp_path, layout, no_format=True, IMPORTED="1")
    assert r.returncode == 0
    assert not [ln for ln in log if "import" in ln]


def test_a_target_on_a_file(tmp_path: Path) -> None:
    r, log = _run(tmp_path, _vm("OSTDEV2=/srv/ost2\nOSTSIZE=300"))
    assert r.returncode == 0, r.stderr
    assert "touch /srv/ost2" in log
    assert "--device-size=300" in _mkfs(log)["/srv/ost2"]
    assert "mount -t lustre_tgt -o loop /srv/ost2 /mnt/lustre-ost2" in log


def test_a_failover_partners_nids_are_in_the_target(tmp_path: Path) -> None:
    layout = _cluster("mgs+mds:v:1", "oss:o:1", "o2=o", "client:c:0")
    r, log = _run(tmp_path, layout)
    assert r.returncode == 0, r.stderr
    mkfs = [ln for ln in log if ln.startswith("mkfs")]
    (ost,) = [ln for ln in mkfs if "--ost" in ln]
    (mdt,) = [ln for ln in mkfs if "--mdt" in ln]
    assert "--failnode=10.0.0.9@tcp,10.0.1.9@o2ib" in ost
    assert "--failnode" not in mdt


def test_a_shared_pool_keeps_its_check_for_another_host(
    tmp_path: Path,
) -> None:
    layout = _cluster(
        "mgs+mds:v:1", "oss:o:1", "o2=o", "client:c:0", fstypes={"ost": "zfs"}
    )
    r, log = _run(tmp_path, layout)
    assert r.returncode == 0, r.stderr
    assert "zpool set failmode=panic lustre-ost1" in log
    assert not [ln for ln in log if "multihost" in ln]


def test_a_failed_format_mounts_nothing(tmp_path: Path) -> None:
    r, log = _run(tmp_path, _vm(), BAD="/dev/vdd")
    assert r.returncode == 1
    assert "cannot format the targets" in r.stderr
    assert "ost1: mkfs.lustre --ost" in r.stderr
    assert not _mounts(log)


def test_mdts_that_never_connect_are_a_warning(tmp_path: Path) -> None:
    r, log = _run(tmp_path, _vm(), FULL="5")
    assert r.returncode == 0
    assert "have 5 of 6 connections" in r.stderr
    assert _mounts(log)[-1].endswith(" /mnt/lustre")


# === the commands ===


@pytest.fixture
def guests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Guests:
    g = install(monkeypatch, tmp_path)
    g.counts += "\n" + _read("MDSCOUNT=1")
    return g


def _co1(guests: Guests) -> None:
    info = ClusterInfo("co1", NODES["co1"])
    for node in info.nodes:
        disks = {"co1-mds": (1, 0), "co1-oss": (0, 2)}
        node["mdt_disks"], node["ost_disks"] = disks.get(node["name"], (0, 0))
    block = _read(generate_local_sh(info))
    guests.counts = "targets 1 2\nbackends ldiskfs\n" + block


@pytest.mark.parametrize(
    ("argv", "node"),
    [(["llmount", "v"], "v"), (["cluster", "llmount", "one"], "one-a")],
)
def test_it_takes_the_place_of_llmount_sh(
    guests: Guests,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    node: str,
) -> None:
    if node == "one-a":
        guests.counts = guests.counts.replace(
            guests.counts.split(" target ")[1].split()[0], node
        )
    guests.up = {node}
    assert command(*argv, "--quick-mount") == 0
    assert guests.scripts() == [
        ("llmountcleanup.sh", node),
        (lustre_mount.QUICK, node),
    ]
    assert mount_check.DROP_PAGE_CACHE in guests.sent[-1][1]
    out = capsys.readouterr().out
    assert quick_mount.NOTE in out and "Lustre mounted on" in out


def test_a_cluster_is_mounted_from_every_node(guests: Guests) -> None:
    _co1(guests)
    assert command("cluster", "llmount", "co1", "--quick-mount") == 0
    nodes = [node for _, node in guests.scripts()]
    assert set(nodes[:4]) == {"co1-mds", "co1-oss", "co1-cli", "co1-cli2"}
    assert set(nodes[-2:]) == {"co1-cli", "co1-cli2"}


def test_the_record_of_moved_targets_goes(guests: Guests) -> None:
    """llmount.sh's init_test_env deletes it, also when nothing is up."""
    _co1(guests)
    guests.up = set()
    assert command("cluster", "llmount", "co1", "--quick-mount") == 0
    forgot = {
        n for n, cmd, _ in guests.sent if lustre_mount._FORGET_MOVED in cmd
    }
    assert "co1-cli" in forgot


def test_the_servers_alone(guests: Guests) -> None:
    _co1(guests)
    argv = ["cluster", "llmount", "co1", "--quick-mount", "--server-only"]
    assert command(*argv) == 0
    assert {node for _, node in guests.scripts()} == {"co1-mds", "co1-oss"}


def test_a_backend_it_has_not_is_refused_first(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before anything is taken down."""
    guests.up = {"v"}
    guests.counts = guests.counts.replace("- ldiskfs", "- wbcfs")
    assert command("llmount", "v", "--quick-mount") == EXIT_ERROR
    assert "not wbcfs" in capsys.readouterr().err
    assert not guests.ran


def test_one_node_of_a_cluster_is_refused(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its cfg/local.sh names the whole cluster's targets, and they would
    all be formatted on this node."""
    assert command("llmount", "co1-mds", "--quick-mount") == EXIT_ERROR
    err = capsys.readouterr().err
    assert "ltvm cluster llmount co1 --quick-mount" in err
    assert not guests.ran


def test_a_deploy_to_one_refuses_before_its_build(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(quick_mount=True, mount=False)
    with pytest.raises(SystemExit):
        lustre_mount.before_deploy(load_nodes("co1-mds"), args)
    assert "ltvm cluster llmount co1" in capsys.readouterr().err


def test_a_failure_is_reported(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    guests.status[lustre_mount.QUICK] = 7
    assert command("llmount", "v", "--quick-mount") == EXIT_ERROR
    assert "the quick mount failed (rc=7)" in capsys.readouterr().err


class TestRunAll:
    """_NodeWatch.run_all(), with this host's shell for the nodes."""

    @pytest.fixture(autouse=True)
    def _here(self, guests: Guests, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.undo()
        monkeypatch.setattr(lustre_mount, "_ssh_host", lambda node: node)
        monkeypatch.setattr(
            lustre_mount,
            "sshpass_ssh_argv",
            lambda host, cmd, extra_opts: ["bash", "-c", cmd],
        )
        self.watch = lustre_mount._NodeWatch([], 30)
        self.checks = 0
        monkeypatch.setattr(self.watch, "check", self._check)

    def _check(self, script: str) -> None:
        self.checks += 1

    def test_all_at_once(self, tmp_path: Path) -> None:
        """Each waits for the other."""
        a, b = tmp_path / "a", tmp_path / "b"
        meet = "touch {}; until [ -e {} ]; do sleep 0.01; done"
        ended = self.watch.run_all(
            {"a": meet.format(a, b), "b": meet.format(b, a)}, "x"
        )
        assert ended == {"a": 0, "b": 0}
        assert self.checks

    def test_the_others_end_after_a_failure(self, tmp_path: Path) -> None:
        """A guest left formatting would spoil the next attempt."""
        b = tmp_path / "b"
        ended = self.watch.run_all(
            {
                "a": f"until [ -e {b} ]; do sleep 0.01; done; sleep 0.1",
                "b": f"touch {b}; exit 3",
            },
            "x",
        )
        assert ended == {"a": 0, "b": 3}

    def test_but_not_for_ever(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self.watch, "END_LIMIT", 0.1)
        ended = self.watch.run_all({"a": "sleep 60", "b": "exit 3"}, "x")
        assert ended == {"b": 3}

    def test_it_ends_in_time(self) -> None:
        self.watch.deadline = time.monotonic() + 0.2
        with pytest.raises(subprocess.TimeoutExpired):
            self.watch.run_all({"a": "true", "b": "sleep 60"}, "x")


def test_too_long_says_what_to_do(
    guests: Guests, capsys: pytest.CaptureFixture[str]
) -> None:
    guests.status[lustre_mount.QUICK] = -1
    argv = ["llmount", "v", "--quick-mount", "--timeout", "9"]
    assert command(*argv) == EXIT_TIMEOUT
    err = capsys.readouterr().err
    assert "the quick mount timed out after 9s on v" in err
    assert "ltvm llmount v --timeout" in err
