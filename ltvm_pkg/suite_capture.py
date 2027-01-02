"""Collect diagnostics and preserve failed suite guests.

- capture_node saves the Lustre debug buffer, the kernel log, uptime and
  boot id, the dumps the host wrote of the node (host_dump) and any
  kdump vmcore a crash left in /var/crash.  Each step
  stands alone, so an unreachable node or a missing lctl costs only the
  steps that need it;
- freeze and thaw stop and continue the guest through QMP, which pauses
  its clock too: nothing times out or evicts while it is stopped;
- dump_memory has QEMU write the guest's memory to a file without
  killing the guest; QEMU restores the guest's run state.  The VM
  needs QEMU's vmcoreinfo device (launch_qemu adds it) for drgn or
  crash to read the dump.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import host_dump, mem_snapshot_qmp, remote_host, suite_run
from .priv import invoking_user, sudo_run
from .suite_run import Unreachable
from .vm_commands import qmp_execute, run_state
from .vm_net import command_argv
from .vm_state import VMInfo, VMNotFound

DUMP_FORMATS = (
    "elf",
    "kdump-zlib",
    "kdump-lzo",
    "kdump-snappy",
    "kdump-raw-zlib",
    "kdump-raw-lzo",
    "kdump-raw-snappy",
)
# Room a dump needs beyond the guest's memory: ELF headers and notes.
DUMP_HEADROOM = 1.1
DUMP_POLL_SECONDS = 0.5
CRASH_DMESG_LINES = 200

_QMP_ERRORS = (OSError, RuntimeError, ValueError)

# Lustre's buffer, with its settings first; the dk is the step that
# matters, so the settings never fail it.
_LCTL_PARAMS = "lctl get_param debug subsystem_debug debug_mb 2>&1"
# Exits 3 when there is no crash dir, 4 when the newest has no dmesg.
_CRASH_DMESG = (
    "d=$(ls -td /var/crash/*/ 2>/dev/null | head -1); "
    '[[ -n "$d" ]] || exit 3; '
    '[[ -f "$d/vmcore-dmesg.txt" ]] || { echo "$d"; exit 4; }; '
    f'tail -{CRASH_DMESG_LINES} "$d/vmcore-dmesg.txt"'
)


def _ssh_to_file(
    node: str, command: str, out: Path, timeout: float
) -> tuple[int, str]:
    """Run *command* on *node* with its stdout written to *out*.

    Returns the exit status and stderr.  The output goes straight to
    the file, since a debug buffer can be gigabytes.
    """
    ip = VMInfo.load(node).ssh_host
    argv = command_argv(ip, command, extra_opts=suite_run._SSH_EXTRA)
    with open(out, "wb") as f:
        try:
            r = subprocess.run(
                argv,
                stdout=f,
                stderr=subprocess.PIPE,
                timeout=timeout,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired as e:
            raise Unreachable(f"{node}: no answer in {timeout:.0f}s") from e
    return r.returncode, r.stderr.decode(errors="replace").strip()


def _ssh_failed(rc: int, err: str) -> str:
    # ssh itself exits 255 when it cannot reach the node.
    what = "ssh failed" if rc == 255 else f"rc={rc}"
    return f"{what}: {err}" if err else what


def _step_file(
    node: str, command: str, out: Path, timeout: float
) -> str | None:
    """One capture step: None if it worked, else why not."""
    try:
        rc, err = _ssh_to_file(node, command, out, timeout)
    except (Unreachable, VMNotFound, OSError) as e:
        return str(e)
    return None if rc == 0 else _ssh_failed(rc, err)


def _copy_crash(node: str, dest: Path, timeout: float) -> str | None:
    """Copy /var/crash to dest/crash/."""
    try:
        ip, ssh = suite_run.rsync_transport(node)
    except VMNotFound as e:
        return str(e)
    try:
        r = subprocess.run(
            [
                "rsync",
                "-a",
                f"--timeout={int(max(timeout, 1))}",
                "-e",
                ssh,
                f"root@{ip}:/var/crash/",
                f"{dest / 'crash'}/",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return f"rsync: {e}"
    if r.returncode != 0:
        return f"rsync rc={r.returncode}: {r.stderr.strip()}"
    return None


def _host_dumps(node: str, since: float) -> list[Path]:
    """The dumps the host wrote of *node* at or after *since*."""
    return [
        d
        for d in host_dump.dumps(node)
        if (d / host_dump.VMCORE).stat().st_mtime >= since
    ]


def save_host_dumps(node: str, dest: Path, since: float = 0) -> str | None:
    """Copy the dumps the host wrote of *node* at or after *since* to
    dest/crash/, but for those already there: destroying the VM deletes
    them.  None when all are saved, else why not."""
    try:
        sources = _host_dumps(node, since)
    except OSError as e:
        return str(e)
    return _save_dumps(node, dest, sources)


def _save_dumps(node: str, dest: Path, sources: list[Path]) -> str | None:
    for src in sources:
        to = dest / "crash" / src.name
        try:
            if all(
                (to / f.name).is_file()
                and (to / f.name).stat().st_size == f.stat().st_size
                for f in src.iterdir()
                if f.is_file()
            ):
                continue
            host_dump.copy_dump(src, to)
        except OSError as e:
            return f"{src}: {e}"
    return host_dump.unreadable(node)


def capture_node(
    node: str, dest: Path, timeout: int = 300, since: float = 0
) -> dict[str, Any]:
    """Save a running node's logs and state into *dest*.

    Writes lctl-dk.log (and lctl-params.txt), dmesg.txt,
    uptime-boot.txt, and, when the node crashed, crash/ and
    crash-dmesg.txt, from the host's dumps of it written at or after
    *since* (epoch seconds) or its /var/crash.
    /var/crash is copied whenever it holds a crash dir, with or without
    its vmcore-dmesg.txt.  Every step runs whatever the others did.
    *timeout* bounds the whole capture but the copy of the host's dumps.

    Returns {"node", "dest", "files": {name: bytes}, "errors": {step:
    message}, "bytes", "seconds"}.  A failed step's file is kept and
    listed when it holds any output.
    """
    t0 = time.monotonic()
    deadline = t0 + timeout
    dest.mkdir(parents=True, exist_ok=True)
    files: dict[str, int] = {}
    errors: dict[str, str] = {}

    def left() -> float:
        return max(deadline - time.monotonic(), 1.0)

    def run(step: str, name: str, command: str) -> bool:
        out = dest / name
        err = _step_file(node, command, out, left())
        if err is None:
            files[name] = out.stat().st_size
            return True
        errors[step] = err
        if out.exists() and out.stat().st_size == 0:
            out.unlink()
        elif out.exists():
            files[name] = out.stat().st_size
        return False

    run("lctl_params", "lctl-params.txt", _LCTL_PARAMS)
    run("lctl_dk", "lctl-dk.log", "lctl dk")
    run("dmesg", "dmesg.txt", "dmesg -T 2>/dev/null || dmesg")
    run(
        "uptime",
        "uptime-boot.txt",
        "uptime; echo boot_id $(cat /proc/sys/kernel/random/boot_id)",
    )
    capture_crash(node, dest, deadline, since, files, errors)
    # A failed lctl params is noise when lctl dk says the same thing.
    if "lctl_dk" in errors:
        errors.pop("lctl_params", None)
        (dest / "lctl-params.txt").unlink(missing_ok=True)
        files.pop("lctl-params.txt", None)
    return {
        "node": node,
        "dest": str(dest),
        "files": files,
        "errors": errors,
        "bytes": sum(files.values()),
        "seconds": round(time.monotonic() - t0, 1),
    }


def capture_crash(
    node: str,
    dest: Path,
    deadline: float,
    since: float = 0,
    files: dict[str, int] | None = None,
    errors: dict[str, str] | None = None,
) -> str | None:
    """Return a copy error when a known dump is still at risk."""
    if files is None:
        files = {}
    if errors is None:
        errors = {}
    dest.mkdir(parents=True, exist_ok=True)

    def left() -> float:
        return max(deadline - time.monotonic(), 1.0)

    crash_out = dest / "crash-dmesg.txt"
    try:
        rc, err = _ssh_to_file(node, _CRASH_DMESG, crash_out, min(60, left()))
    except (Unreachable, VMNotFound, OSError) as e:
        rc, err = -1, str(e)
    # 3: no /var/crash entry, the usual case.  Any other answer from
    # the node means the script found a crash dir.
    crashed = rc not in (-1, 3, 255)
    if rc == 0:
        files[crash_out.name] = crash_out.stat().st_size
    else:
        if rc == 4:
            where = crash_out.read_text(errors="replace").strip()
            errors["crash_dmesg"] = f"no vmcore-dmesg.txt in {where}"
        elif crashed:
            errors["crash_dmesg"] = _ssh_failed(rc, err)
        elif rc != 3:
            errors["crash"] = err if rc < 0 else _ssh_failed(rc, err)
        crash_out.unlink(missing_ok=True)
    if crashed:
        cerr = _copy_crash(node, dest, left())
        if cerr is not None:
            errors["crash"] = cerr
    try:
        host_dumps = _host_dumps(node, since)
        herr = _save_dumps(node, dest, host_dumps)
    except OSError as e:
        host_dumps = []
        herr = str(e)
    if herr is not None:
        errors["host_dump"] = herr
    if host_dumps:
        try:
            text = (host_dumps[-1] / host_dump.DMESG).read_text(
                errors="replace"
            )
            lines = text.splitlines(keepends=True)[-CRASH_DMESG_LINES:]
            crash_out.write_text("".join(lines))
            files[crash_out.name] = crash_out.stat().st_size
        except OSError as e:
            errors["crash_dmesg"] = str(e)
    if (crashed and "crash" not in errors) or host_dumps:
        files["crash"] = sum(
            p.stat().st_size for p in (dest / "crash").rglob("*") if p.is_file()
        )
    return herr or (errors.get("crash") if crashed else None)


def qemu_pids(nodes: list[str]) -> dict[str, int]:
    """Each node's QEMU pid, so a later thaw can tell the frozen guest
    from a VM made since under its name."""
    out = {}
    for n in nodes:
        try:
            out[n] = int(VMInfo.load(n).pid)
        except (VMNotFound, ValueError, TypeError):
            continue
    return out


def capture_failure(
    t: suite_run.SuiteTarget,
    info: dict[str, Any],
    out: Path,
    *,
    since: float,
    pause: bool,
    dump: str | None,
    dump_lock: threading.Lock,
    timeout: float,
) -> None:
    """Collect each node independently before stopping guest clocks."""
    captures = {}
    for node in t.nodes:
        try:
            captures[node] = capture_node(node, out / node, since=since)
        except Exception as e:  # noqa: BLE001
            info["errors"][f"capture {node}"] = repr(e)
    info["captures"] = captures
    if info.get("run_id"):
        try:
            suite_run.collect(
                t,
                info["run_id"],
                out / "auster",
                True,
                timeout=timeout,
            )
        except (Exception, SystemExit) as e:  # noqa: BLE001
            info["errors"]["auster"] = f"could not copy the run: {e!r}"
    if pause:
        try:
            info["paused"] = freeze(t.nodes)
        except Exception as e:  # noqa: BLE001
            info["errors"]["pause"] = repr(e)
    if dump:
        dumps = {}
        with dump_lock:
            for node in t.nodes:
                try:
                    dumps[node] = dump_memory(node, out / node / "vmcore", dump)
                except Exception as e:  # noqa: BLE001
                    dumps[node] = {"errors": {"dump": repr(e)}}
        info["dumps"] = dumps


def _qmp(
    vm: VMInfo, command: str, arguments: dict[str, Any] | None, timeout: float
) -> Any:
    return qmp_execute(vm.socket_path, command, arguments, timeout)


def _each(
    nodes: list[str], what: str, act: Callable[[VMInfo], None]
) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in nodes:
        try:
            info = VMInfo.load(node)
            act(info)
        except (VMNotFound, *_QMP_ERRORS) as e:
            out[node] = f"error: {what}: {e}"
            continue
        out[node] = run_state(info) or "error: no run state"
    return out


def freeze(nodes: list[str]) -> dict[str, str]:
    """QMP stop on each node; {node: run state after, or "error: ..."}.

    A stopped guest's clock stops too, so it sees no gap when thawed.
    With a node on another host none is stopped: that one would run on
    and evict or time out the rest.
    """
    away = remote_host.remote_nodes(nodes)[1]
    if away:
        why = f"error: not stopped: nodes on {', '.join(away)}"
        return dict.fromkeys(nodes, why)
    return _each(nodes, "stop", lambda vm: mem_snapshot_qmp.pause(vm, qmp=_qmp))


def thaw(nodes: list[str]) -> dict[str, str]:
    """QMP cont on each node; {node: run state after, or "error: ..."}."""
    return _each(
        nodes, "cont", lambda vm: mem_snapshot_qmp.resume(vm, qmp=_qmp)
    )


def _qemu_uid(pid: int) -> int | None:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None


def _give_back(path: Path) -> str | None:
    """chown a root QEMU's dump to the invoking user."""
    owner = invoking_user()
    if owner is None:
        return None
    try:
        r = sudo_run(
            ["chown", f"{owner[0]}:{owner[1]}", str(path)],
            check=False,
            quiet=True,
            noninteractive=True,
        )
    except OSError as e:
        return f"chown: {e}"
    if r.returncode != 0:
        return f"dump is owned by root; chown to {owner[0]} failed"
    return None


