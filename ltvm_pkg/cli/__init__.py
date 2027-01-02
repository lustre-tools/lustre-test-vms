"""Command implementations for ltvm CLI.

Each cmd_* function takes an argparse.Namespace and returns an int
exit code.  They live in per-concern submodules (util, build, targets,
fetch, deploy, cluster, suite, vm, setup).

``from ltvm_pkg.cli import cmd_build_all`` works for every name in _FROM,
and so does patching it here (``patch.object(cli_mod, "X")``).  A name is
looked up in its module when it is used, so that a command loads only the
modules it needs: loading all of them takes longer than most commands run.
"""

from __future__ import annotations

import importlib
import os
from typing import Any

# GitHub repo for release downloads.  Override with LTVM_GITHUB_REPO
# so a fork can use `ltvm fetch` / `ltvm publish` without editing
# source.
GITHUB_REPO = os.environ.get("LTVM_GITHUB_REPO", "lustre-tools/lustre-test-vms")

# The names that are here too, by the module that has them.
_FROM: dict[str, tuple[str, ...]] = {
    "ltvm_pkg.cli.bisect": (
        "cmd_bisect_commits",
        "cmd_bisect_resume",
        "cmd_bisect_status",
        "cmd_bisect_stop",
        "cmd_bisect_subtests",
    ),
    "ltvm_pkg.cli.build": (
        "_do_build_container",
        "_gate_lustre_validation",
        "_resolve_lustre_tree",
        "cmd_build_all",
        "cmd_build_container",
        "cmd_build_image",
        "cmd_build_kernel",
        "cmd_build_lustre",
        "cmd_build_mofed_kmods",
        "cmd_build_shell",
        "cmd_build_zfs",
        "cmd_clean",
        "cmd_status",
    ),
    "ltvm_pkg.cli.claim": (
        "cmd_claim",
        "cmd_release",
    ),
    "ltvm_pkg.cli.clean": ("cmd_prune",),
    "ltvm_pkg.cli.util": (
        "EXIT_ERROR",
        "EXIT_NOT_FOUND",
        "EXIT_OK",
        "_artifact_label",
        "_container_status",
        "_emit_error",
        "_error",
        "_load_target",
        "_load_target_args",
        "_maybe_print_traceback",
        "_output",
        "_print_target_header",
        "_qemu_ns",
        "_require_root",
    ),
    "ltvm_pkg.deploy": (
        "configure_fstype",
        "retire_stale_zfs",
    ),
    "ltvm_pkg.image_build": (
        "build_image",
        "build_image_base",
        "image_status",
    ),
    "ltvm_pkg.kernel_build": (
        "SrpmNotFoundError",
        "build_kernel",
        "kernel_status",
    ),
    "ltvm_pkg.lustre_build": (
        "build_lustre",
        "staging_path",
    ),
    "ltvm_pkg.lustre_compat": (
        "ValidationResult",
        "validate_target",
    ),
    "ltvm_pkg.paths": ("load_meta_safe",),
    "ltvm_pkg.release_package": (
        "fetch_target",
        "package_target",
        "snapshot_lustre",
    ),
    "ltvm_pkg.target_config": (
        "LustreMode",
        "TargetConfig",
        "list_targets",
    ),
    "ltvm_pkg.cli.check": ("cmd_build_check",),
    "ltvm_pkg.cli.cluster": (
        "cmd_cluster_create",
        "cmd_cluster_deploy",
        "cmd_cluster_destroy",
        "cmd_cluster_exec",
        "cmd_cluster_failback",
        "cmd_cluster_failover",
        "cmd_cluster_krb5",
        "cmd_cluster_list",
        "cmd_cluster_ssh",
        "cmd_cluster_start",
        "cmd_cluster_status",
        "cmd_cluster_stop",
    ),
    "ltvm_pkg.cli.deploy": ("cmd_deploy",),
    "ltvm_pkg.cli.fetch": (
        "_KVER_PREFIX_RE",
        "_RHEL_RE",
        "_checkout_key",
        "_fetched_kernel_name",
        "_find_release_url",
        "_gh_api",
        "_gh_draft_releases",
        "_gh_next_link",
        "_gh_release_delete",
        "_gh_release_info",
        "_gh_release_publish",
        "_gh_release_upload",
        "_is_base_stem",
        "_kernel_release_signature",
        "_list_releases",
        "_named_fits",
        "_publish_input_mismatches",
        "_release_matches_kernel",
        "cmd_delete",
        "cmd_fetch",
        "cmd_promote",
        "cmd_publish",
    ),
    "ltvm_pkg.cli.host": ("cmd_host_capacity",),
    "ltvm_pkg.cli.make": (
        "cmd_make_install",
        "cmd_make_reinstall",
        "cmd_make_uninstall",
    ),
    "ltvm_pkg.cli.mount": ("cmd_mount",),
    "ltvm_pkg.cli.release": ("cmd_build_release",),
    "ltvm_pkg.cli.setup": (
        "_current_version",
        "_git",
        "_ltvm_repo_root",
        "cmd_completion",
        "cmd_create",
        "cmd_destroy",
        "cmd_doctor",
        "cmd_setup",
        "cmd_skills",
        "cmd_uninstall",
        "cmd_update",
    ),
    "ltvm_pkg.cli.snapshot": (
        "cmd_cluster_restore",
        "cmd_cluster_snapshot",
    ),
    "ltvm_pkg.cli.suite": (
        "cmd_suite_collect",
        "cmd_suite_dial",
        "cmd_suite_flake",
        "cmd_suite_logs",
        "cmd_suite_needs",
        "cmd_suite_queue",
        "cmd_suite_results",
        "cmd_suite_run",
        "cmd_suite_status",
        "cmd_suite_timings",
        "cmd_suite_upgrade",
        "cmd_suite_waits",
    ),
    "ltvm_pkg.cli.targets": (
        "_VALIDATE_EXIT",
        "_release_status",
        "_release_status_full",
        "_validation_result_to_dict",
        "_variant_suffix_in_tag",
        "cmd_target_archive",
        "cmd_target_export",
        "cmd_target_restore",
        "cmd_target_show",
        "cmd_targets",
        "cmd_validate",
    ),
    "ltvm_pkg.cli.telemetry": ("cmd_telemetry",),
    "ltvm_pkg.cli.vm": (
        "cmd_console_log",
        "cmd_crash_collect",
        "cmd_exec",
        "cmd_list",
        "cmd_nmi",
        "cmd_restore",
        "cmd_snapshot",
        "cmd_vm_link",
        "cmd_vm_power",
        "cmd_vm_record",
        "cmd_vm_reimage",
        "cmd_vm_set",
        "cmd_vm_shmrdmad",
        "cmd_vm_start",
        "cmd_vm_stop",
    ),
}
_MODULE_OF = {name: module for module, names in _FROM.items() for name in names}


def __getattr__(name: str) -> Any:
    module = _MODULE_OF.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # Not kept here: it may be a test's stand-in.
    return getattr(importlib.import_module(module), name)
