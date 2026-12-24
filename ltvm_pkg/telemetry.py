"""ltvm usage telemetry -- an anonymous weekly check-in.

Sends a random install ID, the ltvm version, a description of the
host, and counts of which commands and targets were used to
https://ltvm.mulberrytree.cc once a week, so the people maintaining
ltvm can tell whether anyone is using it and which parts they use.
Opt-out, with a notice on first run.

**Notice and send are gated separately**, which is the whole reason
this is not modelled on update_check's single TTY gate:

  * the notice needs a human, so it prints once on first run;
  * the send needs no human, so it is gated on `enabled` and the
    seven-day interval alone.

Gating the send on a TTY would have excluded CI and agent-driven
installs entirely -- which is a large share of how ltvm is actually
run, and the share least likely to ever see a prompt.  Installation
is the consent point: the notice is in the first run's output, and
opting out is one command.

What is sent is a closed list, built in _payload() and printed
verbatim by `ltvm telemetry show`.  Hostnames, usernames, paths, VM
names, Lustre tree identity, git branches and IP addresses are not on
it and must not be added -- the rule of thumb is that a week of the
server's table should be safe to paste into a public ticket.  (The
server records a *hash* of the source IP so distinct networks can be
counted; the address itself is never stored.)

Two specific things that stay off it.  Failure *reasons*: commands
carry an ok/fail count and nothing more, because a reason is a string
built at an error site and error sites are where paths live.  And
names from outside the shipped target and variant lists, which are
replaced with "other" -- a target someone added themselves identifies
their site far better than an install ID does.

Who ran each command is sent as one of four words -- human, agent,
ci, script -- worked out from whether a terminal is attached and
whether an AI agent's or a CI system's marker variables are set.  CI
runs also count under the CI system's name, from a fixed list (github,
gitlab, jenkins and so on, or "other").  Only the variables' presence
is read; no environment value is sent.

Nothing here may ever fail a user's command.  Every entry point
swallows its own exceptions, and the ltvm hook wraps the lot again.
"""

from __future__ import annotations

import configparser
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import site_config

log = logging.getLogger("ltvm.telemetry")

ENDPOINT = os.environ.get(
    "LTVM_TELEMETRY_URL", "https://ltvm.mulberrytree.cc/v1/checkin"
)
SCHEMA_VERSION = 4
# Every counter key is drawn from a closed set already (our own command
# function names, the shipped target list, a fixed option list), so this
# is a backstop against a bug rather than against a user.
MAX_COUNTER_KEYS = 64
# Variants ship with the targets; anything else is somebody's local
# experiment and its name is not ours to send.
KNOWN_VARIANTS = frozenset({"base", "mofed"})
# Set by AI coding agents in the environment of the commands they run:
# AI_AGENT is a cross-vendor convention, the rest are Claude Code, Codex
# and Gemini CLI.
AGENT_ENV_VARS = (
    "AI_AGENT",
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "GEMINI_CLI",
)
# Set by CI systems in every job's environment, checked in order: the
# generic CI variable last, since most of the named systems set it too.
CI_ENV_VARS = (
    ("GITHUB_ACTIONS", "github"),
    ("GITLAB_CI", "gitlab"),
    ("JENKINS_URL", "jenkins"),
    ("BUILDKITE", "buildkite"),
    ("CIRCLECI", "circleci"),
    ("TF_BUILD", "azure"),
    ("TEAMCITY_VERSION", "teamcity"),
    ("BITBUCKET_BUILD_NUMBER", "bitbucket"),
    ("TRAVIS", "travis"),
    ("CI", "other"),
)
SEND_INTERVAL = timedelta(days=7)
# Long enough that a stalled network never delays the child past the
# point of being noticed; short enough to cross an ocean.
SEND_TIMEOUT = 5
# A writer holds the lock for milliseconds.
CONFIG_LOCK_TIMEOUT = 2.0

