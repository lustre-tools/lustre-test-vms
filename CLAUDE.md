# lustre-test-vms (ltvm) -- agent and developer reference

ltvm builds and runs QEMU microVMs for Lustre development and testing.
Per target OS it makes four cacheable artifacts -- build container,
kernel, VM base image, and Lustre staging (userland plus modules per
kernel) -- and an optional fifth, ZFS, when a build asks for it.  On top
of those it runs VMs, clusters, and Lustre's test suites.

Every session loads this file, so it holds only what every change needs.
The rest is in topic files under [docs/internals/](docs/internals/): how
each part works, why it is that way, what was measured, and what broke
before.  **Before you change a part, read its file in the index below.**
What you learn goes into the topic file, not here.  Link to topic files;
an `@` import would load them into every session again.

## What to read first

Modules are in `ltvm_pkg/` unless a path says otherwise.  A `cli/` module
goes with the modules it calls.  For one that is not listed: `grep -l
<name> docs/internals/*.md docs/*.md`, else its docstring.

### Host and command line

| Files and commands | Read |
|---|---|
| `host_setup.py`, `host_setup_version.py`, `host_uninstall.py`, `host_subids.py`, `host_nics.py`, `vfio.py`, `vhost_net.py`, `host_firewall.py`, `host_cpufreq.py`, `host_ksm.py`, `host_map_count.py`, `kernel_setting.py`, `host_checks.py`, `findings.py`, `vm_net.py`, `rootless.py`, `priv.py`, `skills.py`, `host-config/`; `ltvm install`, `uninstall`, `doctor --fix`; anything that elevates or writes under `/opt/qemu-vms` | [host-setup.md](docs/internals/host-setup.md) |
| `ltvm`, `cli/` (a new command or option), `processes.py`, `prompt_wait.py`, `vm_options.py`, `completion.py`, `shell_completion.py`, `version_info.py`, `update_check.py`, `telemetry.py` | [cli.md](docs/internals/cli.md) |

### Artifacts and builds

| Files and commands | Read |
|---|---|
| `target_config.py`, `meta_schema.py`, `image_store.py`, `kernel_store.py`, `kernel_fit.py`, `module_dir.py`, `artifact_lock.py`, `cli/fetch.py`; `build status`, `target fetch` | [artifacts.md](docs/internals/artifacts.md) |
| `storage.py`, `artifact_users.py`, `podman_gc.py`, `podman_store.py`, `cli/clean.py`; `ltvm clean`, `target archive`, `restore`, `delete` | [storage-and-pruning.md](docs/internals/storage-and-pruning.md) |
| `targets/` (targets.yaml, Dockerfiles, package lists, setup scripts), `image_build.py`, `mofed_kmod_build.py`, `mofed-kmod-build-inner.sh`; adding a target, kernel or variant; the e2fsprogs tag | [targets-and-images.md](docs/internals/targets-and-images.md) |
| `kernel_build.py`, `kernel-build-inner*.sh`, `upstream_kernel.py`, `lustre_compat.py`, `targets/common/kernel-*` | [kernel-builds.md](docs/internals/kernel-builds.md) |
| `lustre_build.py`, `lustre_version.py`, `lustre_tree.py`, `staging_sources.py`, `cross_compile.py`, `lnd_deps.py`, `build_budget.py`, `build_timeout.py`, `module_build.py`; anything that starts a build container | [lustre-build.md](docs/internals/lustre-build.md) |
| `build_check.py`, `cli/check.py` | [build-check.md](docs/internals/build-check.md) |
| `build_volumes.py`, `podman_idle.py`, `podman_run.py`, the podman machine in `host_setup.py` | [macos-podman.md](docs/internals/macos-podman.md) |
| `zfs_build.py`, `zfs-build-inner.sh`, `dkms_build.py`, `dkms-build-inner.sh`; `--zfs*`, `--dkms` | [zfs.md](docs/internals/zfs.md) |
| `lustre_deploy.py`, `deploy.py`, `local_sh.py`, `lustre_mount.py`, `quick_mount.py`, `quick-mount.sh`, `deploy_options.py`, `cli/deploy.py`, `cli/mount.py`, `e2fsprogs.py` (`--e2fsprogs`) | [deploy.md](docs/internals/deploy.md) |
| `image_export.py`, `local_install.py`, `cli/make.py` | [export-and-local-install.md](docs/internals/export-and-local-install.md) |
| `release_package.py`, `release_tags.py`, `release_build.py`, `cli/release.py`; `target publish`, `promote`, `build release` | [release-format.md](docs/internals/release-format.md), [RELEASING.md](docs/RELEASING.md) |

