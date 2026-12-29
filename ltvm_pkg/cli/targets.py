"""Target-management subcommands.

Covers:
  * `ltvm target list`     -- multi-target table with fetch/build hints
  * `ltvm target show`     -- single-target detail view
  * `ltvm target export`   -- bundle built image as a bootable qcow2/raw
  * `ltvm target validate` -- run the Lustre-compat gate without building

Depends on fetch.py for release-listing helpers (_find_release_url,
_release_matches_kernel, _kernel_release_signature, _gh_api).  Tests
monkey-patch those on ltvm_pkg.cli, so this submodule reaches them
via _cli_attr at call time.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from ltvm_pkg.cli.build import add_target_build_parser, add_target_clean_parser
from ltvm_pkg.cli.fetch import (
    add_delete_parser,
    add_fetch_parser,
    add_promote_parser,
    add_publish_parser,
)
from ltvm_pkg.cli.shared_args import ParentParsers, Subparsers, _add_target_arg
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    _error,
    _load_target_args,
    _output,
)
from ltvm_pkg.completion import complete_kernels
from ltvm_pkg.lustre_compat import ValidationResult
from ltvm_pkg.target_config import LustreMode


def _cli_attr(name: str) -> Any:
    """Look up ``name`` on ``ltvm_pkg.cli`` at call time."""
    import ltvm_pkg.cli as _cli

    return getattr(_cli, name)


def _warn_no_releases(e: Exception) -> None:
    print(
        f"warning: could not read the releases from GitHub, so which are "
        f"published is unknown: {e}",
        file=sys.stderr,
    )


# ------------------------------------------------------------------
# Subcommand: targets (list configured target OSes)
# ------------------------------------------------------------------


def _release_status(
    target: str,
    arch: str,
    all_releases: list | None,
    kernel_signature: str | None = None,
    variant: str = "base",
) -> tuple[str, str]:
    """Return (local_tag, remote_tag) for a target/arch/variant; see
    _release_status_full, which also says whether the remote release
    matches this checkout."""
    local, remote, _ = _release_status_full(
        target, arch, all_releases, kernel_signature, variant
    )
    return local, remote


def _release_status_full(
    target: str,
    arch: str,
    all_releases: list | None,
    kernel_signature: str | None = None,
    variant: str = "base",
    kernel: str | None = None,
    memo: dict | None = None,
) -> tuple[str, str, bool | None]:
    """Return (local_tag, remote_tag, remote_matches_checkout) for a
    target/arch/variant.

    Both tags strip the ``rel-`` and ``<target>-<arch>-`` prefixes so
    only the bit that actually varies shows up in the table.  ``-``
    means "nothing" built/published; ``?`` means GitHub was
    unreachable.  The remote release is the one fetch would take: the
    one keyed with this checkout's inputs when there is one (see
    release_tags.pick_release).  The third value is True for that
    match, False for a release keyed with other inputs, None when the
    release has no key or there is none.

    For non-base variants, only releases that ship a
    ``manifest-*-<variant>.json`` asset are considered; base lookups
    reject any asset that has a variant-ish suffix so a mofed
    publish doesn't satisfy a base query.  (Matches the filter logic
    in _find_release_url so `target list`, `target fetch`, and
    `target show` agree on what's available.)
    """
    from ltvm_pkg.cli.util import read_release_tag, released_kvers
    from ltvm_pkg.release_tags import (
        KEYED_PREFIX,
        Publisher,
        manifest_names,
        pick_release,
        selectable,
        tag_is_for,
        tag_key,
    )

    prefix = f"{target}-{arch}-"

    def _trim(tag: str) -> str:
        if tag.startswith(KEYED_PREFIX):
            tag = tag[len(KEYED_PREFIX) :]
        return tag[len(prefix) :] if tag.startswith(prefix) else tag

    # Release tags are recorded per (kernel, variant), so this is an
    # exact lookup -- no need to guess from a single arch-wide tag
    # whether it happened to be written by a variant fetch or for a
    # different kernel.
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    tag_root = ARTIFACTS_DIR / target / arch
    kvers = released_kvers(tag_root, target, arch, variant)
    if kernel_signature:
        kvers = [k for k in kvers if kernel_signature in k]
    raw_local = (
        read_release_tag(tag_root, target, arch, kvers[-1], variant)
        if kvers
        else ""
    )
    local = _trim(raw_local) if raw_local else "-"

    matched: bool | None = None
    if all_releases is None:
        remote = "?"
    else:
        from ltvm_pkg.release_package import _declared_variant_names

        known_variants = _declared_variant_names(target, arch)
        arch_match = f"-{arch}-"
        remote = "-"
        candidates: list[tuple[str, str, Publisher]] = []
        names: dict = {}
        for rel in selectable(all_releases):
            tag = rel.get("tag_name", "")
            if not tag_is_for(tag, target):
                continue
            # The same rules _find_release_url uses, so list/fetch/show
            # agree on availability: a release whose notes name its
            # kernel and variant by them, any other by a manifest asset
            # matching the variant and the kernel's signature.
            notes = Publisher.of(rel)
            fits = _cli_attr("_named_fits")(
                notes, target, arch, variant, kernel, names
            )
            if fits is False:
                continue
            if fits and len(manifest_names(rel)) != 1:
                continue
            manifest_match = ""
            for a in rel.get("assets", []):
                name = a.get("name", "")
                if not name.startswith(f"manifest-{target}{arch_match}"):
                    continue
                if not name.endswith(".json"):
                    continue
                if fits is None:
                    if variant == "base":
                        if not _cli_attr("_is_base_stem")(
                            name[: -len(".json")], known_variants
                        ):
                            continue
                    elif not name.endswith(f"-{variant}.json"):
                        continue
                manifest_match = name[: -len(".json")]
                break
            if not manifest_match:
                continue
            by_name = fits is None or kernel is None
            if (
                by_name
                and kernel_signature
                and not _cli_attr("_release_matches_kernel")(
                    rel, kernel_signature, arch
                )
            ):
                continue
            candidates.append((tag, manifest_match, notes))

        def _expected(i: int) -> str | None:
            k = (
                candidates[i][2].kernel
                or kernel
                or _cli_attr("_fetched_kernel_name")(
                    target, candidates[i][1], arch
                )
            )
            key: str | None = _cli_attr("_checkout_key")(
                target, arch, k, variant, memo
            )
            return key

        pick = pick_release(
            [c[0] for c in candidates],
            [c[2] for c in candidates],
            _expected,
            None,
        )
        if pick.index is not None:
            remote = _trim(candidates[pick.index][0])
            matched = (
                True
                if pick.matched
                else (False if tag_key(candidates[pick.index][0]) else None)
            )

    return (local, remote, matched)


def _variant_suffix_in_tag(tag: str) -> str | None:
    """Heuristic: does ``tag`` look like it ends with ``-<variant>``?

    A bare kver (digits+dots+underscore) returns None;
    ``rocky9-x86_64-...-mofed`` returns ``"mofed"``.

    _release_status no longer needs this -- release tags are recorded
    per (kernel, variant), so which variant wrote one is a fact rather
    than a guess.  Kept for the legacy-tag migration in cli.util, which
    has only the tag text to go on.
    """
    last = tag.rsplit("-", 1)[-1]
    if last and not any(ch.isdigit() for ch in last):
        return last
    return None


def _filter_rows(
    rows: list[dict[str, Any]],
    scope: str | None,
) -> list[dict[str, Any]]:
    """Apply the ``local`` / ``remote`` filter to the row list.

    Drops variant rows that don't match, and only keeps a kernel
    header row when at least one variant row beneath it survives
    (so empty kernel sections don't linger).  Error rows (no
    ``kernel`` key) pass through unchanged -- the user should still
    see parse failures.
    """
    if scope is None:
        return rows

    def keep(r: dict[str, Any]) -> bool:
        if scope == "local":
            return bool(r.get("built"))
        # scope == "remote": '-' = no release, '?' = unreachable,
        # anything else is a real release tag.
        return r.get("remote_release") not in (None, "-", "?")

    kept: list[dict[str, Any]] = []
    pending_header: dict[str, Any] | None = None
    for r in rows:
        if "kernel" not in r:
            kept.append(r)
            pending_header = None
            continue
        if r["variant"] is None:
            pending_header = r
            continue
        if keep(r):
            if pending_header is not None:
                kept.append(pending_header)
                pending_header = None
            kept.append(r)
    return kept


def cmd_targets(args: argparse.Namespace) -> int:
    use_json = args.json
    scope = getattr(args, "list_filter", None)
    names = _cli_attr("list_targets")()

    # One API call is enough to answer every row -- releases list is
    # target-agnostic, we just filter client-side.  Network failure
    # degrades to "?" in the Remote column rather than aborting.
    all_releases: list | None
    try:
        resp = _cli_attr("_gh_api")("releases")
        all_releases = resp if isinstance(resp, list) else [resp]
    except Exception as e:
        _warn_no_releases(e)
        all_releases = None

    # Pick which arches to render per target: every arch the target
    # actually exists for -- arches with local artifacts on disk AND
    # arches that have a published (remote) release.  Without the remote
    # half, a target published only for x86_64 rendered under the host
    # arch (e.g. aarch64) with every cell dashed, hiding its real x86_64
    # release.  --arch pins to a single arch.  A target with nothing
    # built or published anywhere falls back to the host arch so it still
    # shows one row inviting a local build.
    from ltvm_pkg.cli.util import host_arch
    from ltvm_pkg.release_tags import selectable, split_tag
    from ltvm_pkg.storage import storage_fields
    from ltvm_pkg.target_config import ARTIFACTS_DIR

    explicit_arch = getattr(args, "arch", None)
    host_a = host_arch()
    _KNOWN_ARCHES = ("x86_64", "aarch64")

    def _declared_arch(target_name: str) -> str:
        """The target's own arch from targets.yaml, else the host's."""
        try:
            return str(_cli_attr("TargetConfig")(target_name).arch)
        except Exception:
            return host_a

    def _archs_for(target_name: str) -> list[str]:
        if explicit_arch:
            return [explicit_arch]
        archs: set[str] = set()
        # arches with local build artifacts
        target_root = ARTIFACTS_DIR / target_name
        if target_root.is_dir():
            for entry in target_root.iterdir():
                if entry.is_dir() and (entry / "kernels").is_dir():
                    archs.add(entry.name)
        # arches with a published release (tag "<target>-<arch>-...",
        # or the same inside "rel-...-<key>")
        for rel in selectable(all_releases or []):
            tag = split_tag(rel.get("tag_name", ""))[0]
            for a in _KNOWN_ARCHES:
                if tag.startswith(f"{target_name}-{a}-"):
                    archs.add(a)
        # Nothing anywhere -- show the target's declared arch so it
        # still lists one row (available action: build it here).
        # Falling back to the host arch instead rendered aarch64-only
        # targets like rocky9-64k as "(x86_64)" on an x86_64 host,
        # contradicting targets.yaml and the row's own build hint.
        if not archs:
            archs.add(_declared_arch(target_name))
        return sorted(archs)

    TargetConfig = _cli_attr("TargetConfig")
    rows: list[dict[str, Any]] = []
    key_memo: dict = {}
    for name in names:
        for arch in _archs_for(name):
            try:
                tc = TargetConfig(name, arch=arch)
            except ValueError as e:
                rows.append({"name": name, "error": f"error: {e}"})
                continue
            declared = tc.declared_kernels()
            declared_variants = ["base", *tc.declared_variants()]
            # storage/cold_path: archived by `ltvm target archive`, as
            # `build status` reports it.  Per arch dir, on every row.
            where = storage_fields(tc.output_dir)
            for kname in declared:
                signature = _cli_attr("_kernel_release_signature")(kname)
                # Emit one header-style row per kernel with blank Variants;
                # each variant then gets its own row below so "base" reads
                # explicitly alongside any declared variants (instead of
                # being the implicit interpretation of the kernel row).
                rows.append(
                    {
                        "name": name,
                        "arch": tc.arch,
                        "status": tc.status,
                        "os_name": tc.os_name,
                        "os_version": tc.os_version,
                        "kernel": kname,
                        "variant": None,  # header row
                        "is_default": kname == tc.default_kernel,
                        "server": tc.lustre_mode != LustreMode.CLIENT,
                        "default_kernel": tc.default_kernel,
                        "lustre_mode": tc.lustre_mode.value,
                        "available": "",
                        "built": False,
                        "local_release": "-",
                        "remote_release": "-",
                        "remote_matches_checkout": None,
                        **where,
                    }
                )
                for variant in declared_variants:
                    # Honor variant kernel-pin: a pinned variant only
                    # surfaces under its single declared kernel (see
                    # lustre_test_vms_v2-stp).
                    if variant != "base" and kname not in tc.applicable_kernels(
                        variant
                    ):
                        continue
                    local, remote, remote_match = _release_status_full(
                        name,
                        tc.arch,
                        all_releases,
                        kernel_signature=signature,
                        variant=variant,
                        kernel=kname,
                        memo=key_memo,
                    )
                    # "Built" here = a variant-specific image meta exists on
                    # disk.  The kernel meta is variant-independent, so
                    # checking image.meta is a better proxy for "this
                    # variant is actually ready to run on this kernel".
                    if variant == "base":
                        built = tc.meta_path("kernel", kname).exists()
                    else:
                        img_meta = (
                            tc.image_output_dir(kname, variant=variant)
                            / "meta.json"
                        )
                        built = img_meta.exists()

                    # A built image can still be Lustre-less (happens when
                    # someone ran `ltvm build image --no-lustre` during
                    # iteration, or when the target is client-only and
                    # Lustre wasn't baked).  `ltvm create` picks the base
                    # image verbatim, so a Lustre-less image produces a VM
                    # that can't mount anything -- the precise failure mode
                    # the user hit with `pafvm`.  Record the miss so the
                    # renderer can flag it.
                    lustre_missing = False
                    if built:
                        img_meta_path = (
                            tc.image_output_dir(kname, variant=variant)
                            / "meta.json"
                        )
                        try:
                            meta_doc = _cli_attr("load_meta_safe")(
                                img_meta_path
                            )
                        except Exception:
                            meta_doc = None
                        if meta_doc is not None:
                            # Only the image meta carries these fields; kernel
                            # meta does not.  Treat None/empty as "missing".
                            lv = meta_doc.get("lustre_version")
                            wl = meta_doc.get("with_lustre")
                            lustre_missing = not (lv or wl)

                    if built:
                        avail = "ready"
                    elif remote not in ("-", "?"):
                        avail = "fetch"
                    else:
                        avail = "build"
                    behind = (
                        local not in ("-", "?")
                        and remote not in ("-", "?")
                        and local != remote
                    )
                    if behind:
                        avail = f"{avail}!"
                    rows.append(
                        {
                            "name": name,
                            "arch": tc.arch,
                            "status": tc.status,
                            "kernel": kname,
                            "variant": variant,
                            # Default is a per-kernel property; attach it to
                            # the kernel's header row only so JSON consumers
                            # can match `is_default==True` to "exactly one
                            # default kernel".
                            "is_default": False,
                            "server": tc.lustre_mode != LustreMode.CLIENT,
                            "default_kernel": tc.default_kernel,
                            "lustre_mode": tc.lustre_mode.value,
                            "available": avail,
                            "built": built,
                            "local_release": local,
                            "remote_release": remote,
                            "remote_matches_checkout": remote_match,
                            "lustre_missing": lustre_missing,
                            **where,
                        }
                    )

    # Preserve the pre-filter GH-unreachable signal so a `list remote`
    # with no hits on unreachable network doesn't look indistinguishable
    # from "nothing is published".
    gh_unreachable = all_releases is None
    rows = _filter_rows(rows, scope)

    if use_json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK

    if not rows:
        if scope == "local":
            print("No targets with local builds.")
        elif scope == "remote":
            if gh_unreachable:
                print(
                    "remote status unknown; "
                    "try `ltvm target list` without a filter"
                )
            else:
                print("No targets with published remote releases.")
        else:
            print("No targets configured.")
        return EXIT_OK

    # ---- Text renderer: one block per (target, arch) ----
    #
    # The old flat table doubled every kernel with a "base" sub-row and
    # parked the check-mark columns four columns away from what they
    # qualified.  Blocks read top-down instead: a header line names the
    # target and says in words what it is; each kernel is ONE line with
    # its status cells adjacent; non-base variants indent beneath the
    # kernels they apply to.  "base" is the kernel line itself and is
    # never printed as a row.
    _MODE_HUMAN = {
        "server_ldiskfs": "Lustre server (ldiskfs backend)",
        "server_zfs": "Lustre server (ZFS backend)",
        "client": "Lustre client only",
    }
    CHECK = "✓"
    has_experimental = False
    has_behind = False
    has_unreachable = False
    has_no_lustre = False
    has_cold = False
    has_keyed: set[bool] = set()

    def _cells(r: dict[str, Any]) -> tuple[str, str, str]:
        """Local / Remote / State cells for a variant row."""
        nonlocal has_behind, has_unreachable, has_no_lustre
        local_col = CHECK if r["built"] else "-"
        remote_raw = r["remote_release"]
        if remote_raw == "?":
            remote_col = "?"
            has_unreachable = True
        elif remote_raw == "-":
            remote_col = "-"
        else:
            remote_col = CHECK
            # '✓=' keyed with this checkout's inputs, '✓~' with others.
            match = r.get("remote_matches_checkout")
            if match is not None:
                remote_col += "=" if match else "~"
                has_keyed.add(bool(match))
        if (
            r["built"]
            and r["local_release"] not in ("-", "?")
            and remote_raw not in ("-", "?")
            and r["local_release"] != remote_raw
        ):
            local_col = f"{CHECK}!"
            has_behind = True
        # '✓*' -> image is built but has no Lustre baked in.
        # Stacks with the '✓!' behind marker.
        if r.get("lustre_missing") and local_col.startswith(CHECK):
            local_col = f"{local_col}*"
            has_no_lustre = True
        return local_col, remote_col, r.get("available", "")

    # Group rows into (target, arch) blocks, preserving order.  Each
    # block holds kernel entries; each entry holds its base row (the
    # kernel line) and any non-base variant rows (indented lines).
    blocks: list[dict[str, Any]] = []
    cur_block: dict[str, Any] | None = None
    cur_kernel: dict[str, Any] | None = None
    for r in rows:
        if "kernel" not in r:
            blocks.append({"error": r})
            cur_block = None
            cur_kernel = None
            continue
        key = (r["name"], r["arch"])
        if cur_block is None or cur_block["key"] != key:
            cur_block = {"key": key, "meta": r, "kernels": []}
            cur_kernel = None
            blocks.append(cur_block)
        if r["variant"] is None:
            cur_kernel = {"header": r, "base": None, "variants": []}
            cur_block["kernels"].append(cur_kernel)
            continue
        # Variant rows normally follow their kernel's header row, but a
        # local/remote scope filter can drop the header -- resynthesize
        # an entry from the variant row itself in that case.
        if cur_kernel is None or cur_kernel["header"]["kernel"] != r["kernel"]:
            cur_kernel = {"header": r, "base": None, "variants": []}
            cur_block["kernels"].append(cur_kernel)
        if r["variant"] == "base":
            cur_kernel["base"] = r
        else:
            cur_kernel["variants"].append(r)

    # Arch scoping: text output shows only the host arch by default --
    # other arches collapse into a closing note instead of interleaving
    # with the blocks the user actually runs here.  --all-arches (or an
    # explicit --arch) widens the view; JSON always carries all rows.
    all_arches = bool(getattr(args, "all_arches", False))
    show_all = all_arches or explicit_arch is not None
    error_blocks = [b for b in blocks if "error" in b]
    real_blocks = [b for b in blocks if "error" not in b]
    hidden: list[tuple[str, str]] = []
    if not show_all:
        kept_blocks = []
        for blk in real_blocks:
            if blk["key"][1] == host_a:
                kept_blocks.append(blk)
            else:
                hidden.append(blk["key"])
        real_blocks = kept_blocks

    # Kernel-presence filter: by default only kernels that exist
    # somewhere -- built locally or published remotely -- get a row;
    # the full declared list is theory, not state, and drowns the
    # signal.  --all-kernels restores it.  Skipped when a local/remote
    # scope is active (already an explicit filter) and when GitHub is
    # unreachable (remote presence unknowable; hiding everything
    # unbuilt would read as "no kernels at all").
    all_kernels = bool(getattr(args, "all_kernels", False))
    hidden_kernels = 0
    if not all_kernels and scope is None and not gh_unreachable:

        def _row_present(vr: dict[str, Any] | None) -> bool:
            if vr is None:
                return False
            return bool(vr.get("built")) or (
                vr.get("remote_release") not in (None, "-", "?")
            )

        def _present(entry: dict[str, Any]) -> bool:
            return _row_present(entry["base"]) or any(
                _row_present(v) for v in entry["variants"]
            )

        for blk in real_blocks:
            kept = [e for e in blk["kernels"] if _present(e)]
            blk["hidden_kernels"] = len(blk["kernels"]) - len(kept)
            hidden_kernels += blk["hidden_kernels"]
            blk["kernels"] = kept
            # Same rule for variant rows under a surviving kernel:
            # a variant with nothing local or remote is theory, not
            # state (matches build status, which only rows variants
            # that are actually built).
            for krow in kept:
                krow["variants"] = [
                    v for v in krow["variants"] if _row_present(v)
                ]

    # Never interleave arches: render one section per arch, each with
    # its own heading when more than one arch is shown.
    arches_present = sorted({b["key"][1] for b in real_blocks})
    sectioned = len(arches_present) > 1

    ordered: list[dict[str, Any]] = list(error_blocks)
    for a in arches_present:
        ordered.extend(b for b in real_blocks if b["key"][1] == a)

    first = True
    prev_arch: str | None = None
    for blk in ordered:
        if not first:
            print()
        first = False
        if "error" in blk:
            # Not `e`: the `except ValueError as e` earlier in this
            # function deletes that name at block exit.
            errblk = blk["error"]
            print(f"{errblk['name']}: {errblk.get('error', '')}")
            continue
        if sectioned and blk["key"][1] != prev_arch:
            prev_arch = blk["key"][1]
            print(f"===== {prev_arch} =====")
            print()
        meta = blk["meta"]
        marker = "*" if meta["status"] != "working" else ""
        if marker:
            has_experimental = True
        mode_h = _MODE_HUMAN.get(meta["lustre_mode"], meta["lustre_mode"])
        os_bits = " ".join(
            str(meta[k]) for k in ("os_name", "os_version") if meta.get(k)
        )
        os_part = f", {os_bits}" if os_bits else ""
        cold_tag = ""
        if meta.get("storage") == "cold":
            cold_tag = " [cold]"
            has_cold = True
        print(
            f"{meta['name']}{marker} ({meta['arch']}) -- "
            f"{mode_h}{os_part}{cold_tag}"
        )
        if cold_tag:
            print(f"  archived in {meta['cold_path']}")
        if not blk["kernels"]:
            n = blk.get("hidden_kernels", 0)
            print(
                f"  (nothing built or published; {n} declared "
                f"kernel(s) -- `ltvm target list --all-kernels`)"
            )
            continue
        print(f"  {'Kernel':<28} {'Local':<7} {'Remote':<7} State")
        for entry in blk["kernels"]:
            hdr_row = entry["header"]
            kname = hdr_row["kernel"]
            is_default = hdr_row["is_default"] or kname == hdr_row.get(
                "default_kernel"
            )
            label = f"{kname} (default)" if is_default else kname
            if entry["base"] is not None:
                local_col, remote_col, state = _cells(entry["base"])
            else:
                # Base row filtered out by a local/remote scope: still
                # print the kernel line as context for its variants.
                local_col, remote_col, state = "-", "-", ""
            print(f"  {label:<28} {local_col:<7} {remote_col:<7} {state}")
            for vr in entry["variants"]:
                local_col, remote_col, state = _cells(vr)
                print(
                    f"    {vr['variant']:<26} {local_col:<7} {remote_col:<7} "
                    f"{state}"
                )

    print()
    print(
        f"Local = built on this machine, Remote = published release; "
        f"{CHECK} yes, - no"
    )
    print(
        "State: ready = usable now | fetch = prebuilt available "
        "(`ltvm target fetch <target>`) | build = build locally "
        "(`ltvm build all <target>`)"
    )
    if has_experimental:
        print("* experimental -- may not build or boot cleanly")
    if has_unreachable:
        print("? remote status unknown")
    if True in has_keyed:
        print(f"{CHECK}= release built from this checkout's inputs")
    if False in has_keyed:
        print(
            f"{CHECK}~ release built from other inputs than this "
            f"checkout's (`ltvm build status` shows it stale)"
        )
    if has_behind:
        print(
            "✓! = local copy differs from latest release -- "
            "`sudo ltvm target fetch --replace <target>` to refresh"
        )
    if has_cold:
        print(
            "[cold] = archived to cold storage, usable but slower -- "
            "`ltvm target restore <target> --arch <arch>` brings it back"
        )
    if has_no_lustre:
        print(
            "✓* = image does NOT have Lustre baked in.  Lustre "
            "must be installed (`ltvm deploy-lustre`) before this "
            "image can use Lustre, or rebuild with `ltvm build "
            "image <target> --lustre-tree <path>` (drop "
            "--no-lustre) or `ltvm target fetch <target>`."
        )
    if hidden:
        other_arches = ", ".join(sorted({a for _, a in hidden}))
        print()
        print(
            f"Note: {len(hidden)} listing(s) for other arches "
            f"({other_arches}) hidden -- "
            f"`ltvm target list --all-arches` shows them."
        )
    if hidden_kernels:
        print()
        print(
            f"Note: {hidden_kernels} declared kernel(s) with no local "
            f"build or published release hidden -- "
            f"`ltvm target list --all-kernels` shows them."
        )
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommand: target show (one-target detail view)
# ------------------------------------------------------------------


def _built_zfs_versions(tc: Any, kernel: str) -> list[str]:
    """ZFS versions already built against ``kernel``.

    Reported per kernel because that is how the artifact is keyed --
    a ZFS built for one kernel is useless to another.  Empty for every
    target nobody has passed --zfs for, which is the normal state.
    """
    try:
        zfs_root = tc.kernel_output_dir(kernel) / "zfs"
    except ValueError:
        # resolve_kernel rejects a kernel this target doesn't declare.
        return []
    if not zfs_root.is_dir():
        return []
    return sorted(d.name for d in zfs_root.iterdir() if d.is_dir())


def cmd_target_show(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    try:
        resp = _cli_attr("_gh_api")("releases")
        all_releases: list | None = resp if isinstance(resp, list) else [resp]
    except Exception as e:
        _warn_no_releases(e)
        all_releases = None

    kernels: list[dict[str, Any]] = []
    for kname in tc.declared_kernels():
        signature = _cli_attr("_kernel_release_signature")(kname)
        local, remote, remote_match = _release_status_full(
            tc.name,
            tc.arch,
            all_releases,
            kernel_signature=signature,
            kernel=kname,
        )
        built = tc.meta_path("kernel", kname).exists()
        if built:
            avail = "ready"
        elif remote not in ("-", "?"):
            avail = "fetch"
        else:
            avail = "build"
        kernels.append(
            {
                "kernel": kname,
                "is_default": kname == tc.default_kernel,
                "available": avail,
                "built": built,
                "local_release": local,
                "remote_release": remote,
                "remote_matches_checkout": remote_match,
                "zfs_built": _built_zfs_versions(tc, kname),
            }
        )

    payload = {
        "name": tc.name,
        "status": tc.status,
        "arch": tc.arch,
        "os_family": tc.os_family,
        "os_name": tc.os_name,
        "os_version": tc.os_version,
        "container_image": tc.container_image,
        "lustre_mode": tc.lustre_mode.value,
        "zfs_version": tc.zfs_version,
        "default_mem": tc.default_mem,
        "default_kernel": tc.default_kernel,
        "kernels": kernels,
        "output_dir": str(tc.output_dir),
    }

    if use_json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK

    print(
        f"target:           {payload['name']}"
        + (f"  ({payload['status']})" if payload["status"] != "working" else "")
    )
    print(f"arch:             {payload['arch']}")
    print(
        f"os:               {payload['os_family']} / "
        f"{payload['os_name']} {payload['os_version']}"
    )
    print(f"container image:  {payload['container_image']}")
    print(f"lustre mode:      {payload['lustre_mode']}")
    if payload["zfs_version"]:
        print(f"zfs version:      {payload['zfs_version']}  (on --zfs)")
    print(f"default mem:      {payload['default_mem']} MB")
    print(f"output dir:       {payload['output_dir']}")
    print()
    print("kernels:")
    for k in kernels:
        mark = "  (default)" if k["is_default"] else ""
        print(f"  {k['available']:<8} {k['kernel']}{mark}")
        if k["local_release"] != "-":
            print(f"            local:  {k['local_release']}")
        if k["remote_release"] not in ("-", "?"):
            note = {
                True: " (built from this checkout's inputs)",
                False: " (built from other inputs)",
            }.get(k["remote_matches_checkout"], "")
            print(f"            remote: {k['remote_release']}{note}")
        if k["zfs_built"]:
            print(f"            zfs:    {', '.join(k['zfs_built'])}")
    return EXIT_OK


# ------------------------------------------------------------------
# Subcommands: target archive / restore (hot and cold storage)
# ------------------------------------------------------------------


def _move_target(args: argparse.Namespace, *, to_cold: bool) -> int:
    """Move a target's arch dirs between hot and cold storage."""
    import sys

    from ltvm_pkg import storage

    use_json = args.json
    verb = "archive" if to_cold else "restore"
    if not args.target:
        return _error(
            f"target required (e.g. ltvm target {verb} rocky8)", use_json
        )
    # Progress goes to stderr under --json so stdout stays one document.
    out = sys.stderr if use_json else sys.stdout
    try:
        moves = storage.move_target(
            args.target,
            getattr(args, "arch", None),
            to_cold=to_cold,
            force=bool(getattr(args, "force", False)),
            say=lambda line: print(line, file=out, flush=True),
        )
    except storage.StorageError as e:
        return _error(str(e), use_json)
    if use_json:
        _output(
            {
                "target": args.target,
                "action": verb,
                "moved": [
                    {
                        "arch": m.arch,
                        "from": str(m.src),
                        "to": str(m.dest),
                        "bytes": m.bytes,
                        "vms": sorted({r.vm for r in m.refs}),
                        "repointed": [
                            {"vm": r.vm, "what": r.what, "path": new}
                            for r, new in m.repoint
                        ],
                        "warning": m.warning,
                    }
                    for m in moves
                ],
            },
            use_json,
        )
    return EXIT_ERROR if any(m.warning for m in moves) else EXIT_OK