# Resolved per call rather than at import.  As module constants these
# were fixed by whatever the environment happened to be when the module
# was first imported, which made them untestable without reloading the
# module -- and a reload silently undoes any patching a test has done.
# That is not a theoretical tidiness point: it let the test suite write
# and very nearly send the developer's real counters as usage data.


def _config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "ltvm"


def _config_file() -> Path:
    return _config_dir() / "config.json"


def _state_dir() -> Path:
    shared = _site_state_dir()
    if shared is not None:
        return shared
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "ltvm"


def _state_file() -> Path:
    return _state_dir() / "telemetry.json"


def _counters_file() -> Path:
    return _state_dir() / "counters.json"


def _site_config() -> Path:
    return site_config.path()


NOTICE = """\
ltvm sends anonymous usage telemetry once per week, so developers can
know what usage is and where to focus improvements.
  ltvm telemetry show   what it sends      ltvm telemetry off   stop it
"""


# ---------------------------------------------------------------------------
# Config and state
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# What a person may write for "off", in the environment or by hand in
# config.json.
_OFF_WORDS = ("", "0", "no", "n", "false", "off", "disabled", "never")


def _says_off(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in _OFF_WORDS
    return not value


def read_shared_config(path: Path) -> dict[str, Any] | None:
    """What config.json holds: {} if there is none, None if it is there
    but cannot be read as a JSON object."""
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, NotADirectoryError):
        # A link to nothing may be to a file system not mounted yet.
        return None if path.is_symlink() else {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@contextlib.contextmanager
def shared_config_lock(path: Path) -> Iterator[None]:
    """Hold off other writers of config.json from the read to the write.

    Locks the directory, since the file itself is replaced.  Goes on
    without the lock where there is none (NFS) or its holder is stuck.
    """
    fd = -1
    try:
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            deadline = time.monotonic() + CONFIG_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.02)
        yield
    finally:
        if fd >= 0:
            os.close(fd)


def write_shared_config(path: Path, data: dict[str, Any]) -> None:
    """Replace config.json in one step, so no reader sees half of it.

    One that cannot be replaced, in a directory that is not writable or
    itself a mount point, is written in place.  Raises OSError or
    RuntimeError when it cannot be written.
    """
    from .priv import atomic_write, chown_to_invoking_user

    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.resolve()  # the rename would replace a symlink
    text = json.dumps(data, indent=2) + "\n"
    try:
        mode = target.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    # atomic_write would go to sudo for a directory that is not writable.
    replace = os.access(target.parent, os.W_OK)
    if replace:
        try:
            atomic_write(target, text, mode, noninteractive=True)
        except OSError as e:
            # Not on a full disk: writing in place would empty the file.
            if e.errno not in (errno.EBUSY, errno.EACCES, errno.EPERM):
                raise
            replace = False
    if not replace:
        with target.open("r+") as fh:
            fh.write(text)
            fh.truncate()
    chown_to_invoking_user(path.parent)
    chown_to_invoking_user(target)


def _load_config() -> dict[str, Any]:
    """The telemetry block of ltvm's config, with defaults filled in.

    A config that cannot be read may hold an opt-out, so it is one.
    """
    out: dict[str, Any] = {
        "enabled": True,
        "install_id": None,
        "notice_shown": False,
    }
    data = read_shared_config(_config_file())
    if data is None:
        out["enabled"] = False
        return out
    block = data.get("telemetry")
    if isinstance(block, dict):
        out.update(block)
        out["enabled"] = not _says_off(out["enabled"])
    elif block is not None:
        out["enabled"] = not _says_off(block)
    return out


def _save_config(changes: dict[str, Any]) -> None:
    """Merge *changes* into config.json's telemetry block.

    Pass only the keys to change: one read earlier may be out of date,
    and writing it back would undo an opt-out made since.
    """
    with shared_config_lock(_config_file()):
        _save_config_locked(changes)