### VMs and clusters

| Files and commands | Read |
|---|---|
| `guest_commands.py`; anything that runs a command in a guest | [guest-commands.md](docs/internals/guest-commands.md) |
| `vm_commands.py`, `vm_exec.py`, `vm_state.py`, `vm_claim.py`, `vm_owner.py`, `node_state.py`, `remote_host.py`, `qmp.py`, `host_dump.py`, `interrupts.py`; a new VM command | [vm-lifecycle.md](docs/internals/vm-lifecycle.md) |
| `disk_floor.py`, `disk_reserve.py`, `disk_usage.py`, `disk_io.py`, `sizes.py`; `--disk-*`, `--root-size` | [vm-disks.md](docs/internals/vm-disks.md) |
| `vm_launch.py`, `qemu_run.py`, `qemu_scope.py`, `host_wait.py`, `lockfiles.py`, `launch_hold.py`, `launch_waits.py`, `bridge_addresses.py`, `vcpu_pin.py`, `l3_bind.py` | [vm-launch.md](docs/internals/vm-launch.md) |
| `admission.py`, `host_memory.py`, `meminfo.py`, `mem_pool.py`, `mem_packing.py`, `mac_host.py`, `resource_estimate.py`, `refusal_log.py`; `[memory]` in `/etc/ltvm.conf` | [memory-admission.md](docs/internals/memory-admission.md) |
| `page_reporting.py`, `guest_reclaim.py`; `--no-ksm`, the page cache drop | [guest-memory.md](docs/internals/guest-memory.md) |
| `nic_*.py`, `numa_dist.py`; `--nic`, `--numa-*`, `--nesting` | [vm-devices.md](docs/internals/vm-devices.md) |
| `vm_cluster.py`, `cluster_krb5.py`, `krb5-*.sh`, `cluster_lustre_state.py`, `cli/cluster.py`; a cluster's cfg/local.sh | [clusters.md](docs/internals/clusters.md) |
| `cluster_failover.py`, `failover-facets.sh`, `power_api.py`, `vm_power.py`, `ltvm-power.sh`, `ltvm-zpool.sh`; anything that sends QMP `stop` or `cont` | [failover.md](docs/internals/failover.md) |

### Suites

