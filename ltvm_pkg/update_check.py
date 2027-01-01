"""ltvm self-update check.

Compares the local ``ltvm_pkg.__version__`` (which embeds the short
git sha written to ``_build_info.py`` at install time) against the
tip of ``master`` on the upstream GitHub repo, and -- if the local
tree is behind -- tells the user.

The work is split three ways because each part has different rules:

  * **refresh** -- hit the network, cache the verdict.  Weekly.
  * **notify** -- tell somebody.  Interactive callers get the prompt;
    everyone else gets one line on stderr, at most daily while an
    update is pending.
  * **act** -- ``git pull`` + reinstall, in update().  Only ever from
    an interactive prompt in the installed copy, or an explicit ``sudo
    ltvm update``.

Splitting them is what makes the check useful to non-TTY callers --
scripts, CI, and agents driving ltvm through a subprocess.  Those
callers are a large share of real usage and previously saw nothing
at all, because one TTY gate suppressed the network check, the
notice and the action together.

**Acting without a TTY is forbidden, not merely skipped.** ``auto``
mode runs ``sudo ltvm install`` and then exits 0; with no TTY the
sudo either fails or blocks on a password, and a "successful" run
exits 0 *without having run the user's command* -- which a caller
reads as that command having succeeded.  Non-interactive auto mode
degrades to a notice.

Preferences live in ``~/.config/ltvm/config.json``::

    {"update_check": {"mode": "prompt" | "auto" | "never"}}

The cached verdict lives apart from them, in
``~/.local/state/ltvm/update_cache.json``::

    {
      "last_check_iso": "2026-04-16T16:00:00+00:00",
      "last_notice_iso": "2026-04-16T16:00:00+00:00",
      "pending_update": {"local": "abc1234", "remote": "def5678"},
      "told_local_changes": "def5678"
    }

Two files, because they have different writers.  The config records
what the human chose and is written only when they answer a prompt;
the cache is regenerable machine state written by any invocation.
Keeping the cache separate also means an agent's non-TTY run no
longer consumes the weekly check that the human's next interactive
run was going to prompt from -- the verdict persists, so both see it.
"""

from __future__ import annotations

import contextlib
import copy
import importlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


REPO_SLUG = "lustre-tools/lustre-test-vms"

# How often we ask GitHub anything.
CHECK_INTERVAL = timedelta(days=7)
# How often we mention a pending update to a non-interactive caller.
# Shorter than CHECK_INTERVAL on purpose: a weekly network check that
# also notified weekly would leave an available update unmentioned for
# six days out of seven.
NOTICE_INTERVAL = timedelta(hours=24)

_CONFIG_DIR = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ltvm"
)
_CONFIG_FILE = _CONFIG_DIR / "config.json"

_STATE_DIR = (
    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    / "ltvm"
)
_STATE_FILE = _STATE_DIR / "update_cache.json"


_DEFAULT_CONFIG: dict[str, Any] = {
    "update_check": {"mode": "prompt"},
}
_DEFAULT_STATE: dict[str, Any] = {
    "last_check_iso": None,
    "last_notice_iso": None,
    "pending_update": None,
    "told_local_changes": None,
}


# ---------------------------------------------------------------------------
# Config IO
# ---------------------------------------------------------------------------


def _default_config() -> dict[str, Any]:
    """A fresh deep copy of the default config."""
    return copy.deepcopy(_DEFAULT_CONFIG)


def _load_config() -> dict[str, Any]:
    if not _CONFIG_FILE.is_file():
        return _default_config()
    try:
        data = json.loads(_CONFIG_FILE.read_text())
    except (OSError, ValueError):
        log.warning(
            "ltvm config at %s is unreadable; using defaults", _CONFIG_FILE
        )
        return _default_config()
    # Merge defaults so a partial config still works.
    out = _default_config()
    uc = data.get("update_check") if isinstance(data, dict) else None
    if isinstance(uc, dict):
        out["update_check"].update(uc)
    return out