def dump_memory(
    node: str, path: Path, fmt: str = "elf", timeout: float = 1800
) -> dict[str, Any]:
    """Write the guest's memory to *path* with QMP dump-guest-memory.

    The guest is not killed.  QEMU puts it back in the run state it had
    before the dump; this never stops or continues it, so a guest
    someone pauses meanwhile stays paused.  *fmt* is a QMP dump format
    (DUMP_FORMATS); anything else raises ValueError.  Refuses when
    *path* exists or its file system has less free space than the
    guest's memory plus 10%.

    Returns {"node", "path", "format", "bytes", "seconds", "state",
    "errors"}: "state" is the run state after the dump, a state other
    than the one before is an error, and the dump is good only when
    "errors" is empty.
    """
    if fmt not in DUMP_FORMATS:
        raise ValueError(
            f"dump format {fmt!r}: use one of {', '.join(DUMP_FORMATS)}"
        )
    path = path.absolute()
    result: dict[str, Any] = {
        "node": node,
        "path": str(path),
        "format": fmt,
        "bytes": 0,
        "seconds": 0.0,
        "state": None,
        "errors": [],
    }
    errors: list[str] = result["errors"]
    try:
        info = VMInfo.load(node)
    except VMNotFound as e:
        errors.append(str(e))
        return result
    if host := remote_host.host_of(info):
        errors.append(
            f"{node} runs on {host}: `ltvm vm crash-collect {node} "
            f"--trigger` collects its memory"
        )
        return result
    if path.exists():
        errors.append(f"{path} exists; not overwriting it")
        return result
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(path.parent).free
    except OSError as e:
        errors.append(f"{path.parent}: {e}")
        return result
    need = int(info.mem * (1 << 20) * DUMP_HEADROOM)
    if free < need:
        errors.append(
            f"not enough space for a {info.mem} MiB guest's dump in "
            f"{path.parent}: {free >> 20} MiB free, need {need >> 20} MiB"
        )
        return result
    qemu_uid = _qemu_uid(info.pid)
    if qemu_uid is not None and qemu_uid != os.geteuid() and qemu_uid != 0:
        # Under sudo the directory is root's; QEMU writes the file.
        try:
            os.chown(path.parent, qemu_uid, -1)
        except OSError as e:
            errors.append(f"QEMU (uid {qemu_uid}) cannot write there: {e}")
            return result
    before = run_state(info)
    if before is None:
        errors.append(f"{node}: QMP does not answer")
        return result
    try:
        cap = qmp_execute(
            info.socket_path, "query-dump-guest-memory-capability"
        )
    except _QMP_ERRORS as e:
        errors.append(f"query-dump-guest-memory-capability: {e}")
        return result
    offered = cap.get("formats", []) if isinstance(cap, dict) else []
    if fmt not in offered:
        errors.append(
            f"this QEMU cannot write {fmt} dumps; it offers "
            f"{', '.join(offered) or 'none'}"
        )
        return result
    result["state"] = before
    t0 = time.monotonic()
    try:
        qmp_execute(
            info.socket_path,
            "dump-guest-memory",
            {
                "paging": False,
                "protocol": f"file:{path}",
                "format": fmt,
                "detach": True,
            },
            timeout=30,
        )
    except _QMP_ERRORS as e:
        errors.append(f"dump-guest-memory: {e}")
        return result
    status = "active"
    while time.monotonic() - t0 < timeout:
        try:
            q = qmp_execute(info.socket_path, "query-dump")
        except _QMP_ERRORS as e:
            errors.append(f"query-dump: {e}")
            break
        status = q.get("status", "") if isinstance(q, dict) else ""
        if status != "active":
            break
        time.sleep(DUMP_POLL_SECONDS)
    result["seconds"] = round(time.monotonic() - t0, 1)
    if status == "active" and not errors:
        # QEMU finishes it, and restores the run state, on its own.
        errors.append(f"dump still running after {timeout:.0f}s")
        return result
    if status != "completed" and not errors:
        errors.append(f"dump {status or 'status unknown'}")
    state = run_state(info)
    result["state"] = state
    if state != before:
        errors.append(f"{node}: was {before}, now {state}")
    if qemu_uid == 0 and os.geteuid() != 0 and path.exists():
        err = _give_back(path)
        if err:
            errors.append(err)
    try:
        result["bytes"] = path.stat().st_size
    except OSError:
        pass
    return result