def _save_config_locked(changes: dict[str, Any]) -> None:
    """Read-modify-write rather than a whole-file rewrite: this file is
    shared with update_check, and clobbering someone's `mode` to record
    an install ID would be a memorable bug.
    """
    block = _load_config()
    block.update(changes)
    data = read_shared_config(_config_file()) or {}
    data["telemetry"] = block
    try:
        write_shared_config(_config_file(), data)
    except (OSError, RuntimeError) as e:
        log.debug("cannot write %s: %s", _config_file(), e)


def _load_state() -> dict[str, Any]:
    out: dict[str, Any] = {"last_send_iso": None}
    try:
        data = json.loads(_state_file().read_text())
    except (OSError, json.JSONDecodeError):
        return out
    if isinstance(data, dict):
        out.update(data)
    return out


def _write_json_state(path: Path, data: dict[str, Any]) -> None:
    """Write one state file atomically, and never raise.

    Both state files are written by root invocations too (`sudo ltvm
    cluster create`), so both carry the chown against the
    root-owned-file trap update_check._save_config documents.  The
    counters file gets written after *every* command, which is what
    makes that trap a certainty here rather than a possibility.

    tempfile + replace because two ltvm processes can be running at
    once and a half-written file would read back as corrupt.
    """
    shared = _site_state_dir() is not None
    try:
        _state_dir().mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(_state_dir()), prefix=f".{path.name}."
        )
        try:
            if shared:
                # Every user who runs ltvm here reads it.
                os.fchmod(fd, 0o644)
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError as e:
        log.debug("cannot write %s: %s", path, e)
        return
    from .priv import chown_to_invoking_user

    if not shared:
        chown_to_invoking_user(_state_dir())
    chown_to_invoking_user(path)


def _save_state(state: dict[str, Any]) -> None:
    _write_json_state(_state_file(), state)


def _site_disabled() -> bool:
    """True if /etc/ltvm.conf turns telemetry off for the whole host.

    The site file can only ever disable.  It exists so an admin can
    opt a shared lab out in one place, and an opt-out a user could
    silently undo would not be one.  A file that cannot be read or
    parsed may hold an opt-out, so it counts as one.
    """
    site = _site_config()
    try:
        if not stat.S_ISREG(site.stat().st_mode):
            return False
        parser = site_config.load(strict=True)
        return not all(
            parser.getboolean(name, "enabled", fallback=True)
            for name in parser.sections()
            if name.lower() == "telemetry"
        )
    except (FileNotFoundError, NotADirectoryError):
        # A link to nothing may be to a file system not mounted yet.
        return site.is_symlink()
    except (configparser.Error, ValueError, OSError) as e:
        log.debug("telemetry off: cannot read %s: %s", site, e)
        return True


def _site_settings() -> dict[str, str]:
    """The [telemetry] section of /etc/ltvm.conf, or nothing."""
    site = _site_config()
    try:
        if not site.is_file():
            return {}
        parser = site_config.load()
        if not parser.has_section("telemetry"):
            return {}
        return dict(parser["telemetry"])
    except (configparser.Error, ValueError, OSError) as e:
        log.debug("ignoring unreadable %s: %s", site, e)
        return {}


def _site_install_id() -> str | None:
    """The install ID an admin set in /etc/ltvm.conf for the whole host.

    For hosts whose ltvm runs start from a fresh home every time, such
    as an agent service's containers, where each run would otherwise
    mint an install of its own.  Only a version 4 UUID is taken: a
    version 1 carries the host's MAC address.
    """
    raw = _site_settings().get("install_id", "").strip()
    if not raw:
        return None
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        parsed = None
    if parsed is None or parsed.version != 4:
        log.debug("ignoring install_id in %s: not a uuid4", _site_config())
        return None
    return str(parsed)


def _site_state_dir() -> Path | None:
    """Where a site install keeps its schedule and counters, if set.

    Only with a site install ID: one schedule shared by users who send
    under different IDs would send each user's counts as someone else's.
    """
    raw = _site_settings().get("state_dir", "").strip()
    if not raw or not os.path.isabs(raw) or _site_install_id() is None:
        return None
    return Path(raw)


def _env_disabled() -> bool:
    value = os.environ.get("LTVM_TELEMETRY", "").strip()
    return bool(value) and _says_off(value)