def _save_config(cfg: dict[str, Any]) -> None:
    """Merge *cfg* into config.json, keeping it owned by the human.

    telemetry keeps its own block, the opt-out included, in this file.
    One that cannot be read may have held an opt-out, so what replaces
    it does.

    maybe_check_for_updates() runs on invocations that need root
    (`sudo ltvm cluster create`).  On a distro that preserves HOME
    under sudo, the first such call wrote the user's config.json as
    root; every later unprivileged ltvm could still read it but not
    write it, and the resulting PermissionError was swallowed by
    ltvm's blanket `except Exception`.  The schedule stamp then never
    advanced, so the check was always due -- a git ls-remote on every
    single command, and an update prompt with it.  _save_state carries
    the same hazard and the same chown.
    """
    from .telemetry import (
        read_shared_config,
        shared_config_lock,
        write_shared_config,
    )

    with shared_config_lock(_CONFIG_FILE):
        data = read_shared_config(_CONFIG_FILE)
        if data is None:
            data = {"telemetry": {"enabled": False}}
        data.update(cfg)
        try:
            write_shared_config(_CONFIG_FILE, data)
        except (OSError, RuntimeError) as e:
            log.debug("cannot write %s: %s", _CONFIG_FILE, e)


# ---------------------------------------------------------------------------
# State IO (the cached verdict)
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_state() -> dict[str, Any]:
    """A fresh deep copy of the default state."""
    return copy.deepcopy(_DEFAULT_STATE)


def _load_state() -> dict[str, Any]:
    if not _STATE_FILE.is_file():
        return _default_state()
    try:
        data = json.loads(_STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return _default_state()
    if not isinstance(data, dict):
        return _default_state()
    out = _default_state()
    out.update(data)
    return out


def _save_state(state: dict[str, Any]) -> None:
    """Persist the cached verdict, atomically and without nagging.

    Written by every invocation, including the root ones (`sudo ltvm
    cluster create`), so it hits the same ownership trap documented on
    _save_config -- hence the chown.  tempfile + replace because two
    ltvm processes can be running at once and a half-written cache
    would be read back as corrupt.

    Every failure here is swallowed: a lost cache costs one extra
    network check, which is not worth failing a user's command over.
    """
    try:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(_STATE_DIR), prefix=".update_cache.")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(state, indent=2) + "\n")
            os.replace(tmp, _STATE_FILE)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError as e:
        log.debug("cannot write %s: %s", _STATE_FILE, e)
        return

    from .priv import chown_to_invoking_user

    chown_to_invoking_user(_STATE_DIR)
    chown_to_invoking_user(_STATE_FILE)


def _mark_noticed(state: dict[str, Any]) -> None:
    state["last_notice_iso"] = _now_iso()
    _save_state(state)


def _clear_pending(state: dict[str, Any]) -> None:
    state["pending_update"] = None
    _save_state(state)


# ---------------------------------------------------------------------------
# Schedule gate
# ---------------------------------------------------------------------------


def _is_interactive() -> bool:
    """Check for a terminal outside CI. The caller handles CLI flags."""
    return (
        os.environ.get("CI", "").lower() in ("", "0", "false")
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )


def is_disabled(no_update: bool) -> bool:
    return no_update or os.environ.get("LTVM_NO_UPDATE", "") not in ("", "0")


def _elapsed_since(stamp: Any, interval: timedelta) -> bool:
    """True if *stamp* is missing, unparseable, or older than *interval*."""
    if not isinstance(stamp, str) or not stamp:
        return True
    try:
        stamp_dt = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - stamp_dt >= interval


def _due_for_check(state: dict[str, Any]) -> bool:
    return _elapsed_since(state.get("last_check_iso"), CHECK_INTERVAL)


def _due_for_notice(state: dict[str, Any]) -> bool:
    return _elapsed_since(state.get("last_notice_iso"), NOTICE_INTERVAL)


