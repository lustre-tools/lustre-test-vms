"""Claims: which session is using a VM right now.

Several agent sessions (or people) on one host see the same VMs, and
nothing in ``ltvm list`` says which of them is in the middle of a deploy
or a test run on one.  A claim records that.  Commands that change what
runs on a VM (deploy, llmount, start/stop/destroy, snapshot, cluster
deploy/exec) refuse a VM that someone else holds a live claim on, and
``deploy-lustre`` claims an unclaimed VM for an agent session.

A claim is ``VM_DIR/claims/<vm>``: a 0666 file in a 1777 directory, so
every user can claim and release every VM without sudo.  It is updated
in place under ``flock`` and never renamed or unlinked, because the
sticky bit stops one user from replacing a file another created.  An
empty file means unclaimed.

The claimant is identified by ``owner`` (``--owner``, ``$LTVM_OWNER_ID``,
a Claude Code session, else ``user:<name>``) and, when known, a ``pid``
whose exit ends the claim (``--pid``, ``$LTVM_OWNER_PID``, the Claude Code
process).  Each command an agent runs is a fresh shell, so ltvm's own
parent is no use for that.  ``expires`` ends a claim after a ``--ttl``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from . import remote_host
from .vm_owner import OWNER_ID_ENV, validate_owner_id
from .vm_state import VM_DIR

CLAIMS_DIR = VM_DIR / "claims"
CLAIMS_DIR_MODE = 0o1777
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
OWNER_PID_ENV = "LTVM_OWNER_PID"

# Claude Code exports these into every command it runs, so a session
# is recognised without the agent remembering to export anything.
CLAUDE_SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CLAUDE_PID_ENV = "CLAUDE_PID"

_TTL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


class ClaimError(RuntimeError):
    """A VM is claimed by someone else, or the claim store is unusable."""


class ClaimHeld(ClaimError):
    """A VM is claimed by another live owner."""


@dataclass
class Claim:
    vm: str
    owner: str
    user: str
    pid: int | None = None
    pid_start: str | None = None
    pid_ticks: str | None = None
    pid_boot: str | None = None
    since: float = 0.0
    expires: float | None = None
    tree: str | None = None

    def live(self, now: float | None = None) -> bool:
        """Is this claim still in force?"""
        now = time.time() if now is None else now
        if self.expires is not None and now >= self.expires:
            return False
        if self.pid is None:
            return True
        return _pid_alive(
            self.pid, self.pid_start, self.pid_ticks, self.pid_boot
        )

    def describe(self) -> str:
        parts = [f"owner {self.owner}", f"user {self.user}"]
        if self.pid is not None:
            parts.append(f"pid {self.pid}")
        if self.tree:
            parts.append(f"tree {self.tree}")
        parts.append(
            "since " + time.strftime("%F %T", time.localtime(self.since))
        )
        if self.expires is not None:
            parts.append(
                "until " + time.strftime("%F %T", time.localtime(self.expires))
            )
        return ", ".join(parts)

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["live"] = self.live()
        return d


# ── identity ─────────────────────────────────────────────


def _user_name() -> str:
    import pwd

    name = os.environ.get("SUDO_USER")
    if name and name != "root":
        return name
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def current_owner(
    explicit: str | None = None, *, environ: Mapping[str, str] | None = None
) -> str:
    """Who is asking: --owner, $LTVM_OWNER_ID, a Claude Code session, or
    the user."""
    env = os.environ if environ is None else environ
    if explicit:
        return validate_owner_id(explicit)
    if env.get(OWNER_ID_ENV):
        return validate_owner_id(env[OWNER_ID_ENV])
    if env.get(CLAUDE_SESSION_ENV):
        return validate_owner_id(f"claude:{env[CLAUDE_SESSION_ENV]}")
    return f"user:{_user_name()}"


def is_session_owner(owner: str) -> bool:
    """True for an agent session, False for the per-user fallback."""
    return not owner.startswith("user:")


def current_pid(
    explicit: int | None = None, *, environ: Mapping[str, str] | None = None
) -> int | None:
    """The process whose exit ends a claim, if one is known."""
    env = os.environ if environ is None else environ
    if explicit is not None:
        return explicit
    for key in (OWNER_PID_ENV, CLAUDE_PID_ENV):
        if key == CLAUDE_PID_ENV and not env.get(CLAUDE_SESSION_ENV):
            continue
        val = env.get(key, "")
        if val.isdigit() and int(val) > 0:
            return int(val)
    return None


def _pid_start(pid: int) -> str | None:
    """Start time of *pid* as ps reports it, to tell a reused pid apart."""
    try:
        r = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            # Compared across users and sudo, so pin the locale and zone.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    return out or None


def _pid_ticks(pid: int) -> str | None:
    """Start time of *pid* in ticks since boot, or None without /proc.

    Unlike ps's date, it stays the same when the wall clock is stepped.
    """
    try:
        text = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        # comm may hold spaces and parentheses.
        return text.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _boot_id() -> str | None:
    """The running kernel's boot id, or None without /proc."""
    try:
        return BOOT_ID.read_text().strip() or None
    except OSError:
        return None