def is_enabled() -> bool:
    """Whether telemetry may run at all, cheapest check first."""
    if _env_disabled():
        return False
    if _site_disabled():
        return False
    return bool(_load_config().get("enabled", True))


def install_id() -> str:
    """This install's random ID, minted on first use.

    uuid4 rather than anything derived from the host: an ID that could
    be recomputed from a hostname or MAC would identify the machine,
    which is the property we are specifically trying not to have.
    Deleting it yields a new install, which is also the user's escape
    hatch.

    A site ID in /etc/ltvm.conf comes first and is never copied into
    the user's config.  It is the same kind of ID, a random uuid4 an
    admin generates once, so the property holds for it too.
    """
    site = _site_install_id()
    if site is not None:
        return site
    existing = _load_config().get("install_id")
    if isinstance(existing, str) and existing:
        return existing
    new = str(uuid.uuid4())
    with shared_config_lock(_config_file()):
        # Another first run may have saved one by now.
        existing = _load_config().get("install_id")
        if isinstance(existing, str) and existing:
            return existing
        _save_config_locked({"install_id": new})
    return new


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


def _jitter(uid: str) -> timedelta:
    """A stable per-install offset of +/-12h on the send interval.

    Derived from the install ID rather than random so it does not move
    between runs.  Without it every install that updated on the same
    day would check in within the same hour a week later, which turns
    a trickle into a spike for no reason.
    """
    digest = hashlib.sha256(uid.encode()).digest()
    seconds = int.from_bytes(digest[:4], "big") % (24 * 3600) - 12 * 3600
    return timedelta(seconds=seconds)


def _due_for_send(state: dict[str, Any], uid: str) -> bool:
    last = state.get("last_send_iso")
    if not isinstance(last, str) or not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return True
    due = last_dt + SEND_INTERVAL + _jitter(uid)
    return datetime.now(timezone.utc) >= due


# ---------------------------------------------------------------------------
# Host facts (sampled at send time)
# ---------------------------------------------------------------------------


def _bucket(value: int | None, edges: tuple[int, ...]) -> str | None:
    """Put a count in a bucket rather than reporting it exactly.

    With a population this small, an exact number next to a country and
    a version starts to identify a machine, and "can the default VM
    size go up" is a bucket-shaped question anyway.
    """
    if value is None or value < 0:
        return None
    lo = 0
    for edge in edges:
        if value < edge:
            return f"{lo}-{edge - 1}" if lo else f"<{edge}"
        lo = edge
    return f"{lo}+"


def _host_os() -> tuple[str | None, str | None]:
    """(id, version) for the host OS."""
    import platform

    if platform.system() == "Darwin":
        return "macos", (platform.mac_ver()[0] or None)
    fields = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                fields[k] = v.strip().strip('"')
    except OSError:
        return None, None
    return fields.get("ID"), fields.get("VERSION_ID")


def _ram_gb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // (1024 * 1024)
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return int(out.stdout.strip()) // (1024**3)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _qemu_version() -> str | None:
    import platform

    from .vm_state import qemu_binary_for_arch

    arch = "aarch64" if platform.machine() in ("aarch64", "arm64") else "x86_64"
    binary = qemu_binary_for_arch(arch)
    try:
        out = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=5
        )
    except (subprocess.SubprocessError, OSError):
        return None
    # "QEMU emulator version 8.2.2 (...)" -- take the bare version.
    for word in out.stdout.split():
        if word[:1].isdigit():
            return word[:MAX_STR_LEN]
    return None