# ---------------------------------------------------------------------------
# Remote comparison
# ---------------------------------------------------------------------------


def _local_hash() -> str | None:
    """Short sha of the local ltvm tree.

    Prefers the baked BUILD_HASH so we work even when the install
    isn't a git checkout.  Falls back to `git rev-parse` if the
    baked file is missing, or in a checkout that is not the installed
    one, where a pull is not followed by the install that bakes it.
    """
    repo = Path(__file__).resolve().parent.parent
    has_git = (repo / ".git").exists()
    if not (has_git and _is_second_copy()):
        with contextlib.suppress(ImportError):
            # By name: the module is generated and gitignored, and mypy in a
            # tree without it reports `from . import _build_info` as an error.
            _build_info = importlib.import_module("ltvm_pkg._build_info")
            h = getattr(_build_info, "BUILD_HASH", None)
            if isinstance(h, str) and h:
                return h
    if not has_git:
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        return r.stdout.strip() or None
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None


def _remote_hash() -> str | None:
    """Short sha of origin/master on the upstream repo.

    Uses `git ls-remote` so we don't require `gh` to be authenticated
    for a read that's already public.  Network failures are silent --
    the caller interprets ``None`` as "skip the check this time".
    """
    try:
        r = subprocess.run(
            [
                "git",
                "ls-remote",
                f"https://github.com/{REPO_SLUG}.git",
                "refs/heads/master",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None
    out = r.stdout.strip().split()
    if not out:
        return None
    return out[0][:7]


def _is_newer(local: str, remote: str) -> bool:
    """True if remote's sha is reachable but different from local.

    When we have the git tree we use `merge-base --is-ancestor` so a
    user sitting on a private branch AHEAD of master doesn't get a
    spurious "update available" prompt.  Without git, fall back to
    string equality (any mismatch implies newer).
    """
    if local == remote:
        return False
    repo = Path(__file__).resolve().parent.parent
    if not (repo / ".git").exists():
        return True  # can't check ancestry; assume remote is newer
    try:
        # If remote is an ancestor of local, we're ahead (or equal): no update.
        r = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "merge-base",
                "--is-ancestor",
                remote,
                local,
            ],
            capture_output=True,
            timeout=3,
        )
        if r.returncode == 0:
            return False
        # returncode == 1 means "not an ancestor" -> remote is newer
        # (or a divergent branch, which we conservatively treat as newer).
        return True
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return True


# ---------------------------------------------------------------------------
# Prompt + apply
# ---------------------------------------------------------------------------


_PROMPT = """
A newer ltvm is available (local={local}, remote={remote}).

  [y] yes, update now
  [a] auto-update from now on (still checks daily)
  [n] not right now
  [x] don't ask again (ltvm will stop checking for updates)

Your choice [y/a/N/x]: """


