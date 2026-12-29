"""Host-setup and self-update subcommands, plus the create / destroy
/ doctor thin wrappers (root-gated VM lifecycle entry points).

``cmd_setup`` wraps ``host_setup.run_setup`` / ``host_setup.verify``.
``cmd_update`` pulls the ltvm repo with --ff-only, refreshes
``_build_info.py`` so the next invocation reports the new git hash
without a reload, and reruns ``ltvm install`` for any new host steps.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from ltvm_pkg import host_setup
from ltvm_pkg.cli.shared_args import (
    _TARGET_FLAG_DEST,
    ParentParsers,
    Subparsers,
    _add_disk_option_args,
    _add_eth0_speed_arg,
    _add_ignored_confirm_flags,
    _add_numa_dist_args,
    _wait_seconds,
)
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _claim_error,
    _error,
    _output,
    _root_nic,
    _vm_privileges,
    _vms_root_nic,
)
from ltvm_pkg.completion import (
    complete_targets,
    complete_variants,
    complete_vms,
)
from ltvm_pkg.nic_spec import DEFAULT_SPEED
from ltvm_pkg.vm_state import DEFAULT_TARGET

log = logging.getLogger("ltvm.setup")


def _require_root(*a: Any, **kw: Any) -> int | None:
    """Thunk to ltvm_pkg.cli._require_root so tests patching it at the
    package level still gate create/destroy/doctor/update."""
    import ltvm_pkg.cli as _cli

    return _cli._require_root(*a, **kw)


def _vm_call(*a: Any, **kw: Any) -> int:
    """Thunk to ltvm_pkg.cli._vm_call (from cli.vm).

    Tests don't currently patch _vm_call itself, but going through the
    package attribute keeps the dispatch consistent with every other
    vm-dispatching command.
    """
    import ltvm_pkg.cli as _cli

    return _cli._vm_call(*a, **kw)


# ------------------------------------------------------------------
# VM lifecycle: create / destroy / doctor.
#
# These run as the invoking user; the per-operation sudo elevation
# happens inside vm_commands / vm_net / qemu_run via priv.sudo_run.
# ``sudo_prime`` here gives the user a single password prompt at the
# top instead of a scatter of mid-flow prompts.  JSON mode skips
# priming so an interactive password prompt can't clobber the
# structured output stream (sudo_run will still elevate ad-hoc).
# ------------------------------------------------------------------


def cmd_create(args: argparse.Namespace) -> int:
    use_json = args.json
    # A dry run only reads, so priming sudo would prompt for a password
    # that nothing is going to spend -- the one thing guaranteed to stop
    # people using --dry-run.
    if not getattr(args, "dry_run", False):
        nics = getattr(args, "nic", None) or []
        from ltvm_pkg import rootless

        err = _vm_privileges(
            "ltvm create needs root for bridge/tap/qemu-img writes",
            use_json,
            root_nic=_root_nic(nics),
            drop=rootless.drop_to_sudo_user,
        )
        if err is not None:
            return err
    from ltvm_pkg import interrupts
    from ltvm_pkg.vm_commands import cmd_create as _create

    with interrupts.handled():
        return _vm_call(_create, args, use_json)


def cmd_destroy(args: argparse.Namespace) -> int:
    use_json = args.json
    err = _claim_error(list(args.names), "destroy", use_json)
    if err is not None:
        return err
    err = _vm_privileges(
        "ltvm destroy needs root for tap teardown and VM_DIR cleanup",
        use_json,
        root_nic=_vms_root_nic(list(args.names)),
    )
    if err is not None:
        return err
    from ltvm_pkg.vm_commands import cmd_destroy as _destroy

    return _vm_call(_destroy, args, use_json)


def cmd_doctor(args: argparse.Namespace) -> int:
    use_json = args.json
    # Every check is a read.  Only a repair can need root, and a user
    # without sudo still gets the report.
    if args.fix and not use_json:
        from ltvm_pkg.priv import SudoUnavailable, sudo_prime

        try:
            sudo_prime("ltvm doctor --fix needs root for some repairs")
        except SudoUnavailable as e:
            log.warning("%s -- repairs that need root will fail", e)
    from ltvm_pkg.vm_commands import cmd_doctor as _doctor

    rc = _vm_call(_doctor, args, use_json)
    qemu_rc = _offer_linux_qemu_update(args)
    return rc or qemu_rc


def _offer_linux_qemu_update(args: argparse.Namespace) -> int:
    version = host_setup.linux_qemu_update()
    if version is None:
        return EXIT_OK

    from ltvm_pkg import update_check

    recommended = host_setup.QEMU_VERSION
    out = sys.stderr if args.json else sys.stdout
    print(
        f"QEMU {version} is out of date. ltvm packages QEMU {recommended} "
        "with newer q35 and virt machine types.",
        file=out,
    )
    sudo = (
        "sudo "
        if os.geteuid() != 0
        and host_setup.QEMU_PREFIX == host_setup.DEFAULT_QEMU_PREFIX
        else ""
    )
    advice = f"Run: {sudo}ltvm install --qemu"
    mode = update_check._load_config()["update_check"]["mode"]
    if (
        args.json
        or args.fix
        or update_check.is_disabled(getattr(args, "no_update", False))
        or mode == "never"
        or not update_check._is_interactive()
    ):
        print(advice, file=out)
        return EXIT_OK

    if mode != "auto":
        try:
            answer = input(f"Update QEMU to {recommended} now? [Y/n] ")
        except (EOFError, KeyboardInterrupt):
            print()
            answer = "n"
        if answer.strip().lower() not in ("", "y", "yes"):
            print(advice, file=out)
            return EXIT_OK

    if update_check.run_install(_ltvm_repo_root(), qemu_only=True):
        print(f"Updated to QEMU {recommended} for future VM starts.")
        return EXIT_OK
    print(advice, file=out)
    return EXIT_ERROR


# ------------------------------------------------------------------
# Subcommand: setup
# ------------------------------------------------------------------


def cmd_setup(args: argparse.Namespace) -> int:
    """Run host setup (QEMU, network, scripts, SSH)."""
    use_json = args.json

    # Collect requested steps
    explicit = []
    if args.qemu:
        explicit.append("qemu")
    if args.network:
        explicit.append("network")
    if args.install:
        explicit.append("install")
    if args.ssh:
        explicit.append("ssh")
    allow_nics = getattr(args, "allow_nic", None) or []
    nic_ports = getattr(args, "nic_ports", None)
    if nic_ports is not None and not 1 <= nic_ports <= 256:
        return _error("--nic-ports must be from 1 to 256", use_json)
    if (allow_nics or nic_ports) and not explicit:
        explicit.append("nics")
    steps = explicit or None  # None = all

    if args.verify:
        try:
            # verify reports on what is configured, so with no flag it
            # asks about the range the install actually chose.  macOS
            # has no bridge subnet, and no `ip` to look one up with.
            subnet = (
                host_setup.DEFAULT_SUBNET
                if host_setup.is_macos()
                else host_setup.choose_subnet(args.subnet)
            )
            results = host_setup.verify(subnet=subnet)
        except Exception as e:
            return _error(str(e), use_json)
        if use_json:
            print(json.dumps(results, indent=2))
        else:
            host_setup.print_verify(results)
        return EXIT_OK if results["all_ok"] else EXIT_ERROR

    try:
        host_setup.run_setup(
            steps=steps,
            subnet=args.subnet,
            force=getattr(args, "force", False),
            allow_nics=allow_nics,
            nic_ports=nic_ports,
        )
    except (RuntimeError, ValueError) as e:
        return _error(str(e), use_json)
    except Exception as e:
        return _error(f"Setup failed: {e}", use_json)

    # Agent skills are a convenience, not part of the host setup: a
    # failure here must not fail an install that otherwise worked.
    if steps is None or "install" in active_steps(steps):
        try:
            _link_skills(use_json)
        except Exception as e:  # noqa: BLE001
            log.warning("skills not linked: %s", e)

    return EXIT_OK


def active_steps(steps: list[str] | None) -> list[str]:
    """The steps a setup run covers; None means all of them."""
    return steps if steps is not None else ["qemu", "network", "install", "ssh"]


def _link_skills(use_json: bool) -> None:
    from ltvm_pkg import skills

    result = skills.install_skills(_ltvm_repo_root())
    if use_json:
        return
    for line in skills.describe(result):
        print(line)


# ------------------------------------------------------------------
# Subcommand: uninstall
# ------------------------------------------------------------------


def _ask(question: str) -> bool:
    """A yes/no question whose answer, unless yes, is no."""
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Undo `ltvm install`, asking about what holds the user's data."""
    import sys

    from ltvm_pkg import host_uninstall, priv

    use_json = args.json
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user and sudo_user != "root":
        return _error(
            "Do not run `ltvm uninstall` under sudo: the podman store, "
            "skills, artifacts and crash dumps it removes are yours, not "
            "root's.  Run it as yourself; it asks for sudo only for the "
            "steps that need it.",
            use_json,
        )

    choices = host_uninstall.Choices(
        artifacts=args.artifacts,
        crashes=args.crashes,
        podman_machine=args.podman_machine,
        podman_images=args.podman_images,
    )
    try:
        survey = host_uninstall.survey()
    except Exception as e:  # noqa: BLE001
        return _error(f"uninstall: {e}", use_json)
    try:
        host_uninstall.check(survey)
    except host_uninstall.Refused as e:
        return _error(
            str(e),
            use_json,
            hint="Release them (ltvm release <vm>) or wait for that session.",
        )

    if args.yes:
        # What a real --yes run does, so that --dry-run shows it too.
        for attr in ("artifacts", "crashes", "podman_machine", "podman_images"):
            if getattr(choices, attr) is None:
                setattr(choices, attr, False)

    if args.dry_run:
        if use_json:
            _output(
                {
                    "dry_run": True,
                    "plan": host_uninstall.describe(survey, choices),
                    "left_in_place": host_uninstall.left_in_place(
                        survey, choices
                    ),
                },
                True,
            )
        else:
            print("\n".join(host_uninstall.describe(survey, choices)))
        return EXIT_OK

    if not args.yes:
        if use_json or not sys.stdin.isatty():
            return _error(
                "ltvm uninstall asks before it removes anything",
                use_json,
                hint="Pass --yes, with --delete-*/--keep-* for anything "
                "that should not be kept.",
            )
        print("\n".join(host_uninstall.describe(survey, choices)))
        print()
        for attr, question in host_uninstall.questions(survey):
            if host_uninstall.goes_with_machine(attr, survey, choices):
                continue
            if getattr(choices, attr) is None:
                setattr(choices, attr, _ask(question))
        if not _ask(host_uninstall.confirmation(survey, choices)):
            print("Nothing removed.")
            return EXIT_OK
    for attr in ("artifacts", "crashes", "podman_machine", "podman_images"):
        if getattr(choices, attr) is None:
            setattr(choices, attr, False)

    if not use_json:
        try:
            priv.sudo_prime("Uninstalling ltvm needs root for its system files")
        except priv.SudoUnavailable as e:
            return _error(str(e), use_json)

    report = host_uninstall.run(survey, choices, use_json)
    left = host_uninstall.left_in_place(survey, choices)
    failed = [
        r
        for r in report
        if r.status in (host_uninstall.FAILED, host_uninstall.SKIPPED)
    ]
    if use_json:
        _output(
            {
                "ok": not failed,
                "steps": [r.as_dict() for r in report],
                "left_in_place": left,
            },
            True,
        )
    else:
        for r in report:
            if r.status == host_uninstall.KEPT:
                print(f"Kept {r.name}: {r.detail}")
            elif r.status == host_uninstall.FAILED:
                print(f"FAILED {r.name}: {r.detail}")
            elif r.status == host_uninstall.SKIPPED:
                print(f"Skipped {r.name}: {r.detail}")
        print("Left in place:")
        for line in left:
            print(f"  {line}")
        print(
            "ltvm uninstalled."
            if not failed
            else "ltvm uninstall finished with failures (above); run it again "
            "after fixing them."
        )
    return EXIT_ERROR if failed else EXIT_OK