def _pid_alive(
    pid: int,
    start: str | None,
    ticks: str | None = None,
    boot: str | None = None,
) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    # Ticks count from boot, so they tell processes apart only within one.
    if boot is not None and _boot_id() not in (None, boot):
        return False
    now_ticks = _pid_ticks(pid) if ticks is not None else None
    if now_ticks is not None:
        return now_ticks == ticks
    if start is None:
        return True
    now_start = _pid_start(pid)
    return now_start is None or now_start == start


def parse_ttl(text: str) -> float:
    """``90``, ``30m``, ``4h`` or ``2d`` as seconds."""
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", text or "")
    if not m or int(m.group(1)) == 0:
        raise ValueError(f"bad TTL '{text}': want e.g. 90, 30m, 4h or 2d")
    return int(m.group(1)) * _TTL_UNITS[m.group(2)]


# ── store ────────────────────────────────────────────────


def _path(vm: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", vm):
        raise ClaimError(f"invalid VM name '{vm}'")
    return CLAIMS_DIR / vm


def claims_dir_ok() -> bool:
    try:
        st = CLAIMS_DIR.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o7777) == CLAIMS_DIR_MODE


def claims_dir_self_heals() -> bool:
    """Can the first claim set the directory up without root?  True when
    it is ours to chmod, or missing under a VM_DIR we may write."""
    try:
        st = CLAIMS_DIR.lstat()
    except FileNotFoundError:
        return os.access(VM_DIR, os.W_OK | os.X_OK)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()


def ensure_claims_dir(*, noninteractive: bool = False) -> None:
    """Create ``VM_DIR/claims`` as 1777, with sudo if VM_DIR needs it."""
    if claims_dir_ok():
        return
    from .priv import sudo_ready, sudo_run

    if CLAIMS_DIR.is_symlink():
        raise ClaimError(f"{CLAIMS_DIR} is a symlink; refusing to use it")
    try:
        CLAIMS_DIR.mkdir(parents=True, exist_ok=True)
        CLAIMS_DIR.chmod(CLAIMS_DIR_MODE)
        return
    except PermissionError:
        pass
    if noninteractive and not sudo_ready():
        raise ClaimError(
            f"{CLAIMS_DIR} is missing and needs root to create; "
            "run `ltvm doctor --fix` once"
        )
    sudo_run(
        ["mkdir", "-p", str(CLAIMS_DIR)],
        quiet=True,
        noninteractive=noninteractive,
    )
    sudo_run(
        ["chmod", f"{CLAIMS_DIR_MODE:o}", str(CLAIMS_DIR)],
        quiet=True,
        noninteractive=noninteractive,
    )


def _open(path: Path, create: bool) -> int:
    """Open the claim file, creating it only when it is not there.

    Never O_CREAT an existing file: with fs.protected_regular (the
    default on current Linux distributions) that fails in a sticky
    world-writable directory for a file another user created.
    """
    while True:
        try:
            return os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            if not create or not path.parent.is_dir():
                raise
        try:
            return os.open(
                path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL, 0o666
            )
        except FileExistsError:
            continue


@contextlib.contextmanager
def _locked(vm: str, *, create: bool) -> Iterator[int | None]:
    """Open and flock the claim file; yield None when there is none."""
    path = _path(vm)
    try:
        fd = _open(path, create)
    except FileNotFoundError:
        if create:
            raise ClaimError(f"{CLAIMS_DIR} is missing") from None
        yield None
        return
    except PermissionError as e:
        raise ClaimError(f"cannot open {path}: {e.strerror}") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise ClaimError(
                f"{path} is a symlink; refusing to use it"
            ) from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ClaimError(f"{path} is not a regular file")
        # The other users must be able to take over a stale claim.
        with contextlib.suppress(OSError):
            if os.fstat(fd).st_uid == os.geteuid():
                os.fchmod(fd, 0o666)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def deploy_lock_path(vm: str) -> Path:
    """The lock that serializes deploys into *vm*.

    Beside its claim, in the one directory every user can create files
    in on both host layouts.  The leading dot keeps it out of
    all_claims(), which only reads names a VM could have.
    """
    return _path(vm).with_name(f".{vm}.deploy")


