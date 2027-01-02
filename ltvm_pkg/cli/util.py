"""Shared helpers for ltvm CLI submodules.

Output formatting, error emission, target loading, and small utilities
used across command implementations.  Other cli submodules import from
here; nothing here imports from another cli submodule (to keep the
dependency graph cycle-free).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import platform
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ltvm_pkg.paths import load_meta_safe

if TYPE_CHECKING:
    from ltvm_pkg.target_config import TargetConfig as _TargetConfig


# TargetConfig / list_targets are re-exported on ltvm_pkg.cli so that
# tests can patch them at a stable location (``patch.object(cli_mod,
# "TargetConfig", ...)``).  Helpers here look those names up through
# ltvm_pkg.cli at call time so the monkey-patched value wins, matching
# the pre-split behavior when everything lived in cli.py.
def _cli_attr(name: str) -> Any:
    import ltvm_pkg.cli as _cli

    return getattr(_cli, name)


log = logging.getLogger("ltvm.cli")

# Exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_FOUND = 2


def host_arch() -> str:
    """Return the host CPU architecture, normalized for ltvm.

    Linux reports ``aarch64`` and ``x86_64``; macOS reports ``arm64``
    and ``x86_64``.  We fold ``arm64`` into ``aarch64`` so the rest of
    the codebase (artifact paths, release asset names) has a single
    spelling.  Other values pass through unchanged.
    """
    m = platform.machine()
    return "aarch64" if m in ("aarch64", "arm64") else m


def _output(data: Any, use_json: bool) -> None:
    """Print data as JSON or as a human-readable string."""
    if use_json:
        print(json.dumps(data, indent=2))
    else:
        if isinstance(data, str):
            print(data)
        elif isinstance(data, dict):
            for k, v in data.items():
                print(f"  {k}: {v}")
        elif isinstance(data, list):
            for item in data:
                print(item)


@contextlib.contextmanager
def _stdout_to_stderr(on: bool) -> Iterator[None]:
    """Send stdout, the fd that child processes inherit too, to stderr."""
    if not on:
        yield
        return
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        yield
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


class _HeldError(threading.local):
    """A stderr that holds back an "error: ..." print until the next
    write, so that died_as_error can take the one that die() exits on.
    Each thread has its own held text."""

    def __init__(self, err: Any) -> None:
        self._err = err
        self.held = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self._err, name)

    def release(self) -> None:
        held, self.held = self.held, ""
        if held:
            self._err.write(held)

    def write(self, text: str) -> int:
        # print() writes its newline separately.
        if self.held and text != "\n":
            self.release()
        if self.held or text.startswith("error: "):
            self.held += text
        else:
            self._err.write(text)
        return len(text)


def save_default_boot(args: argparse.Namespace) -> None:
    """At the end of a fetch or a build of what *args* name, save the boot
    that the next VMs of it start from."""
    from ltvm_pkg import vm_create

    with _stdout_to_stderr(bool(getattr(args, "json", False))):
        vm_create.save_default_boot(
            args.target,
            getattr(args, "arch", None),
            getattr(args, "variant", None),
            getattr(args, "kernel", None),
        )


@contextlib.contextmanager
def died_as_error() -> Iterator[None]:
    """Raise the error that a die() in the block exits on as a
    CommandError, unprinted, for a caller that has more to say.

    Inside another one it leaves sys.stderr alone, so threads can each
    have one while the thread that started them is in its own."""
    from ltvm_pkg.vm_state import CommandError

    now = sys.stderr
    err: Any = now if isinstance(now, _HeldError) else _HeldError(now)
    err.release()
    ours = contextlib.nullcontext if err is now else contextlib.redirect_stderr
    try:
        with ours(err):
            yield
    except SystemExit as e:
        msg, err.held = err.held, ""
        if not msg:
            raise
        code = e.code if isinstance(e.code, int) else EXIT_ERROR
        msg = msg.removeprefix("error: ").rstrip("\n")
        raise CommandError(msg, code) from e
    finally:
        err.release()


def run_handler(
    fn: Callable[[argparse.Namespace], object],
    args: argparse.Namespace,
    use_json: bool,
) -> int:
    """Run a command's handler: its exit code.

    The one place that turns a handler's failure into an exit code and a
    message, which is JSON under --json.  A handler die()s, or lets
    through what the code under it raised: a VM or cluster that is not
    there, a record that does not load, a missing file, or a
    RuntimeError.  An exception may name its own ``exit_code``.

    ltvm's main() runs every command through this.  A handler that does
    something with the code of another runs that one through it too.
    """
    from ltvm_pkg.vm_state import ClusterNotFound, VMNotFound

    # A handler that got a namespace of its own (_qemu_ns) reads it there.
    args.json = use_json
    try:
        with died_as_error() if use_json else contextlib.nullcontext():
            rc = fn(args)
    except SystemExit as e:
        if isinstance(e.code, str):  # sys.exit("why")
            return _emit_error(e.code, use_json)
        return EXIT_ERROR if e.code is None else e.code
    except (
        VMNotFound,
        ClusterNotFound,
        FileNotFoundError,
        RuntimeError,
    ) as e:
        code = int(getattr(e, "exit_code", EXIT_ERROR))
        line = getattr(e, "json_line", "")
        hint = getattr(e, "hint", "") or None
        return _emit_error(str(e), use_json, hint, code, line)
    return rc if isinstance(rc, int) else EXIT_OK


def split_json_error(text: str) -> tuple[str, str]:
    """What another ltvm wrote to stderr under --json, as its progress
    and the last error in it ("" for none).  The error is an object, on
    one line or several, which may follow progress on the same line."""
    found = (len(text), len(text), "")
    at = text.find("{")
    while at >= 0:
        end = at + 1
        with contextlib.suppress(ValueError):
            got, end = json.JSONDecoder().raw_decode(text, at)
            if "error" in got:
                found = at, end, str(got["error"]).strip()
        at = text.find("{", end)
    at, end, error = found
    return text[:at] + text[end:].removeprefix("\n"), error


def _emit_error(
    msg: str,
    use_json: bool,
    hint: str | None = None,
    code: int = EXIT_ERROR,
    json_line: str = "",
) -> int:
    """Print an error message and return the given exit code.

    JSON goes to stderr, over several lines.  *json_line* names the
    stream to print it on as one line instead: on "stdout" for `vm exec`,
    `vm nmi` and `vm power`, whose scripts read it there, and on "stderr"
    for `vm crash-collect`, whose error an older ltvm on another host
    looks for at the end of the progress.

    When called from inside an ``except`` block with LTVM_VERBOSE=1 (or
    --verbose flipped the root logger to DEBUG), append the in-flight
    traceback so programming bugs (TypeError, AttributeError) surface
    their real origin instead of being flattened into
    ``"<Cmd> failed: <str(exc)>"`` mystery strings.
    """
    if use_json:
        err = {"error": msg}
        if hint:
            err["hint"] = hint
        if json_line:
            print(json.dumps(err), file=getattr(sys, json_line))
        else:
            print(json.dumps(err, indent=2), file=sys.stderr)
    else:
        print(f"error: {msg}", file=sys.stderr)
        if hint:
            print(f"hint: {hint}", file=sys.stderr)
        _maybe_print_traceback()
    return code


def _maybe_print_traceback() -> None:
    """Print the active exception's traceback iff verbose logging is on.

    Reads the root logger level so --verbose (which sets DEBUG in the
    main entry point) enables tracebacks without requiring callers to
    thread a flag through.  LTVM_VERBOSE=1 is honored as an alternative
    for contexts where argparse state isn't reachable.
    """
    import os as _os
    import traceback as _tb

    if sys.exc_info()[0] is None:
        return
    verbose = (
        logging.getLogger().isEnabledFor(logging.DEBUG)
        or _os.environ.get("LTVM_VERBOSE") == "1"
    )
    if verbose:
        _tb.print_exc(file=sys.stderr)


def _error(msg: str, use_json: bool, hint: str | None = None) -> int:
    return _emit_error(msg, use_json, hint=hint, code=EXIT_ERROR)


def _load_target(
    name: str | None,
    use_json: bool,
    arch: str | None = None,
    variant: str = "base",
) -> tuple[_TargetConfig | None, int | None]:
    """Load a TargetConfig, returning (config, None) or
    (None, exit_code) on failure.

    Handles the "no target given" case explicitly: ``_reconcile_target_args``
    resolves positional vs --target but leaves ``args.target`` as ``None``
    when neither was supplied.  Without this guard, ``TargetConfig(None)``
    crashes with ``TypeError: PosixPath / NoneType`` deep inside __init__,
    which is useless to the user.
    """
    TargetConfig = _cli_attr("TargetConfig")
    list_targets = _cli_attr("list_targets")
    if not name:
        targets = list_targets()
        hint = (
            f"Available targets: {', '.join(targets)}"
            if targets
            else "No targets configured"
        )
        code = _emit_error(
            "target required (pass a positional target or --target)",
            use_json,
            hint=hint,
            code=EXIT_NOT_FOUND,
        )
        return None, code
    try:
        return TargetConfig(name, arch=arch, variant=variant), None
    except ValueError as e:
        targets = list_targets()
        hint = (
            f"Available targets: {', '.join(targets)}"
            if targets
            else "No targets configured"
        )
        code = _emit_error(str(e), use_json, hint=hint, code=EXIT_NOT_FOUND)
        return None, code


def resolve_arch(args: argparse.Namespace, target: str | None) -> str | None:
    """Which arch a target-taking command should operate on.

    Precedence: explicit --arch, then an arch *declared* by the target
    in targets.yaml, then the host's.

    The middle step matters because targets.yaml's `arch` key means two
    different things.  For rocky9-64k ("arch: aarch64 -- must not
    inherit the x86_64 default") it is a constraint; for rocky9, which
    never states one and is published for both arches, the inherited
    x86_64 is just a default and the host should win.  Commands that
    substituted host_arch() unconditionally built rocky9-64k as x86_64,
    while `target clean`/`delete` passed None and resolved the declared
    arch -- so they cleaned a directory the builds never wrote to.

    Returns None when the target's own default should stand, which is
    what TargetConfig expects for "no override".
    """
    return arch_for(target, getattr(args, "arch", None))


def arch_for(target: str | None, explicit: str | None = None) -> str:
    """:func:`resolve_arch` without an argparse namespace: *explicit*
    (an --arch value), else the arch *target* declares, else the
    host's."""
    if explicit:
        return str(explicit)
    if target:
        try:
            tc = _cli_attr("TargetConfig")(target)
        except Exception:
            return host_arch()
        if tc.arch_is_declared:
            return str(tc.arch)
    return host_arch()


def _load_target_args(
    args: argparse.Namespace, use_json: bool
) -> tuple[_TargetConfig | None, int | None]:
    """Load TargetConfig from args.target + optional args.arch + --variant.

    Applies CLI param overrides (e.g. --mofed-version) onto the variant
    so they fold into the input hash.
    """
    variant = getattr(args, "variant", "base") or "base"
    # Pass None when the user didn't say --arch, so the target's own
    # declared arch wins.  Substituting host_arch() here made
    # TargetConfig's documented "CLI override > target > defaults"
    # chain collapse to "always CLI", because it treats any non-None
    # value as an override -- so `ltvm build all rocky9-64k` on an
    # x86_64 host built an x86_64 kernel into
    # artifacts/rocky9-64k/x86_64/ and applied CONFIG_ARM64_64K_PAGES
    # as a no-op, defeating the target's entire purpose.  It also made
    # cli/build.py's cross-arch warning unreachable, since tc.arch had
    # just been forced to host_arch().  targets.yaml's own default is
    # x86_64, so undeclared targets are unaffected.
    arch = resolve_arch(args, getattr(args, "target", None))
    tc, err = _load_target(args.target, use_json, arch=arch, variant=variant)
    if tc is None:
        return None, err
    # Thread ad-hoc param overrides into the bound variant.
    overrides: dict[str, Any] = {}
    if getattr(args, "mofed_version", None):
        overrides["mofed_version"] = args.mofed_version
    if overrides and variant != "base":
        tc._variants[variant] = tc._variants[variant].with_param_overrides(
            overrides
        )
    return tc, None


# ------------------------------------------------------------------
# Container status helper
# ------------------------------------------------------------------


def _container_status(target_config: _TargetConfig) -> dict[str, Any]:
    """Return status dict for the build container artifact."""
    meta_file = target_config.container_output_dir() / "meta.json"
    meta = load_meta_safe(meta_file)
    if meta is None:
        return {"built": False, "stale": True}
    stale = target_config.is_stale("container")
    return {"built": True, "stale": stale, **meta}


# What `build status` leaves uncompared when an artifact's staleness is
# unknown.
KERNEL_UNKNOWN = "Lustre tree not compared"
IMAGE_UNKNOWN = "baked-in modules not compared"


def _artifact_label(status_dict: dict[str, Any], unknown: str = "?") -> str:
    """Produce a human label like 'current', 'stale (config changed)',
    or 'not built'.

    `stale` may be None for kernel artifacts when called from cmd_status,
    which has no Lustre tree on hand to recompute the round-17
    Lustre-inputs hash -- in that case we can't honestly say whether the
    cached vmlinuz is stale, so we render "built (<unknown>)", which says
    what was not compared, rather than lying in either direction.
    """
    if not status_dict.get("built", False):
        return "not built"
    stale = status_dict.get("stale", False)
    if stale is None:
        return f"built ({unknown})"
    if stale:
        return "stale"
    return "current"


def staleness_reasons(
    target_config: _TargetConfig,
    artifact: str,
    status: dict[str, Any],
    kernel: str | None = None,
    variant: str | None = None,
) -> list[str]:
    """Which recorded inputs no longer match, for `build status --why`.

    "stale" on its own leaves the user guessing whether a 40-minute
    kernel rebuild is really warranted.  This compares the per-input
    digests in meta.json against freshly computed ones and names the
    difference.

    Returns an empty list when there is nothing to say -- including for
    an artifact built before these digests were recorded, which reads as
    "no recorded inputs" rather than being silently mistaken for "no
    differences"; the caller distinguishes the two.

    One file can be named twice: packages-dev.txt, for instance, reaches
    the container hash both through the Dockerfile's COPY scan and
    through the package-list digest, so editing it changes two
    components.  Reported as it is rather than deduplicated -- that is
    genuinely how the hash reads it, and guessing which labels refer to
    one file would be a worse kind of wrong than a repeated line.
    """
    from ltvm_pkg.target_config import GENERATION_ARTIFACTS, generation_mismatch

    generation = (
        generation_mismatch(status)
        if artifact in GENERATION_ARTIFACTS
        else None
    )
    reasons = target_config.moved_inputs(
        artifact, status, kernel=kernel, variant=variant
    )
    return [*(reasons or []), *([generation] if generation else [])]


def has_recorded_components(status: dict[str, Any]) -> bool:
    """True when this artifact's meta.json carries per-input digests.

    False for anything built before they were written, where --why has
    to say it cannot tell rather than imply nothing changed.
    """
    stored = status.get("input_components")
    return isinstance(stored, dict) and bool(stored)


def _local_lustre_version(
    tc: _TargetConfig, kernel: str | None, variant: str
) -> str | None:
    """Read the baked Lustre version from the target's image meta.

    Returns ``None`` when no image is on disk (pre-fetch / pre-build)
    or when the image was built with ``--no-lustre``.  Used by
    :func:`_print_target_header` so the header reflects what's
    currently sitting in ``artifacts/<target>/``.
    """
    try:
        img_dir = tc.image_output_dir(kernel, variant=variant)
    except Exception:
        return None
    meta_path = img_dir / "meta.json"
    meta = load_meta_safe(meta_path)
    if not isinstance(meta, dict):
        return None
    v = meta.get("lustre_version")
    if not isinstance(v, str) or not v:
        return None
    # Reject the historical "2.8.0 (in-kernel)" stub: LNet modules like
    # ko2iblnd.ko carry a legacy MODULE_VERSION from the in-tree-Lustre
    # era, and an older image_build scan picked whichever .ko rglob
    # returned first.  Show "?" instead of known-wrong data so the
    # header doesn't lie.  Newer builds scan lustre.ko first and avoid
    # writing this value at all.
    if "in-kernel" in v:
        return None
    return v


def _lustre_tree_version(tree: Path | str) -> str | None:
    """Read the Lustre version from a source tree.

    Prefers ``LUSTRE-VERSION-FILE`` (generated, present in release
    tarballs and after a build) over the ``LUSTRE-VERSION-GEN`` script
    so we don't fork a subprocess on every header print.  Returns
    ``None`` if the tree has neither.
    """
    tree = Path(tree)
    vf = tree / "LUSTRE-VERSION-FILE"
    if vf.is_file():
        try:
            text = vf.read_text().strip()
        except OSError:
            return None
        # Format: "LUSTRE_VERSION = 2.17.51_dirty"
        _, _, val = text.partition("=")
        val = val.strip()
        if val:
            return val
    gen = tree / "LUSTRE-VERSION-GEN"
    if gen.is_file():
        import subprocess

        try:
            r = subprocess.run(
                [str(gen)],
                cwd=str(tree),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return None


def _print_target_header(
    tc: _TargetConfig,
    kernel: str | None = None,
    variant: str = "base",
    action: str = "Target",
    lustre_version: str | None = None,
) -> None:
    """Print a two-line target-description header.

    Shared by ``target fetch`` / ``build all`` / ``target delete``
    (and anything else that wants to show the user what target
    they're about to operate on).  ``action`` lets callers pick the
    lead verb -- "Fetching", "Building", "Deleting", "Target".

    ``lustre_version`` may be passed explicitly (e.g. a fetch has
    just resolved the release's manifest); otherwise the helper
    falls back to whatever is baked into the target's local image
    meta.  ``?`` is shown when nothing is known, so the field is
    always present and never silently missing.

    Callers suppress this in ``--json`` mode; the helper just prints.
    """
    # Prefer the short/user-facing kernel name (as declared in
    # targets.yaml) over ``tc.resolve_kernel()`` -- resolve_kernel
    # returns the on-disk ``<short>-<uname>`` directory name when the
    # artifact is already built, which is noisy in a header.
    short = kernel or tc.default_kernel
    if lustre_version is None:
        lustre_version = _local_lustre_version(tc, kernel, variant)
    lv = lustre_version or "?"
    print(
        f"{action}: {tc.name} ({tc.os_name} {tc.os_version}, "
        f"{tc.arch}, {tc.lustre_mode.value})"
    )
    print(f"  kernel={short}  variant={variant}  lustre={lv}")


def _require_root(use_json: bool, hint: str = "") -> int | None:
    """Return an error code if not root, or None if root."""
    if os.getuid() != 0:
        msg = "This command requires root. Use: sudo ltvm ..."
        if hint:
            msg += f"\n  {hint}"
        return _error(msg, use_json)
    return None


def _claim_error(names: list[str], verb: str, use_json: bool) -> int | None:
    """Refuse VMs another session claimed, before asking for sudo."""
    from ltvm_pkg import vm_claim

    try:
        for name in names:
            vm_claim.check(name, verb)
    except vm_claim.ClaimError as e:
        return _error(str(e), use_json)
    return None


def _vm_privileges(
    reason: str,
    use_json: bool,
    *,
    root_nic: str = "",
    drop: Callable[[], object] | None = None,
) -> int | None:
    """Get privileges in order for a VM lifecycle command.

    On a host set up for unprivileged VMs a plain `ltvm` needs no sudo
    at all, and under `sudo ltvm` *drop* moves a command that creates
    VM files to the right user; one that only stops or removes a VM
    stays root.  Otherwise sudo is primed once, as before.  *root_nic*
    (_root_nic) says why a NIC needs a root QEMU, and takes the sudo path.
    Returns an exit code when sudo refuses.
    """
    from ltvm_pkg import priv, rootless

    if root_nic:
        reason = root_nic
    else:
        if os.geteuid() == 0:
            if drop is not None:
                drop()
            return None
        if rootless.ready():
            return None
    if use_json:
        return None
    try:
        priv.sudo_prime(reason)
    except priv.SudoUnavailable as e:
        return _error(str(e), use_json)
    return None


def boot_privileges(
    names: list[str], verb: str, use_json: bool, *, boots: bool = True
) -> int | None:
    """What every command that boots or ends existing VMs asks first, in
    this order: that no other session claimed them, and root if the NICs
    of those on this host, or the host, need it.  Under sudo one that
    *boots* goes on as the VMs' owner, or their QEMUs would be root's.
    Returns an exit code when one says no."""
    from ltvm_pkg import remote_host

    err = _claim_error(names, verb, use_json)
    here = remote_host.remote_nodes(names)[0]
    if err is not None or not here:
        return err
    return _vm_privileges(
        f"to {verb} {', '.join(here)}, ltvm needs root for tap "
        f"{'setup' if boots else 'teardown'}",
        use_json,
        root_nic=_vms_root_nic(here),
        drop=(lambda: _drop_to_vm_owner(here)) if boots else None,
    )


def _drop_to_vm_owner(names: list[str]) -> None:
    from ltvm_pkg import rootless
    from ltvm_pkg.vm_state import SOCKETS

    rootless.drop_to_owner([SOCKETS / f"{n}.info" for n in names])


def _vms_root_nic(names: list[str]) -> str:
    """_root_nic() of these existing VMs' NICs."""
    from ltvm_pkg.vm_state import VMInfo

    for name in names:
        try:
            nics = VMInfo.load(name).nics
        except Exception:
            continue
        if why := _root_nic([str(n) for n in nics]):
            return why
    return ""


def _root_nic(specs: list[str]) -> str:
    """Why one of these --nic needs a root QEMU on this host, or ""."""
    from ltvm_pkg import host_nics
    from ltvm_pkg.nic_spec import NicSpec, NicSpecError

    for spec in specs:
        # A bad spec is refused, with its reason, by the command itself.
        with contextlib.suppress(NicSpecError):
            nic = NicSpec.parse(spec)
            if host_nics.needs_root(nic):
                return host_nics.problem(nic)
    return ""


def _qemu_ns(**kwargs: Any) -> argparse.Namespace:
    """Build a minimal argparse.Namespace for qemu command functions."""
    return argparse.Namespace(**kwargs)


# ------------------------------------------------------------------
# Release-tag bookkeeping
# ------------------------------------------------------------------
#
# Which published release is on disk is tracked per (kernel, variant),
# not per (target, arch).  A single file per arch conflated artifact
# sets that are designed to coexist -- kernels/<k>/ and images/<k>/ are
# per-kernel -- so fetching a second kernel read as a "divergent
# release" and was refused, and the remedy fetch itself suggested
# (--replace) rmtree'd the whole arch directory, taking the first
# kernel's artifacts with it.

LEGACY_RELEASE_TAG = ".ltvm-release-tag"
RELEASE_TAG_DIR = ".ltvm-release-tags"

# All of these take ``root`` -- the <artifacts>/<target>/<arch> dir --
# explicitly rather than deriving it from the global ARTIFACTS_DIR.
# Callers already hold it (TargetConfig.output_dir is exactly this),
# and reaching for the global instead writes into the real artifacts
# tree under tests that patch only the TargetConfig.


def release_tag_dir(root: Path) -> Path:
    return Path(root) / RELEASE_TAG_DIR


def kver_from_release_tag(
    tag: str, target: str, arch: str, variant: str = "base"
) -> str:
    """Extract the kernel-version core of a release tag.

    Tags are ``<target>-<arch>-<kver>[-<variant>]``, or the same inside
    ``rel-...-<key>`` (see release_tags), which records one kernel under
    the same name whichever scheme fetched it.
    """
    from ltvm_pkg.release_tags import split_tag

    core = split_tag(tag.strip())[0]
    prefix = f"{target}-{arch}-"
    if core.startswith(prefix):
        core = core[len(prefix) :]
    if variant != "base" and core.endswith(f"-{variant}"):
        core = core[: -(len(variant) + 1)]
    return core


def release_tag_file(root: Path, kver: str, variant: str = "base") -> Path:
    # "/" cannot appear in a kver, but be defensive: this becomes a
    # filename.
    return release_tag_dir(root) / f"{variant}__{kver.replace('/', '_')}"


def migrate_legacy_release_tag(root: Path, target: str, arch: str) -> None:
    """Move a pre-per-kernel .ltvm-release-tag into the new layout.

    One-time and best-effort: a tree fetched by an older ltvm should
    not suddenly read as "nothing fetched".
    """
    legacy = Path(root) / LEGACY_RELEASE_TAG
    if not legacy.is_file():
        return
    try:
        tag = legacy.read_text().strip()
        if tag:
            # The legacy file records one tag for the whole arch and
            # doesn't say which variant wrote it, so recover that from
            # the tag's own suffix -- filing a mofed tag under base
            # would make a base query claim the variant's release.
            variant = "base"
            from ltvm_pkg.release_package import _declared_variant_names

            for v in _declared_variant_names(target, arch):
                if tag.endswith(f"-{v}"):
                    variant = v
                    break
            else:
                # Not a variant this ltvm declares.  Fall back to the
                # shape rule, applied to the part after
                # "<target>-<arch>-": a kver's last dashed segment
                # always carries a digit, so a purely alphabetic tail
                # is a variant name we no longer know about.  Require
                # more than one segment, or a single-segment kver
                # (which need not contain a digit) reads as a variant.
                core = kver_from_release_tag(tag, target, arch)
                segs = core.split("-")
                if len(segs) > 1 and not any(ch.isdigit() for ch in segs[-1]):
                    variant = segs[-1]
            kver = kver_from_release_tag(tag, target, arch, variant)
            dest = release_tag_file(root, kver, variant)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                dest.write_text(tag + "\n")
        legacy.unlink()
    except OSError:
        pass


def read_release_tag(
    root: Path, target: str, arch: str, kver: str, variant: str = "base"
) -> str:
    """Release tag recorded for this (kernel, variant), or ""."""
    migrate_legacy_release_tag(root, target, arch)
    try:
        return release_tag_file(root, kver, variant).read_text().strip()
    except OSError:
        return ""


def write_release_tag(
    root: Path, target: str, arch: str, tag: str, variant: str = "base"
) -> None:
    kver = kver_from_release_tag(tag, target, arch, variant)
    f = release_tag_file(root, kver, variant)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(tag + "\n")


def released_kvers(
    root: Path, target: str, arch: str, variant: str = "base"
) -> list[str]:
    """kvers with a recorded release tag for this variant."""
    migrate_legacy_release_tag(root, target, arch)
    d = release_tag_dir(root)
    if not d.is_dir():
        return []
    pre = f"{variant}__"
    return sorted(
        p.name[len(pre) :]
        for p in d.iterdir()
        if p.is_file() and p.name.startswith(pre)
    )


# ------------------------------------------------------------------
# Build progress: step timing and a completion notification.
#
# A full `build all` is tens of minutes, most of it the kernel.  Without
# timings there is no way to know whether a run is progressing normally
# or wedged, and no record afterwards of where the time went.
# ------------------------------------------------------------------

# Below this, a run finished quickly enough that nobody walked away from
# it, so there is nobody to notify.
NOTIFY_AFTER_SECONDS = 60


def format_duration(seconds: float) -> str:
    """A duration a human reads at a glance: 9s, 45s, 2m 05s, 1h 12m."""
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


class StepTimer:
    """Collects per-step durations and renders a closing summary.

    Used by the build commands, which print their own ``==> step`` banner
    and then hand the step here to be timed, so the summary at the end
    accounts for the whole run rather than just totalling what the
    individual builders happened to log.
    """

    def __init__(self, label: str, *, quiet: bool = False) -> None:
        self.label = label
        self.quiet = quiet
        self._start = time.monotonic()
        self.steps: list[tuple[str, float]] = []

    def step(self, name: str) -> Any:
        """Context manager timing one named step."""

        @contextlib.contextmanager
        def _timer() -> Iterator[None]:
            began = time.monotonic()
            try:
                yield
            finally:
                # Recorded even when the step raised: knowing a failure
                # took 30 minutes is worth as much as knowing a success
                # did.
                elapsed = time.monotonic() - began
                self.steps.append((name, elapsed))
                if not self.quiet:
                    print(f"    {name} took {format_duration(elapsed)}")

        return _timer()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._start

    def summary_lines(self) -> list[str]:
        total = self.elapsed
        lines = [f"{self.label} finished in {format_duration(total)}"]
        name_width = max((len(n) for n, _ in self.steps), default=0)
        shown = [(n, format_duration(s)) for n, s in self.steps]
        # Durations right-aligned: the column mixes "12s" with "32m 40s",
        # and the point of the breakdown is comparing them at a glance.
        time_width = max((len(d) for _, d in shown), default=0)
        for name, duration in shown:
            lines.append(f"  {name:<{name_width}}  {duration:>{time_width}}")
        return lines

    def report(self) -> None:
        """Print the summary and notify, when not in JSON mode.

        The rule separates a per-step breakdown from the output above it;
        a single-step command has nothing to break down, so it just gets
        its one line.
        """
        if not self.quiet:
            if self.steps:
                print("---")
            for line in self.summary_lines():
                print(line)
        notify_done(self.label, self.elapsed)


def notify_done(label: str, seconds: float) -> None:
    """Nudge a human who walked away from a long build.

    A terminal bell, because it is the one mechanism every terminal has
    and many turn into a desktop notification on their own.  Skipped for
    quick runs, skipped when stdout is not a terminal (so it never ends
    up in CI logs or a pipe), and skipped when LTVM_NO_BELL is set.

    $LTVM_NOTIFY_COMMAND, if set, is also run with the summary appended
    as one argument -- the hook for `notify-send`, `terminal-notifier`
    or anything else.  Split with shlex and executed as an argument
    list, never through a shell.
    """
    if seconds < NOTIFY_AFTER_SECONDS:
        return
    message = f"ltvm: {label} finished in {format_duration(seconds)}"

    if not os.environ.get("LTVM_NO_BELL") and sys.stdout.isatty():
        # stderr: a bell on stdout would land in anything redirecting it.
        sys.stderr.write("\a")
        sys.stderr.flush()

    command = os.environ.get("LTVM_NOTIFY_COMMAND")
    if not command:
        return
    try:
        argv = shlex.split(command)
    except ValueError as e:
        log.debug("LTVM_NOTIFY_COMMAND is not parseable: %s", e)
        return
    if not argv:
        return
    try:
        subprocess.run(
            [*argv, message],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        # A notification that fails must never fail the build it is
        # announcing.
        log.debug("LTVM_NOTIFY_COMMAND failed: %s", e)