# ------------------------------------------------------------------
# Subcommand: skills
# ------------------------------------------------------------------


def cmd_skills(args: argparse.Namespace) -> int:
    """Link (or unlink) this checkout's agent skills."""
    from ltvm_pkg import skills

    use_json = args.json
    try:
        if getattr(args, "uninstall", False):
            result = skills.uninstall_skills(_ltvm_repo_root())
        else:
            result = skills.install_skills(_ltvm_repo_root())
    except Exception as e:  # noqa: BLE001
        return _error(f"Skills: {e}", use_json)

    if use_json:
        _output(result, True)
        return EXIT_OK
    lines = skills.describe(result)
    _output(lines or ["Nothing to do."], False)
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: update
# ------------------------------------------------------------------


def _ltvm_repo_root() -> Path:
    """Return the on-disk repo root for this ltvm checkout.

    `ltvm install` symlinks the entry-point script into ``/usr/local/bin``
    and then resolves that symlink at startup, so when the user runs
    ``ltvm update`` from an installed copy we still load ``ltvm_pkg``
    from the real checkout.

    We read ``__file__`` off ``ltvm_pkg.cli`` (not this submodule)
    because a test flips ``ltvm_pkg.cli.__file__`` via ``patch.object``
    to simulate a symlinked install.  The cli module used to be
    ``ltvm_pkg/cli.py`` and now lives at ``ltvm_pkg/cli/__init__.py``,
    so the on-disk depth varies.  Walk up from the resolved path
    until we find the ``ltvm_pkg`` package dir and return its parent.
    """
    import ltvm_pkg.cli as _cli

    resolved = Path(_cli.__file__).resolve()
    for parent in resolved.parents:
        if parent.name == "ltvm_pkg":
            return parent.parent
    raise RuntimeError(
        f"cannot locate ltvm_pkg package directory above {resolved}"
    )