@contextlib.contextmanager
def link_lock(vm: str) -> Iterator[None]:
    """Hold *vm*'s link lock (``ltvm vm link``), waiting for another
    change to finish; beside its claim, as deploy_lock() is.  Without a
    usable claims directory the change goes ahead unlocked."""
    try:
        fd = _open(_path(vm).with_name(f".{vm}.link"), True)
    except (OSError, ClaimError):
        yield
        return
    try:
        with contextlib.suppress(OSError):
            if os.fstat(fd).st_uid == os.geteuid():
                os.fchmod(fd, 0o666)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class DeployInProgress(ClaimError):
    """Another deploy into the VM is running."""


def _deploy_busy(
    vm: str, holder: tuple[str, str], doing: str = "deploy"
) -> DeployInProgress:
    pid, theirs = holder
    who = f" (pid {pid})" if pid.isdigit() else ""
    if theirs == "deploy" and doing == "deploy":
        return DeployInProgress(
            f"another deploy to {vm} is running{who}; let it finish (or "
            f"stop it), then deploy again"
        )
    return DeployInProgress(
        f"{vm} is busy: {'an' if theirs[0] in 'aeiou' else 'a'} {theirs} "
        f"of it is running{who}; let it finish "
        f"(or stop it), then try again"
    )


def _holder(fd: int) -> tuple[str, str]:
    """The holder's pid and what it is doing (a deploy unless it says)."""
    os.lseek(fd, 0, os.SEEK_SET)
    # A holder that wrote without truncating leaves the tail of a longer
    # record after its own; the doing word is checked against the known
    # ones for that reason.
    lines = os.read(fd, 64).decode(errors="replace").strip().splitlines()
    pid = lines[0].strip() if lines else ""
    doing = lines[1].strip() if len(lines) > 1 else ""
    return pid, doing if doing in _DOINGS else "deploy"


# What may hold a VM's deploy lock, as the refusal names it.  An ltvm
# that does not know a word here calls it a deploy.
_DOINGS = (
    "deploy",
    "snapshot",
    "restore",
    "start",
    "stop",
    "reimage",
    "set",
    "power",
    "mount",
    "unmount",
    "suite start",
)

# VMs whose deploy lock this process holds through deploy_locks(): a
# deploy_lock() inside that hold (a cluster deploy's per-node deploys,
# on its threads) goes ahead without taking it a second time.
_held: dict[str, int] = {}
_held_mutex = threading.Lock()


