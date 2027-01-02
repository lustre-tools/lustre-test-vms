"""The copy that sends a VM only what it lacks (fast_copy.py)."""

from __future__ import annotations

import fcntl
import json
import os
import struct
import subprocess
import time
import weakref
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest

from ltvm_pkg import fast_copy, module_strip, vm_net

SHF_ALLOC = 2
KVER = "5.14.0-test"
MARK = "etc/modprobe.d/ltvm-deploy-unfinished.conf"


def elf(sections: list[tuple[str, int, int, bytes]]) -> bytes:
    """A relocatable ELF64 file of (name, type, flags, contents)."""
    names = b"\0"
    heads = [struct.pack("<IIQQQQIIQQ", *[0] * 10)]
    body = b""
    for name, kind, flags, data in [*sections, (".shstrtab", 3, 0, b"")]:
        at = len(names)
        names += name.encode() + b"\0"
        if name == ".shstrtab":
            data = names
        heads.append(
            struct.pack(
                "<IIQQQQIIQQ",
                *(at, kind, flags, 0, 64 + len(body), len(data), 0, 0, 1, 0),
            )
        )
        body += data
    head = bytearray(64)
    head[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", head, 0x10, 1)
    struct.pack_into("<Q", head, 0x28, 64 + len(body))
    struct.pack_into("<HHH", head, 0x3A, 64, len(heads), len(heads) - 1)
    return bytes(head) + body + b"".join(heads)


def module(code: bytes = b"code", modinfo: bytes = b"alias=a\0") -> bytes:
    return elf(
        [
            (".text", 1, SHF_ALLOC, code),
            (".modinfo", 1, SHF_ALLOC, modinfo),
            ("__versions", 1, SHF_ALLOC, b"crc+name"),
            (".debug_info", 1, 0, b"D" * 5000),
            (".BTF", 1, 0, b"btf"),
        ]
    )


def stripped(data: bytes) -> bytes:
    return b"".join(module_strip.without_debug_info(memoryview(data)))


def contents(data: bytes) -> dict[bytes, bytes]:
    view = memoryview(data)
    return {
        name: bytes(view[h[4] : h[4] + h[5]])
        for name, h in module_strip._sections(view) or []
        if h[1]
    }


def test_strip_drops_only_debug_sections() -> None:
    whole, short = contents(module()), contents(stripped(module()))
    assert whole.pop(b".debug_info")
    assert short == whole
    assert len(stripped(module())) < 1000


def test_strip_leaves_a_signed_module_and_other_files_alone() -> None:
    signed = module() + b"sig~Module signature appended~\n"
    assert stripped(signed) == signed
    assert stripped(b"not an ELF file") == b"not an ELF file"


def test_depmod_signature_ignores_code_and_srcversion() -> None:
    def sig(data: bytes) -> str:
        return module_strip.depmod_signature(memoryview(data))

    a = sig(module(b"one", b"alias=a\0srcversion=1\0"))
    assert a == sig(module(b"two", b"alias=a\0srcversion=2\0"))
    assert a != sig(module(b"one", b"alias=b\0srcversion=1\0"))


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The agent in a local process, on files under a scratch root."""
    root = tmp_path / "guest"
    (root / "etc/modprobe.d").mkdir(parents=True)
    real = Path(fast_copy.__file__).with_name("guest_copy_agent.py")
    source = (
        real.read_text()
        .replace('"/var/lib/ltvm"', repr(str(root / "state")))
        .replace('"/etc/modprobe.d/', f'"{root}/etc/modprobe.d/')
        .replace('"/lib/modules/', f'"{root}/lib/modules/')
        .replace("os.uname().release", repr(KVER))
        .replace("LOCK_WAIT = 60", "LOCK_WAIT = 0.3")
        .replace("not st.st_uid and not st.st_gid", "True")
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/guest_copy_agent.py").write_text(source)
    monkeypatch.setattr(fast_copy, "__file__", str(tmp_path / "pkg/x.py"))
    for how in ("command_argv", "sshpass_ssh_argv"):
        monkeypatch.setattr(
            vm_net,
            how,
            lambda host, command, extra_opts=None: ["bash", "-c", command],
        )
    return root


def deploy(
    root: Path,
    staging: Path,
    kver: str = "",
    stop_after_commit: bool = False,
    before_done: Callable[[], object] = lambda: None,
) -> dict:
    m = fast_copy.scan(staging, modules=True, strip=True)
    for f in m.files:
        f.path = str(root) + f.path
    m.links = [(str(root) + p, t) for p, t in m.links]
    m.dirs = [(str(root) + p, mode) for p, mode in m.dirs]
    installs = [f.path for f in m.files]
    s = fast_copy.GuestSession("vm", 10)
    try:
        plan = fast_copy.send(s, m, installs, kver)
        plan["marked"] = (root / MARK).exists()
        if stop_after_commit:
            return plan
        plan["finish"] = s.ask(
            {"op": "finish", "removed_modules": "", "ldconfig": False}
        )
        before_done()
        s.ask({"op": "done", "installs": installs})
    finally:
        s.close()
    plan["sent"] = [os.path.relpath(p, root) for p in plan["sent"]]
    return plan


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    top = tmp_path / "staging"
    (top / "usr/bin").mkdir(parents=True)
    (top / "usr/bin/lfs").write_text("lfs")
    (top / "usr/bin/lctl").write_text("lctl")
    (top / "usr/bin/lctl").chmod(0o755)
    (top / "usr/bin/link").symlink_to("lfs")
    (top / ".ltvm-staging-stamp").write_text("host only")
    return top


def test_sends_everything_once_then_nothing(guest: Path, staging: Path) -> None:
    assert sorted(deploy(guest, staging)["sent"]) == [
        "usr/bin/lctl",
        "usr/bin/lfs",
    ]
    assert (guest / "usr/bin/lctl").stat().st_mode & 0o777 == 0o755
    assert os.readlink(guest / "usr/bin/link") == "lfs"
    assert not (guest / ".ltvm-staging-stamp").exists()
    again = deploy(guest, staging)
    assert (again["sent"], again["hashed"]) == ([], 0)


def test_a_file_edited_in_the_guest_is_put_back(
    guest: Path, staging: Path
) -> None:
    deploy(guest, staging)
    lfs = guest / "usr/bin/lfs"
    was = lfs.stat()
    lfs.write_text("LFS")
    os.utime(lfs, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert deploy(guest, staging)["sent"] == ["usr/bin/lfs"]
    assert lfs.read_text() == "lfs"


def test_a_touched_file_is_hashed_but_not_sent(
    guest: Path, staging: Path
) -> None:
    deploy(guest, staging)
    os.utime(guest / "usr/bin/lfs")
    plan = deploy(guest, staging)
    assert (plan["sent"], plan["hashed"]) == ([], 1)


def test_a_copy_cut_short_changes_nothing(
    guest: Path, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy(guest, staging)
    (staging / "usr/bin/lctl").write_text("lctl, new")
    (staging / "usr/bin/lfs").write_text("lfs, new")
    whole = fast_copy._pieces

    def pieces(src: Path, strip: bool) -> list:
        if src.name == "lfs":  # lctl has been sent by now
            raise OSError("gone")
        return whole(src, strip)

    monkeypatch.setattr(fast_copy, "_pieces", pieces)
    with pytest.raises(RuntimeError, match="cannot read the build: gone"):
        deploy(guest, staging)
    monkeypatch.setattr(fast_copy, "_pieces", whole)
    assert (guest / "usr/bin/lctl").read_text() == "lctl"
    assert (guest / "usr/bin/lfs").read_text() == "lfs"
    assert not list(guest.rglob("*.ltvm-new"))
    assert len(deploy(guest, staging)["sent"]) == 2


def test_what_a_killed_agent_left_is_removed(
    guest: Path, staging: Path
) -> None:
    deploy(guest, staging)
    left = guest / "usr/bin/old-tool.ltvm-new"
    left.write_text("half")
    (guest / "state/deploy-incoming").write_text(f"{left}\n")
    deploy(guest, staging)
    assert not left.exists()


def test_a_changed_mode_is_put_back(guest: Path, staging: Path) -> None:
    deploy(guest, staging)
    (guest / "usr/bin/lctl").chmod(0o600)
    assert deploy(guest, staging)["sent"] == []
    assert (guest / "usr/bin/lctl").stat().st_mode & 0o777 == 0o755


def test_a_file_the_guest_cannot_read_is_sent(
    guest: Path, staging: Path
) -> None:
    deploy(guest, staging)
    lfs = guest / "usr/bin/lfs"
    lfs.write_text("LFS")  # the same size
    lfs.chmod(0)
    assert deploy(guest, staging)["sent"] == ["usr/bin/lfs"]
    assert lfs.read_text() == "lfs"


def test_one_file_is_open_at_a_time(
    guest: Path, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each one mapped holds a descriptor, for every node of a cluster."""
    for n in range(4):
        (staging / f"usr/bin/big{n}").write_bytes(bytes([n]) * (2 << 20))
    real, open_, most = fast_copy._read, [], 0

    def read(src: Path) -> memoryview:
        nonlocal most
        most = max(most, sum(ref() is not None for ref in open_))
        view = real(src)
        open_.append(weakref.ref(view))
        return view

    monkeypatch.setattr(fast_copy, "_read", read)
    assert len(deploy(guest, staging)["sent"]) == 6
    assert most <= 1


@pytest.fixture
def depmod(
    guest: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A depmod that lists every module.  It and ldconfig log their calls."""
    bin_, log = tmp_path / "bin", tmp_path / "depmod.log"
    bin_.mkdir()
    log.write_text("")
    top = guest / "lib/modules" / KVER
    (bin_ / "depmod").write_text(
        f"#!/bin/bash\ncd {top} && echo depmod $* >> {log} && "
        "find . -name '*.ko' | sed 's,^./,,; s,$,:,' > modules.dep\n"
    )
    (bin_ / "ldconfig").write_text(f"#!/bin/bash\necho ldconfig >> {log}\n")
    for tool in bin_.iterdir():
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return log


def test_depmod_runs_only_when_its_result_could_change(
    guest: Path, staging: Path, depmod: Path
) -> None:
    extra = f"lib/modules/{KVER}/extra"
    (staging / extra).mkdir(parents=True)
    ko = staging / extra / "lustre.ko"
    ko.write_bytes(module(b"one"))
    first = deploy(guest, staging, KVER)
    assert first["marked"] and not (guest / MARK).exists()
    assert first["finish"]["depmod"] == "no record of the last depmod"
    assert (guest / extra / "lustre.ko").read_bytes() == stripped(
        module(b"one")
    )

    ko.write_bytes(module(b"two"))  # new code, the same symbols
    again = deploy(guest, staging, KVER)
    assert again["sent"] == [f"{extra}/lustre.ko"]
    assert not again["finish"]["depmod"]

    ko.write_bytes(module(b"two", b"alias=b\0"))
    assert "aliases changed" in deploy(guest, staging, KVER)["finish"]["depmod"]
    (guest / extra / "mine.ko").write_bytes(b"by hand")
    assert "changed since" in deploy(guest, staging, KVER)["finish"]["depmod"]
    assert depmod.read_text().splitlines() == [f"depmod -a {KVER}"] * 3


def test_a_changed_compressed_module_runs_depmod(
    guest: Path, staging: Path, depmod: Path
) -> None:
    extra = staging / f"lib/modules/{KVER}/extra"
    extra.mkdir(parents=True)
    (extra / "lustre.ko.xz").write_bytes(b"one")
    deploy(guest, staging, KVER)
    (extra / "lustre.ko.xz").write_bytes(b"two")
    again = deploy(guest, staging, KVER)["finish"]
    assert again["depmod"] == "a module this cannot read changed"
    assert not deploy(guest, staging, KVER)["finish"]["depmod"]


def test_a_deploy_that_stopped_after_the_renames(
    guest: Path, staging: Path, depmod: Path
) -> None:
    """modprobe refuses Lustre until the next one, which makes up for the
    ldconfig the first did not get to."""
    (staging / "usr/lib64").mkdir()
    (staging / "usr/lib64/liblustreapi.so.1").write_text("one")
    extra = staging / f"lib/modules/{KVER}/extra"
    extra.mkdir(parents=True)
    (extra / "lustre.ko").write_bytes(module())
    deploy(guest, staging, KVER, stop_after_commit=True)
    refused = (guest / MARK).read_text()
    assert "install libcfs {" in refused and "install ldiskfs {" in refused
    assert depmod.read_text() == ""
    assert deploy(guest, staging, KVER)["sent"] == []
    assert depmod.read_text().split("\n")[-2] == "ldconfig"
    assert not (guest / MARK).exists()
    depmod.write_text("")
    deploy(guest, staging, KVER)
    assert depmod.read_text() == ""


def test_a_module_that_another_copy_hides_is_named(
    guest: Path, staging: Path, depmod: Path, tmp_path: Path
) -> None:
    extra = f"lib/modules/{KVER}/extra"
    (staging / extra).mkdir(parents=True)
    (staging / extra / "lustre.ko").write_bytes(module())
    other = guest / "lib/modules" / KVER / "updates"
    other.mkdir(parents=True)
    (other / "lustre.ko").write_bytes(b"older")
    (tmp_path / "bin/depmod").write_text(
        f"#!/bin/bash\necho updates/lustre.ko: > {other.parent}/modules.dep\n"
    )
    wrong = deploy(guest, staging, KVER)["finish"]["wrong"]
    assert wrong == [["lustre.ko", "updates/lustre.ko"]]


def test_the_guests_own_reason_for_a_failed_copy(
    guest: Path, staging: Path
) -> None:
    """A full disk, say: the guest stops reading part way."""
    (staging / "usr/bin/big").write_bytes(b"x" * (4 << 20))
    (guest / "usr/bin").mkdir(parents=True)
    (guest / "usr/bin").chmod(0o555)
    with pytest.raises(fast_copy.SessionError, match="Permission denied"):
        deploy(guest, staging)


def test_a_guest_that_stops_reading_is_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vm_net,
        "command_argv",
        lambda host, command, extra_opts=None: [
            *("bash", "-c", r"printf '\0ltvm-copy-agent\0'; exec sleep 4")
        ],
    )
    s = fast_copy.GuestSession("vm", 10)
    s.timeout = 1
    try:
        with pytest.raises(fast_copy.Stalled, match="no progress for 1s"):
            s.ask({"op": "put"}, [b"x" * (4 << 20)])
        assert s.lost()
    finally:
        s.close()


def test_a_script_ends_with_its_connection(guest: Path) -> None:
    """Left running, it would go on removing files under the next deploy."""
    guest.mkdir(exist_ok=True)
    pid = guest / "pid"
    s = fast_copy.GuestSession("vm", 10)
    head = json.dumps(
        {
            "op": "run",
            "script": f"echo $$ > {pid}.new; mv {pid}.new {pid}; sleep 60",
            "timeout": 90,
        }
    ).encode()
    s._write([struct.pack(">I", len(head)), head])
    end = time.monotonic() + 10
    while not pid.exists() and time.monotonic() < end:
        time.sleep(0.01)
    s.close()  # waits for the agent, which waits for the script
    assert s.proc.returncode == 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_a_cleanup_nobody_listens_to_removes_nothing(tmp_path: Path) -> None:
    from ltvm_pkg import deploy as dep

    old = tmp_path / "old"
    old.write_text("")
    (script,) = dep.stale_files_scripts({"/old"}, set(), str(tmp_path))
    script = script.replace("owned() {", "owned() { return 1;", 1)
    unread, out = os.pipe()
    os.close(unread)
    with os.fdopen(out, "w") as closed:
        subprocess.run(["bash", "-c", script], stdout=closed, timeout=20)
    assert old.exists()
    subprocess.run(["bash", "-c", script], timeout=20, check=True)
    assert not old.exists()


def test_a_file_cut_short_by_a_full_disk_is_an_error(
    guest: Path, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write that fills the disk is short, and raises nothing."""
    (staging / "usr/bin/big").write_bytes(b"x" * 300_000)
    real = vm_net.command_argv
    monkeypatch.setattr(
        vm_net,
        "command_argv",
        lambda host, command, extra_opts=None: real(
            host, f"ulimit -f 200; {command}"
        ),
    )
    with pytest.raises(fast_copy.SessionError, match="File too large"):
        deploy(guest, staging)
    assert not (guest / "usr/bin/big").exists()


def test_a_commit_that_cannot_start_leaves_modprobe_alone(
    guest: Path, staging: Path, depmod: Path
) -> None:
    (staging / f"lib/modules/{KVER}").mkdir(parents=True)
    (guest / "state/deployed-files.new").mkdir(parents=True)
    with pytest.raises(fast_copy.SessionError):
        deploy(guest, staging, KVER)
    assert not (guest / MARK).exists()
    assert not (guest / "usr/bin/lfs").exists()


def test_a_library_something_else_copied_gets_its_ldconfig(
    guest: Path, staging: Path, depmod: Path
) -> None:
    """As a tar copy that stopped part way leaves it."""
    for top in (staging, guest):
        (top / "usr/lib64").mkdir(parents=True)
        (top / "usr/lib64/liblustreapi.so.1").write_text("one")
    deploy(guest, staging)
    assert depmod.read_text() == "ldconfig\n"
    deploy(guest, staging)
    assert depmod.read_text() == "ldconfig\n"


def test_an_edit_during_the_deploy_is_not_recorded_as_the_builds(
    guest: Path, staging: Path
) -> None:
    lfs = guest / "usr/bin/lfs"
    deploy(guest, staging, before_done=lambda: lfs.write_text("LFS"))
    assert deploy(guest, staging)["sent"] == ["usr/bin/lfs"]


def test_a_deploy_waits_for_the_last_ones_agent(
    guest: Path, staging: Path
) -> None:
    deploy(guest, staging)
    with open(guest / "state/deploy-lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(fast_copy.SessionError, match="still running"):
            deploy(guest, staging)
    deploy(guest, staging)


def test_a_connection_lost_while_idle_is_not_used(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = fast_copy.GuestSession("vm", 10)
    monkeypatch.setitem(vm_net.SESSIONS, "vm", s)
    try:
        s.proc.kill()
        s.proc.wait()
        assert vm_net.run_ssh("vm", "echo hi", timeout=5).stdout == "hi\n"
        assert "connection closed" in s.lost()
    finally:
        s.close()


def test_a_dropped_connection_is_ssh_exit_255(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = fast_copy.GuestSession("vm", 10)
    monkeypatch.setitem(vm_net.SESSIONS, "vm", s)
    try:
        assert vm_net.open_session("vm") is s
        r = vm_net.run_ssh("vm", "kill -9 $PPID", timeout=5)
        assert r.returncode == 255 and "connection closed" in r.stderr
        assert vm_net.open_session("vm") is None
        # The next command logs in.
        assert vm_net.run_ssh("vm", "echo hi", timeout=5).stdout == "hi\n"
        with pytest.raises(fast_copy.SessionError):
            s.ask({"op": "plan"})
    finally:
        s.close()


def test_userspace_only_leaves_an_unfinished_deploy_marked(
    guest: Path, staging: Path
) -> None:
    mark = guest / "etc/modprobe.d/ltvm-deploy-unfinished.conf"
    mark.write_text("install libcfs false")
    deploy(guest, staging)
    assert mark.exists()


def test_run_takes_stdin_and_reports_failure(guest: Path) -> None:
    s = fast_copy.GuestSession("vm", 10)
    try:
        assert s.run("cat; echo e >&2; exit 3", 10, stdin="in").stdout == "in"
        r = s.run("echo e >&2; exit 3", 10)
        assert (r.returncode, r.stderr) == (3, "e\n")
        with pytest.raises(vm_net.SshTimeout):
            s.run("sleep 5", 0.1)
        # A process that the kill does not end, as an umount stuck in the
        # kernel would be.
        began = time.monotonic()
        with pytest.raises(vm_net.SshTimeout):
            s.run("setsid sleep 20 & sleep 20", 0.1)
        assert time.monotonic() - began < 10
        assert s.run("echo on", 10).stdout == "on\n"
    finally:
        s.close()


def test_what_the_login_prints_is_skipped(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        vm_net,
        "command_argv",
        lambda host, command, extra_opts=None: [
            *("bash", "-c", f"echo Welcome to a test VM; {command}")
        ],
    )
    s = fast_copy.GuestSession("vm", 10)
    try:
        assert s.run("echo hi", 10).stdout == "hi\n"
    finally:
        s.close()


def test_a_clusters_connections_are_closed_on_request(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = vm_net.command_argv

    def argv(host: str, command: str, extra_opts: object = None) -> list[str]:
        if host == "down":
            text = "ssh: connect to host down port 22: No route to host"
            return ["bash", "-c", f"echo '{text}' >&2; exit 255"]
        return real(host, command)

    monkeypatch.setattr(vm_net, "command_argv", argv)
    monkeypatch.delenv("LTVM_DEPLOY_COPY")
    with fast_copy.sessions(["a", "b", "down"], 10) as close:
        opened = dict(vm_net.SESSIONS)
        assert sorted(opened) == ["a", "b"]
        with fast_copy.session("a", 10) as s:
            assert s is opened["a"]
        assert vm_net.open_session("a") is s  # the cluster's to close
        close()
        assert not vm_net.SESSIONS
        assert all(s.proc.returncode == 0 for s in opened.values())


@pytest.mark.parametrize("full", [True, False])
def test_copy_changed_removes_what_the_build_lacks(
    staging: Path, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    """The host's steps around the agent's, in order."""
    from ltvm_pkg import deploy as dep

    (staging / f"lib/modules/{KVER}").mkdir(parents=True)
    (staging / f"lib/modules/{KVER}/lustre.ko").write_bytes(module())
    steps: list = []

    class Session:
        def ask(self, msg: dict, payload: Iterable = ()) -> dict:
            steps.append(msg["op"])
            if msg["op"] == "plan":
                steps.append(msg["kver"])
                return {"need": [0], "gone": ["/usr/bin/lfs", "/usr/lib/a.so"]}
            if msg["op"] == "put":
                assert b"".join(payload)
            if msg["op"] == "finish":
                steps.append((msg["removed_modules"], msg["ldconfig"]))
                return {"depmod": "", "wrong": []}
            return {}

    for name in (
        "remove_unstaged_modules",
        "remove_unstaged_test_files",
        "ensure_auster_wrapper",
    ):
        monkeypatch.setattr(
            dep, name, lambda *a, _n=name, **k: steps.append(_n) or 2
        )
    monkeypatch.setattr(
        dep,
        "remove_stale_files",
        lambda vm, gone, kept: steps.append(sorted(gone)),
    )
    vm = SimpleNamespace(name="co1")
    installs = dep._copy_changed(Session(), vm, [staging], not full)
    assert "/usr/bin/lfs" in installs
    assert steps == [
        *("plan", KVER if full else "", "put", "commit"),
        *(["remove_unstaged_modules"] if full else []),
        "remove_unstaged_test_files",
        ["/usr/lib/a.so"],
        "ensure_auster_wrapper",
        *("finish", ("modules removed" if full else "", True)),
    ]


@pytest.mark.parametrize("up_after", [2, 99])
def test_a_booting_guest_is_tried_again(
    guest: Path, monkeypatch: pytest.MonkeyPatch, up_after: int
) -> None:
    real, tries = vm_net.command_argv, []
    sleeps: list[float] = []

    def argv(host: str, command: str, extra_opts: object = None) -> list[str]:
        tries.append(host)
        if len(tries) <= up_after:
            text = "ssh: connect to host vm port 22: Connection refused"
            return ["bash", "-c", f"echo '{text}' >&2; exit 255"]
        return real(host, command)

    monkeypatch.setattr(vm_net, "command_argv", argv)
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append)
    monkeypatch.setattr(fast_copy, "time", clock)
    monkeypatch.delenv("LTVM_DEPLOY_COPY")
    if up_after == 2:
        with fast_copy.session("vm", 10) as s:
            assert s is not None
        assert sleeps == [2, 5]
        return
    with (
        pytest.raises(fast_copy.NotConnected, match="Connection refused"),
        fast_copy.session("vm", 10),
    ):
        pass
    assert len(tries) == 1 + len(vm_net.SSH_CONNECT_RETRY_DELAYS)


@pytest.mark.parametrize(
    ("command", "warning"),
    [("exit 86", ""), ("echo no >&2; exit 1", "copying the whole build")],
)
def test_a_guest_that_cannot_run_the_agent_has_no_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    warning: str,
) -> None:
    """Without python3 quietly, as for some minimal images."""
    monkeypatch.setattr(
        vm_net, "command_argv", lambda *a, **k: ["bash", "-c", command]
    )
    monkeypatch.delenv("LTVM_DEPLOY_COPY")
    with fast_copy.session("vm", 5) as s:
        assert s is None
    err = capsys.readouterr().err
    assert warning in err and bool(err) == bool(warning)
