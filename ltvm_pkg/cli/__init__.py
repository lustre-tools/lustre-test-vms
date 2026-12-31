"""Command implementations for ltvm CLI.

Each cmd_* function takes an argparse.Namespace and returns an int
exit code.  Implementation now lives in per-concern submodules
(util, build, targets, fetch, deploy, cluster, suite, vm, setup); this
package's __init__ re-exports every public name those submodules
expose so ``from ltvm_pkg.cli import cmd_build_all`` keeps working
and attribute-patching tests (``patch.object(cli_mod, "X")``) still
find every name they expect.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from ltvm_pkg import host_setup
from ltvm_pkg.cli.bisect import (
    cmd_bisect_commits,
    cmd_bisect_resume,
    cmd_bisect_status,
    cmd_bisect_stop,
    cmd_bisect_subtests,
)
from ltvm_pkg.cli.build import (
    _do_build_container,
    _gate_lustre_validation,
    _resolve_lustre_tree,
    cmd_build_all,
    cmd_build_container,
    cmd_build_image,
    cmd_build_kernel,
    cmd_build_lustre,
    cmd_build_mofed_kmods,
    cmd_build_shell,
    cmd_build_zfs,
    cmd_clean,
    cmd_status,
)
from ltvm_pkg.cli.claim import cmd_claim, cmd_release
from ltvm_pkg.cli.clean import cmd_prune
from ltvm_pkg.cli.util import (
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    _artifact_label,
    _container_status,
    _emit_error,
    _error,
    _load_target,
    _load_target_args,
    _maybe_print_traceback,
    _output,
    _print_target_header,
    _qemu_ns,
    _require_root,
)
from ltvm_pkg.deploy import (
    configure_fstype,
    deploy_to_vm,
    lustre_mount_vm,
    retire_stale_zfs,
    targets_unformatted,
)
from ltvm_pkg.image_build import build_image, build_image_base, image_status
from ltvm_pkg.kernel_build import (
    SrpmNotFoundError,
    build_kernel,
    kernel_status,
)
from ltvm_pkg.lustre_build import (
    _hash_file,
    _stamp_suffix,
    build_lustre,
    module_btf_possible,
    read_staging_meta,
    staging_path,
    vmlinux_id,
)
from ltvm_pkg.lustre_compat import ValidationResult, validate_target
from ltvm_pkg.paths import load_meta_safe
from ltvm_pkg.release_package import (
    fetch_target,
    package_target,
    snapshot_lustre,
)
from ltvm_pkg.target_config import LustreMode, TargetConfig, list_targets

# GitHub repo for release downloads.  Override with LTVM_GITHUB_REPO
# so a fork can use `ltvm fetch` / `ltvm publish` without editing
# source.
GITHUB_REPO = os.environ.get("LTVM_GITHUB_REPO", "lustre-tools/lustre-test-vms")

# Imported AFTER GITHUB_REPO so fetch.py's module-level _gh_api reads
# the live value (tests flip it via monkeypatch).  fetch uses the
# _cli_attr indirection at call time, so order here is mostly a
# style issue -- but keep it consistent with the "constants first,
# submodule re-exports second" pattern.
from ltvm_pkg.cli.check import cmd_build_check  # noqa: E402
from ltvm_pkg.cli.cluster import (  # noqa: E402
    cmd_cluster_create,
    cmd_cluster_deploy,
    cmd_cluster_destroy,
    cmd_cluster_exec,
    cmd_cluster_failback,
    cmd_cluster_failover,
    cmd_cluster_krb5,
    cmd_cluster_list,
    cmd_cluster_llmount,
    cmd_cluster_ssh,
    cmd_cluster_start,
    cmd_cluster_status,
    cmd_cluster_stop,
)
from ltvm_pkg.cli.deploy import (  # noqa: E402
    cmd_deploy,
    cmd_llmount,
)
from ltvm_pkg.cli.fetch import (  # noqa: E402
    _KVER_PREFIX_RE,
    _RHEL_RE,
    _checkout_key,
    _fetched_kernel_name,
    _find_release_url,
    _gh_api,
    _gh_draft_releases,
    _gh_next_link,
    _gh_release_delete,
    _gh_release_info,
    _gh_release_publish,
    _gh_release_upload,
    _is_base_stem,
    _kernel_release_signature,
    _list_releases,
    _named_fits,
    _publish_input_mismatches,
    _release_matches_kernel,
    cmd_delete,
    cmd_fetch,
    cmd_promote,
    cmd_publish,
)
from ltvm_pkg.cli.host import cmd_host_capacity  # noqa: E402
from ltvm_pkg.cli.make import (  # noqa: E402
    cmd_make_install,
    cmd_make_reinstall,
    cmd_make_uninstall,
)
from ltvm_pkg.cli.release import cmd_build_release  # noqa: E402
from ltvm_pkg.cli.setup import (  # noqa: E402
    _current_version,
    _git,
    _ltvm_repo_root,
    cmd_completion,
    cmd_create,
    cmd_destroy,
    cmd_doctor,
    cmd_setup,
    cmd_skills,
    cmd_uninstall,
    cmd_update,
)
from ltvm_pkg.cli.snapshot import (  # noqa: E402
    cmd_cluster_restore,
    cmd_cluster_snapshot,
)
from ltvm_pkg.cli.suite import (  # noqa: E402
    cmd_suite_collect,
    cmd_suite_dial,
    cmd_suite_flake,
    cmd_suite_logs,
    cmd_suite_needs,
    cmd_suite_queue,
    cmd_suite_results,
    cmd_suite_run,
    cmd_suite_status,
    cmd_suite_timings,
    cmd_suite_upgrade,
    cmd_suite_waits,
)
from ltvm_pkg.cli.targets import (  # noqa: E402
    _VALIDATE_EXIT,
    _release_status,
    _release_status_full,
    _validation_result_to_dict,
    _variant_suffix_in_tag,
    cmd_target_archive,
    cmd_target_export,
    cmd_target_restore,
    cmd_target_show,
    cmd_targets,
    cmd_validate,
)
from ltvm_pkg.cli.telemetry import cmd_telemetry  # noqa: E402
from ltvm_pkg.cli.vm import (  # noqa: E402
    _vm_call,
    cmd_console_log,
    cmd_crash_collect,
    cmd_exec,
    cmd_list,
    cmd_nmi,
    cmd_restore,
    cmd_snapshot,
    cmd_vm_link,
    cmd_vm_power,
    cmd_vm_record,
    cmd_vm_reimage,
    cmd_vm_set,
    cmd_vm_shmrdmad,
    cmd_vm_start,
    cmd_vm_stop,
)

# Every name above is re-exported, not used here: this package is a
# compatibility hub (see the module docstring).  Listing them in
# __all__ is what says so -- without it a linter sees 99 unused
# imports and the obvious 'cleanup' silently breaks both
# `from ltvm_pkg.cli import cmd_build_all` and the tests that patch
# through this module (patch.object(cli.subprocess, 'run'), and
# patch.object(cli_mod, '<private>') for the _-prefixed entries).
__all__ = [
    "Any",
    "EXIT_ERROR",
    "EXIT_NOT_FOUND",
    "EXIT_OK",
    "LustreMode",
    "Path",
    "SrpmNotFoundError",
    "TargetConfig",
    "ValidationResult",
    "_KVER_PREFIX_RE",
    "_RHEL_RE",
    "_VALIDATE_EXIT",
    "_artifact_label",
    "_container_status",
    "_current_version",
    "_do_build_container",
    "_emit_error",
    "_error",
    "_checkout_key",
    "_find_release_url",
    "_gate_lustre_validation",
    "_fetched_kernel_name",
    "_gh_api",
    "_is_base_stem",
    "_gh_next_link",
    "_gh_draft_releases",
    "_gh_release_delete",
    "_gh_release_info",
    "_gh_release_publish",
    "_gh_release_upload",
    "_git",
    "_kernel_release_signature",
    "_list_releases",
    "_load_target",
    "_load_target_args",
    "_ltvm_repo_root",
    "_maybe_print_traceback",
    "_output",
    "_print_target_header",
    "_named_fits",
    "_publish_input_mismatches",
    "_qemu_ns",
    "_release_matches_kernel",
    "_release_status",
    "_release_status_full",
    "_require_root",
    "_resolve_lustre_tree",
    "_validation_result_to_dict",
    "_variant_suffix_in_tag",
    "_vm_call",
    "argparse",
    "build_image",
    "build_image_base",
    "build_kernel",
    "build_lustre",
    "cmd_build_all",
    "cmd_build_check",
    "cmd_build_release",
    "cmd_build_container",
    "cmd_build_image",
    "cmd_build_kernel",
    "cmd_build_lustre",
    "cmd_build_mofed_kmods",
    "cmd_build_zfs",
    "cmd_build_shell",
    "cmd_clean",
    "cmd_cluster_create",
    "cmd_cluster_deploy",
    "cmd_cluster_destroy",
    "cmd_cluster_exec",
    "cmd_cluster_failback",
    "cmd_cluster_failover",
    "cmd_cluster_krb5",
    "cmd_cluster_list",
    "cmd_cluster_llmount",
    "cmd_cluster_ssh",
    "cmd_cluster_start",
    "cmd_cluster_restore",
    "cmd_cluster_snapshot",
    "cmd_cluster_status",
    "cmd_cluster_stop",
    "cmd_completion",
    "cmd_console_log",
    "cmd_crash_collect",
    "cmd_create",
    "cmd_delete",
    "cmd_deploy",
    "cmd_destroy",
    "cmd_doctor",
    "cmd_host_capacity",
    "cmd_fetch",
    "cmd_list",
    "cmd_llmount",
    "cmd_bisect_commits",
    "cmd_bisect_resume",
    "cmd_bisect_status",
    "cmd_bisect_stop",
    "cmd_bisect_subtests",
    "cmd_make_install",
    "cmd_make_reinstall",
    "cmd_make_uninstall",
    "cmd_exec",
    "cmd_nmi",
    "cmd_vm_record",
    "cmd_prune",
    "cmd_promote",
    "cmd_publish",
    "cmd_restore",
    "cmd_setup",
    "cmd_skills",
    "cmd_uninstall",
    "cmd_snapshot",
    "cmd_status",
    "cmd_suite_collect",
    "cmd_suite_dial",
    "cmd_suite_flake",
    "cmd_suite_upgrade",
    "cmd_suite_needs",
    "cmd_suite_queue",
    "cmd_suite_logs",
    "cmd_suite_results",
    "cmd_suite_run",
    "cmd_suite_status",
    "cmd_suite_timings",
    "cmd_suite_waits",
    "cmd_target_archive",
    "cmd_target_export",
    "cmd_target_restore",
    "cmd_target_show",
    "cmd_telemetry",
    "cmd_targets",
    "cmd_update",
    "cmd_validate",
    "cmd_vm_set",
    "cmd_vm_link",
    "cmd_vm_power",
    "cmd_vm_reimage",
    "cmd_vm_shmrdmad",
    "cmd_vm_start",
    "cmd_vm_stop",
    "cmd_claim",
    "cmd_release",
    "configure_fstype",
    "deploy_to_vm",
    "fetch_target",
    "host_setup",
    "image_status",
    "json",
    "kernel_status",
    "list_targets",
    "load_meta_safe",
    "logging",
    "lustre_mount_vm",
    "retire_stale_zfs",
    "targets_unformatted",
    "os",
    "package_target",
    "_hash_file",
    "_stamp_suffix",
    "read_staging_meta",
    "vmlinux_id",
    "module_btf_possible",
    "shlex",
    "snapshot_lustre",
    "staging_path",
    "subprocess",
    "sys",
    "validate_target",
]