def _repo_owner(repo: Path) -> tuple[int, int, str] | None:
    """(uid, gid, home) of the human who owns ``repo``, or None for us.

    ``ltvm update`` is root-gated, but a ``git pull`` run as root
    rewrites every changed file as root in a checkout that belongs to a
    human -- who then cannot edit the tree, and whose next `git pull`
    fails on the root-owned objects.  Returns None when we are not root
    or the checkout really is root's, in which case git runs as us.
    """
    if os.geteuid() != 0:
        return None
    try:
        st = (repo / ".git").stat()
    except OSError:
        return None
    if st.st_uid == 0:
        return None
    import pwd

    try:
        pw = pwd.getpwuid(st.st_uid)
    except KeyError:
        return None
    # Their own group: .git's can be root's.
    return st.st_uid, pw.pw_gid, pw.pw_dir


def _git(
    repo: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess:
    """Run a git command against ``repo`` and return the CompletedProcess."""
    kwargs: dict[str, Any] = {}
    owner = _repo_owner(repo)
    if owner is not None:
        uid, gid, home = owner
        env = dict(os.environ)
        env["HOME"] = home
        kwargs = {
            "user": uid,
            "group": gid,
            "extra_groups": [],
            "env": env,
        }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=60,
        **kwargs,
    )


def _current_version(refresh: bool = False) -> str:
    """Return the version string, recomputing fresh from disk.

    ``ltvm_pkg.__version__`` is captured at import time, so after a
    successful update we recompute via ``_compute_version`` to pick up
    the new git hash.  Pass ``refresh=True`` once the update has
    rewritten ``_build_info.py``: ltvm_pkg imported that module at
    startup, so without dropping the cached copy the "new" version is
    the old one and `ltvm update` reports "Already up to date" after a
    real fast-forward.
    """
    from ltvm_pkg import _compute_version

    return _compute_version(refresh=refresh)


def _bake_build_info(repo: Path) -> None:
    """Write *repo*'s HEAD into _build_info.py after a pull or install.

    The new version then takes effect immediately, even if the
    post-commit hook isn't installed.
    """
    import ltvm_pkg.cli as _cli

    try:
        from ltvm_pkg import version_info

        new_hash = _cli._git(
            repo, "rev-parse", "--short", "HEAD"
        ).stdout.strip()
        if new_hash:
            desc = _cli._git(
                repo, *version_info.describe_args(), check=False
            ).stdout
            build_info = repo / "ltvm_pkg" / "_build_info.py"
            build_info.write_text(
                version_info.build_info_text(
                    "ltvm install or update",
                    new_hash,
                    version_info.version_from(new_hash, desc or ""),
                )
            )
            owner = _repo_owner(repo)
            if owner is not None:
                os.chown(build_info, owner[0], owner[1])
    except (subprocess.SubprocessError, OSError):
        # Non-fatal: version reporting will fall back to the runtime
        # git rev-parse path.
        pass