def _host_info() -> dict[str, Any]:
    """What the machine is -- sampled now, not accumulated.

    Answers the questions that decide what ltvm has to keep working:
    whether anyone is on macOS or aarch64, how much of the population
    is WSL (which changes networking, clocks and filesystem behaviour
    enough to be a different product), and whether the Python floor
    can move.

    Deliberately absent: the container runtime, because ltvm only ever
    drives podman, so the answer is known before asking; and the CPU
    count, which nothing was going to be decided on.  RAM stays --
    default VM sizing is a real question.
    """
    import platform

    os_id, os_version = _host_os()
    try:
        from .host_setup import is_wsl2

        wsl = bool(is_wsl2())
    except Exception:  # noqa: BLE001
        wsl = False
    machine = platform.machine()
    return {
        "os": os_id,
        "os_version": os_version,
        "arch": "aarch64" if machine in ("aarch64", "arm64") else machine,
        "wsl": wsl,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "qemu": _qemu_version(),
        "ram_gb": _bucket(_ram_gb(), (8, 16, 32, 64, 128)),
    }


# ---------------------------------------------------------------------------
# Counters (accumulated between sends)
# ---------------------------------------------------------------------------

MAX_STR_LEN = 64
_TARGETS_CACHE: frozenset[str] | None = None


def _known_targets() -> frozenset[str]:
    """The targets this checkout ships, as an allowlist.

    A target someone added themselves is named something we have no
    business transmitting -- `acme-internal` identifies a site far
    better than an install ID does.  Unknown names become "other".
    """
    global _TARGETS_CACHE
    if _TARGETS_CACHE is None:
        try:
            root = Path(__file__).resolve().parent.parent / "targets"
            _TARGETS_CACHE = frozenset(
                d.name
                for d in root.iterdir()
                if d.is_dir() and d.name != "common"
            )
        except OSError:
            _TARGETS_CACHE = frozenset()
    return _TARGETS_CACHE


def _empty_counters() -> dict[str, Any]:
    return {
        "since": _now_iso(),
        "targets": {},
        "commands": {},
        "options": {},
        "callers": {},
        "ci": {},
    }


def _load_counters() -> dict[str, Any]:
    out = _empty_counters()
    try:
        data = json.loads(_counters_file().read_text())
    except (OSError, json.JSONDecodeError):
        return out
    if not isinstance(data, dict):
        return out
    for key in ("targets", "commands", "options", "callers", "ci"):
        if isinstance(data.get(key), dict):
            out[key] = data[key]
    if isinstance(data.get("since"), str):
        out["since"] = data["since"]
    return out


def _save_counters(counters: dict[str, Any]) -> None:
    _write_json_state(_counters_file(), counters)


def _command_label(args: Any) -> str | None:
    """A stable name for the command that just ran.

    Taken from the handler's own function name rather than reassembled
    from argparse dests: every subparser sets `func`, the names are
    ours rather than the user's, and `cmd_build_lustre` already
    distinguishes itself from `cmd_build_kernel` without us
    maintaining a mapping.
    """
    fn = getattr(args, "func", None)
    name = getattr(fn, "__name__", "")
    if not isinstance(name, str) or not name.startswith("cmd_"):
        return None
    label = name[4:]
    if not label:
        return None
    # Most handlers are named for their full command path already
    # (cmd_build_lustre), but a few shared ones are not: `build status`
    # is cmd_status, which on a dashboard reads as nothing in
    # particular.  Prefix the group when the name does not carry it.
    group = str(getattr(args, "command", "") or "").replace("-", "_")
    if group and not label.startswith(group):
        label = f"{group}.{label}"
    return label[:MAX_STR_LEN]


def _agent_env(env: Mapping[str, str]) -> bool:
    return any(env.get(name) for name in AGENT_ENV_VARS)


def _ci_system(env: Mapping[str, str]) -> str | None:
    """The CI system running us, by name from CI_ENV_VARS, or None."""
    for name, system in CI_ENV_VARS:
        if env.get(name, "").strip().lower() not in ("", "0", "false", "no"):
            return system
    return None