| Files and commands | Read |
|---|---|
| `suite_run.py`, `suite_require.py`, `run_record.py`, `random_order.py`, `wait_census.py`, `wait-census.sh`, `wait_report.py`, `suite_trim.py` | [suite-run.md](docs/internals/suite-run.md) |
| `suite_results.py`, `results_command.py`, `log_cuts.py`, `run_end.py`, `run_console.py`, `failure_capture.py`, `crash_text.py`; `suite results`, `suite logs`, `--full-results` | [ci-results.md](docs/internals/ci-results.md), [CI_RESULTS.md](docs/CI_RESULTS.md) |
| `suite_queue.py`, `queue_state.py`, `queue_job.py`, `queue_scheduler.py`, `queue_machines.py`, `queue_attempts.py`, `queue_collect.py`, `queue_ops.py`, `queue_command.py`, `queue_control.py`, `queue_watch.py` (disk), `queue_summary.py`, `queue_hosts.py`, `queue_base.py`, `suite_schedule.py` | [queue-runner.md](docs/internals/queue-runner.md), which lists the other queue files |
| `queue_watch.py` (memory), `mem_watch.py`, `queue_share.py`, `host_capacity.py`; evictions, `suite queue --status` | [queue-host-sharing.md](docs/internals/queue-host-sharing.md) |
| `suite_plan.py`, `queue_plan.py`, `suite_needs.py`, `suite_mdts.py`, `suite_nested.py`, `suite_slow.py`, `suite_inspect.py`, `suite_timings.py`, `ltsh_*.py`, `suite-data/` | [queue-planning.md](docs/internals/queue-planning.md) |
| `suite_dial.py`, `suite_changes.py`; `--dial`, `--must-run`, `--changed-since` | [queue-dial.md](docs/internals/queue-dial.md) |
| `suite_shape.py`; `--shape`, the VMs' default size | [queue-shapes.md](docs/internals/queue-shapes.md) |
| `saved_boot.py`, `vm_create.py` (how a create skips the boot) | [saved-boots.md](docs/internals/saved-boots.md), [SAVED_BOOTS.md](docs/SAVED_BOOTS.md) |
| `queue_forks.py`, `suite_fork.py`, `vm_fork.py`, `fork_net.py`, `fork_cache.py`, `fork_idle.py`, `shmrdma/daemon/forknet.c` | [queue-forks.md](docs/internals/queue-forks.md) |
| `queue_mounts.py`, `mount_state.py`; mounts kept between jobs, `suite queue --snapshots` | [queue-mounts.md](docs/internals/queue-mounts.md) |
| `suite_upgrade.py`, `upgrade-files.sh`; `suite queue --server-tree` | [interop-and-upgrade.md](docs/internals/interop-and-upgrade.md) |
| `suite_flake.py`, `flake_stats.py`, `suite_capture.py` | [flake-farm.md](docs/internals/flake-farm.md), [FLAKE_FARM.md](docs/FLAKE_FARM.md) |
| `bisect.py`, `bisect_search.py`, `bisect_hosts.py`, `cli/bisect.py` | [bisect.md](docs/internals/bisect.md) |
| `bisect_deps.py`, `bisect_ddmin.py` | [bisect-subtests.md](docs/internals/bisect-subtests.md) |
| `tests/`: fixtures, isolation, goldens | [testing.md](docs/internals/testing.md) |

### Described in the operator notes, code included

| Files and commands | Read |
|---|---|
| `mem_snapshot.py`, `mem_snapshot_qmp.py`, `net_hold.py`, `cli/snapshot.py` | [CLUSTER_SNAPSHOTS.md](docs/CLUSTER_SNAPSHOTS.md) |
| `shmrdma/`, `shmrdma.py`, `shmrdma_req.py`, `shmlink.py`, `p2pmem.py` | [SHMRDMA.md](docs/SHMRDMA.md) |
| `timewarp/`, `timewarp*.py` | [TIMEWARP.md](docs/TIMEWARP.md) |
| `whpx*.py`, `host-config/whpx/` | [WHPX.md](docs/WHPX.md) |
| `setup_*.py`, `cli/portable.py` | [PORTABLE_SETUPS.md](docs/PORTABLE_SETUPS.md) |
| `ltsh_*.py` | [LTSH_HEADERS.md](docs/LTSH_HEADERS.md) |
| `scripts/`, `qemu_config.py`, any QEMU patch | [RELEASING.md](docs/RELEASING.md), [UPSTREAMING.md](docs/UPSTREAMING.md) |
| `--ip-family`, `ipv6` shapes | [IPV6.md](docs/IPV6.md) |
| `real_nids.py`; `--real-nids` | [REAL_NIDS.md](docs/REAL_NIDS.md) |
| guest tick, clock, exits, L3 binding: the measurements | [VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md) |
| subtests a review still skips | [SKIPPED_TESTS.md](docs/SKIPPED_TESTS.md) |
| `nvme_pi.py`; `--ost-pi` | [README.md](README.md), "NVMe OSTs with T10 protection information" |
| owner IDs and claims: the contract | [VM_OWNERSHIP.md](docs/VM_OWNERSHIP.md) |
| nested hypervisors; SoftRoCE; first setup | [NESTED_VIRTUALIZATION.md](docs/NESTED_VIRTUALIZATION.md), [SOFTROCE_SETUP.md](docs/SOFTROCE_SETUP.md), [GETTING_STARTED.md](docs/GETTING_STARTED.md) |