@contextlib.contextmanager
def deploy_lock(
    vm: str, *, required: bool = False, doing: str = "deploy"
) -> Iterator[None]:
    """Hold *vm*'s deploy lock, or refuse while another deploy has it.

    Claims keep other sessions off a VM, but two deploys from one
    session (two scripts, or a retry started before the first run
    ended) pass that check, and both then stream a staging into the
    same root: two tars write the same files ("Cannot open: File
    exists") and two ldconfigs race on /etc/ld.so.cache~.  Waiting for
    the first would only start the second the moment the first finished,
    over whatever the first was there to do, so the second fails at once
    with DeployInProgress instead.  The holder writes its pid into the
    file, so the refusal can name it.  Without a usable claims directory
    the deploy goes ahead unlocked, as before.

    What else takes it is in _DOINGS (*doing* names which, in the
    refusal), so none of them runs on a VM another has in hand.  Inside
    this process's deploy_locks() for *vm* it is already held and is not
    taken again.
    """
    if doing not in _DOINGS:
        raise ValueError(f"{doing!r} is not in vm_claim._DOINGS")
    with _held_mutex:
        inside = vm in _held
    if inside:
        yield
        return
    try:
        fd = _open(deploy_lock_path(vm), True)
    except (OSError, ClaimError) as e:
        if required:
            raise ClaimError(f"cannot reserve {vm}: {e}") from e
        yield
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            if required:
                raise ClaimError(
                    f"cannot reserve {vm}: deploy lock is not a file"
                )
            yield
            return
        with contextlib.suppress(OSError):
            if os.fstat(fd).st_uid == os.geteuid():
                os.fchmod(fd, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _deploy_busy(vm, _holder(fd), doing) from None
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n{doing}\n".encode(), 0)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def deploy_locks(vms: list[str], *, doing: str = "deploy") -> Iterator[None]:
    """Hold every one of *vms*' deploy locks, or refuse with the first
    busy one and hold none.  Never waits, so no order of these can
    deadlock; a deploy_lock() of one of them in this process (another
    thread included) goes ahead inside it."""
    names = sorted(set(vms))
    with contextlib.ExitStack() as stack:
        for vm in names:
            stack.enter_context(deploy_lock(vm, doing=doing))
        with _held_mutex:
            for vm in names:
                _held[vm] = _held.get(vm, 0) + 1
        try:
            yield
        finally:
            with _held_mutex:
                for vm in names:
                    _held[vm] -= 1
                    if not _held[vm]:
                        del _held[vm]


def require_no_deploy(vms: list[str]) -> None:
    """Refuse up front when a deploy into any of *vms* is running.

    deploy_lock() is what keeps two deploys apart; this only spares the
    second one its Lustre build before deploy_lock() refuses it.
    """
    for vm in vms:
        try:
            fd = _open(deploy_lock_path(vm), False)
        except (OSError, ClaimError):
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _deploy_busy(vm, _holder(fd)) from None
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read(fd: int, vm: str) -> Claim | None:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        b = os.read(fd, 65536)
        if not b:
            break
        chunks.append(b)
    text = b"".join(chunks).decode(errors="replace").strip()
    if not text:
        return None
    try:
        d = json.loads(text)
        return Claim(
            vm=vm,
            owner=str(d["owner"]),
            user=str(d.get("user", "?")),
            pid=int(d["pid"]) if d.get("pid") is not None else None,
            pid_start=d.get("pid_start"),
            pid_ticks=d.get("pid_ticks"),
            pid_boot=d.get("pid_boot"),
            since=float(d.get("since", 0)),
            expires=float(d["expires"])
            if d.get("expires") is not None
            else None,
            tree=d.get("tree"),
        )
    except (ValueError, KeyError, TypeError):
        return None


def _write(fd: int, claim: Claim | None) -> None:
    body = b""
    if claim is not None:
        d = asdict(claim)
        d.pop("vm")
        body = (json.dumps(d, sort_keys=True) + "\n").encode()
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    if body:
        os.write(fd, body)


def load(vm: str) -> Claim | None:
    """The claim on *vm* (live or stale), or None."""
    try:
        with _locked(vm, create=False) as fd:
            return None if fd is None else _read(fd, vm)
    except ClaimError:
        return None


def all_claims() -> dict[str, Claim]:
    out: dict[str, Claim] = {}
    try:
        names = sorted(p.name for p in CLAIMS_DIR.iterdir())
    except OSError:
        return out
    for name in names:
        with contextlib.suppress(ClaimError):
            c = load(name)
            if c is not None:
                out[name] = c
    return out


def _new_claim(
    vm: str,
    owner: str,
    pid: int | None,
    ttl: float | None,
    tree: str | None,
    prev: Claim | None,
) -> Claim:
    now = time.time()
    keep = prev is not None and prev.owner == owner and prev.live(now)
    if pid is not None:
        start, ticks, boot = _pid_start(pid), _pid_ticks(pid), _boot_id()
    elif keep and prev is not None and not ttl:
        pid, start = prev.pid, prev.pid_start
        ticks, boot = prev.pid_ticks, prev.pid_boot
    else:
        start = ticks = boot = None
    return Claim(
        vm=vm,
        owner=owner,
        user=_user_name(),
        pid=pid,
        pid_start=start,
        pid_ticks=ticks,
        pid_boot=boot,
        since=prev.since if keep and prev is not None else now,
        expires=now + ttl if ttl else (prev.expires if keep and prev else None),
        tree=tree or (prev.tree if keep and prev else None),
    )


def claim(
    vm: str,
    *,
    owner: str | None = None,
    pid: int | None = None,
    ttl: float | None = None,
    tree: str | None = None,
    force: bool = False,
    noninteractive: bool = False,
) -> tuple[Claim, Claim | None]:
    """Claim *vm*; return (new claim, claim it replaced if not ours).

    Re-claiming refreshes our own claim.  A live claim by another owner
    raises ClaimError unless *force*.
    """
    owner = current_owner(owner)
    pid = current_pid(pid)
    ensure_claims_dir(noninteractive=noninteractive)
    with _locked(vm, create=True) as fd:
        assert fd is not None
        prev = _read(fd, vm)
        if (
            prev is not None
            and prev.owner != owner
            and prev.live()
            and not force
        ):
            raise ClaimHeld(_held_message(prev, "claim"))
        replaced = prev if prev is not None and prev.owner != owner else None
        # A cluster node on another host is claimed there as well: what
        # that host's own users run asks only that host.
        refused = remote_host.claim_on_host(
            vm, owner, tree, replaced.owner if replaced else None, force
        )
        if refused:
            raise ClaimHeld(refused)
        new = _new_claim(vm, owner, pid, ttl, tree, prev)
        _write(fd, new)
    return new, replaced


def release(
    vm: str, *, owner: str | None = None, force: bool = False
) -> Claim | None:
    """Drop the claim on *vm*; return the claim dropped, if any."""
    owner = current_owner(owner)
    with _locked(vm, create=False) as fd:
        if fd is None:
            return None
        prev = _read(fd, vm)
        if prev is None:
            return None
        if prev.owner != owner and prev.live() and not force:
            raise ClaimHeld(
                f"{vm} is claimed by {prev.describe()}; "
                f"`ltvm release --force {vm}` to break the claim"
            )
        _write(fd, None)
    remote_host.release_on_host(vm, prev.owner)
    return prev


def forget(vm: str) -> None:
    """Clear any claim on *vm*, e.g. once it is destroyed."""
    with contextlib.suppress(ClaimError, OSError):
        with _locked(vm, create=False) as fd:
            if fd is not None:
                _write(fd, None)


def clear(stale: Claim) -> bool:
    """Clear a claim whose session has gone.  False if it is no longer
    there: somebody may have claimed the VM since it was looked at."""
    with _locked(stale.vm, create=False) as fd:
        if fd is None or _read(fd, stale.vm) != stale:
            return False
        _write(fd, None)
    return True


def _held_message(c: Claim, verb: str) -> str:
    msg = (
        f"{c.vm} is claimed by {c.describe()}; refusing to {verb} it.  "
        f"Pick another VM, or `ltvm release --force {c.vm}` to break "
        "the claim"
    )
    if os.geteuid() == 0 and c.user == os.environ.get("SUDO_USER"):
        msg += (
            ".  If the claim is your own session's, sudo dropped its "
            f"identity: keep {OWNER_ID_ENV} and {CLAUDE_SESSION_ENV} "
            "(`ltvm install` sets that up)"
        )
    return msg


def holder(vm: str, owner: str | None = None) -> Claim | None:
    """The live claim on *vm* by someone other than *owner*, if any."""
    me = current_owner(owner)
    c = load(vm)
    if c is not None and c.owner != me and c.live():
        return c
    there = remote_host.host_claim(vm)
    # The copy of a claim from here whose session has ended is void.
    if there is None or there["owner"] in (me, c.owner if c else me):
        return None
    known = {f.name for f in fields(Claim)}
    return Claim(**{k: v for k, v in there.items() if k in known})


def check(vm: str, verb: str) -> None:
    """Raise ClaimError when another live owner holds *vm*."""
    c = holder(vm)
    if c is not None:
        raise ClaimHeld(_held_message(c, verb))


def require(vm: str, verb: str) -> None:
    """check() for CLI paths: print the refusal and exit 1."""
    try:
        check(vm, verb)
    except ClaimError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


def require_all(vms: list[str], verb: str) -> None:
    """require() every VM before touching any, so a refusal never
    leaves a cluster half done."""
    for vm in vms:
        require(vm, verb)


def auto_claim(
    vm: str, tree: str | None = None, *, owner: str | None = None
) -> Claim | None:
    """Claim *vm* for an agent session before changing what runs on it.

    People without a session ID are not claimed for, so a deploy by
    hand never locks a VM away from anyone.  A host without the claims
    directory only gets a warning, but a VM another session claimed
    since the caller's check() raises ClaimHeld.
    """
    owner = current_owner(owner)
    if not is_session_owner(owner):
        return None
    try:
        new, replaced = claim(vm, owner=owner, tree=tree, noninteractive=True)
    except ClaimHeld:
        raise
    except ClaimError as e:
        print(f"warning: not claiming {vm}: {e}", file=sys.stderr)
        return None
    if replaced is not None:
        print(
            f"{vm}: took over stale claim from {replaced.owner}",
            file=sys.stderr,
        )
    return new