def cmd_target_archive(args: argparse.Namespace) -> int:
    return _move_target(args, to_cold=True)


def cmd_target_restore(args: argparse.Namespace) -> int:
    return _move_target(args, to_cold=False)


# ------------------------------------------------------------------
# Subcommand: target export (bootable-disk packaging)
# ------------------------------------------------------------------

# Output extension per --format.  "gce" is a tarball, not a disk.
_EXPORT_EXT = {"qcow2": "qcow2", "raw": "raw", "gce": "tar.gz"}


def cmd_target_export(args: argparse.Namespace) -> int:
    use_json = args.json

    tc, terr = _load_target_args(args, use_json)
    if terr is not None:
        return terr
    assert tc is not None

    # losetup + mount need root; prime sudo up front (single password
    # prompt) instead of demanding the whole command run under sudo.
    # JSON mode skips the prompt since interactive auth would clobber
    # the JSON stream -- sudo_run will then prompt mid-flow if needed,
    # which is acceptable for the structured-output path.
    if not use_json:
        from ltvm_pkg.priv import sudo_prime

        sudo_prime("ltvm target export needs root for losetup/mount")

    from ltvm_pkg.cli.util import _print_target_header
    from ltvm_pkg.image_export import export_image

    kernel = getattr(args, "kernel", None)
    kernel_name = tc.resolve_kernel(kernel)
    fmt = args.format
    ext = _EXPORT_EXT[fmt]

    if not use_json:
        _print_target_header(
            tc,
            kernel=kernel,
            variant=getattr(args, "variant", None) or "base",
            action="Exporting",
        )
    if args.output:
        out = Path(args.output).expanduser().resolve()
    else:
        stem = "gce" if fmt == "gce" else "bootable"
        out = tc.image_output_dir(kernel) / f"{stem}-{kernel_name}.{ext}"

    ssh_key = getattr(args, "ssh_key", None)
    info: dict[str, object] = {}
    try:
        result = export_image(
            tc,
            kernel,
            out,
            image_format=fmt,
            force=args.force,
            disk_size_gb=getattr(args, "disk_size_gb", None),
            ssh_key=Path(ssh_key).expanduser() if ssh_key else None,
            info=info,
        )
    except FileExistsError as e:
        return _error(str(e), use_json, hint="Re-run with --force to overwrite")
    except (FileNotFoundError, RuntimeError, ValueError) as e:
        return _error(str(e), use_json)

    payload = {
        "target": tc.name,
        "kernel": kernel_name,
        "format": fmt,
        "path": str(result),
        "size_mb": round(result.stat().st_size / (1024 * 1024), 1),
    }
    raw_features = info.get("guest_os_features", [])
    features = (
        [str(f) for f in raw_features] if isinstance(raw_features, list) else []
    )
    if fmt == "gce":
        payload["guest_agent"] = bool(info.get("guest_agent", False))
        payload["guest_os_features"] = features
    _output(payload, use_json)
    if fmt == "gce" and not use_json:
        _print_gce_next_steps(
            result,
            tc.name,
            kernel_name,
            have_ssh_key=ssh_key is not None,
            has_agent=bool(info.get("guest_agent", False)),
            features=features,
        )
    return EXIT_OK