def run_install(
    repo: Path, *, stdout: Any = None, qemu_only: bool = False
) -> bool:
    """Run ``ltvm install`` from *repo* in a fresh process.  True on success.

    A new process, so the freshly pulled code does the installing.  The
    interpreter is pinned to the one running ltvm now (already known to
    meet the floor) instead of the script's shebang: on a host whose
    /usr/bin/env python3 is a sub-floor system Python (rocky9's 3.9),
    the install bombed at the floor check, leaving the tree pulled but
    _build_info.py and the wrappers never refreshed.

    macOS install runs as the invoking user (Homebrew refuses root) and
    sudos for the operations that need it, so under ``sudo ltvm update``
    it drops back to ``SUDO_UID``. Linux install runs as root except for
    QEMU-only installs at a private prefix.
    """
    import platform

    from .qemu_config import DEFAULT_QEMU_PREFIX, QEMU_PREFIX

    installer = repo / "ltvm"
    if not installer.exists():
        return False
    install_args = ["install", "--qemu"] if qemu_only else ["install"]
    cmd = [sys.executable, str(installer), *install_args]
    operation = " ".join(install_args)
    kwargs: dict[str, Any] = {}
    say = f"  Running {installer} {operation}..."
    if platform.system() == "Darwin":
        if os.geteuid() == 0:
            from .priv import invoking_user

            who = invoking_user()
            if who is None:
                print(
                    "  `ltvm install` must run as your own user on macOS; "
                    "run it without sudo.",
                    file=sys.stderr,
                )
                return False
            import functools
            import pwd

            from .rootless import become

            pw = pwd.getpwnam(who[0])
            env = dict(os.environ)
            env["HOME"] = pw.pw_dir
            env["USER"] = env["LOGNAME"] = pw.pw_name
            for var in ("SUDO_UID", "SUDO_GID", "SUDO_USER", "SUDO_COMMAND"):
                env.pop(var, None)
            # Not subprocess's extra_groups: it setgroups() the whole
            # list, and macOS refuses more than 16.
            kwargs = {"preexec_fn": functools.partial(become, pw), "env": env}
    elif os.geteuid() != 0 and (
        not qemu_only or QEMU_PREFIX == DEFAULT_QEMU_PREFIX
    ):
        say = f"  Running {installer} {operation} (will sudo)..."
        preserve = (
            ["--preserve-env=LTVM_QEMU_PREFIX"]
            if "LTVM_QEMU_PREFIX" in os.environ
            else []
        )
        cmd = ["sudo", *preserve, *cmd]
    print(say, file=stdout or sys.stdout)
    try:
        subprocess.run(cmd, check=True, stdout=stdout, **kwargs)
    except (subprocess.CalledProcessError, OSError):
        print(
            f"  `ltvm {operation}` failed"
            + ("." if qemu_only else "; update incomplete."),
            file=sys.stderr,
        )
        return False
    return True


class UpdateError(Exception):
    """Why the checkout was not updated, and what to do about it.

    *changed*: the pull may have replaced files all the same.
    """

    def __init__(
        self, problem: str, hint: str | None = None, *, changed: bool = False
    ) -> None:
        super().__init__(problem)
        self.hint = hint
        self.changed = changed


@dataclass(frozen=True)
class Update:
    """What update() did."""

    old: str
    new: str
    git: str
    """What git pull printed."""
    pulled: bool
    install: str
    """ran, failed, skipped or not needed"""


def _git(repo: Path, *args: str, hint: str | None = None) -> str:
    """What git prints, run as *repo*'s owner when this is root."""
    import ltvm_pkg.cli as cli

    try:
        return str(cli._git(repo, *args).stdout)
    except (subprocess.SubprocessError, OSError) as e:
        why = str(getattr(e, "stderr", None) or e).strip()
        raise UpdateError(f"git {args[0]} failed: {why}", hint) from None


def _check_is_git(repo: Path) -> None:
    if not (repo / ".git").exists():
        raise UpdateError(
            f"{repo} is not a git checkout -- cannot update",
            f"Reinstall ltvm by cloning https://github.com/{REPO_SLUG}",
        )


def commits_behind(repo: Path) -> int:
    """How many commits the upstream of *repo*'s branch has on it."""
    _check_is_git(repo)
    _git(repo, "fetch", "--quiet")
    count = _git(
        repo,
        "rev-list",
        "--count",
        "HEAD..@{u}",
        hint="Is the current branch tracking an upstream?",
    )
    return int(count.strip() or "0")


def local_changes(repo: Path) -> bool:
    """Whether files that git tracks were edited.  Others do not count:
    git pull refuses by itself to overwrite one."""
    return bool(
        _git(repo, "status", "--porcelain", "--untracked-files=no").strip()
    )


def head_version(repo: Path) -> tuple[str, str]:
    """(version, short hash) of *repo*'s HEAD."""
    from . import version_info

    short = _git(repo, "rev-parse", "--short", "HEAD").strip()
    desc = ""
    with contextlib.suppress(UpdateError):  # a clone without tags
        desc = _git(repo, *version_info.describe_args())
    return version_info.version_from(short, desc), short