## Rules for any change

- **Do not perturb `input_hash`.**  It *is* the staleness decision: a
  different value for unchanged inputs makes that artifact stale on every
  machine at once, a kernel rebuild per target, and nothing warns you.
  Its inputs are nearly everything the builds read under `targets/`, the
  `kernel-build-inner*.sh` scripts, `shmrdma/kmod/`, and the bytes
  `target_config.py`'s `_hash_parts` puts together; a comment in a script
  or Dockerfile counts.  `zfs-build-inner.sh` and
  `mofed-kmod-build-inner.sh` are in the hashes of what they build.
  `tests/test_input_hash_stability.py` pins it.  If that fails, assume you
  changed the hash by accident; when it is meant, update the goldens in
  the same commit.  [artifacts.md](docs/internals/artifacts.md)
- **Build Python that changes what a kernel or image contains, without
  moving an input hash, replaces `BUILD_GENERATION`** in
  `release_package.py` with a new dated value.  A change an older ltvm
  could not fetch bumps `SCHEMA_VERSION`.
  [release-format.md](docs/internals/release-format.md)
- **Adding or changing an install step bumps `HOST_SETUP_VERSION`**
  (`host_setup_version.py`, with a line in its history), or hosts already
  set up never get it.  The step must be safe to rerun, and needs its
  inverse in `host_uninstall.py`.
  [host-setup.md](docs/internals/host-setup.md)
- **A change to QEMU is a patch file in this repository**, prototypes
  included, not a QEMU tree or fork kept somewhere else.  The Linux build
  applies `scripts/qemu/*.patch` in the order of their numbers: take the
  next one.  The macOS patches are in `shmrdma/macos/`, the Windows ones
  in `ltvm_pkg/host-config/whpx/qemu/`.  Commit the patch with the ltvm
  code that uses it, and list it in [UPSTREAMING.md](docs/UPSTREAMING.md).
  Releasing one takes a new package revision:
  [RELEASING.md](docs/RELEASING.md).
- **No VM command may need sudo**, on this host or a remote one.  A new
  step that needs root goes into `ltvm install`.
- **`tests/goldens/` pins QEMU's argv in order, the QMP commands, signals
  and host commands.**  Device order decides the guest's PCI addresses,
  so a changed golden is a behaviour change.  Regenerate one only when
  that is meant, and review the diff in the same commit.
  [testing.md](docs/internals/testing.md)
- **`deploy-lustre` and `cluster deploy` are one function**,
  `lustre_deploy.run()`, where one VM is a cluster of one node.  A check,
  a fix or a new step goes there, once, and an option into
  `DEPLOY_OPTIONS`, with the reason if a VM, a cluster or
  `--image-lustre` cannot take it.  Code under `c.single` needs a reason
  too.  Give each a case in `tests/test_one_deploy.py`, which runs both
  commands and compares them.  [deploy.md](docs/internals/deploy.md)
- **Lustre is mounted and unmounted in `lustre_mount.py` alone**, where one
  VM is a cluster of one node.  A fix or a new step goes into `mount()`,
  so that `llmount`, `deploy-lustre --mount` and their `cluster` forms all
  get it, and an option into the tables of `deploy_options.py`, with the
  reason if a VM or a cluster cannot take it.  A suite run mounts in the
  guest, through auster: give it the step too.
  `tests/test_one_mount_path.py` checks this.
  [deploy.md](docs/internals/deploy.md)
- **The version comes from git tags** (`git describe` against `v*`).  Do
  not bump a number per commit.  A new minor or major version is a new
  tag: [cli.md](docs/internals/cli.md).
- **ltvm's users are agents** that read the `ltvm` skill (`skills/ltvm/`)
  first, every time.  So the order of commands and options in `--help`
  need not be preserved: take whichever is simplest.  A change in how
  ltvm is *used* belongs in the skill, in the file for its task under
  `skills/ltvm/references/`; a change in how it works in a topic file.