def gce_image_name(target: str, kernel_name: str) -> str:
    """Derive a legal GCE image name from a target and kernel name.

    GCE requires ``[a-z]([-a-z0-9]*[a-z0-9])?`` and at most 63
    characters.  Kernel names carry both dots and underscores --
    ``6.12-rhel10.2-6.12.0-211.47.1.el10_2`` -- and only the dots used
    to be replaced, so the command this prints was rejected as given.
    """
    name = f"ltvm-{target}-{kernel_name}".lower()
    name = re.sub(r"[^a-z0-9-]", "-", name)
    name = re.sub(r"-{2,}", "-", name)
    return name[:63].rstrip("-")


def _print_gce_next_steps(
    asset: Path,
    target: str,
    kernel_name: str,
    have_ssh_key: bool,
    has_agent: bool = False,
    features: list[str] | None = None,
) -> None:
    """Print the upload/import commands, then how you will get in: via
    the guest agent's metadata keys if the image has it, else only a
    key baked in with --ssh-key.

    *features* must reach `images create`: without UEFI_COMPATIBLE GCE
    boots the image through legacy BIOS, and H4D's BIOS fallback cannot
    read its NVMe boot disk.
    """
    image_name = gce_image_name(target, kernel_name)
    print()
    print("Next steps (GCE):")
    print(f"  gcloud storage cp {asset} gs://YOUR_BUCKET/")
    print(f"  gcloud compute images create {image_name} \\")
    if features:
        print(f"      --guest-os-features={','.join(features)} \\")
    print(f"      --source-uri gs://YOUR_BUCKET/{asset.name}")
    print()
    print(
        "  Hardened for the cloud: password auth is off and root's empty\n"
        "  password is locked, so this image does NOT carry ltvm's "
        "passwordless\n"
        "  root over to GCE.  Key-based root SSH and the serial console "
        "still work."
    )
    if has_agent:
        print()
        print(
            "  The Google guest agent is installed, so `gcloud compute ssh "
            "<instance>`\n"
            "  works: it puts your key in metadata, and the agent creates "
            "your\n"
            "  account and makes it a sudoer.  Log in as yourself, not root."
        )
    elif not have_ssh_key:
        print()
        print(
            "  WARNING: no --ssh-key was given, and this image ships no "
            "Google guest\n"
            "  agent, so GCE cannot inject your keys either -- with "
            "password auth\n"
            "  off you will only reach it over the serial console.  "
            "Build with\n"
            "  --variant gce for the agent, or re-export with\n"
            "  --ssh-key ~/.ssh/id_ed25519.pub to bake a key in."
        )