def cmd_update(args: argparse.Namespace) -> int:
    """Pull the latest ltvm from the upstream git remote.

    Refuses to act on a dirty working tree unless --force is given.
    Uses --ff-only so we never silently create a merge commit on the
    user's checkout.  Reports the old and new version on success.
    """
    import ltvm_pkg.cli as _cli

    use_json = args.json
    # git pull writes into the checkout (.git/FETCH_HEAD, refs, ...).
    # In shared-install deployments the ltvm repo is owned by one user
    # (e.g. admin) and everyone else runs ltvm through PATH, so letting
    # the unprivileged caller hit this leaks a git permission error
    # mid-command.  Require root up front so sudo is the obvious fix.
    err = _require_root(use_json)
    if err is not None:
        return err
    repo = _cli._ltvm_repo_root()

    if not (repo / ".git").exists():
        return _error(
            f"{repo} is not a git checkout -- cannot update",
            use_json,
            hint="Reinstall ltvm by cloning "
            "https://github.com/lustre-tools/lustre-test-vms",
        )

    old_version = _cli._current_version()

    # --check: just report whether an update is available
    if getattr(args, "check", False):
        try:
            _cli._git(repo, "fetch", "--quiet")
        except subprocess.CalledProcessError as e:
            return _error(
                f"git fetch failed: {e.stderr.strip() or e}", use_json
            )
        try:
            behind = _cli._git(
                repo, "rev-list", "--count", "HEAD..@{u}"
            ).stdout.strip()
        except subprocess.CalledProcessError as e:
            return _error(
                f"git rev-list failed: {e.stderr.strip() or e}",
                use_json,
                hint="Is the current branch tracking an upstream?",
            )
        n = int(behind or "0")
        result = {
            "version": old_version,
            "behind": n,
            "update_available": n > 0,
        }
        _output(result, use_json)
        return EXIT_OK

    # Refuse on dirty working tree unless forced
    if not getattr(args, "force", False):
        status = _cli._git(repo, "status", "--porcelain").stdout
        if status.strip():
            return _error(
                "working tree has local changes -- refusing to update",
                use_json,
                hint="Commit or stash your changes, or pass --force",
            )

    try:
        _cli._git(repo, "fetch", "--quiet")
    except subprocess.CalledProcessError as e:
        return _error(f"git fetch failed: {e.stderr.strip() or e}", use_json)

    # The version to go back to when install fails.
    build_info = repo / "ltvm_pkg" / "_build_info.py"
    if not build_info.exists():
        _bake_build_info(repo)
    baked = build_info.read_text() if build_info.exists() else None

    try:
        pull = _cli._git(repo, "pull", "--ff-only")
    except subprocess.CalledProcessError as e:
        return _error(
            f"git pull --ff-only failed: {e.stderr.strip() or e}",
            use_json,
            hint="The local branch has diverged from upstream. "
            "Resolve manually with git.",
        )

    _bake_build_info(repo)
    new_version = _cli._current_version(refresh=True)

    result = {
        "old_version": old_version,
        "new_version": new_version,
        "changed": old_version != new_version,
        "git": pull.stdout.strip(),
    }
    if not use_json:
        if old_version == new_version:
            print(f"Already up to date at {new_version}")
        else:
            print(f"Updated ltvm: {old_version} -> {new_version}")
        if pull.stdout.strip():
            print(pull.stdout.strip())

    # New code can bring new install steps, which only `ltvm install`
    # applies; the automatic update path has always run it.  Also run
    # it with nothing pulled when this host's setup is behind the code,
    # as after a plain `git pull`.  Never from a checkout other than the
    # installed one: the launcher would then run this one.
    from ltvm_pkg import host_setup_version, update_check

    if getattr(args, "no_install", False):
        result["install"] = "skipped"
    elif update_check._is_second_copy():
        result["install"] = "skipped"
        sudo = "" if host_setup_version._is_macos() else "sudo "
        print(
            f"`ltvm install` not run: the installed ltvm is "
            f"{host_setup_version.installed_script()} (to install this one: "
            f"{sudo}{host_setup_version.this_script()} install)",
            file=sys.stderr,
        )
    elif result["changed"] or host_setup_version.is_stale():
        ok = False
        try:
            # Under --json, install's chatter goes to stderr.
            ok = update_check.run_install(
                repo, stdout=sys.stderr if use_json else None
            )
        finally:
            # With the new version baked, the next update would find
            # nothing changed and not run install again.
            if not ok and baked is not None:
                build_info.write_text(baked)
        result["install"] = "ran" if ok else "failed"
    else:
        result["install"] = "not needed"
    if use_json:
        print(json.dumps(result, indent=2))
    if result["install"] == "failed":
        if not use_json:
            print(
                f"ltvm was updated but `ltvm install` failed. "
                f"Run: {host_setup_version.install_command()}",
                file=sys.stderr,
            )
        return EXIT_ERROR
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: completion
# ------------------------------------------------------------------


def cmd_completion(args: argparse.Namespace) -> int:
    """Print -- or install -- the shell code that enables tab completion.

    `ltvm install` already installs for every shell on the host, so this
    exists for the cases that does not cover: a host installed before
    zsh/fish support, a shell whose completion dir appeared later, and
    anyone who wants it in their own dotfiles rather than system-wide.
    """
    from ltvm_pkg import shell_completion

    use_json = args.json
    shell = args.shell or shell_completion.detect_shell()

    if getattr(args, "uninstall", False):
        shells = (shell,) if args.shell else None
        results = shell_completion.uninstall(shells)
        return _report_completion(results, use_json, "Nothing to remove.")

    if getattr(args, "install", False):
        # An explicit --shell narrows the install to that one shell;
        # without it we cover whatever the host has.
        shells = (shell,) if args.shell else None
        results = shell_completion.install(
            shells, all_shells=getattr(args, "all_shells", False)
        )
        rc = _report_completion(results, use_json, "Nothing to install.")
        if rc == EXIT_OK and not use_json:
            _output(["", "Open a new shell to pick it up."], False)
        return rc

    try:
        code = shell_completion.shellcode(shell)
    except (ImportError, ValueError) as e:
        return _error(f"Completion: {e}", use_json)
    if use_json:
        _output({"shell": shell, "shellcode": code}, True)
        return EXIT_OK
    # Straight to stdout with no trailing commentary, so that
    # `eval "$(ltvm completion)"` and a redirect into a completion
    # directory both work.  Guidance goes to the log (stderr).
    print(code, end="" if code.endswith("\n") else "\n")
    log.info("%s", _completion_hint(shell))
    return EXIT_OK