def _is_kdump(vmcore: Path) -> bool:
    try:
        with open(vmcore, "rb") as f:
            head = f.read(12)
    except OSError:
        return False
    return head.startswith((b"KDUMP   ", b"makedumpfile"))


def drgn_check(
    vmcore: Path, vmlinux: Path | None = None, arch: str | None = None
) -> dict[str, Any]:
    """Whether drgn opens *vmcore*: {"ok", "release", "error"}.

    With *vmlinux* it also reads the kernel release from the dump.
    *arch* is the guest's (the host's if None), which drgn has to be
    told for a QEMU kdump dump.
    """
    drgn = shutil.which("drgn")
    if drgn is None:
        return {"ok": False, "release": None, "error": "drgn not found"}
    argv = [drgn, "-q", "-c", str(vmcore)]
    if _is_kdump(vmcore):
        # QEMU leaves the kdump header's machine name empty.
        argv += ["--architecture", arch or platform.machine()]
    if vmlinux is not None:
        argv += ["-s", str(vmlinux)]
        code = "print(prog['init_uts_ns'].name.release.string_().decode())"
    else:
        argv += ["--no-default-symbols"]
        code = "print(prog.flags)"
    try:
        r = subprocess.run(
            [*argv, "-e", code],
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "release": None, "error": str(e)}
    if r.returncode != 0:
        err = r.stderr.strip().splitlines()
        return {"ok": False, "release": None, "error": err[-1] if err else ""}
    out = r.stdout.strip().splitlines()
    release = out[-1] if out and vmlinux is not None else None
    return {"ok": True, "release": release, "error": None}