# ------------------------------------------------------------------
# Subcommand: validate (Lustre compatibility gate)
# ------------------------------------------------------------------


# Exit codes used by cmd_validate.  "refuse" is a first-class
# failure (1); "error" is reserved for parse / IO problems (2) so
# scripts can distinguish "Lustre says no" from "we couldn't even
# tell".
_VALIDATE_EXIT = {
    "ok": EXIT_OK,
    "best_effort": EXIT_OK,
    "refuse": EXIT_ERROR,
    "error": EXIT_NOT_FOUND,
}


def _validation_result_to_dict(r: ValidationResult) -> dict[str, Any]:
    return {
        "status": r.status,
        "mode": r.mode.value if r.mode is not None else None,
        "kernel_version": r.kernel_version,
        "matched_in": r.matched_in,
        "message": r.message,
    }


def cmd_validate(args: argparse.Namespace) -> int:
    use_json = args.json
    tc, err = _load_target_args(args, use_json)
    if err is not None:
        return err
    assert tc is not None

    # Default to cwd like every other --lustre-tree consumer does
    # (see _resolve_lustre_tree).  Previously this defaulted to
    # ~/lustre-release, which disagreed with `build all / kernel /
    # image / lustre`, `target publish` and surprised users
    # who had ``cd``'d into their tree.
    lustre_arg = getattr(args, "lustre_tree", None)
    lustre_tree, err_msg = _cli_attr("_resolve_lustre_tree")(lustre_arg)
    if err_msg:
        return _error(
            err_msg,
            use_json,
            hint="Run from a Lustre tree, or pass "
            "--lustre-tree /path/to/lustre-release",
        )
    assert lustre_tree is not None

    kernel = getattr(args, "kernel", None)
    resolved_kernel = tc.resolve_kernel(kernel)
    kbt = tc.kernel_output_dir(kernel=resolved_kernel) / "build-tree"
    result = _cli_attr("validate_target")(
        tc, lustre_tree, kernel_build_tree=kbt, kernel=resolved_kernel
    )
    exit_code = _VALIDATE_EXIT[result.status]
    force = args.force_compat

    if use_json:
        print(json.dumps(_validation_result_to_dict(result), indent=2))
    else:
        tag = f"[{result.status}]"
        if result.status == "refuse" and force:
            print(f"--force-compat: {tag} {result.message}")
        else:
            print(f"{tag} {result.message}")

    if result.status == "refuse" and force:
        return EXIT_OK
    return exit_code