def _pull(repo: Path) -> tuple[str, bool, str]:
    """(what git said, whether HEAD moved, the version now)."""
    before = _git(repo, "rev-parse", "HEAD")
    try:
        said = _git(
            repo,
            "pull",
            "--ff-only",
            hint=f"Resolve it with git in {repo}: ltvm only adds upstream's "
            "commits, and does not merge or overwrite your work.",
        ).strip()
        moved = _git(repo, "rev-parse", "HEAD") != before
        return said, moved, head_version(repo)[0]
    except UpdateError as e:
        now = None
        with contextlib.suppress(UpdateError):
            now = _git(repo, "rev-parse", "HEAD")
        if now == before:
            raise
        raise UpdateError(
            str(e), "Files have changed: run `ltvm update` again", changed=True
        ) from None


def update(
    repo: Path,
    *,
    force: bool = False,
    install: bool = True,
    use_json: bool = False,
) -> Update:
    """Pull *repo* and run `ltvm install` from it if that is needed.

    The one way ltvm updates itself: `ltvm update`, a yes at the prompt
    and auto mode all come here.  Raises UpdateError when *repo* is not
    updated: no git checkout, edited files without *force*, or a pull
    that is no fast-forward, so that no merge commit is made in it.

    The new version is baked after install, and not if that fails: with
    it there the next update finds nothing changed and does not install.
    """
    import ltvm_pkg.cli as cli

    from . import host_setup_version
    from .cli.setup import _bake_build_info

    _check_is_git(repo)
    old = cli._current_version()
    if not force and local_changes(repo):
        raise UpdateError(
            "working tree has local changes -- refusing to update",
            "Commit or stash your changes, or pass --force",
        )
    if not (repo / "ltvm_pkg" / "_build_info.py").exists():
        _bake_build_info(repo)
    said, pulled, new = _pull(repo)
    if not use_json:
        if old == new:
            print(f"Already up to date at {new}")
        else:
            print(f"Updated ltvm: {old} -> {new}")
        if said:
            print(said)

    def done(install: str) -> Update:
        if install != "failed":
            _bake_build_info(repo)
        return Update(old, new, said, pulled, install)

    # New code can bring new install steps, which only `ltvm install`
    # applies.  Also run it with nothing pulled when this host's setup is
    # behind the code, as after a plain `git pull`.  Never from a checkout
    # other than the installed one: the launcher would then run this one.
    if not install:
        return done("skipped")
    if _is_second_copy():
        sudo = "" if host_setup_version._is_macos() else "sudo "
        print(
            f"`ltvm install` not run: the installed ltvm is "
            f"{host_setup_version.installed_script()} (to install this one: "
            f"{sudo}{host_setup_version.this_script()} install)",
            file=sys.stderr,
        )
        return done("skipped")
    if old == new and not pulled and not host_setup_version.is_stale():
        return done("not needed")
    # Under --json, install's chatter goes to stderr.
    ok = run_install(repo, stdout=sys.stderr if use_json else None)
    return done("ran" if ok else "failed")


def _apply_update() -> bool | None:
    """Update the checkout this package was loaded from, for the prompt
    and auto mode.  Returns True on success, None when there was nothing
    to pull and so this process runs the current code.  False if it
    failed and nothing was pulled; otherwise a failure ends the process.
    """
    from .host_setup_version import install_command

    repo = Path(__file__).resolve().parent.parent
    print(f"  Updating {repo}...")
    try:
        done = update(repo)
    except UpdateError as e:
        print(f"  ltvm not updated: {e}", file=sys.stderr)
        if e.hint:
            print(f"  {e.hint}", file=sys.stderr)
        if e.changed:
            _exit_after_update(1)
        return False
    if done.install == "failed":
        print(f"  Run: {install_command()}", file=sys.stderr)
        if done.pulled:
            print("  Then run your command again.", file=sys.stderr)
            _exit_after_update(1)
        return False
    if done.pulled:
        print("  ltvm updated.  Re-run your command.")
        return True
    try:
        names = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", "@{u}").split()
    except UpdateError:
        names = []
    if len(names) == 2:
        print(f"  Nothing to pull: {names[0]} has all of {names[1]}.")
    else:
        print("  Nothing to pull.")
    return None