def _completion_hint(shell: str) -> str:
    """How to actually use the code we just printed, per shell."""
    if shell == "fish":
        return (
            "save to ~/.config/fish/completions/ltvm.fish, "
            "or run `ltvm completion --install` as root"
        )
    if shell == "zsh":
        return (
            "save as _ltvm in a directory on your fpath (after compinit), "
            "or run `ltvm completion --install` as root"
        )
    return (
        'add `eval "$(ltvm completion)"` to ~/.bashrc, '
        "or run `ltvm completion --install` as root"
    )


def _report_completion(
    results: list[Any], use_json: bool, empty_msg: str
) -> int:
    """Render install/uninstall results; non-zero if anything failed."""
    if use_json:
        _output(
            [
                {
                    "shell": r.shell,
                    "path": str(r.path),
                    "status": r.status,
                    "detail": r.detail,
                }
                for r in results
            ],
            True,
        )
    else:
        lines = [
            f"{r.shell}: {r.status} {r.path}"
            + (f" ({r.detail})" if r.detail else "")
            for r in results
        ]
        _output(lines or [empty_msg], False)
    if any(r.status == "failed" for r in results):
        return EXIT_ERROR
    return EXIT_OK


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_install_parsers(
    sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm install``, ``uninstall``, ``update`` and ``skills``."""
    # -- install (host setup) --
    sp = sub.add_parser(
        "install",
        parents=[common],
        help="Install ltvm: QEMU, network, scripts, SSH, ltvm to PATH",
    )
    sp.add_argument("--qemu", action="store_true", help="Install QEMU only")
    sp.add_argument(
        "--network", action="store_true", help="Configure bridge + dnsmasq only"
    )
    sp.add_argument(
        "--install",
        action="store_true",
        help="Install scripts and VM directories only",
    )
    sp.add_argument(
        "--ssh", action="store_true", help="Configure host SSH only"
    )
    sp.add_argument(
        "--verify",
        action="store_true",
        help="Check existing setup (no changes)",
    )
    sp.add_argument(
        "--force",
        action="store_true",
        help="Force rebuild of installed components",
    )
    sp.add_argument(
        "--subnet",
        default=None,
        help="Bridge subnet (default: 192.168.100, or the next free "
        "192.168.x when something else already uses it)",
    )
    sp.add_argument(
        "--allow-nic",
        action="append",
        default=None,
        metavar="SPEC",
        help="Let VMs use a device of this host with no root: "
        "tcp:lan=IFACE (a host interface or bridge) or passthrough:BDF (a "
        "PCI device, bound to vfio-pci). Kept across reboots; repeat for "
        "more. Alone, it is the only step done",
    )
    sp.add_argument(
        "--nic-ports",
        type=int,
        default=None,
        metavar="N",
        help="How many VMs can use each --allow-nic interface at once "
        "(default: 8; a bridge has no limit)",
    )
    sp.set_defaults(func=cmd_setup)

    # -- uninstall (undo install) --
    sp = sub.add_parser(
        "uninstall",
        parents=[common],
        help="Remove what `ltvm install` set up on this host (asks first)",
    )
    for dest, flag, what in (
        ("artifacts", "artifacts", "the built and fetched artifacts"),
        ("crashes", "crashes", "the crash dumps in ~/ltvm-crashes"),
        ("podman_machine", "podman-machine", "the podman machine (macOS)"),
        ("podman_images", "podman-images", "ltvm's podman images and volumes"),
    ):
        g = sp.add_mutually_exclusive_group()
        g.add_argument(
            f"--delete-{flag}",
            dest=dest,
            action="store_const",
            const=True,
            help=f"Delete {what} without asking",
        )
        g.add_argument(
            f"--keep-{flag}",
            dest=dest,
            action="store_const",
            const=False,
            help=f"Keep {what} without asking",
        )
    sp.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Ask nothing: keep whatever no --delete-* names",
    )
    sp.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be removed; change nothing",
    )
    sp.set_defaults(func=cmd_uninstall)

    # -- update --
    sp = sub.add_parser(
        "update",
        parents=[common],
        help="Pull the latest ltvm from GitHub (git fast-forward) and rerun "
        "`ltvm install`",
    )
    sp.add_argument(
        "--check",
        action="store_true",
        help="Check whether an update is available without pulling",
    )
    sp.add_argument(
        "--force",
        action="store_true",
        help="Update even if the working tree has local changes",
    )
    sp.add_argument(
        "--no-install",
        action="store_true",
        help="Do not rerun `ltvm install` after pulling",
    )
    sp.set_defaults(func=cmd_update)

    # -- skills (agent skills for this checkout) --
    sp = sub.add_parser(
        "skills",
        parents=[common],
        help="Link this checkout's agent skills into ~/.claude/skills "
        "(and ~/.codex/skills if Codex is installed)",
    )
    sp.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the links this checkout installed",
    )
    sp.set_defaults(func=cmd_skills)


def _create_options(
    nesting: argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    """A parent parser with the options that shape a new VM."""
    _vm_create_args = argparse.ArgumentParser(add_help=False, parents=[nesting])
    _vm_create_args.add_argument(
        "--vcpus", type=int, default=2, help="vCPU count (default: 2)"
    )
    _vm_create_args.add_argument(
        "--mem",
        type=int,
        default=None,
        help="Memory in MB (default: target's "
        "default_mem from targets.yaml, "
        "else 2048)",
    )
    _vm_create_args.add_argument("--ip", default=None, help="Static IP address")
    _vm_create_args.add_argument(
        "--image", default=None, help="Explicit base image path"
    )
    _vm_create_args.add_argument(
        "--kernel",
        default=None,
        help="Kernel version to boot (default: the target's)",
    )
    # --target accepts the same OS name as the positional 'target'.
    # Parked on a sentinel dest; the CLI reconciler sets both
    # args.target and args.os (the latter is what vm_commands reads)
    # after checking for conflicts with the positional.
    _vm_create_tflag = _vm_create_args.add_argument(
        "--target",
        dest=_TARGET_FLAG_DEST,
        default=None,
        help=argparse.SUPPRESS,
    )
    _vm_create_tflag.completer = complete_targets  # type: ignore[attr-defined]
    _vm_create_args.add_argument(
        "--mdt-disks",
        dest="mdt_disks",
        type=int,
        default=1,
        help="Number of MDT disks (default: 1)",
    )
    _vm_create_args.add_argument(
        "--ost-disks",
        dest="ost_disks",
        type=int,
        default=2,
        help="Number of OST disks (default: 2)",
    )
    _vm_create_args.add_argument(
        "--disk-size",
        dest="disk_size",
        default=None,
        help=(
            "Per-disk size for the MDT/OST disks, suffix M or G "
            "(e.g. 500M, 2G); default 500M, max 100G"
        ),
    )
    _vm_create_args.add_argument(
        "--nvme",
        action="append",
        metavar="SIZE",
        help="Add a local NVMe drive, e.g. 2G or 512M (64M to 100G). "
        "Repeat for more drives.",
    )
    _vm_create_args.add_argument(
        "--ost-pi",
        choices=("512", "4096", "mixed"),
        help="Put ldiskfs OST disks on NVMe with T10 PI at this interval in "
        "bytes. Mixed alternates 4096 and 512, starting at 4096.",
    )
    _vm_create_args.add_argument(
        "--share-disks",
        dest="share_disks",
        action="store_true",
        help=(
            "Let one failover partner (a VM made with --disks-from "
            "this one) open this VM's MDT/OST disks at the same time.  "
            "The disks bypass the host page cache (cache=none)."
        ),
    )
    _vm_disks_from = _vm_create_args.add_argument(
        "--disks-from",
        dest="disks_from",
        default=None,
        metavar="VM",
        help=(
            "Make a failover partner: attach the MDT/OST disks of VM, "
            "which needs --share-disks, in the same order (vdb, ...) "
            "instead of disks of its own"
        ),
    )
    _vm_disks_from.completer = complete_vms  # type: ignore[attr-defined]
    _add_disk_option_args(_vm_create_args)
    _vm_create_args.add_argument(
        "--root-size",
        dest="root_size",
        default=None,
        help=(
            "Root (OS) disk size, suffix M or G (e.g. 16G); default 8G, "
            "max 100G.  The guest grows its root filesystem into it on "
            "boot."
        ),
    )
    _vm_create_variant = _vm_create_args.add_argument(
        "--variant",
        default="base",
        help="Target variant to boot (default: base). E.g. 'mofed'.",
    )
    _vm_create_variant.completer = complete_variants  # type: ignore[attr-defined]
    _vm_create_args.add_argument(
        "-N",
        "--nic",
        action="append",
        default=None,
        metavar="TYPE[:KEY=VALUE,...]",
        help=(
            "Add an extra NIC beyond the mgmt NIC (eth0).  Repeat for "
            "multiple.  Types: 'tcp' (plain virtio-net), 'softroce' "
            "(virtio-net with rdma_rxe brought up on it at boot, for "
            "o2iblnd without RDMA hardware), and 'passthrough:<BDF>' "
            "(bind a PCI device to vfio-pci and hand it to the guest; "
            "needs a host IOMMU).  Options follow the ':' as "
            "comma-separated key=value pairs; passthrough's BDF may "
            "omit its 'bdf=' key.  node=N (not passthrough) puts the NIC "
            "on guest NUMA node N of --numa-nodes. net= groups NICs on "
            "one LNet network; subnet= and subnet6= choose their IPv4 "
            "and IPv6 data networks (not passthrough).  "
            "'shmnet[:SOCKET]' is a virtio-net NIC on shmrdmad's "
            "host-memory switch instead of the bridge; the guest "
            "configures it as a tcp NIC (see --shmrdma), queues=N "
            "(1-8) gives it N queue pairs, and tso=off has the switch "
            "deliver MSS-sized TCP segments to it rather than 64 KB "
            "frames.  'shmrdma' is a shmnet NIC with a shmrdma RDMA "
            "device bound to it (o2ib, one more rail per NIC; see "
            "`ltvm vm link` for taking it down).  Set max_qp_wr, "
            "max_send_sge, max_recv_sge, max_cqe or "
            "max_fast_reg_page_list_len on each shmrdma NIC.  "
            "speed=MBPS (tcp, softroce) is the link speed the "
            "NIC advertises, "
            f"default {DEFAULT_SPEED}; speed=0 or speed=none advertises "
            "none, as upstream CI's VMs do.  lan=IFACE (tcp, Linux) "
            "puts the NIC on the host's own network instead of ltvm's "
            "NAT'd bridge: its TAP joins IFACE when that is a bridge, "
            "else it is a macvtap on IFACE (no change to the host's "
            "network; the VM cannot reach this host through it).  It "
            "gets no automatic address, and QEMU runs as root."
        ),
    )
    _add_eth0_speed_arg(_vm_create_args)
    _vm_create_args.add_argument(
        "--numa-nodes",
        dest="numa_nodes",
        type=int,
        default=0,
        metavar="N",
        help=(
            "Simulate N NUMA nodes: the vCPUs (which N must divide) and "
            "memory split evenly, one socket per node -- for testing "
            "Lustre CPTs.  0 (the default) is none; `ltvm vm set` "
            "changes it on a stopped VM."
        ),
    )
    _add_numa_dist_args(_vm_create_args, "for --numa-nodes")
    _vm_create_args.add_argument(
        "--backend",
        choices=["native", "whpx"],
        default=None,
        help=(
            "How the VM runs. whpx uses Windows QEMU on the "
            "Windows Hypervisor Platform from WSL2. The default is "
            "/etc/ltvm.conf's [whpx] default, else native. See docs/WHPX.md."
        ),
    )
    _vm_create_args.add_argument(
        "--no-ksm",
        dest="no_ksm",
        action="store_true",
        help=(
            "Keep this VM's memory out of the host's page merging (KSM), "
            "for timing runs: a merged page costs a host fault when the "
            "guest writes it.  Costs host memory: the VM counts in full "
            "against the memory budget, [memory] overcommit or not.  "
            "WHPX guests always run without page merging. "
            "`ltvm vm set --ksm on|off` changes it on a stopped VM."
        ),
    )
    _vm_create_args.add_argument(
        "--host-node",
        dest="host_node",
        type=int,
        default=-1,
        metavar="N",
        help=(
            "Bind the VM to host NUMA node N: guest memory is allocated "
            "there and QEMU runs on that node's CPUs.  On a multi-node "
            "host, VMs that talk to each other (and shmrdmad, see "
            "[shmrdma] nodes in /etc/ltvm.conf) on one node move data "
            "several times faster.  WHPX accepts node 0 on a single-node "
            "Windows host.  `ltvm vm set` changes it."
        ),
    )
    _vm_create_args.add_argument(
        "--guest-reclaim",
        dest="guest_reclaim",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Have the guest give back the memory it has free: free page "
            "reporting down to 32 KiB blocks, and freed pages zeroed for "
            "KSM on native Linux (guest kernel arguments; --kernel-args can override "
            "each).  On by "
            "default; --no-guest-reclaim overrides [memory] guest_reclaim "
            "in /etc/ltvm.conf.  Linux only; `ltvm vm set "
            "--guest-reclaim` changes it on a stopped VM."
        ),
    )
    _vm_create_args.add_argument(
        "--kdump",
        dest="kdump",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Collect crashes with kdump in the guest, as before: "
            "crashkernel memory reserved and a crash kernel loaded.  "
            "Off by default: QEMU dumps the guest's memory from the host "
            "when it panics.  --kdump overrides [crash] kdump in "
            "/etc/ltvm.conf; `ltvm vm set --kdump` changes it on a "
            "stopped VM."
        ),
    )
    _vm_create_args.add_argument(
        "--page-reporting",
        dest="page_reporting",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Give the guest a virtio-balloon that reports the memory it "
            "frees, which the host then takes back (free page reporting); "
            "the guest keeps all of --mem.  On by default; "
            "--no-page-reporting overrides [memory] page_reporting in "
            "/etc/ltvm.conf.  Linux only; `ltvm vm set --page-reporting` "
            "changes it on a stopped VM."
        ),
    )
    _vm_create_args.add_argument(
        "--pin",
        dest="pin",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Give each vCPU thread a host core of its own, with QEMU's "
            "other threads on those cores' SMT siblings, choosing the "
            "least busy cores no other pinned VM holds, on one NUMA "
            "node (--host-node's, if given) when one has enough.  "
            "On a 2-socket EPYC host it ran a sanity subset 14%% faster "
            "on 4-vCPU guests, for a sixth less host CPU, and made no "
            "difference on 2-vCPU ones.  The cores are held from "
            "each start to the stop; too few free and the VM starts "
            "unpinned, with a warning.  Pinned cores are not reserved "
            "against unpinned VMs or other processes, which may still "
            "run on them.  --no-pin overrides [host] pin = on in "
            "/etc/ltvm.conf.  Linux and WHPX; `ltvm vm set --pin` changes it."
        ),
    )
    _vm_create_args.add_argument(
        "--l3-bind",
        dest="l3_bind",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run all of QEMU's threads on the CPUs of one L3 cache group "
            "(an EPYC CCX), the one with the fewest bound vCPUs, so the "
            "vCPUs keep their cache.  On by default on bare-metal Linux "
            "and WHPX hosts with more than one L3 group; on a dual EPYC "
            "7551 it cut host CPU 9%% and test time 5%%.  Not done for "
            "a --pin VM or one with more vCPUs than a group has CPUs.  "
            "--no-l3-bind overrides [host] l3_bind in /etc/ltvm.conf; "
            "`ltvm vm set --l3-bind` changes it."
        ),
    )
    _vm_create_args.add_argument(
        "--shmrdma",
        dest="shmrdma",
        nargs="?",
        const="auto",
        default="",
        metavar="SOCKET",
        help=(
            "Give the VM a shmrdma device: an RDMA (RoCE) device whose "
            "transfers to other VMs on this host are one memcpy by "
            "shmrdmad, and LNet on o2ib over it.  Guest RAM becomes a "
            "shared memfd.  ltvm builds and starts the daemon for you; "
            "SOCKET names one you run yourself instead."
        ),
    )
    _vm_create_args.add_argument(
        "--p2pmem",
        dest="p2pmem",
        default="",
        metavar="SIZE[:near=NIC]",
        help=(
            "Give the VM SIZE (a power of two, e.g. 64M or 1G) of PCI "
            "P2PDMA memory, published at /sys/bus/pci/devices/<bdf>/"
            "p2pmem/allocate, for testing P2PDMA users such as Lustre "
            "direct I/O.  shmrdma devices can DMA to it.  near=NIC "
            "(default auto: eth0's --shmrdma device, else the first "
            "--nic shmrdma) puts it and that NIC's RDMA device under one "
            "PCIe switch, which an Intel host needs for P2P; near=none "
            "leaves it on the root bus."
        ),
    )
    _vm_create_args.add_argument(
        "--timewarp",
        action="store_true",
        help="Boot with tickless idle and kernel IBT disabled. "
        "Only suite run --timewarp enables jumps.",
    )
    _vm_create_args.add_argument(
        "--kernel-args",
        dest="kernel_args",
        default=None,
        metavar="ARGS",
        help=(
            "Extra kernel command-line arguments, appended after ltvm's "
            "own on every boot (e.g. 'slub_debug=FZPU page_owner=on').  "
            "Fixed at create time."
        ),
    )
    _vm_create_args.add_argument(
        "--owner",
        "--owner-id",
        dest="owner_id",
        default=None,
        metavar="ID",
        help=(
            "Opaque lifecycle owner/session ID. Explicit value overrides "
            "$LTVM_OWNER_ID; otherwise defaults to pid:<ltvm-pid>."
        ),
    )

    return _vm_create_args


def add_create_parser(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm create``."""
    _vm_create_args = _create_options(shared.nesting)
    sp = sub.add_parser(
        "create",
        parents=[shared.common, _vm_create_args],
        help="Create a VM (idempotent: starts it if stopped, no-ops if running)",
    )
    sp.add_argument(
        "--require-new", action="store_true", help="Fail if the VM exists"
    )
    sp.add_argument("--creation-id", type=uuid.UUID, help=argparse.SUPPRESS)
    _create_name = sp.add_argument("name", help="VM name (e.g. co1-single)")
    _create_name.completer = complete_vms  # type: ignore[attr-defined]
    # Optional positional target; also accepts --target.  If omitted,
    # vm_commands falls back to DEFAULT_TARGET.
    _create_target = sp.add_argument(
        "target",
        nargs="?",
        default=None,
        help="OS target (e.g. rocky9); also accepts --target",
    )
    _create_target.completer = complete_targets  # type: ignore[attr-defined]
    sp.add_argument(
        "--host",
        default=None,
        metavar="HOST",
        help="Create the VM on another host, an ssh destination "
        "([user@]host[:port]) with the same ltvm installed. Commands about "
        "the VM then work from here: those on the VM itself go to its "
        "host, and deploys, exec and suites reach it through that host",
    )
    sp.add_argument(
        "--dry-run",
        "-n",
        dest="dry_run",
        action="store_true",
        help="Resolve and validate everything, print what would be "
        "created, and write nothing.  Needs no root.",
    )
    sp.add_argument(
        "--wait",
        type=_wait_seconds,
        default=0,
        metavar="SECONDS",
        help=(
            "When the host has no room for the VM (memory, CPU or disk "
            "space), wait up to SECONDS for it instead of failing at once "
            "(default: 0)"
        ),
    )
    sp.set_defaults(func=cmd_create)


def add_destroy_parser(
    sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm destroy``."""
    sp = sub.add_parser(
        "destroy",
        parents=[common],
        help="Destroy one or more VMs",
    )
    sp.add_argument("--if-creation-id", type=uuid.UUID, help=argparse.SUPPRESS)
    _destroy_names = sp.add_argument("names", nargs="+", help="VM name(s)")
    _destroy_names.completer = complete_vms  # type: ignore[attr-defined]
    _add_ignored_confirm_flags(sp)
    sp.set_defaults(func=cmd_destroy)


def add_doctor_parser(sub: Subparsers, common: argparse.ArgumentParser) -> None:
    """Register ``ltvm doctor``."""
    sp = sub.add_parser(
        "doctor",
        parents=[common],
        help="Check for and optionally fix VM infrastructure issues",
    )
    sp.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Fix issues automatically",
    )
    _doc_shm = sp.add_argument(
        "--shmrdma",
        nargs="?",
        const=DEFAULT_TARGET,
        default=None,
        metavar="TARGET",
        help="Also check what --shmrdma, --nic shmnet, --host-node and "
        "SMC need on this host and in TARGET's image and kernel "
        f"(default {DEFAULT_TARGET}); with --fix, install and build it",
    )
    _doc_shm.completer = complete_targets  # type: ignore[attr-defined]
    sp.add_argument(
        "--kernel",
        default=None,
        help="With --shmrdma: the kernel of TARGET to check",
    )
    sp.add_argument(
        "--lustre-tree",
        dest="lustre_tree",
        default=None,
        help="With --shmrdma --fix: the Lustre tree a kernel rebuild "
        "(for SMC) takes its patches from",
    )
    sp.set_defaults(func=cmd_doctor)


def add_completion_parser(
    sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm completion`` (shell registration)."""
    from ltvm_pkg.shell_completion import SHELLS as SHELL_COMPLETION_SHELLS

    sp = sub.add_parser(
        "completion",
        parents=[common],
        help="Print the shell code that enables tab completion",
    )
    # No completer needed: argcomplete completes `choices` on its own.
    sp.add_argument(
        "--shell",
        default=None,
        choices=list(SHELL_COMPLETION_SHELLS),
        help="Shell to emit code for (default: guessed from $SHELL)",
    )
    sp.add_argument(
        "--install",
        action="store_true",
        help="Write the code into the system completion directory "
        "instead of stdout (needs root; `ltvm install` does this too)",
    )
    sp.add_argument(
        "--all-shells",
        dest="all_shells",
        action="store_true",
        help="With --install, install for every supported shell rather "
        "than only the ones present on this host",
    )
    sp.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the installed completion files (needs root)",
    )
    sp.set_defaults(func=cmd_completion)