### Checks

```bash
make hooks        # once per clone: pre-commit runs ruff, mypy, hash goldens
uv run pytest --no-cov tests/test_x.py     # one file
make test-fast    # the whole suite in parallel, no coverage
make check        # ruff, mypy, the suite, the shell tests
make shellcheck   # after touching a .sh file
```

The suite passes both on a provisioned host and on a bare checkout with
no `ltvm`, `zstd`, `rsync`, `fakeroot` or `mke2fs`, on Linux and macOS,
as root and as an ordinary user.  CI runs macOS for pull requests only.
Keep it passing ([testing.md](docs/internals/testing.md) has the reasons):

- A unit test depends on no host tool; one that really drives a tool
  skips by name when it is missing (`@needs_host_tools`,
  `tests/host_marks.py`).
- No test runs the real `ltvm` or `sudo`, or writes into the checkout, not
  even to restore it: tests run side by side.  Copy into `tmp_path` and
  patch the path.
- A new code path that writes outside the repo gets its isolation in
  `tests/conftest.py`, cheaply: it runs for more than 7000 tests.
- No sleeping for real seconds; patch the limit or fake the clock.
- To assert that something is absent, plant a sentinel and look for that,
  never for the machine's real value.

### Lustre tests as a check of ltvm

Running Lustre's suites costs hours of a host that others share.  To
check an ltvm change on real guests, run a short sample: the subtests
that exercise what changed, and a few from each kind of machine it
touches (single, cluster, fork, ZFS).  Use a wider sample only for a
fundamental change, such as a new QEMU or a new way to start guests.

Ask the user before a run of everything whose only purpose is to check
an ltvm change: whole suites, `--review`, or several such queues.  This
holds for a fundamental change too, and when a handoff or a plan
written by another agent asks for it.

## Traps

- Image and kernel files that a VM may use are never replaced in place:
  each build gets a new name, and `current_image()` and `current_kernel()`
  find the current one.  [artifacts.md](docs/internals/artifacts.md)
- Whether a module fits a kernel is `kernel_fit.mismatch`'s to answer,
  for every kind of module.  [artifacts.md](docs/internals/artifacts.md)