def _exit_after_update(rc: int = 0) -> None:
    """Stop once an update has changed files, instead of continuing.

    _apply_update() does `git pull --ff-only` + `ltvm install` and then
    returned, so main() went on to run the user's command with the
    already-imported *old* ltvm_pkg modules against the freshly-pulled
    tree.  Anything read from disk after the pull -- targets.yaml,
    SCHEMA_VERSION, host-config/ templates, kernel-build-inner*.sh --
    is then the new file interpreted by old code: a new targets.yaml
    key, for instance, fails validation against the old in-memory
    _KNOWN_TARGET_KEYS immediately after a "successful" update.  The
    message already says "Re-run your command"; make that true.
    """
    raise SystemExit(rc)


def _update_now(state: dict[str, Any]) -> None:
    """Update; return only if this process can go on with its command."""
    updated = _apply_update()
    if updated is False:
        return
    _clear_pending(state)
    if updated:
        _exit_after_update()


def _prompt_choice(local: str, remote: str) -> str:
    """Ask the user which of y/a/n/x they want; default is n."""
    try:
        ans = input(_PROMPT.format(local=local, remote=remote)).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return "n"
    if not ans:
        return "n"
    return ans[0]


# ---------------------------------------------------------------------------
# Refresh / notify
# ---------------------------------------------------------------------------


_NOTICE = "ltvm: update available ({local} -> {remote}).  {advice}"


def _is_second_copy() -> bool:
    """Whether the ltvm on PATH runs some other checkout that is there.

    `ltvm install` run from this one would point it here.
    """
    from . import host_setup_version as hsv

    installed = hsv.installed_script()
    if installed is None or installed == hsv.this_script():
        return False
    try:
        installed.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass  # there, in a directory this user cannot search
    return True


def _pull_advice() -> str:
    """How to update a checkout that is not the installed one."""
    repo = Path(__file__).resolve().parent.parent
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "symbolic-ref", "--short", "-q", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        branch = r.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        branch = ""
    if branch == "master":
        return f"Run: git -C {repo} pull --ff-only"
    return f"{repo} is not on master."


def _refresh_cache(state: dict[str, Any]) -> None:
    """Ask GitHub, and cache the verdict in *state*.

    A network or git failure leaves any previous verdict alone rather
    than clearing it -- an offline week should not make a known-pending
    update disappear.  last_check_iso is bumped either way so a host
    that cannot reach GitHub does not retry on every invocation.
    """
    local = _local_hash()
    remote = _remote_hash()
    state["last_check_iso"] = _now_iso()
    if local is not None and remote is not None:
        state["pending_update"] = (
            {"local": local, "remote": remote}
            if _is_newer(local, remote)
            else None
        )
    _save_state(state)


def _pending_if_current(state: dict[str, Any]) -> dict[str, Any] | None:
    """The cached verdict, or None if the local tree has moved since.

    Someone who has just run `sudo ltvm update` should not be told
    about the update they already applied for the rest of the week.
    _local_hash() prefers the baked BUILD_HASH, so this costs a dict
    lookup rather than a subprocess.
    """
    pending = state.get("pending_update")
    if not isinstance(pending, dict):
        return None
    if _local_hash() != pending.get("local"):
        # A second copy may be looking at the installed one's verdict.
        if not _is_second_copy():
            _clear_pending(state)
        return None
    return pending