def _agent_above_sudo(depth: int = 3) -> bool:
    """True if the sudo that started us was run by an agent.

    sudo resets the environment, so `sudo ltvm` run by an agent arrives
    without its variables; the sudo process itself still has them.
    Only sudo processes are read: past them is the user's own shell,
    which may sit under an agent without being driven by one.
    """
    pid = os.getppid()
    for _ in range(depth):
        proc = Path("/proc") / str(pid)
        try:
            if (proc / "comm").read_text().strip() != "sudo":
                return False
            raw = (proc / "environ").read_bytes()
            stat = (proc / "stat").read_text()
            # The comm field may itself contain ") ", so split at the last.
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        env: dict[str, str] = {}
        for item in raw.split(b"\0"):
            name, sep, value = item.decode(errors="replace").partition("=")
            if sep:
                env[name] = value
        if _agent_env(env):
            return True
        pid = ppid
    return False


def _caller() -> str:
    """Who most likely ran this command: "agent", "ci", "human" or "script".

    Agents are checked first: Codex and Gemini CLI run commands in a
    pty, so a terminal alone does not mean a person is at it, and an
    agent run inside a CI job is still an agent.
    """
    if _agent_env(os.environ) or _agent_above_sudo():
        return "agent"
    if _ci_system(os.environ):
        return "ci"
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if stream is not None and stream.isatty():
                return "human"
        except (OSError, ValueError):
            continue
    return "script"


def _bump(table: dict[str, Any], key: str, amount: int = 1) -> None:
    if key not in table and len(table) >= MAX_COUNTER_KEYS:
        return
    table[key] = int(table.get(key, 0)) + amount


def record(args: Any, rc: int) -> None:
    """Note one finished command.  Called once, from ltvm's main().

    Counts are usage plus a bare ok/fail split.  The *reason* a command
    failed is deliberately not collected: a reason is a string built at
    an error site, which is where paths and tree names live.  A rate
    tells us where to look; people can file bugs for the rest.

    A single instrumentation point: all of this is already on `args`
    and `rc` by the time the command returns, so nothing has to be
    threaded through the rest of the codebase.
    """
    if not is_enabled():
        return
    counters = _load_counters()

    label = _command_label(args)
    if label:
        commands = counters["commands"]
        if label in commands or len(commands) < MAX_COUNTER_KEYS:
            entry = commands.get(label)
            if not isinstance(entry, dict):
                # Repair rather than skip.  A counters file written by
                # another ltvm version can hold a different shape here,
                # and silently declining to count it would mean this
                # command never being counted again.
                entry = {"ok": 0, "fail": 0}
                commands[label] = entry
            key = "ok" if rc == 0 else "fail"
            entry[key] = int(entry.get(key, 0)) + 1

    target = getattr(args, "target", None)
    if isinstance(target, str) and target:
        known = target if target in _known_targets() else "other"
        _bump(counters["targets"], known)

    if getattr(args, "zfs", False):
        _bump(counters["options"], "zfs")
    variant = getattr(args, "variant", None)
    if isinstance(variant, str) and variant and variant != "base":
        name = variant if variant in KNOWN_VARIANTS else "other"
        _bump(counters["options"], f"variant:{name}")

    caller = _caller()
    _bump(counters["callers"], caller)
    if caller == "ci":
        _bump(counters["ci"], _ci_system(os.environ) or "other")

    _save_counters(counters)


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def _payload() -> dict[str, Any]:
    """Everything that leaves the machine.

    If you are adding a field here, it belongs on the list in this
    module's docstring first.
    """
    from . import __version__

    counters = _load_counters()
    return {
        "schema": SCHEMA_VERSION,
        "install_id": install_id(),
        "sent_at": _now_iso(),
        "ltvm_version": __version__,
        "host": _host_info(),
        "since": counters["since"],
        "targets": counters["targets"],
        "commands": counters["commands"],
        "options": counters["options"],
        "callers": counters["callers"],
        "ci": counters["ci"],
    }


def _post(payload: dict[str, Any]) -> bool:
    """POST the payload.  True if the server took it."""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"ltvm/{payload.get('ltvm_version', '?')}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as resp:
            return bool(200 <= resp.status < 300)
    except (urllib.error.URLError, OSError, ValueError) as e:
        log.debug("telemetry send failed: %s", e)
        return False


