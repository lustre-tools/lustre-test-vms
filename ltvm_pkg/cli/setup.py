"""Host-setup and self-update subcommands, plus the create / destroy
/ doctor thin wrappers (root-gated VM lifecycle entry points).

``cmd_setup`` wraps ``host_setup.run_setup`` / ``host_checks.verify``.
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

from ltvm_pkg import host_checks, host_setup
from ltvm_pkg.cli.shared_args import (
    ParentParsers,
    Subparsers,
    _add_ignored_confirm_flags,
    _add_target_arg,
)
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_OK,
    _claim_error,
    _cli_attr,
    _error,
    _output,
    _root_nic,
    _vm_privileges,
    _vms_root_nic,
    boot_privileges,
    run_handler,
)
from ltvm_pkg.completion import (
    complete_targets,
    complete_vms,
)
from ltvm_pkg.vm_options import add_options
from ltvm_pkg.vm_state import DEFAULT_TARGET

log = logging.getLogger("ltvm.setup")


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
    dry_run = getattr(args, "dry_run", False)
    from ltvm_pkg.vm_commands import is_down

    if not dry_run and is_down(args.name):
        # An existing VM, which it starts as `ltvm start` does.
        err = boot_privileges([args.name], "start", use_json)
        if err is not None:
            return err
    elif not dry_run:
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
        return run_handler(_create, args, use_json)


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

    return run_handler(_destroy, args, use_json)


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

    rc = run_handler(_doctor, args, use_json)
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
            results = host_checks.verify(subnet=subnet)
        except Exception as e:
            return _error(str(e), use_json)
        if use_json:
            print(json.dumps(results, indent=2))
        else:
            host_checks.print_verify(results)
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
        try:
            _renew_shmrdmad(use_json)
        except Exception as e:  # noqa: BLE001
            log.warning("the running shmrdmad was not replaced: %s", e)

    return EXIT_OK


def _renew_shmrdmad(use_json: bool) -> None:
    """Replace a shmrdmad that an ltvm of other sources started, which
    would run on for as long as the host is up."""
    from ltvm_pkg import shmrdma

    try:
        d = shmrdma.daemon(create=False)
    except KeyError:
        return  # a uid with no passwd entry (a container) has none
    if not shmrdma.outdated(d):
        return
    done = shmrdma.renew_daemon()
    if not use_json:
        print(done)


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
    err: int | None = _cli_attr("_require_root")(use_json)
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


def add_create_parser(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm create``."""
    sp = sub.add_parser(
        "create",
        parents=[shared.common],
        help="Create a VM (idempotent: starts it if stopped, no-ops if running)",
    )
    _create_name = sp.add_argument("name", help="VM name (e.g. co1-single)")
    _create_name.completer = complete_vms  # type: ignore[attr-defined]
    # If the target is omitted, vm_commands falls back to DEFAULT_TARGET.
    _add_target_arg(sp)
    add_options(sp)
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