def _emit_notice(state: dict[str, Any], pending: dict[str, Any]) -> None:
    """Tell a non-interactive caller, on stderr.

    stderr rather than stdout because stdout is the data channel --
    `ltvm list --json` is parsed by callers and must stay clean.  We
    emit under --json for that reason: the JSON itself is untouched,
    and --json is exactly what a scripted or agent caller reaches for,
    so suppressing there would hide the notice from the audience that
    most needs it.
    """
    from . import host_setup_version as hsv

    if _is_second_copy():
        # `ltvm update` would update the installed copy, not this one.
        advice = _pull_advice()
    else:
        # In full: sudo's own path may lack /usr/local/bin.
        script = hsv.LAUNCHER if hsv.is_installed_copy() else hsv.this_script()
        advice = f"Run: sudo {script} update"
    print(
        _NOTICE.format(
            local=pending.get("local", "?"),
            remote=pending.get("remote", "?"),
            advice=advice,
        ),
        file=sys.stderr,
    )
    _mark_noticed(state)


def _say_local_changes(
    state: dict[str, Any], local: str, remote: str, repo: Path
) -> None:
    """Why there is no prompt and no automatic update: once for each new
    version, and not at every command."""
    if state.get("told_local_changes") == remote:
        return
    advice = (
        f"Not installed, because {repo} has local changes: commit or stash "
        f"them first."
    )
    print(
        _NOTICE.format(local=local, remote=remote, advice=advice),
        file=sys.stderr,
    )
    state["told_local_changes"] = remote
    _mark_noticed(state)


def _handle_interactive(
    cfg: dict[str, Any],
    state: dict[str, Any],
    mode: str,
    pending: dict[str, Any],
) -> None:
    """Prompt (or auto-apply) for a caller that has a human attached,
    unless the checkout has edits that update() would refuse."""
    local = pending.get("local", "?")
    remote = pending.get("remote", "?")

    repo = Path(__file__).resolve().parent.parent
    with contextlib.suppress(UpdateError):  # update() will say it
        if local_changes(repo):
            _say_local_changes(state, local, remote, repo)
            return

    if mode == "auto":
        _mark_noticed(state)
        print(f"ltvm: auto-updating ({local} -> {remote})...", file=sys.stderr)
        _update_now(state)
        return

    choice = _prompt_choice(local, remote)
    _mark_noticed(state)  # always: we DID tell them, regardless of answer
    if choice == "y":
        _update_now(state)
    elif choice == "a":
        cfg["update_check"]["mode"] = "auto"
        _save_config(cfg)
        _update_now(state)
    elif choice == "x":
        cfg["update_check"]["mode"] = "never"
        _save_config(cfg)
        print(
            "  ltvm will not check for updates again.  "
            'Re-enable by setting the update_check mode to "prompt" in '
            f"{_CONFIG_FILE}",
            file=sys.stderr,
        )
    # choice == "n" (or unrecognized): nothing further.


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def maybe_check_for_updates(
    *, force: bool = False, use_json: bool = False
) -> None:
    """Top-level hook called once per ltvm invocation.

    ``force=True`` bypasses both schedules (used when a caller has
    already seen a schema mismatch and wants the user told now).
    ``use_json=True`` suppresses the interactive prompt -- JSON
    callers are scripts, and we never block a script on a prompt --
    but they still get the stderr notice.
    """
    cfg = _load_config()
    mode = cfg["update_check"].get("mode", "prompt")
    # "never" means never: not even a schema-mismatch force bypasses
    # the user's explicit opt-out.  The raw fetch error still surfaces.
    if mode == "never":
        return

    state = _load_state()
    if force or _due_for_check(state):
        _refresh_cache(state)

    pending = _pending_if_current(state)
    if pending is None:
        return

    if _is_interactive() and not use_json and not _is_second_copy():
        _handle_interactive(cfg, state, mode, pending)
    elif force or _due_for_notice(state):
        # No human on the far end, or not the installed copy: say it
        # once and act on nothing.
        _emit_notice(state, pending)