def send_now() -> bool:
    """Send one check-in and record the attempt.

    The stamp moves on *attempt*, not success.  Retrying a failed send
    is how a telemetry client turns into something that hammers a
    server through an outage; a missed week is just a missed week.
    """
    state = _load_state()
    ok = _post(_payload())
    state["last_send_iso"] = _now_iso()
    _save_state(state)
    if ok:
        # Only on success: a failed send keeps the counters, so the
        # next one carries two weeks rather than losing one.  `since`
        # says which, so the server is never guessing at the span.
        _save_counters(_empty_counters())
    return ok


# ---------------------------------------------------------------------------
# Notice
# ---------------------------------------------------------------------------


def _maybe_show_notice(cfg: dict[str, Any]) -> None:
    """Print the first-run notice, once.

    Printed regardless of whether anyone is watching: stderr survives
    redirection into a log, and a machine that only ever runs ltvm from
    CI has still been told.

    It does not gate the send.  This is opt-out: the first check-in
    goes out on the first run, alongside the notice.  Holding it back
    for a week would be the behaviour of an opt-in scheme, and would
    lose every install that gets used for a few days and dropped --
    which is exactly the population "how many people use this" is
    asking about.
    """
    if cfg.get("notice_shown"):
        return
    print(NOTICE, file=sys.stderr)
    _save_config({"notice_shown": True})


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def _spawn_detached_send() -> None:
    """Run the send in a detached child and return immediately.

    In-band would put a network round trip in front of the user's
    command.  update_check can afford that because it only ever runs
    with a human waiting; this runs on scripted invocations too, where
    even a couple of hundred milliseconds on every `ltvm list` is not
    ours to spend.

    `telemetry` is skipped by the hook in ltvm, so the child does not
    recurse into spawning another child.
    """
    script = Path(__file__).resolve().parent.parent / "ltvm"
    if not script.exists():
        return
    with contextlib.suppress(OSError, ValueError):
        subprocess.Popen(
            [sys.executable, str(script), "telemetry", "send", "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def maybe_send() -> None:
    """Top-level hook, called once per ltvm invocation."""
    if not is_enabled():
        return
    cfg = _load_config()
    state = _load_state()
    # A site ID was set by an admin who has read the notice, and its
    # users may each start from an empty home.
    if _site_install_id() is None:
        _maybe_show_notice(cfg)
    uid = install_id()
    if not _due_for_send(state, uid):
        return
    # Mark the attempt here rather than leaving it to the child.  The
    # child is what actually POSTs, and it records the attempt too --
    # but it takes a moment to start, and until it does the clock has
    # not moved.  A script running ltvm in a loop would spawn a sender
    # per invocation in that window.
    state["last_send_iso"] = _now_iso()
    _save_state(state)
    _spawn_detached_send()


def status() -> dict[str, Any]:
    """What `ltvm telemetry status` reports."""
    cfg = _load_config()
    state = _load_state()
    reason = None
    if _env_disabled():
        reason = "LTVM_TELEMETRY in the environment"
    elif _site_disabled():
        reason = f"{_site_config()} (site-wide)"
    elif not cfg.get("enabled", True):
        reason = str(_config_file())
    site_id = _site_install_id()
    return {
        "enabled": is_enabled(),
        "disabled_by": reason,
        "install_id": site_id or cfg.get("install_id"),
        "install_id_from": str(_site_config()) if site_id else None,
        "state_dir": str(_state_dir()),
        "last_send": state.get("last_send_iso"),
        "endpoint": ENDPOINT,
        "interval_days": SEND_INTERVAL.days,
    }


def user_enabled() -> bool:
    """The per-user setting alone, as config.json has it now."""
    return bool(_load_config()["enabled"])


def set_enabled(value: bool) -> None:
    # Someone turning it on explicitly has seen the notice by
    # definition; don't print it at them afterwards.
    _save_config({"enabled": value, "notice_shown": True})


def preview() -> dict[str, Any]:
    """The exact payload a send would post.

    The point of this being a command is that "look at what leaves
    your machine" is checkable rather than promised.
    """
    return _payload()