# ------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------


def add_parsers(sub: Subparsers, shared: ParentParsers) -> None:
    """Register ``ltvm target`` and its actions."""
    target_parser = sub.add_parser(
        "target",
        parents=[shared.common],
        help="Target OS management "
        "(list/show/build/clean/delete/archive/restore/validate/fetch/export/"
        "publish/promote)",
    )
    target_sub = target_parser.add_subparsers(
        dest="target_action", metavar="<action>"
    )

    _add_list_parser(target_sub, shared.common)
    _add_show_parser(target_sub, shared.common)
    add_target_build_parser(target_sub, shared)
    add_target_clean_parser(target_sub, shared.common)
    add_delete_parser(target_sub, shared.common)
    _add_archive_parsers(target_sub, shared.common)
    _add_validate_parser(target_sub, shared)
    add_fetch_parser(target_sub, shared.common)
    _add_export_parser(target_sub, shared)
    add_publish_parser(target_sub, shared)
    add_promote_parser(target_sub, shared.common)

    def _target_no_action(args: argparse.Namespace) -> int:
        target_parser.print_help()
        return EXIT_ERROR

    target_parser.set_defaults(func=_target_no_action)


def _add_list_parser(
    target_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    tlp = target_sub.add_parser(
        "list",
        parents=[common],
        help="List configured target OSes",
    )
    tlp.add_argument(
        "list_filter",
        nargs="?",
        choices=["local", "remote"],
        default=None,
        metavar="[local|remote]",
        help="Only show rows with a local build (local) or a "
        "published remote release (remote)",
    )
    tlp.add_argument(
        "--all-arches",
        action="store_true",
        help="Show every architecture in separate sections "
        "(default: only the host arch, with a note about others; "
        "JSON output always includes all arches)",
    )
    tlp.add_argument(
        "--all-kernels",
        action="store_true",
        help="Show every declared kernel (default: only kernels that "
        "are built locally or published remotely; JSON output always "
        "includes all kernels)",
    )
    tlp.set_defaults(func=cmd_targets)


def _add_show_parser(
    target_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    tshp = target_sub.add_parser(
        "show",
        parents=[common],
        help="Show details for one target",
    )
    _add_target_arg(tshp, required=True)
    tshp.set_defaults(func=cmd_target_show)


def _add_archive_parsers(
    target_sub: Subparsers, common: argparse.ArgumentParser
) -> None:
    """Register ``ltvm target archive`` and ``restore``."""
    tarp = target_sub.add_parser(
        "archive",
        parents=[common],
        help="Move a target's artifacts to cold storage, leaving a symlink",
        description="Move <hot>/<target>/<arch> (every arch without "
        "--arch) to the same path under [storage] cold in /etc/ltvm.conf "
        "and leave a symlink, so everything that names the old path keeps "
        "working.  Refused while a VM uses the artifacts; --force goes "
        "ahead for stopped VMs, never running ones.",
    )
    _add_target_arg(tarp, required=True)
    tarp.add_argument(
        "--force",
        action="store_true",
        help="Archive even though stopped VMs use the artifacts (they "
        "keep working through the symlink)",
    )
    tarp.set_defaults(func=cmd_target_archive)

    trsp = target_sub.add_parser(
        "restore",
        parents=[common],
        help="Move an archived target back from cold storage",
        description="Move <cold>/<target>/<arch> (every arch without "
        "--arch) back to the hot artifacts directory, replacing the "
        "symlink archive left.  Refused while a VM uses the artifacts; "
        "--force goes ahead for stopped VMs, repointing any that name "
        "the cold path.",
    )
    _add_target_arg(trsp, required=True)
    trsp.add_argument(
        "--force",
        action="store_true",
        help="Restore even though stopped VMs use the artifacts, "
        "repointing the .info and overlay of any that name a cold path",
    )
    trsp.set_defaults(func=cmd_target_restore)


def _add_validate_parser(target_sub: Subparsers, shared: ParentParsers) -> None:
    tvp = target_sub.add_parser(
        "validate",
        parents=[shared.common, shared.force_compat],
        help="Check Lustre-tree compatibility for a target (read-only)",
    )
    _add_target_arg(tvp, required=True)
    tvp.add_argument(
        "--lustre-tree",
        help="Path to Lustre source tree (default: cwd)",
    )
    _tvp_kernel = tvp.add_argument(
        "--kernel",
        help="Kernel to validate (default: from targets.yaml)",
    )
    _tvp_kernel.completer = complete_kernels  # type: ignore[attr-defined]
    tvp.set_defaults(func=cmd_validate)


def _add_export_parser(target_sub: Subparsers, shared: ParentParsers) -> None:
    # export (bootable-disk packaging for non-ltvm users)
    tep = target_sub.add_parser(
        "export",
        parents=[shared.common, shared.kernel, shared.variant],
        help="Export base.ext4 + kernel as a bootable qcow2/raw disk, "
        "or a Google Compute Engine image (--format gce)",
    )
    _add_target_arg(tep, required=True)
    tep.add_argument(
        "--output",
        "-o",
        default=None,
        help="Output file (default: "
        "artifacts/<target>/<arch>/images/<kernel>/bootable-<kernel>.<ext>; "
        "gce-<kernel>.tar.gz for --format gce)",
    )
    tep.add_argument(
        "--format",
        choices=["qcow2", "raw", "gce"],
        default="qcow2",
        help="Output format (default: qcow2).  'gce' writes the "
        "disk.raw tar.gz that Google Compute Engine's custom-image "
        "import expects, and configures the guest for DHCP.",
    )
    tep.add_argument(
        "--disk-size-gb",
        dest="disk_size_gb",
        type=int,
        default=None,
        help="Grow the exported disk to this many GiB instead of "
        "sizing it to the rootfs.  Must be at least as large as the "
        "rootfs needs.  A minimum, not a limit: the root partition "
        "grows at boot to fill any larger disk it is given.",
    )
    tep.add_argument(
        "--ssh-key",
        dest="ssh_key",
        default=None,
        help="Public key file to append to root's authorized_keys "
        "inside the image.  Recommended for --format gce, whose metadata "
        "key injection needs the guest agent that only the gce variant "
        "(--variant gce) ships.",
    )
    tep.add_argument(
        "--force",
        action="store_true",
        help="Overwrite --output if it already exists",
    )
    tep.set_defaults(func=cmd_target_export)