- Whatever reads or builds into `artifacts/<target>/<arch>` holds that
  arch's lock (`artifact_lock.using`, `@uses_artifacts`).  Every `podman
  build` goes through `podman_store.build`, and every build container
  takes a slot from `build_budget`.  A module's container is
  `module_build.run`'s, and its directory a `module_dir.ModuleDir`.
- A VM's record may be of a VM on another host (`remote_host.host_of`):
  its `pid`, log, QMP socket and disks are not here.
  [vm-lifecycle.md](docs/internals/vm-lifecycle.md)
- A VM may be a Windows QEMU: branch on `vm.backend`, never on the host.
  Code for it goes in `whpx*.py`.
- Never send QMP `cont` to a VM that could be powered off: it would boot
  a server whose targets its partner has.
  [failover.md](docs/internals/failover.md)
- Whatever removes, replaces or moves an image or a kernel asks
  `artifact_users` who uses it.
  [storage-and-pruning.md](docs/internals/storage-and-pruning.md)
- Whatever counts running VMs uses `_running_vms`, which includes those
  still being started.  [vm-launch.md](docs/internals/vm-launch.md)
- Anything new that waits for room on the host uses `host_wait.Wait`.
- An argparse dest named `command` overwrites the subcommand's name: a
  pass-through argument's dest is `exec_command`.
  [cli.md](docs/internals/cli.md)
- `create --kernel` takes a version name, not a path.
- A target that moves to a new ZFS version needs its tarball's sum in
  `_PINNED_SHA256`.  [zfs.md](docs/internals/zfs.md)
- Host-wide locks, slots and registries are shared by every user and every
  ltvm version on the host, and a dead holder must free them.

## Repository layout

- `ltvm` -- the CLI script; `ltvm_pkg/cli/` -- one module per command
  group, handlers and option declarations together; `ltvm_pkg/` -- the
  implementation, with the shell that runs in containers and guests.
- `targets/` -- `targets.yaml` (source of truth), shared `common/` files
  (kernel fragment, package lists, setup scripts), and per-target
  directories with `container.Dockerfile`, `image.Dockerfile`,
  `packages-os.txt` and optional overlay Dockerfiles in `variants/`.
- `artifacts/<target>/<arch>/{container,kernels/<kver>,images/<kver>[/<variant>]}/`
  -- gitignored build artifacts with a `meta.json` each.  ZFS, when
  built, lands at `kernels/<kver>/zfs/<version>/`.  `LTVM_ARTIFACTS_DIR`
  or `[storage] hot` moves the whole tree.
- `shmrdma/`, `timewarp/` -- the shared-memory RDMA daemon and guest
  drivers; the guest clock module.
- `scripts/` -- how the pre-built QEMU for Linux is made.
- `skills/ltvm/` -- the skill for *using* ltvm, which `ltvm install`
  links into agents' skill directories.
- `docs/` -- operator notes; `docs/internals/` -- the topic files above;
  [README.md](README.md) -- the user manual.

## Setting up a user

If the user has just opened this repo, walk them through installation:

```bash
ltvm doctor                    # already installed?
sudo ./ltvm install            # if not: installs QEMU + bridge + dnsmasq + SSH
ltvm target fetch rocky9       # pre-built artifacts (fastest)
# or: ltvm build all rocky9 --lustre-tree ~/lustre-release
ltvm build status
```

On macOS run `./ltvm install` *without* sudo: it refuses to run as root
there (Homebrew will not) and elevates only the steps that need it -- see
"Running on macOS" in README.md.  `./ltvm uninstall` is the inverse.

Ask: **"Where is your Lustre source checkout?"**  The usage guidance an
agent needs is the `ltvm` skill -- there is nothing to copy into a
workspace CLAUDE.md.

## Landing changes

New features go to master through a pull request on
`lustre-tools/lustre-test-vms`: a branch, a PR whose description says
what it adds and how it was tested, and CI passing before it merges.
If `tests-macos` fails for lack of a runner, and the other jobs have
passed, merge anyway: macOS runners are scarce.  The job's annotation then
says "was not acquired by Runner".  One that ran its tests and failed does
hold up the merge.
A feature is anything that adds a command, option, role or behaviour,
or changes what an existing one does.  Bug fixes, test fixes and
documentation corrections may be pushed straight to master.  A change
that makes an existing command give the result it claims (a run that
reports success for tests that never ran, a plan that drops the tests
it was asked for, admission that overcommits the disk) is a bug fix,
even when the fix needs a new option.  When in doubt, open a PR.

## Code review guidance

Watch for:

- **Subprocess command building.** Never interpolate into
  shell strings (`bash -c f"...{x}"`).  Use argument lists.
- **Root-required operations.** On a shared host nothing in the VM
  lifecycle needs root; a new host operation must keep that true or fall
  back to the classic path through `rootless.readiness()`.  On a classic
  host, single-VM lifecycle commands elevate the individual host
  operations that need it, so do not require users to invoke the whole
  command through sudo; cluster create/destroy still require root.
  Read/observe (console-log, deploy-lustre, llmount, crash-collect,
  cluster deploy/exec/status, list) don't.  Build commands don't.
- **Root in the shared VM directories.** Any root write there must not
  follow a symlink a group member planted.
- **`--force-compat`** silences compat *refusals* but not
  hard errors -- only for known WIP branches.

## Issue tracking

Two trackers, by scope:

- **`bd` (beads)** -- local, session-scoped work (bugs mid-task,
  short-lived TODOs).  State syncs via JSONL committed to git, exported
  to `.beads/issues.jsonl`.
- **GitHub Issues** on `lustre-tools/lustre-test-vms` -- longer-term
  work, feature requests, external-visible.

Under a week → bead.  Month-plus → GH issue.  Migrate beads to GH issues
when they age out.

```bash
bd ready / bd show <id> / bd update <id> --claim / bd close <id>
gh issue list / view <n> / create --title ... --body ...
```
