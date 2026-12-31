# lustre-test-vms-v2 -- Agent and Developer Reference

Build infrastructure for Lustre development/testing using
QEMU microVMs. Produces four cacheable artifacts per
target OS: build container, kernel, VM base image, and
Lustre staging (userland + modules per kernel), plus an
optional fifth -- ZFS -- when a build asks for it.

## LLM: Getting the User Set Up

If the user has just opened this repo, walk them through
installation proactively:

```bash
ltvm doctor                    # already installed?
sudo ./ltvm install            # if not: installs QEMU + bridge + dnsmasq + SSH
ltvm target fetch rocky9       # pre-built artifacts (fastest)
# or: ltvm build all rocky9 --lustre-tree ~/lustre-release
```

On macOS run `./ltvm install` *without* sudo: it refuses to run
as root there (Homebrew will not) and elevates only the steps
that need it -- see "Running on macOS" in README.md.

`./ltvm uninstall` is the inverse, on both platforms run *without* sudo
(`ltvm_pkg/host_uninstall.py`).  It keeps artifacts, crash dumps and the
podman machine and images unless told otherwise (`--delete-*`), and
`--dry-run` shows the plan without sudo.  A new install step needs its
inverse there, next to the installer's own constants.

Ask: **"Where is your Lustre source checkout?"**  The usage
guidance an agent needs is the `ltvm` skill, which `ltvm
install` links into their skill directories -- there is
nothing to copy into a workspace CLAUDE.md.

## Versioning and git hooks

The version comes from git, not from a file that every commit edits:
`git describe` against the newest annotated `vMAJOR.MINOR` tag, so
`v0.5-114-g71992dd888ab` is reported as `0.5.114+71992dd888ab` -- commits
since the tag, plus the hash ([ltvm_pkg/version_info.py](ltvm_pkg/version_info.py)).
Only `v*` tags count; the artifact and QEMU release tags share the repo.
Without the tag (a shallow clone) it is `BASE_VERSION+<hash>`, and
without git just `BASE_VERSION`.

A new minor or major version is a new tag on master, with `BASE_VERSION`
in `ltvm_pkg/version_info.py` and `version` in `pyproject.toml` moved to
match:

```bash
git tag -a v0.6 -m "ltvm 0.6" && git push origin v0.6
```

The tracked hooks in `.githooks/` are enabled per clone:

```bash
make hooks        # git config core.hooksPath .githooks
```

`pre-commit` runs ruff, mypy and the input hash goldens
(`tests/test_input_hash_stability.py`).  `post-commit` bakes the
version into `ltvm_pkg/_build_info.py` (gitignored), as `ltvm update`
does after a pull, so `ltvm --version` does not run git on every
invocation.

The self-update check ([ltvm_pkg/update_check.py](ltvm_pkg/update_check.py))
runs before every command but `install`, `uninstall` and `completion`.
In auto mode an interactive run pulls, reinstalls and exits without
running the command (it goes on when there was nothing to pull), so
`--no-update` or `LTVM_NO_UPDATE=1` skips the
check for one run (`_update_check_disabled` in `ltvm`).  A checkout
other than the installed one gets only the daily notice, since installing
from it would repoint `/usr/local/bin/ltvm`; its own HEAD, not the baked
hash, says whether it is current.  The flag is on
the top-level parser and in `common`, with `default=SUPPRESS`: a
subparser's False default would otherwise overwrite the top-level True,
so `ltvm --no-update list` and `ltvm list --no-update` both work.

`ltvm update` reruns `ltvm install` after the pull, as the automatic
path does, through one helper (`update_check.run_install`: a new
process on the current interpreter; sudo on Linux unless already root;
on macOS as the user, dropping from `SUDO_UID` under `sudo ltvm
update`).  It skips install when nothing was pulled and the host setup
is current, or when this checkout is not the installed one, which it
names; `--no-install` skips it always, and a failed install fails the
update.

**Adding or changing an install step means bumping
`HOST_SETUP_VERSION`** in
[ltvm_pkg/host_setup_version.py](ltvm_pkg/host_setup_version.py), with
a line in its history.  A full `ltvm install` (no step flags) records
the value in `/var/lib/ltvm/host-setup.json` (macOS: `/Library/
Application Support/ltvm/`; `LTVM_HOST_SETUP_RECORD` moves it, and
`tests/conftest.py` points it at a current record).  No record counts as
0, so every host installed before the record existed is behind version
1 (vhost-net for the ltvm group, #63).  Every command the update check
runs for (same exclusions and `--no-update`), less `update` and
`doctor`, then prints "ltvm: host setup is older than this ltvm (N <
M). Run: sudo /usr/local/bin/ltvm install" (the full path, since sudo's
own may lack that directory until install has run) on stderr, with or without a TTY, at most
once a day per user (`last_host_setup_notice_iso` in the update
check's state file).  This is what reaches a host updated by a plain
`git pull`.  `ltvm doctor` reports both versions and counts a stale
host as an issue; `--fix` runs install.

Install steps must stay safe to rerun, since update and doctor now run
them unasked.  ltvm-dnsmasq, for one, is restarted only when its config
or unit changed or it is not running, so a rerun leaves the guests'
DNS alone.

## Agent Skills

`skills/ltvm/` is the skill that teaches an agent to use this
tool: VM and cluster lifecycle, deploying a Lustre tree, the root rules,
crash collection. `ltvm install` links it into `~/.claude/skills` (and
`~/.codex/skills` when Codex is installed) for the invoking user -- under
sudo that is `$SUDO_USER`, not root. `ltvm skills` does only the linking
and `ltvm skills --uninstall` removes it. `ltvm doctor` reports links
that are missing and makes them with `--fix`, which is what catches a
host installed before the skills existed. A skill directory that is not
a symlink is someone else's: doctor names it and `--fix` leaves it
alone.

Links, not copies: `git pull` or `ltvm update` updates the skill with the
ltvm it describes. It covers *using* ltvm; target configuration, artifact
internals and release mechanics stay in this file.

**ltvm's users are agents.**  Almost everyone who runs ltvm is an agent
that reads the skill first, every time.  So the order of commands and
options in `--help` need not be preserved: take whichever is simplest.

## Tab Completion

Two modules, split along the line between *what* to offer and
*how a shell gets asked*:

- `ltvm_pkg/completion.py` -- the argcomplete completers.  Every one is
  wrapped in `_safe`, because an exception here lands as a traceback in
  the user's prompt.  They read live state (targets.yaml, VM and
  cluster files, snapshot tags via `qemu-img snapshot -l -U`), so they
  stay right without a word list to maintain.
- `ltvm_pkg/shell_completion.py` -- generating and installing the
  per-shell registration, via `argcomplete.shellcode()` in-process (not
  the `register-python-argcomplete` script, which lives in the venv's
  `bin/` that `sudo ltvm install` has no PATH for).

`ltvm install` installs for every shell on the host; `ltvm completion`
prints or installs it by hand, and `ltvm doctor` reports missing or
stale files and writes them with `--fix`.  Writes go through
`priv.atomic_write`, so only the write elevates -- the command itself
does not need root.

`ltvm install --verify` reports it too (`host_setup.verify`), but
deliberately *not* as part of `all_ok`: a file gone stale across a
version bump is normal and self-heals on the next install, so failing
that command's exit code over it would cry wolf.  `ltvm doctor` is the
one that exits non-zero and fixes it.

Wiring lives in `ltvm`: `_COMPLETERS_BY_OPTION` is attached across the
whole subparser tree by `_attach_completers(p)` at the end of
`build_parser`, so an option that means the same thing everywhere
(`--arch`, `--lustre-tree`) is covered once and a new subcommand is
covered for free.  It only fills arguments with no completer, so a
per-command assignment, made where the option is declared in
`ltvm_pkg/cli/`, always wins.

Three traps worth knowing:

- **`create --kernel` is a version name**, despite reading like a
  path: `_resolve_os_and_kernel` hands it to `resolve_os_artifacts`,
  which matches it against artifact *directory* names, so a real path
  gets "No kernel matching".  It is in the by-option table with every
  other `--kernel` for that reason.  `create --image` genuinely is a
  path and stays out, where argcomplete's default `FilesCompleter` is
  the right answer -- as it is for `--ssh-key`, `--tarball`, `--output`.
- **zsh needs the `#compdef` wrapper.**  An autoloaded `_ltvm`'s body
  *is* the completion function, so the bare shellcode would define
  `_python_argcomplete` and return -- first TAB empty, second one works.
  `shellcode("zsh")` adds the header and a trailing call.
- **`completion` is excluded from telemetry and the update check** in
  `main()`.  The documented usage is `eval "$(ltvm completion)"` from a
  shell rc file, so it runs once per terminal opened.

`LTVM_COMPLETION_ROOT` prefixes every system path -- for staging into an
image, and for the test suite, which sets it in `tests/conftest.py` so
`ltvm doctor --fix` under pytest cannot rewrite the developer's real
`/etc/bash_completion.d`.

macOS takes its directories from the Homebrew prefix instead
(`_SEARCH_MACOS`): `/usr/share` there is on the SIP-sealed system
volume, which not even root can write.  The prefix is the user's, so
nothing elevates, and it is found without running `brew`.

## Repository Layout

- `targets/` -- `targets.yaml` (source of truth), shared
  `common/` files (kernel fragment, package lists, setup
  scripts), and per-target dirs with `container.Dockerfile` +
  `image.Dockerfile` + `packages-os.txt`.  Per-target
  `variants/` dirs hold optional overlay Dockerfiles.
- `ltvm_pkg/` -- Python package; `cli/` subpackage holds
  per-area dispatch (one module per command group: its `cmd_*`
  handlers, and beside them the `add_*parser*` functions that
  declare their options) plus shared `util.py` and
  `shared_args.py` (parent parsers and arguments several groups
  take); rest is implementation.  `ltvm` script at repo root is
  the CLI; its `build_parser` only calls those functions, in the
  order `--help` lists the commands, so a new option goes in its
  group's module.  The options of a new VM are the exception:
  `create` and `cluster create` both take them from the `OPTIONS`
  table in `vm_options.py`, whose `VMOptions` carries the values on
  to each node's create and to the VM's `.info`.  One a cluster does
  not take is listed there in `CLUSTER_WHITEOUTS`, with the reason.
- `artifacts/<target>/<arch>/{container,kernels/<kver>,images/<kver>[/<variant>]}/`
  -- gitignored build artifacts with a `meta.json` each.
  ZFS, when built, lands at `kernels/<kver>/zfs/<version>/`.
  `LTVM_ARTIFACTS_DIR` or `[storage] hot` moves the whole tree
  (see "Hot and cold storage").
- `docs/` -- operator notes (getting started, releasing,
  nested virtualization, SoftRoCE, shmrdma, IPv6, VM ownership,
  cluster snapshots, flake farm, timewarp, VM exit overhead).

## Quick Start

```bash
sudo ./ltvm install                # macOS: no sudo (see above)
ltvm target fetch rocky9
ltvm build status
```

## Artifacts

Four cacheable artifacts per (target, arch, variant):
**build container**, **kernel**, **VM base image**, and
**Lustre staging** (userland + modules per kernel,
written into the Lustre tree's `.ltvm-staging/`).  The
first three each track an `input_hash` in their
`meta.json`; `ltvm build status` reports staleness, and
`--why` names the input that moved.
Images are keyed per-kernel (so multiple kernel minors
can coexist).

### input_hash is load-bearing -- do not perturb it

`input_hash` *is* the staleness decision, so producing a
different value for unchanged inputs invalidates every
artifact on every machine at once, costing a kernel rebuild
per target.  Nothing warns you; builds just start running.

`TargetConfig._hash_parts` feeds the bytes through
`_HashParts`, which records them under labels while
concatenating them unchanged -- so `input_hash()` (the
digest) and `input_components()` (the per-input digests
`--why` diffs, also stored in `meta.json`) come from one
code path.  Keep it that way: an explanation that disagrees
with the rebuild decision is worse than none.

[tests/test_input_hash_stability.py](tests/test_input_hash_stability.py)
pins the digest for every target and artifact.  If it fails,
assume you changed the hash by accident.  When the change is
deliberate, update the goldens in the same commit -- that
test failing is the one signal anybody gets before the
rebuilds start.

An artifact's hash has only what its build reads of the target's
`kernels` block: a kernel's has that kernel's own entry and the config
settings, a container's and an image's have nothing of it (an image
follows its kernel through the kernel's recorded hash).  So declaring a
kernel makes nothing stale, and a new `srpm_version` only that kernel
and then its images.

When it is the composition that changes, not an input, nothing has to
be rebuilt: add a scheme (`HASH_SCHEME` in `target_config.py`) and keep
the old one in `_hash_parts`.  meta.json records the scheme that made
its hash (`hash_scheme`, 1 when absent), and staleness, `--why` and
publish check it by that one.  Release keys follow the newest scheme
only, so each moves once.  Scheme 1, from before the `kernels` block was
left out, can go with the next change that makes everything stale
anyway.  An ltvm from before scheme 2 that shares the artifacts dir
reads what this one built as stale.

Three cases `--why` answers honestly rather than
plausibly, all worth preserving: an artifact built before
the per-input digests existed reports the cause as unknown
(not "nothing changed"); the kernel's `lustre-tree-inputs`
component is never blamed, because `build status` has no
Lustre tree to recompute it from (a kernel is "stale" there when
another of its inputs moved, and unknown otherwise); and a hash that
moved with no component accounting for it says exactly that.

```bash
ltvm build container rocky9
ltvm build kernel rocky9 --lustre-tree ~/lustre-release
ltvm build image rocky9                          # default kernel
ltvm build image rocky9 --kernel 5.14-rhel9.5    # specific kernel
ltvm build all rocky9 --lustre-tree ~/lustre-release  # stale only
ltvm build all rocky9 --lustre-tree ~/lustre-release --force  # everything
ltvm build mofed-kmods rocky9 --variant mofed-24 # MOFED kmods per variant
```

All build commands accept `--arch <arch>` to override
the target's configured architecture (e.g. `aarch64`).
Commands that do not read it refuse it (`_ARCH_COMMANDS` in `ltvm`):
a VM keeps the arch it was created with.

### Pruning stale artifacts

`ltvm clean` walks `artifacts/` and previews superseded
kernel builds, off-list kernel groups (no longer in
`kernels.available`), and orphan images (no matching
kernel).  Default is dry-run; pass `--apply` to delete.

```bash
ltvm clean                      # dry-run, all targets/arches
ltvm clean rocky9               # one target
ltvm clean --older-than 30 --apply
ltvm clean --keep 2 --apply     # keep 2 most recent per group
```

Always preserved (unless `--force`): the target's default
kernel and any variant-pinned kernel.  Preserved even with
`--force`: any kernel a VM on this host boots (its `.info`
`KERNEL`), any image file an overlay is backed by, and any
kernel whose `meta.json` says `"prebuilt": true`
(`target_config.is_prebuilt_kernel`: laid out by hand from
RPMs, see README).  No short name resolves to one either.
Distinct from `ltvm target clean`, which wipes a single
target's whole arch dir in one shot.

It also offers what a killed `target fetch` had unpacked
(`.ltvm-fetch-*`, several GB), but only while it can hold
that target's fetch lock (`artifacts/.fetch-<target>-<arch>.lock`),
so a running fetch keeps its own; it lists those it leaves and why.
An image an older ltvm was unpacking (`artifacts/.ltvm-fetch-image-*`)
has no lock: a full scan offers it a day after its last write.

A scan of every target also offers the dead ltvm podman
images (`podman_gc.dead_tags`): an image build's `-final`
stage, tags no target, arch or variant in targets.yaml
builds, and replaced images a build left for later (below),
shown by id.  While a `podman build` of ltvm's runs in the
same store it removes none of them and says so.  It lists VMs stopped and untouched for
`--idle-days` (14) with the `ltvm destroy` / `ltvm cluster
destroy` lines that would remove them, and never removes
one itself.  A tag another ltvm checkout's targets.yaml
still builds looks dead here; removing it costs that
checkout a rebuild, nothing more.

The same scan offers this user's suite queue templates
(`overlays/.fork-cache-<uid>/`, `fork_cache.Cache.unused`)
that no queue has used for `--template-days` (7), and what
a killed template build left.  A queue drops stale templates
and holds the cache to its limit, but only while it runs, so
the last queue's stayed for good: 64 GB on Sookie on
2026-12-29.  Each use touches the template's directory, and
removing one takes its lock and looks again.  One a VM on
this host was forked from always stays.

What a build makes dead it removes itself, so none of this
piles up between cleans:

- **Superseded podman images.**  A rebuild moves the tag;
  `podman_gc.Superseded` notes each tag's image before the
  `podman build` and `podman rmi`s the old one (no `-f`)
  once the build succeeds, variant before base.
- **The `-final` image.**  An image build's kernel-module
  stage is tagged `-final-<hex>`, one per build -- the other
  tags are per target, so two builds of one target for
  different kernels share them -- and is removed after the
  export and package manifest have read it.

  Neither is removed while another ltvm runs `podman build` or
  `podman load` in the same store
  ([ltvm_pkg/podman_store.py](ltvm_pkg/podman_store.py)): podman
  lists the images and then reads each one's top layer to find
  cached ones, and an image removed in between fails that build
  with "getting top layer info: layer not known", as parallel
  slots of `build release` did.  Builds and loads hold a flock
  shared, removals exclusive and without waiting; the file is
  `~/.local/state/ltvm/podman/<hash of the graph root>.lock`,
  so runs with storage of their own do not meet.  Processes
  with different `HOME` or `XDG_STATE_HOME` do not share the
  lock, even in one store.  When `podman info` fails, the graph
  root it last gave in the same environment counts (`.root`
  beside the lock); without one that process removes no images,
  and says so.  The lock is taken per image, so a waiting build
  gets in between two.  What could not be removed goes on the
  `.pending` list beside it, which the next build to finish
  works off; `ltvm uninstall` removes what is on it, or keeps
  the list when the images stay.  Every `podman build` goes
  through `podman_store.build`, which also runs it once more
  when it fails with exactly that error, since other podman
  commands take no lock.
- **Superseded image files.**  After a build makes a new
  `base-*.ext4` current, the dir's other image files that no
  overlay is backed by go (`image_store.prune_superseded`;
  nothing while any overlay's backing file is unknown).

Kernels are left to `ltvm clean`: an older minor is a choice.
Every build warns when the artifacts or podman filesystem has
under 30 GiB free (`cli.build._warn_low_disk`), since a build
that runs out fails late with nothing naming the cause.

### Hot and cold storage

`target_config.ARTIFACTS_DIR` is `LTVM_ARTIFACTS_DIR`, else `[storage]
hot` in `/etc/ltvm.conf`, else `<repo>/artifacts`, resolved once at
import.  In a linked git worktree `<repo>` is the main checkout
(`target_config.main_checkout`), so a new worktree shares what is
already built; images are never replaced in place, so a branch that
rebuilds one cannot move another checkout's VMs' base ([ltvm_pkg/storage.py](ltvm_pkg/storage.py), parsed the way
`[memory]` and `[build]` are: configparser, a bad value warns once and
is ignored).  `[storage] cold` is read at call time and used only by
`ltvm target archive`/`restore`; `storage.cold_root()` refuses one that
does not exist rather than create it, since an unmounted disk's mount
point is the usual reason.

Archiving keeps every path computation unchanged: `<hot>/<target>/<arch>`
moves to the same place under cold and becomes a symlink to it.  The
unit is always an arch dir, never `<hot>/<target>`, so a target with one
arch archived needs no special case.  Code that walks the tree follows
the link (`is_dir()`, `glob`), so `ltvm clean`, status, target list and
doctor see archived targets; what does not follow it was fixed where it mattered:
`target clean`/`delete` remove the cold tree and the link
(`storage.archived_links`, links into cold only), and `target fetch`
refuses an archived target because tar replaces a symlink to a
directory with a real one.  `build status` and `target list` report it
as `storage: cold` plus `cold_path` -- per target in status, on every row
of the arch in target list -- from one helper, `storage.storage_fields`,
so they cannot disagree; the human output lists it under "Cold" in
status and tags the block `[cold]` in target list.

`storage.relocate` is the move: same filesystem, rename and link;
across filesystems, copy to `.<arch>.ltvm-<pid>-copy` beside the
destination (sparse via SEEK_DATA/SEEK_HOLE, modes and ns mtimes kept,
since `IMAGE_ID` is `size:mtime_ns`), `_verify_copy`, then rename and
link, and remove the source last.  A failure before the switch removes
the partial copy.  `move_target` checks everything before moving
anything: VM references (`vm_references`: each `.info`'s IMAGE and
KERNEL and each overlay's backing file, orphan overlays included),
deletability of the source (`survey`: writable dirs, no foreign entries
in sticky dirs), free space plus 1 GiB.  Running VMs always refuse;
stopped ones refuse without `--force`.  `create` records the image via
`current_image`, which keeps the hot spelling, so references normally go
through the symlink and survive both directions; only a cold spelling
(`create --image` resolves symlinks) needs repointing on restore, which
`--force` does with `_update_fields` and `qemu-img rebase -u -F raw`.

Group sharing: a storage dir is "shared" when setgid, or group-writable
for a group that is not the user's own (`storage.sharing`).  Then the
artifact-writing commands (`_ARTIFACT_WRITERS` in `ltvm`) clear the
umask's group bits (`share_new_files`), `run_podman_with_cleanup` adds
`--umask 0002 -e CCACHE_UMASK=002` to a `podman run` with a read-write
bind mount under a shared root (`podman_share_args`), and archive's copy
gives the group the owner's bits and keeps setgid on directories.  VM
commands are left alone on purpose: a group-writable overlay would let
any member write another's VM disk.  The ZFS ownership rules above are
relative to the kernel dir, so they hold on a group-writable tree.
Tests: tests/test_storage.py (`_same_fs` patched to False exercises the
copy path on one filesystem).

### Kernel build inputs (from Lustre tree)

`ltvm build kernel` parses the Lustre tree for the
target's slice: `lustre/kernel_patches/`
- `targets/<lustre_target>.target.in` (else the generated `.target`):
  SRPM version
- `kernel_configs/kernel-<ver>-<target>-<arch>.config`
- `series/<target>.series` + `patches/` -- patch series

then merges [targets/common/kernel-config.fragment](targets/common/kernel-config.fragment)
(plus the per-target `kernels.config` from `targets.yaml`)
and builds vmlinux/vmlinuz/modules/build-tree inside the
build container.

Two layers of config go on top of the base config:

- **The shared overlay**,
  [targets/common/kernel-config.overlay](targets/common/kernel-config.overlay),
  is best effort.  It goes in first and is never forced: what the
  kernel will not take after `olddefconfig` (an unmet dependency, a
  select, a symbol it lacks) is listed in the build log and in the
  kernel's meta.json as `config_overlay_missed`, and the build goes on.
  It holds what every kernel should have but no single target needs to
  boot: InfiniBand for ko2iblnd, BPF with BTF for bpftrace and drgn,
  the multi-gen LRU on at boot (as RHEL and Debian ship it), the
  function and syscall tracers, hung task and lockup reports, THP,
  netem, the debug and fault-injection facilities, and the hardware a
  headless microvm never has (DRM, sound, media, wireless, staging)
  turned off.  The deb-built kernels that start from defconfig get
  the tooling from here; a distro config already has it.
- **The forced fragment** is `kernel-config.fragment`, the per-arch
  `kernel-config-<arch>.fragment`, then the target's `kernels.config`.
  Its values are forced in before and after `olddefconfig`.  A symbol a
  target sets drops out of the overlay; a symbol it sets to `null`
  (`CONFIG_DRM: null`) is whited out of both shared files, which leaves
  it to the kernel's own config.

The four inner scripts share the overlay logic through
`targets/common/kernel-config-overlay.sh`, and the build steps that are
the same for every family (forcing the fragment, the make runs, filling
`/output`) through `targets/common/kernel-build-common.sh`, both staged
beside them with `cross-compile-env.sh`.  The overlay, these helpers and
the whiteouts are all inputs to every kernel's hash.  SRPMs cache under `artifacts/<target>/<arch>/cache/`
with a Rocky-vault fallback for older minors.

The container's tar and `rsync -a` run as container root and keep a
source tarball's owners, so the Ubuntu trees' files (uid 2001 in the
tarball) landed in build-tree/ as one of the user's subuids, which the
user cannot delete.  `_run_kernel_podman` therefore hands them back
after every build, failed ones included, and `target clean` and `ltvm
clean` do the same when a removal is refused
(`podman_run.reclaim_ownership`, `podman_run.rmtree`).  This is done in
Python rather than in the inner scripts, whose bytes are in every
kernel's hash.

### Image

Built as a container via podman, exported to ext4 with
`mke2fs -d` under fakeroot (rootless).  Installs
`packages-{base,server,test,debug}.txt` +
`packages-os.txt`, source-built tools (IOR, mdtest,
iozone, pjdfstest, FlameGraph, drgn), Whamcloud's
e2fsprogs, passwordless root SSH, serial console
autologin, kdump pre-configured (vmlinuz + initramfs
baked in at build time; used only by a VM booted with
`--kdump`, see **Crash dumps**).  No kernel inside the image --
QEMU passes it via `-kernel`.

e2fsprogs is the Whamcloud ("-wc") release CI runs, at the one tag
`DEFAULT_E2FS_TAG` in `targets/common/build-e2fsprogs.sh` pins for the
build containers and images alike.  EL and SUSE images install
Whamcloud's own packages for it from downloads.whamcloud.com
(`install-e2fsprogs-wc.sh`), the ones Autotest installs, so `rpm -q
e2fsprogs` names it and a distro update cannot put the distro's back.
Whamcloud publishes them for EL 8, 9 and 10 (x86_64, aarch64) and SLES
15 SP4 to SP7 and 16 (x86_64; Leap 15.N takes SLES 15 SPN's); an image
with none (Debian, Ubuntu, Leap on aarch64) builds the same tag from
source.  Build containers still build it from source, for the
headers Lustre's ldiskfs build compiles against.  Bumping the tag
moves every container and image hash, not the kernels'.  Its MMP wait matters: 1.47.3-wc3
and later wait about 2 s on a cleanly unmounted target where earlier
ones waited about 11 s (LU-19784), which every test that remounts an
MMP target pays.

`--e2fsprogs BUILD` (`deploy-lustre`, `cluster deploy`) installs
another build over it, after Lustre and before anything is formatted,
as Autotest's e2fsprogs-reviews sessions do on servers and clients: a
directory of RPMs, a Whamcloud release (`1.47.4-wc2`), a Jenkins build
(`e2fsprogs-reviews/1612`, whose run for the node's distro and arch
is used) or the URL of a page that links the RPMs
([ltvm_pkg/e2fsprogs.py](ltvm_pkg/e2fsprogs.py)).  Review builds keep
the release's version, so the install is checked by package header
digest.  It stays on the VM through later deploys.  RPM families only:
a cluster's Debian and Ubuntu nodes keep their own, and a single one is
refused.  Lustre itself still builds against the build container's
e2fsprogs.  Autotest's two groups are conf-sanity, and sanity with mmp:
`ltvm suite queue conf-sanity sanity mmp --deploy-opt=--e2fsprogs=B
--cluster-deploy-opt=--e2fsprogs=B`.

The shmrdma guest driver (`shmrdma/kmod/`) is built per kernel in the
build container (`ltvm_pkg/shmrdma.py`; for a cross-arch image it is
cross-compiled there with `ARCH=`/`CROSS_COMPILE=`, against an overlay
of the tree given host programs by `cross-host-tools.sh` as for
Lustre's cross builds below; cached under
`kernels/<k>/shmrdma/`, or `~/.cache/ltvm/shmrdma/` for a user who does
not own the kernel, by ZFS's ownership rules) and copied into `/lib/modules/<kver>/extra/`
in the final stage; its sources are an image hash input (not for a
MOFED variant, which never carries it).  A kernel it
does not build for gets an image without it (`shmrdma_kmod: false` in
meta.json), which `create --shmrdma` refuses; so does an image that
installs MOFED's kmods, which replace the ib_core the module is built
against.  meta.json's `shmrdma_kmod_images` says which versioned image
files have it, and a fetch carries the old entries over; a VM records
its own file's answer as `SHMRDMA_KMOD` in its `.info` at create, which
start and `vm set --shmrdma` check (an older VM adopts a yes from the
meta).  docs/SHMRDMA.md covers the daemon and the device.
`ltvm_p2pmem.ko`, the driver for `--p2pmem`'s ivshmem device, is built
in the same run where the kernel has `CONFIG_PCI_P2PDMA` (the Makefile
reads autoconf.h, since kbuild leaves CONFIG_* unset for M= builds on
EL10 and 6.13+) and baked beside it; meta.json's `p2pmem_kmod` says
whether the image has it.

**What an ssh command into a guest costs.**  On a cluster the
framework sends every remote command as a new pdsh ssh, so the image
keeps that path short (`setup-ssh.sh`): the EL profile.d scripts that
`bash -c` would source for nothing (environment-modules' tclsh,
scl-init, debuginfod, which2, the colour aliases) are gone, sshd's PAM
session stack has no pam_systemd, and `/usr/local/bin/ssh` shares one
connection per node (ControlMaster), started from `/` because a master
keeps its working directory and would hold a Lustre mount busy.  It
leaves interactive use and callers with their own `Control*` options
alone.  After boot `_seed_kdump_boot` also keeps journald's info
messages off the serial console with a drop-in under /run, so the next
boot still shows its progress; `ltvm-power on` puts it back after a
power cycle, and `ltvm-power off` closes the node's shared connection.
On a two-node replay-single slice the four cut host CPU from 184 to 62
CPU-s and wall time from 264 to 150 s.

### Image files are never replaced

A VM's root disk is a qcow2 overlay backed by an image file
*by path*, holding only the blocks the VM wrote.  Renaming a
rebuilt image over that path left running VMs fine (QEMU
holds the old inode) and every stopped one booting its blocks
over a different filesystem: "No working init found".  So
([ltvm_pkg/image_store.py](ltvm_pkg/image_store.py)):

- Each build, and each fetch, lands as
  `base-<UTC stamp>-<hex>.ext4`; `current.ext4`, a relative
  symlink beside it, names the one new VMs get, and is
  swapped atomically.  `current_image(dir)` is the only way
  to find "the image" -- status, export, publish, doctor and
  create all go through it.
- `create` hands qemu-img the **resolved** versioned file
  (and resolves a symlinked `--image`), so no later build can
  move an overlay's base.
- `base.ext4` is the legacy name, the plain file pre-scheme
  overlays name.  Nothing writes it again: it is current only
  in a directory with no `current.ext4`.  Do not turn it into
  a symlink or a pointer -- old overlays would follow it.
- Publish still ships the current image as `base.ext4`
  (tar `-h` through a tree of symlinks), so the release
  format is unchanged; fetch extracts the image asset into a
  staging dir and installs it versioned.
- `create` records the image's `size:mtime_ns` as `IMAGE_ID`
  in the `.info`; `launch_qemu` reads the backing file from
  the overlay's qcow2 header and refuses to boot when it is
  gone or its identity moved.  A VM without `IMAGE_ID` is
  warned about when the image's mtime/ctime is after its
  `CREATED`, and otherwise adopts the record.
- `ltvm clean` removes image files that are neither current
  nor any overlay's backing file (qcow2 headers in
  `overlays/`, plus every `.info`'s `IMAGE`), and keeps an
  orphan image dir that one still uses -- `--force`
  included.  One overlay whose backing file it cannot read
  keeps every image.

### Kernel files are never overwritten

A kernel dir is keyed on kernel.release, so a rebuild whose
inputs moved without moving the release (the 2026-11-16
config overlay change) lands in the same dir, and the inner
script's `cp ... /output/vmlinuz` wrote through the old
inode.  Every VM created earlier then booted the new kernel
over the modules its image carries: "disagrees about version
of symbol module_layout", `modprobe lnet`: Exec format error.
31 VMs broke at once, and start and doctor said nothing
([ltvm_pkg/kernel_store.py](ltvm_pkg/kernel_store.py)):

- Each build's and each fetch's vmlinuz is also hard-linked
  as `vmlinuz-<UTC stamp>-<hex>` (a copy with the same
  size:mtime where links fail).  `vmlinuz` stays a real
  file naming the current one, so image builds, export,
  kdump seeding and an older ltvm read it unchanged.
- `kernel_store.replacing(kdir)` wraps every kernel build's
  podman run and the kernel asset's untar.  It takes the
  name `vmlinuz` off the inode first (a legacy `vmlinuz`
  with no versioned link is renamed to one), so the write
  makes a new file; afterwards it links the new one and
  prunes versioned files no VM uses, and a failed run puts
  the previous one back.  The inner scripts are untouched:
  their bytes are in every kernel's hash.
- `current_kernel(dir)` is how create finds "the kernel"
  (`resolve_os_artifacts`): the versioned file, so `KERNEL`
  names one no rebuild moves, with its `size:mtime_ns` as
  `KERNEL_ID`.
- `launch_qemu` refuses a VM whose kernel is gone or whose
  identity moved (`check_kernel`), naming the fixes:
  recreate, or `ltvm vm set <vm> --current-kernel` and copy
  the new modules in.  When a versioned file with the
  recorded identity is still there -- a VM that adopted the
  record on a legacy `vmlinuz` -- it is repointed there
  instead.  No `KERNEL_ID`: warned when the kernel changed
  after `CREATED`, otherwise adopted, with the versioned
  name.  `ltvm doctor` reports the same VMs
  (`kernel_problem`, read-only).
- Publish excludes `vmlinuz-*` from the kernel asset, which
  carries the current kernel as `vmlinuz` as it always has:
  no schema change.
- `ltvm clean` offers superseded versioned files in the
  kernel dirs it keeps (`kernel-file`), never one a VM's
  `KERNEL` names or whose identity a `KERNEL_ID` records;
  an `.info` this ltvm cannot load is read raw for those two
  keys.  `fetch --replace` still removes the whole dir, as
  it does the image dir.

## Exporting Images

`ltvm target export` repackages a built image + its
kernel + GRUB2 into one self-contained bootable disk -- for
people (or clouds) that don't have the ltvm runtime.

The disk is GPT and boots under both BIOS and UEFI: a BIOS
boot partition holding GRUB's core.img, an EFI system
partition holding a `BOOTX64.EFI` at the removable-media
path (so no NVRAM entry is needed), then root, last so it
can grow.  Both loaders read the same `grub.cfg`.  UEFI is
not optional on GCE's H4D: it falls back to legacy BIOS, and
that BIOS cannot read its NVMe boot disk.  The UEFI loader is
built with `grub-mkimage`, not `grub-install`, whose EFI mode
is distro-patched both ways (Ubuntu's switches to a Secure
Boot shim layout when `grub-efi-amd64-signed` is installed;
RHEL's refuses without `--force`).  Host needs `dosfstools`
and GRUB's x86_64-efi modules (`grub-efi-amd64-bin` /
`grub2-efi-x64-modules`); `ltvm install` and `ltvm doctor`
cover both.  Export needs `losetup` and `mount`, so it is
Linux-only: on macOS doctor prints a note instead of counting
the missing tools as issues.

```bash
ltvm target export rocky9                      # bootable qcow2
ltvm target export rocky9 --format raw
ltvm target export rocky9 --format gce \
    --disk-size-gb 20 --ssh-key ~/.ssh/id_ed25519.pub
```

`--format gce` writes the `disk.raw` tar.gz (oldgnu format,
whole-GiB disk) that Google Compute Engine's custom-image
import requires, and fixes up the guest for it: an explicit
NetworkManager DHCP profile for eth0, because ltvm's own
images take their address from the `fc_ip=` kernel cmdline
that GCE never passes.  The fstab `/` entry is rewritten to
`UUID=` for *every* format -- the image ships `/dev/vda`,
which is right only for ltvm's unpartitioned microvm boot.

The printed `gcloud compute images create` line carries
`--guest-os-features=UEFI_COMPATIBLE,GVNIC` (GVNIC only when
the image's kernel has `gve`).  Leave `UEFI_COMPATIBLE` off
and GCE boots the image through legacy BIOS; GVNIC is the NIC
the newer families (C4D, H4D) use.

Every format also gets `ltvm-growroot.service`, which grows
the root partition and its ext4 at boot to fill the disk.
The export sizes the partition to the image, and the disk it
boots from -- a GCE boot disk sized at instance creation, a
`qemu-img resize`d qcow2 -- is usually bigger.  It needs
`sfdisk`, which Debian and Ubuntu ship in the separate
`fdisk` package; the export warns when the image lacks it.

A base image ships no Google guest agent, so GCE cannot
inject SSH keys: export rocky10's `gce` variant
(`--variant gce`), which carries it, or pass `--ssh-key` to
bake a key in.  `--format gce` turns off password SSH and
locks root, but the image is otherwise ltvm's lab build --
don't open port 22 to the world.

## Lustre/Kernel Compatibility Gate

`ltvm` checks Lustre tree compatibility with the target's
`lustre.mode` (`server_ldiskfs` / `server_zfs` / `client`)
before any Lustre-involving build.

```bash
ltvm target validate rocky9 --lustre-tree ~/lustre-release
# Exit: 0 compatible (or warning), 1 refused, 2 could not tell

# Bypass a refusal (not hard errors):
ltvm build all rocky9 --lustre-tree ~/lustre-release --force-compat
```

A server series comes from `which_patch` when it is listed there.
Otherwise it is chosen the way Lustre's configure chooses it: by
version for vanilla and Debian kernels (`vanilla_ldiskfs_series`;
configure has no Debian case), by base
version and ABI for Ubuntu ones (`ubuntu_ldiskfs_series`), by
filename for the rest.  When a kernel build-tree exists, the series is
then applied in order to a scratch copy of the files it touches, as
the ldiskfs build stages them -- each patch on top of the ones before,
with GNU patch, because BSD patch rejects hunks GNU patch's fuzz takes.
A host with no GNU patch (stock macOS) skips that step and says so.

**Ubuntu servers** (`ubuntu2604-server`).  configure treats a kernel
as Ubuntu's only when its utsrelease.h defines
`UTS_UBUNTU_RELEASE_ABI`, which Ubuntu's packaging writes and a kbuild
from linux-source does not, and reads the ABI from the release's
second field.  So the target pins the exact source upload
(`kernel_deb_source: linux-source-7.0.0=7.0.0-14.14`), sets
`CONFIG_LOCALVERSION="-14-lustre"`, and `kernel_build._mark_ubuntu_abi`
adds the line to the build-tree.  Miss either and Lustre quietly
builds the vanilla `ldiskfs-7.0-ml` series instead.  The kernel is
defconfig plus ubuntu2604's options plus the target's own.  It needs
`CONFIG_KPROBES`, without which every Lustre module fails to load with
-EOPNOTSUPP (libcfs finds `kallsyms_lookup_name` through a kprobe);
the shared overlay sets it for every target, since arm64's defconfig
leaves it off.

**Debian's kernel config** (`debian13`).  The container stages
Debian's own config for both arches, from the linux-image packages of
the upload the source is pinned to, in `$KERNEL_DEB_CONFIG_DIR`
(`config-amd64`, `config-arm64`); `kernel-build-inner-deb.sh` starts
from `config-<deb arch>` there instead of defconfig.  Containers that
do not stage one (the Ubuntu targets) keep defconfig.

**SLES kernels** (`opensuse156`).  A target with `kernel_suse_source`
(the GitHub organisation) builds a SLES kernel from SUSE's own release
tags, not an SRPM: `kernel_build._build_kernel_suse` reads the version
(`lnxmaj`+`lnxmin`, "6.4.0") and release from Lustre's SLES `.target`
(a kernels.available `srpm_version: <version>-<release>` picks another
tag) and downloads `rpm-<version>-<release>` from SUSE/kernel, the
expanded source, and that tag's `config/<arch>/default` from
SUSE/kernel-source.  The expanded tree matched applying the tag's
`series.conf` to the vanilla tarball, except one drm CI text file
(checked 2026-10-13).  It saves applying 60,000 patches: one `patch`
process each takes most of an hour, and one `patch` run for all of
them loses a file that a revert deletes and a later patch recreates.
`CONFIG_SUSE_KERNEL` is what makes Lustre's configure take it for SUSE's
(and install modules under `updates/`).  The kernel is named
`6.4.0-<release>_lustre-default`.  No module carries SUSE's "supported"
mark, so the image sets `allow_unsupported_modules 1`, as SLES sites
running Lustre do.  The userspace is Leap 15.6 (`os_family: suse`,
zypper; systemd runs `/etc/init.d/boot.local`, not `/etc/rc.local`).
SUSE paths stay in `targets/opensuse156/` (`setup-suse.sh` replaces
`common/setup-kdump.sh`) so no other target's image hash moves.  The
build container points `CONFIG_SITE` at SUSE's site-config, the
counterpart of EL's `/usr/share/config.site`, so Lustre installs under
`/usr/lib64` there too, the path SLES's own Lustre packages use.

**SLES 16** (`opensuse160`, kernel `6.12-sles16.0`, client, x86_64
only) is the same build on a Leap 16.0 userspace, which differs from
15.6 in ways kept inside `targets/opensuse160/`: the kernel is built
with GCC 13 (`GCC_VERSION` in SUSE's rpm/config.sh; Leap 16's gcc is
15), linked first on the container's PATH; site-config's file is
`<arch>-pc-linux-gnu`; there is no rc-local generator, so the image
has an `ltvm-rc-local.service`; PAM's and sudo's files live in
/usr/lib/pam.d and /usr/etc, so `setup-ssh.sh` gets /etc copies; and
Whamcloud's sles16 e2fsprogs RPMs carry /lib64 and /sbin links that
collide on the merged /usr, so the target installs them with `rpm
--excludepath` through its own `install-e2fsprogs-wc.sh`.  Its kernel
installs modules under the container kmod's `/usr/lib/modules`, which
`_move_usr_lib_modules` puts back at `modules/lib/modules`.

## ZFS

ZFS is a per-build option, not a property of a target.  It
is entirely out-of-tree, so it sits between the kernel and
Lustre: it *reads* the kernel build-tree and changes
nothing about it, and it is installed into a VM at deploy
time rather than baked into the image.  Nothing about a
target's container, kernel or image artifacts depends on
it -- which is what lets it be a flag.

```bash
ltvm build zfs rocky9                                  # standalone
ltvm build lustre rocky9 --lustre-tree ~/lustre-release --zfs
ltvm deploy-lustre co1-zfs --lustre-tree ~/lustre-release --zfs --mount
ltvm cluster deploy co2 --build ~/lustre-release --zfs --mount
```

`--zfs` on a **build** means "build the ZFS OSD".  The
result has *both* backends: `--enable-server --with-zfs`
produces osd-ldiskfs and osd-zfs from one build, and
`FSTYPE` picks between them at test time.

`--zfs` on a **deploy** additionally means "run this VM on
ZFS", so it implies `--fstype zfs`.  Pass `--fstype
ldiskfs` alongside it to stage ZFS on a VM you want to
keep running ldiskfs.  `--fstype` writes the setting into
the VM's `cfg/local.sh`, which is what `llmount.sh`,
`auster` and a bare `sanity.sh` all read, as
`FSTYPE=${_ltvm_env_FSTYPE:-zfs}`: FSTYPE in the
environment still picks the backend, as it does for the
counts.

Every deploy streams the staging's stock `cfg/local.sh`
over the VM's, so `deploy_to_vm` reads ltvm's OST count,
FSTYPE and cluster blocks first and puts back those it did
not rewrite (`read_kept_blocks`/`restore_kept_blocks`).
That is what makes `--ost-count` and `--fstype` sticky,
and keeps a cluster member's cluster block through a
single-node deploy.  A `cluster deploy` takes its backend
from the cluster record when no flag gives one, and
`cluster llmount` refuses a first client without the
cluster block rather than format a one-node filesystem.

A ZFS deploy also writes `/etc/modprobe.d/ltvm-zfs-mmp.conf`
(`zfs_multihost_fail_intervals=0`) and sets the loaded module's
parameter to match (`deploy.configure_zfs_mmp`).  mkfs.lustre turns
multihost on for every pool, and a guest stalled ten MMP intervals by
host load had its pool suspended and, with failmode=panic, panicked.
The setting keeps the MMP writes and import check and drops only the
suspend.

It also caps the ARC (`deploy.configure_zfs_arc`), in
`/etc/modprobe.d/ltvm-zfs-arc.conf` and on the loaded module.  ZFS's own
`zfs_arc_max` on Linux is 5/8 of memory or all but 1 GiB, whichever is
more, and a VM running the client and every server on ZFS ran out of
memory under it.  `auto`, the default, is a quarter of the guest's
MemTotal with a 640 MiB floor, and no cap where that would not be under
ZFS's own (`zfs_arc_max_bytes`).  MemTotal rather than `-m`, because the
kernel's own memory and, under `--kdump`, the crash kernel's reserve (512
MiB from 2 GiB up) come out of it: a 2048 MiB VM has 1958 MiB, 1448 with
kdump.  Either way its cap is the 640 MiB floor.
The floor is there because a transaction whose memory reservation is
larger than the ARC target is never assigned: the MDT thread retries
forever.  Unlinking a 2000-stripe file (sanity 27Cd) reserves 504 MiB
and hung a 2048 MiB VM capped at 362 MiB; a value under the floor warns.
`--zfs-arc-max` on `deploy-lustre` and `cluster deploy`, else
`LTVM_ZFS_ARC_MAX`, takes `auto`, `off` (removes ltvm's file; the loaded
module keeps its cap until it is reloaded), a size (`768M`, `1G`; a bare
number is MiB) or a share (`30%`).  A value ZFS would ignore (under 64 MiB, or not under MemTotal)
fails the deploy.  `suite queue` takes it as `--deploy-opt=--zfs-arc-max=N`
and `--cluster-deploy-opt=...`, or from the environment, which its
deploys inherit.

For ZFS the test framework takes `MDSDEV*`/`OSTDEV*` as
the **vdevs** to build pools on and derives the dataset
names itself (`$FSNAME-mdt1/mdt1`), so the `/dev/vd*`
mapping deploy already writes is what ZFS wants too --
nothing else in cfg/local.sh changes.

### Version

`--zfs-version VER` (implies `--zfs`) overrides the
target's `zfs.version` in targets.yaml, which in turn
overrides `DEFAULT_ZFS_VERSION` in
[ltvm_pkg/zfs_build.py](ltvm_pkg/zfs_build.py).  Release
tarballs come from openzfs/zfs and cache globally under
`artifacts/cache/zfs/`.  That cache is group-writable on a
shared host, so every tarball is checked against a sha256
before use -- on download, on a cache hit, and again from the
same open file as it is unpacked.  The sums are pinned in
`_PINNED_SHA256` (from the release assets' published digests);
**add one there when a target moves to a new ZFS version**.  An
unpinned version takes its sum from the release's
`zfs-<ver>.sha256.asc` and keeps it in the user's own cache.

rocky8 pins 2.3.4 rather than 2.4.4: 2.4 dropped support
for the 4.18 EL8 kernel.

`--zfs-source DIR` (on `build zfs`, `build lustre`, `build
all`, `deploy-lustre`, `cluster deploy`; implies `--zfs`)
builds an OpenZFS tree of the user's instead of a release, for
a fix no release has yet.  Its version is
`zfs_build.source_label()`: the tree's META version and a
digest of its files (in a git checkout, what git would commit,
so build output left in the tree does not count), e.g.
`2.4.99-src-1a2b3c4d5e6f`.  The files are copied into the
artifact's `src/`, `./autogen.sh` runs first when there is no
`configure` (outside zfs-build-inner.sh, whose bytes are in
every ZFS artifact's input hash), and meta.json records
`zfs_source`.  Everything after that -- the Lustre build's
`zfs_dir`, deploy's `find_zfs_staging` -- is the release path
unchanged.

### DKMS

`--dkms` (on `build lustre`, `deploy-lustre`, `cluster
deploy`; implies `--zfs` for a server build) ships modules
that dkms built from the packages Autotest's full-zfs-dkms
installs: zfs-dkms and lustre-all-dkms, or lustre-client-dkms
for a client-only build.  It is a second step after the
ordinary Lustre build
([ltvm_pkg/dkms_build.py](ltvm_pkg/dkms_build.py),
dkms-build-inner.sh): the packages are made from the same
sources, dkms builds them for the target's kernel in the
build container, and the modules replace the staged ones by
name.  Userspace and the test modules stay the ordinary
build's.  ZFS's DKMS modules go into the Lustre staging,
which a deploy streams after the ZFS artifact, so that
artifact is not changed.  The staging meta records the
packages under `dkms`, and a deploy prints them.

The staged build decides what a deploy ships, as with ZFS: a
suite queue on a tree built with `ltvm build lustre --dkms`
runs the DKMS modules.  A deploy that has to rebuild (an
edited source) goes back to the ordinary modules unless it
has `--dkms` itself.  Every DKMS module is shipped; on
Autotest's nodes the ones kmod-lustre already installed stay.
A rocky8 build took 15 minutes at 12 jobs, against 2 to 5
without `--dkms`.  Not covered: installing the packages on
a node (their dependencies and scriptlets, and dkms's
autoinstall at boot), and Debian's DKMS packages.

### Artifact

`kernels/<kver>/zfs/<version>/` holds `src/` (configured
and built in place, for Lustre's `--with-zfs`) and
`staging/` (a `make install DESTDIR=` tree, for
deploy-lustre to stream into a VM).  It is keyed on the
kernel's release string **and** the kernel artifact's
`input_hash`, because zfs.ko links against Module.symvers
-- which moves when a kernel patch changes without
kernel.release changing.

The ZFS a VM receives is never chosen by the command line:
`build lustre` records the version and the artifact directory
(`zfs_dir`) in the staging meta and deploy ships exactly that
one, since osd_zfs.ko is linked against one specific ZFS build.

**Shared artifacts on a multi-user host.**  Only the kernel
artifact's owner (or root) builds ZFS into it, and only over a
`zfs/` it owns: ownership decides, not access(), because a
default ACL can make `zfs/` group-writable and a group member
building there would own what every other user loads.  Anyone
else builds into
`$XDG_CACHE_HOME/ltvm/zfs/<target>/<arch>/<kver>/<version>/`
(default `~/.cache/ltvm/...`), same layout, and downloads the
tarball to `~/.cache/ltvm/cache/zfs/` when the shared cache is
not writable.  After every owner's build, failed ones included,
`zfs/` loses the group/other write bits the kernel dir lacks.

A shared build is used only when it has `meta.json`, belongs
to the kernel dir's owner, and nothing in it is writable beyond
what the kernel dir allows; otherwise it is ignored with a
warning and the user's own is built.  A fresh trusted shared
build wins over the user's, so the owner saves every user the
build (1-5 minutes) and its ~900 MB (700 MB `src/`, 180 MB
`staging/`) by prebuilding: `ltvm build zfs <target> --kernel
<k>` as the account that owns the artifacts.  Builds into one
dir are serialized by a `.<version>.lock` beside it.

Deploy ships the ZFS dir the Lustre staging recorded, and fails
naming it when that dir has no complete build (no `meta.json`,
another version, no zfs.ko) rather than substitute another.

Per-user builds are never pruned with their kernel: `ltvm
clean --user-zfs` previews those whose kernel is gone from
artifacts (~900 MB each) and `--apply` removes them.  It only
touches the user's own cache.

Both rhel and debian build containers work; the inner
script picks dnf or apt for its extra build deps and takes
the library directory from `rpm --eval %{_libdir}` or the
Debian multiarch triplet, which is where the VM's ldconfig
will look for libzfs.  Any other os_family is refused up
front rather than inside the container.

`ltvm build zfs` works on a **client** target too -- ZFS is
a filesystem, not a server component.  What a client target
cannot do is `--with-zfs`, which needs `--enable-server` to
have an OSD to build; nothing in ltvm consumes a ZFS
artifact built for a client target, so it is only useful if
you are going to install it yourself.

Built per (target, arch, kernel, version):

| target | kernel | ZFS |
|---|---|---|
| rocky8 | 4.18 | 2.3.4 |
| rocky9 | 5.14 | 2.4.4, 2.3.4 |
| rocky10 | 6.12 | 2.4.4 |
| ubuntu2404 | 6.8 | 2.4.4 |

### Publishing

`ltvm target publish` emits a `zfs` asset only when the
Lustre being published was itself built with ZFS.  It
carries `staging/` and not `src/`: staging is what a
fetcher installs into a VM (~48 MB compressed), while
`src/` is only needed to *build* Lustre `--with-zfs`, adds
~180 MB, and `ltvm build zfs` reproduces it in well under
two minutes.  A fetched ZFS therefore reads as stale to
`ltvm build zfs`, which is correct -- it has no source to
configure against.

The kernel asset excludes `zfs/` for the same reason it
excludes `mofed-kmods/`: a fetcher who never passes
`--zfs` should not pay for it.

## VM Management

```bash
ltvm create co1-single --vcpus 2 --mem 4096 --mdt-disks 1 --ost-disks 3
ltvm create co1-single --root-size 20G   # OS disk (default 8G)
ltvm create co1-single rocky9 --dry-run  # resolve + validate, write nothing
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount
ssh co1-single 'lctl dl'
ltvm llmount co1-single               # mount
ltvm llumount co1-single              # unmount (= llmount --cleanup)
ltvm vm console-log co1-single
ltvm vm console-log co1-single -f     # keep streaming (tail -F semantics)
ltvm vm nmi co1-single                # inject NMI -> panic + dump
ltvm vm power co1-single off          # cut its power; `on` boots it
ltvm vm snapshot co1-single [tag]     # snapshot the overlay disk
ltvm vm snapshot co1-single --delete tag
ltvm vm restore co1-single [tag]      # restore (no tag: list them)
ltvm vm snapshot co1-single t --memory   # RAM + devices + disks
ltvm cluster snapshot co1 t; ltvm cluster restore co1 t   # whole cluster
ltvm vm set co1-single --vcpus 2 --mem 4096   # resize a stopped VM
ltvm create co1-hdd --disk-dir /mnt/hdd --disk-cache none --disk-prealloc
ltvm vm crash-collect co1-single --mod-dir $CO/1
ltvm destroy co1-single
```

A deploy's guest steps (depmod, ldconfig, cfg/local.sh) may each take
`LTVM_DEPLOY_TIMEOUT` seconds (default 600), and the tar|gzip|ssh copy
stops only after that long without progress
([ltvm_pkg/deploy.py](ltvm_pkg/deploy.py) `step_timeout`).  A fixed 120s
on the whole copy failed every deploy of a 380 MB staging on a host at
load 60; ssh's keepalives catch a dead guest in 30s, so the limits only
bound a command that is still running.  llmount.sh under `--mount` gets
`llmount_timeout()`, which grows with the target count and triples per
target on ZFS; `--mount-timeout` overrides it.  ssh and scp get the
guest password through `SSHPASS` (`sshpass -e`), never argv, so no
exception or `ps` listing shows it.

The VM commands answer under `vm` too: `ltvm vm create` is `ltvm
create`, and likewise for `destroy`, `start`, `stop`, `list`,
`claim`, `release`, `deploy-lustre`, `llmount`, `llumount` and `doctor`.  One parser
registered under both groups, so there is nothing to keep in sync.

**Memory snapshots** (`ltvm_pkg/mem_snapshot.py`, QMP half in
`mem_snapshot_qmp.py`): every node paused, RAM saved by QMP migrate to a
file, root overlay by an internal qcow2 snapshot (a random suffix keeps
VM and cluster tags apart), raw data disks copied; restore starts each
QEMU with `launch_qemu(incoming=True)` (`-S -incoming defer`) and resumes
all together.  The manifest's `.info` fields must match before anything
is stopped.  Design, measurements and the refusals:
[docs/CLUSTER_SNAPSHOTS.md](docs/CLUSTER_SNAPSHOTS.md).

**Owner/session metadata:** New VMs persist an advisory opaque `owner_id`.
Agent controllers should export `LTVM_OWNER_ID=<durable-session-id>` before
running normal create commands.  (If you do run create under sudo
anyway, use `sudo -E`: plain sudo drops the variable and the VM silently
takes the `pid:` fallback.) `--owner ID` / `--owner-id ID` override the
environment; otherwise LTVM uses `pid:<invoking-ltvm-pid>`. Cluster create
resolves once and applies the same owner to every member. Discover it through
`ltvm list --json`; legacy VMs report `owner_id: null`. See
[docs/VM_OWNERSHIP.md](docs/VM_OWNERSHIP.md).

**Claims:** `ltvm_pkg/vm_claim.py` records which session is using a VM
(`ltvm claim`/`release`, files in `VM_DIR/claims/`, mode 1777, rewritten
in place under flock).  `vm_claim.require()`/`check()` gate deploy,
llmount, the lifecycle commands (in `_require_manageable`, and in the CLI
wrappers ahead of `_vm_privileges` so a refusal never prompts for sudo),
the `vm` actions and the cluster commands; `auto_claim()` claims for a
session owner on deploy.  Claims do not stop two deploys from one
session, so `deploy_to_vm` also holds `vm_claim.deploy_lock(vm)`, a
flock on `claims/.<vm>.deploy` naming the holder's pid.  A second
deploy into the VM fails at once with `DeployInProgress` naming that
pid, rather than waiting: a deploy that starts the moment the first
ends lands over whatever the first was there to do.
`require_no_deploy` makes the same check before the build, for
deploy-lustre and for a cluster deploy's own nodes (so `--server-only`
and `--client-only` still run side by side).  Two at once had two tars
writing the same files ("Cannot open: File exists") and two ldconfigs
racing on `/etc/ld.so.cache~`, each run failing on the nodes the other
finished first.  Memory snapshot and restore, `start`, `stop` and
`set` take the same lock (`doing=` names which, written after the pid,
for the refusal), so none runs on a VM another has in hand.  A cluster
deploy holds its nodes' locks with `deploy_locks()` from their deploys
until the cluster record is written; a `deploy_lock()` of one of those
nodes inside it, from any thread of the process, passes.  Nothing waits
on this lock, so no lock order can deadlock on it.  Tests:
`tests/test_snapshot_locks.py`.  `tests/conftest.py` points `CLAIMS_DIR`
at a tmpdir and drops the session variables, since the suite often runs
under an agent.  Contract: docs/VM_OWNERSHIP.md#claims.

**Disk floor:** a new VM (`create`, or a whole `cluster
create`) is refused, or under `--wait` waited on, while the filesystem
for its overlay or its data disks (`--disk-dir`) would keep less than
the floor free once it has grown: 3 GiB of root overlay and half its
data disks, or all of them with `--disk-prealloc`
(`disk_floor.wait_for_room`, in line: host_wait; a failover
partner counts no data disks).  The floor is `--disk-floor
SIZE` (0 turns the check off), else `[storage] vm_free_floor` in
/etc/ltvm.conf, else 15G.  It runs after the dry run and before
anything is written, and the time it waits comes off the memory
`--wait`.  Converging an existing VM is not checked.  On 2026-12-17 a
full overlays filesystem paused every guest on Sookie in QEMU's
io-error state.  `tests/conftest.py` gives `disk_floor._statvfs` a
petabyte free.  Admission is host wide
([ltvm_pkg/disk_reserve.py](ltvm_pkg/disk_reserve.py)): under one flock
(`disk-admit.lock` in the queue registry) each admitter subtracts every
live reservation on the filesystems its own disks go on, each queue's
and each create's, then writes its own (a `d-*.json` it holds locked
while it lives).  `cluster create` reserves the whole cluster before any
node, so each node's create finds its VM reserved and adds nothing.  A
reservation outlives its owner while one of its VMs runs, and is removed
once none of its VMs exist.  What a VM's files hold is subtracted from its reservation,
and a file or VM listed twice counts once.

**Disks:** `--disk-size` sizes the MDT/OST scratch disks; `--root-size`
sizes the VM's own OS disk (default 8G, floor 1G, and never smaller than
the base image it overlays).  The guest's rc.local grows the root
filesystem into whatever the overlay is, so the flag is the whole
mechanism.  Both are fixed at create time -- `ltvm create` against an
existing VM warns that a differing value was ignored.  `cluster create`
takes `--root-size` too and applies it to every node.

**Where the data disks live and how QEMU opens them:** three create
options, for measuring I/O on a real host device.  `cluster create`
passes all three to every node but a failover partner, which has no
disks of its own.

- `--disk-dir DIR` (`DISK_DIR`) puts the MDT/OST disks in DIR, which must
  be absolute, exist (ltvm never makes it: an unmounted mount point is
  the usual reason it does not) and hold no comma (QEMU's `-drive`
  parser splits on them).  The root overlay stays in `overlays/`.
  `VMInfo.disk_path` is the one place the path is made; destroy finds
  the disks through the `.info` (`_disk_dir_files`, an exact
  `<vm>-disk<N>.img` match, since the directory is the user's), `ltvm
  clean` counts them, and doctor reports a VM whose disks or directory
  are missing and orphans in the directories VMs use, which `--fix`
  leaves alone.  Written as the user when the user can, else through
  sudo and chowned back, as `overlays/` is.  A disk snapshot covers only
  the overlay, so nothing there changes; a memory snapshot copies these
  disks, and its restore replaces them.
- `--disk-cache MODE` (`DISK_CACHE`: none, writeback, writethrough,
  directsync, unsafe) sets `cache=MODE` on the root overlay's, each data
  disk's and each NVMe disk's `-drive`.  Unset (an empty `DISK_CACHE`,
  which is also what an older `.info` loads as) is ltvm's default,
  `VMInfo.cache_mode`, read at every start: `[storage] disk_cache` in
  /etc/ltvm.conf, else `unsafe`.  QEMU turns each guest flush into a
  host fdatasync under every other mode; unsafe keeps the flushes'
  ordering inside the guest and drops only their durability across a
  host crash, which a test VM does not need, and a sanity VM spent 7%
  of its time in those flushes.  QEMU still writes everything to the
  host page cache, so host reads (snapshot copies, `qemu-img` on a
  stopped VM) see it.  Nothing that must outlive a VM is opened through
  this path: base images are the overlays' read-only backing files, and
  image builds run no QEMU.  `ltvm vm set --disk-cache MODE|default`
  changes it on a stopped VM.  A shared disk (`--share-disks`,
  `--disks-from`) is always `cache=none` (`SHARED_DISK_CACHE`,
  `VMInfo.data_cache_mode`) whatever the default, and any other
  explicit mode is refused there; such a VM's root overlay and NVMe
  disks still take the default.  `create`, `create --dry-run`,
  `cluster create --dry-run` and `list --json` (`disk_cache: {root,
  data}`) report the mode, and run records carry it.  ltvm sets no
  `aio=`, so QEMU uses its thread pool, which works with every mode;
  `aio=native` would need none or directsync.  none and directsync open
  the file `O_DIRECT`, which the filesystem must support (tmpfs did not
  before 6.6); `discard=unmap,detect-zeroes=unmap` work under any mode.
- `--disk-prealloc` (`DISK_PREALLOC`) makes the disks with `qemu-img
  create -f raw -o preallocation=falloc` instead of `truncate`, falling
  back to `full` (and recording that) when falloc fails for any reason
  but ENOSPC; `--disk-prealloc=full` asks for full, which writes the
  zeros so the host has no unwritten extents to convert on the first
  write.  A preallocated disk is attached `discard=ignore,
  detect-zeroes=off`: mkfs discards the whole device, and with `unmap`
  that punched the allocation back out.  Mind the optional argument:
  `--disk-prealloc rocky9` reads the target as the mode and is refused.

All three keys load as empty from an older `.info`, which is exactly
the old behaviour, except that an empty `DISK_CACHE` now starts the VM
with ltvm's default cache rather than QEMU's.  An older ltvm ignores
the keys: it looks for a `--disk-dir` VM's disks in `overlays/` and
refuses to start it, starts every VM with QEMU's default cache, and its
`vm set` (a full `.info` rewrite) drops all three.

**Another OS on the same disks:** `ltvm vm reimage <name> --target T
[--kernel K]` (`cmd_reimage`) stops a VM, gives it a new root disk from
T's image, and starts it.  Its name, addresses, size, variant and data
disks stay, so a Lustre server changes distro with its targets as they
are.  Everything on the old root disk goes, its snapshots with it.  The
new disk is made before the VM stops, so a target without an image
leaves the VM as it was.  In a cluster, follow it with `cluster deploy
--node <name>`, which writes the cluster's configuration back.

**Resizing:** vCPUs and memory are not fixed: `ltvm vm set <name>
--vcpus N --mem MB` rewrites them in the stopped VM's `.info`, which
`launch_qemu` reads on every start, so the VM keeps its disks and
installed state.  It refuses a running VM, whose QEMU would keep the
old size while `list` showed the new one.  The host memory check runs
at the next `start`, as for any VM.

**Host memory:** the default is pooled packing (below;
`mem_packing.DEFAULT_MODE`); `[memory] packing = reserved` or
`measured` (Linux) chooses another.  On macOS pooled packing covers the
suite queues' guests only (Pooled packing on macOS, below).
Under the reserved count, `create` and `start` admit a VM only when the
running VMs' `-m` plus its own fit MemTotal less a reserve
(`qemu_run._memory_shortfall`): 25%, at least 1 GiB and at most 8 GiB
(`_memory_reserve`).  It was 1 GiB or 10%, which let a 24 GiB Mac admit
22 GiB of guests beside its podman machine and desktop apps and swap
until the podman machine could not start.  `[memory] reserve` in
`/etc/ltvm.conf` (`site_config.path()`; `LTVM_SITE_CONFIG` moves it, and
the tests point it at a file that does not exist) replaces the default:
MiB, `NM`/`NG`, or `N%`, read raw since configparser would take `%` for
interpolation.  It is host-wide, not per-user, because the budget counts
every user's guests.  `[memory] overcommit` there multiplies the budget
for the sum, never for one VM.  It is 1.0 unless set, for hosts running
KSM; a value below 1.0 or not a number warns once per process and counts
as 1.0.  In a container MemTotal is the host's, so the budget is the
cgroup's `memory.max` when that is smaller (`qemu_run.memory_budget`).
`ltvm list` reports the same budget (`mem_available_mb`, `mem_free_mb`
in `--json`), and `cluster create` checks all its nodes against it
before it makes any (`_require_cluster_memory`).  Under pooled and
measured packing `mem_available_mb` is the `-m` ceiling (the budget
times `packing_cap`, or times `overcommit` when that is larger) and
`mem_free_mb` is what the running VMs leave of it.  Neither is the room
for new guests; under pooled, `ltvm host capacity` reports that.

On macOS the budget also counts the invoking user's applehv podman
machines at their configured `Resources.Memory`, running or not
(`qemu_run.podman_machine_memory`, read from the machine's JSON file
under `$XDG_CONFIG_HOME` or `~/.config`, not `podman machine inspect`,
since `--wait` polls it and sudo would ask root's podman; inspect is
the fallback when no file is found and ltvm is not root).  On 2026-12-01 a 48 GiB Mac admitted 24 GiB of guests,
then a 16 GiB podman machine build and the desktop took the rest, and
WindowServer stalled.  `list` shows it as `mem_podman_mb`.  When the
count passes, `_live_shortfall` checks the host's live numbers
(`live_memory`: MemAvailable, or `kern.memorystatus_level` and
`kern.memorystatus_vm_pressure_level` on macOS): pressure must be
below critical (warning lasts hours on a busy Mac), and available less
what the running guests may still fault in (`-m` less resident,
`resident_mb`: footprint(1)'s figure on macOS, which counts compressed
pages that RSS leaves out; divided by `[memory] overcommit`; a guest whose
size cannot be read counts whole)
less 1 GiB must hold the new `-m` (`live_headroom`).  The reserve is not
taken off again there: what is in use is already out of the available
figure.  In a container the count uses the cgroup's `memory.max` but the
live check the host's MemAvailable.  `cluster create` checks the sum of
its nodes against the live room too, without `--wait`, and counts the
podman machine with it.  Linux PSI is not read.  Nothing acts after
a launch: a guest admitted with room can still be squeezed later.
`tests/conftest.py` stubs both host readers.

**Measured packing:** `[memory] packing = measured` in
`/etc/ltvm.conf` (`mem_packing.py`; `reserved` is the count above) is
for hosts that only run guests.  `settings()` returns
None (reserved count, with a note) unless host KSM is running, because
the hold below is what KSM leaves.  `memory_budget()` then takes the
larger of `packing_cap` (3) and `overcommit` as the overcommit, so the
`-m` sum is a hard cap, and `live_headroom` becomes
`_measured_headroom`: MemAvailable less the reserve (not the 1 GiB
floor) less what each running guest may still grow into,
`packing_hold` (0.5) of its `-m` less its PSS from
`/proc/<pid>/smaps_rollup` (PSS, not RSS, because KSM's shared pages
are divided among the guests that map them; another user's QEMU, whose
smaps_rollup is unreadable, falls back to its RSS from `statm`).  The
new guest needs room for its expected hold (`admitted_mb`).
`live_admits()` decides for `create` and `cluster create` alike, and
also admits whatever `_reserved_room` (the reserved count's live check)
would, so measured never packs tighter than reserved; on Sookie, with
KSM off and other users' guests, it once admitted 3 of 40.  An
unmerged guest (`unmerged_ram`) is expected to hold all of its `-m`.
Memory PSI `some avg10` above `packing_psi` (5) makes the pressure
critical, which refuses every launch until it falls.  CPU too, in
`_cpu_shortfall`, called after the memory check in the launch loop:
running vCPUs plus the new guest's at most `packing_vcpu_ratio` (1)
times the CPUs in this process's affinity, and CPU PSI `some avg10` at
most `packing_cpu_psi` (5).  The reserved mode checks no CPU.  Linux
only.  The defaults come from the design docs'
`plans/ltvm-test-time/research/free-page-reporting.md`: rocky9 guests
running sanity, sanityn and recovery-small with KSM, where tests slowed
past about one vCPU per host thread.

**Pooled packing:** `[memory] packing = pooled`, the default
(`mem_pool.py` for admission, `mem_watch.py` for the watcher's state
machine and the evictability file, `queue_watch.QueueWatch` for its
actions).  Guests are counted by whether a queue may evict them
(`mem_watch.evictable(owner, name)`): the owner is
`suite-queue:<qdir>` and `<qdir>/memory-watch.json` (WATCH_FILE,
written by `QueueWatch.heartbeat` at start and every tick, removed by
`stop`) names a live pid whose start time matches, is under FRESH_S
(30 s) old, and does not list the VM among `protected` (the machines
and nodes of `no_evict` jobs).  Anything else, an unreadable file
included, is not evictable.  `live_admits(..., owner=)` takes the new
guests' owner (`_live_shortfall` passes `vm.owner_id`,
`_require_cluster_memory` the cluster's).  `qemu_run.pooled_room`
builds `mem_pool.Guest`s from `_running_vms` (`evictable` as above,
`node` when the VM is in a cluster record) and `Tenant`s (`foreign_qemus`: QEMUs
not in ltvm's VM dir, at their RSS; `builds`: `libpod-*.scope` cgroups
whose processes include make, cc1, ld or rpmbuild, at `BUILD_MB`
(2 GiB) or their anon, kernel and shmem memory plus a quarter,
whichever is more, within `memory.max`), then `plan()`, whose new
guests are `(mem, kind, unmerged, evictable)`: each evictable guest
counts at the larger of what it holds now (`held_mb`: RSS less its
KSM-merged pages times the share of merged pages that are copies,
within about 10% of PSS and without the 17 ms smaps_rollup read) and
its kind's share of `-m`, and adds its variance to the margin.  Every
other guest counts the same way once it has settled (SETTLED_S, 300 s),
except on macOS.  Before that, and as a new guest (`Room.fixed`), it
counts at the larger of its hold and `fixed_share()` of its `-m`: the
worst case (`PEAKS`, 0.86 single and 0.79 node, with KSM merging; 1.0
without) divided by `[memory] overcommit`, but not below its kind's
share; or for a running one `packing_others` of it when set.  An
unmerged guest needs all of its `-m` to start; settled, it counts at the
share a guest holds without KSM (`PRIORS[(False, kind)]`, its measured
share kept apart as "single no-ksm"), with all of its `-m` as its worst
case whatever `overcommit` and `packing_others` say.  A queue's unmerged
guest, and a fork (`Guest.forked`), whose size is its measured budget,
always count whole.  The share is of the memory a guest uses, swapped
out or not, so a settled guest is expected to grow to it less its
`VmSwap`: it left those pages alone, and they are in its swing instead.
A queue's guests get no such credit, since a queue that filled the host
until it swapped would then admit more.  What a settled guest may still
take to its worst case is its `swing`, added up per cluster; a foreign
QEMU's (once it has run SETTLED_S; before that it is growth) is
`packing_foreign` (0.25) of the `-m` it has not touched, added up over
all of them, since ltvm cannot tell which are one cluster (one of
Sookie's three took 8.6 GB in 15 minutes); and a build's what is left to
`packing_build_mb`.  Only the biggest of these sums counts
(`Room.swing`), in the margin: any of them may go to its worst case,
not all at once.  A queue's guests have none, since the watcher evicts
them.  Until 2026-12-26 every guest a queue may not evict counted at its
worst case for as long as it ran, and every foreign QEMU and build at
all it might take: on Sookie 33 such guests, 3 libvirt VMs and 9 queue
guests that held 32 GB were counted at 72, and nothing could start with
48 GB available.  Until 2026-12-29 swapped out memory counted as growth
to come and settled `--no-ksm` guests at their whole `-m`: 25 guests
there, most of them idle for days, and 8 `--no-ksm` ones that held 11 GB
were counted at 32, and nothing could start with 34 GB available.  The
share (`expected_shares`) is the `PRIORS` mean, moved by what the settled guests use now, `VmSwap` included, where at
least three have settled: their own mean when that is higher, and when
it is lower the mean of both, the prior weighing as LEARN (10) guests,
no lower than one standard deviation under it (macOS keeps the prior as
the floor).  Guests whose KSM merges cannot be read (another user's)
are left out (`swapped_mb` gives None).  All are shares of `basis(-m)`, which is `-m` but
no less than `PRIOR_MEM` (2048): the priors were measured on 2 GiB
guests, and a smaller one holds about what they did, so a 1536 MiB
guest is expected to hold its share of 2048 MiB, up to all of its own
(`expected_share`).  A guest booted with guest reclaim's arguments
(`Guest.reclaim`, from `guest_reclaim.booted_with()` reading its
QEMU's `-append`; a new guest's from `guest_reclaim.expected()`, passed
as `plan(..., reclaim)`) takes `RECLAIM_PRIORS` (0.27 single, 0.22
node) while KSM merges, and its measured share is kept apart
("single reclaim"); its worst case stays `PEAKS`.  `ksm_merging()` decides which priors and worst
case apply: `run` is 1 and either `pages_sharing + ksm_zero_pages` is
at least KSM_SAVES (15%) of the QEMUs' RSS (`host_ksm.guest_pages`),
or `host_ksm.scan_estimate` of that memory (of `host_pages()` with no
guests) is within `host_ksm.SLOW_SCAN_S`, the doctor's line.  The
margin is the root of the sum of two squares, `packing_k` (3) standard
deviations of the pooled guests' summed hold and the biggest swing, plus
`RISE_MB_S` times `packing_react` (4 s) times the square root of the
pooled guests' count, and never more than the evictable guests' own
margin and everyone else's worst cases.  On 100 GB of room, 78
evictable 2.5 GB guests fit with KSM merging (135 with guest reclaim,
52 without KSM); 77, 133 and 51 settled ones that nobody evicts; 46 of
those started at once (40 without KSM, the reserved count's figure).
The design docs' `plans/ltvm-test-time/scripts/pool_backtest.py` replays
the rule against recorded runs; run it after changing the arithmetic.  Pooled
admission's default reserve is 25% capped at 4 GiB
(`_memory_reserve(total, pooled=True)`, `_POOLED_RESERVE_CAP_MB`; an
explicit `[memory] reserve` wins), held back from MemAvailable where the
reserved count's live check held 1 GiB, so a desktop whose other
programs hold memory admits up to 3 GiB fewer; the tests that pin the
reserved count use the `reserved_packing` fixture in conftest.  The priors are in mem_pool's
docstring with their data (the design docs'
`plans/ltvm-test-time/scripts/ksm_compare.py` and `pack_priors.py`).
`cap` defaults to 4, KSM is not required, and there is no
reserved-count fallback, which would admit under the watcher's lines.

CPU under pooled is `_pooled_cpu_shortfall`, not measured's vCPU count.
For an evictable guest the launch loop reads `mem_packing.cpu_busy()`
(the busy share of `/proc/stat` over CPU_WINDOW_S, 2 s, taken before the
launch lock, plus what the guests let through since it began are
expected to burn), and busy times the CPUs plus `mem_pool.CPU_PRIORS`
for the new guest (0.72 single, 0.62 cluster node: mean host CPUs burned
by a 4 vCPU guest's QEMU while testing on Sookie) must stay within
`packing_cpu_target` (0.85) of `host_cpus()`.  CPU PSI some avg10 must
be under `packing_cpu_psi`, 20 by default in pooled (Sookie sat at 7 to
13 at 70 to 100% busy), and the vCPU sum under `packing_vcpu_ratio`, 8
by default in pooled, a ceiling only (256 guests of 4 vCPUs on 128
threads, past the CPU target).  An unreadable `/proc/stat` leaves the
PSI and ceiling checks.  Any other guest skips the busy sample and the
PSI check, as the reserved count checks no CPU, and is held only to the
ceiling. `tests/conftest.py` stubs `cpu_busy` to None.

The watcher (`QueueWatch`, a thread `Queue._run` starts when the mode
is pooled) reads `mem_watch.read_host` every POLL_S (2 s) and
`Watch.step` returns actions: pause (QMP `stop` on every node of the
machine; `cgroup.freeze` for a build), resume (`cont`, `thaw`) and kill
(SIGKILL each node's QEMU; `cgroup.kill`).  Candidates are only the
queue's own running jobs' machines and the build containers its own
deploys started: `build_budget.container_command` passes a
`suite-queue:` `LTVM_OWNER_ID` into the container's environment, and
`mem_pool.build_owner` reads it back from `/proc/<pid>/environ`.  Other
builds count at their limit and are never frozen or killed.  When the
host is hard or kill and there is no candidate, `QueueWatch.tick` logs
it once per spell and records a `hold` event; `admitting()` stays false,
so creates wait, and nothing else is touched.  Lines: soft (`packing_soft`,
default `qemu_run.watch_reserve()`, the reserved count's reserve with
its 8 GiB cap, not pooled admission's 4 GiB, so Sookie keeps 8, 4 and
2 GiB), hard (half), kill (a quarter), resume halfway
between hard and soft.  Under soft, or swap-out over `packing_swap_soft`
MB/s or memory PSI some over `packing_psi`, `admitting()` is false and
`Queue.gate` holds every create; creates are also spaced
`packing_stagger` (5 s) apart, but not forks, which do not boot, deploy
or format.  Under hard (or PSI full over
`packing_psi_hard`) it pauses a build, else the queue job with the
least work; a further pause needs another FALL_MB fall.  Under kill
it kills the paused candidate with the least work, or the running one
with the least when none is paused.  It also kills a candidate paused
`packing_pause` (60 s) while still hard, or `STUCK_PAUSES` (3) times
that while the host stays under the resume line.  Jobs at `no_evict`, ending
(collecting) or with a verdict are not candidates.  QMP stop pauses the
guest clock too, so a resumed suite sees no lost time; the follow loop
adds paused time to the deadline and does not count a paused guest as
unreachable.

**Pooled packing on macOS.**  `mac_host.py` has the readers, through
ctypes: Mach host statistics, libproc, and `footprint --vmObjectDirty`
for what a QEMU holds (0.15 s for five, one call for all of them, kept
HELD_AGE_S).  `phys_footprint`, which `top` and Activity Monitor show,
is wrong for a guest: it counts guest RAM once for QEMU and once for the
guest, and not what `hvf_release_ram` gave back (1664 MiB for a fork
whose exit gave the host 963; vmObjectDirty said 989).  Available memory
is `mac_host.available_mb`, what is unused without compressing anything;
`kern.memorystatus_level` counts all that could be compressed, 57% of a
24 GiB Mac with 6 GiB unused, and stays in `LiveMemory.compressible_mb`
for the reserved rule.  What differs from Linux:

- **Guests nobody may evict** (`qemu_run.macos_fixed`) keep the reserved
  count: `fixed_count` sums the `-m` of the running guests like them and
  the podman machine at its configured size, against MemTotal less the
  reserved count's reserve, and `_reserved_room` is their live check.
  Nothing can make room for the podman machine once they are in, and no
  KSM shrinks them.  Queue guests are left out of the sum, since their
  watcher evicts them.
- **Shares**: `mem_pool.MAC_PRIORS`, for a guest whose QEMU gives memory
  back (`mem_pool.reclaims`; the reporting order alone is guest reclaim
  there), and `disk_usage.queue_memory`.  With another QEMU the no-KSM
  priors apply.
- **Reserve**: 6.25%, 1 to 4 GiB, for admission and for the watcher's
  lines (`watch_reserve`).  macOS compresses idle memory to keep several
  GiB of file cache: with nine guests on a 24 GiB Mac available memory
  stayed above 4.5 GiB and nothing was swapped (2026-12-23).
- **Ceiling** (`qemu_run.pooled_ceiling`): what is available recovers as
  the host compresses and swaps, so it cannot stop admission alone.  What
  the guests, the podman machine and other QEMUs are counted at, which is
  uncompressed, must also fit MemTotal less the reserved count's reserve.
- **Watcher**: no PSI; macOS's critical pressure level counts as hard,
  and `packing_swap_soft` reads its swapouts.  Build containers are
  inside the podman machine, so it freezes none; `podman_tenants` counts
  a running machine as a foreign QEMU.
- **Forks**: pages a fork still shares with its template are file cache
  and count in nobody's hold, so a new fork holds almost nothing.  Its
  budget comes from the priors (`vm_fork._budget`), and no worker is
  measured.

Merging guests' memory in QEMU, as KSM does, is not worth building:
between two forks running sanity and recovery-small, equal 16 KiB pages
beyond what forking shares were 4% of what they held, nearly all of it
inside one guest (18% at 4 KiB).

**Fair share between queues** (`queue_share.py`).  Under pooled
packing the running suite queues share the host by weighted max-min
fairness.  A queue's use is its dominant share: the larger of its
guests' pooled count (`mem_pool.Room.owners[owner].mem_mb`, from
`plan()`, which now keeps per-owner `Usage` and a `breakdown` of
evictable, fixed, build and foreign-QEMU holds) over the memory the
queues share, and their `CPU_PRIORS` sum over the CPU the queues share.
What they share (`queue_share.capacity`) is pooled admission's room now
plus what the queues' own guests count at, and `packing_cpu_target`
of the CPUs less the host's busy CPUs beyond the queues' expected burn,
so ordinary VMs, builds and other QEMUs (admitted as before) leave the
queues less.  A queue's create waits (`yield_to`) while another
queue that is waiting for room has less use per unit of weight and the
room left after this create would not take that queue's next machine;
a machine that could never fit in the shared capacity is not waited
for, and equal use never waits, so two queues cannot hold each other.
The check runs twice: `Queue.share_hold` (from `gate`, polling
`Ops.share_yield` every POLL_S), so a held queue does not spend
create's `--wait`, and `qemu_run._share_shortfall` under the launch
lock, so the room a stopping VM frees goes to the queue furthest below
its share whichever launch looks first.  A queue reuses its machines,
so it would never create again; when a job ends and jobs of the shape
remain, `Queue.machine_yields` asks `Ops.share_release`
(`queue_share.release_to`: `yield_to` with this queue's use taken
without the machine, so two queues at their shares do not hand one
back and forth) and destroys the machine instead of taking the next
job.  A node of a cluster whose
other nodes already run is never held (`_cluster_started`: the queue
sets `LTVM_QUEUE_MACHINE` on its children, and the node's siblings are
running VMs of the same owner named `<machine>-*`).  Nothing is evicted
for fairness: a new queue reaches its share as the others' jobs end.
`queue_share.fair_shares` (water filling, a queue not waiting asking
only what it uses) is for reporting.

Queues find each other in a registry beside the build slots:
`/var/tmp/ltvm-queues` (`[memory] queue_registry`,
`LTVM_QUEUE_REGISTRY`; a per-user directory when it cannot be used,
as for build slots).  `_run` registers the queue (`q-*.json`: owner,
queue dir, weight, pid, user, start, `target_minutes`) once its watcher
starts and holds an flock on it for the run; a create waiting for room
(at the gate, or in `launch_qemu` after its first refusal, for a queue
guest only) holds one on a `w-*.json` (owner, `want_mb`, `want_cpus`:
`qemu_run.queue_want`, the KSM prior share of `basis(-m)` and
`CPU_PRIORS`).
Files are opened `O_NOFOLLOW`, written 0644 and closed on exec.  A
file whose lock can be taken is a dead holder's: skipped and removed
when this user may.  One that cannot be opened or parsed is skipped,
so that queue gets no share and its guests count as load outside the
queues.  `--weight` (0.01 to 1000, default 1) is kept in the config;
`--resume --weight` changes it.  `tests/conftest.py` points
`LTVM_QUEUE_REGISTRY` at the test's scratch directory.

**Refusals are logged.**  `refusals.jsonl` in the VM directory
(`refusal_log.py`) has a JSON line for every VM or cluster this host
refused for want of memory or CPU, and for every one that waited a
minute or more: the message the user saw, how long it waited, whether it
started, and what each running guest held, had swapped out and had burned
in CPU, which tells the idle ones.  A suite queue's guests are left out.
It is there to show whether idle VMs keep others out before anything is
built to reclaim them.

**Outputs for a scheduler.**  `ltvm host capacity [--json] [--mem MB]
[--vcpus N]` (`host_capacity.py`, version 1): `memory` (total,
available, reserve, `growth_mb` (what everything running is expected to
take yet), margin, `swing_mb` (the most of the margin that one
VM, cluster or build, or the other QEMUs, may take) and `swing_of`
(which), the four classes' count, `held_mb` and `counted_mb`, `fixed`'s
`settled` and `swapped_mb`, `free_to_admit_mb` = pooled room with
nothing new,
`admittable_mb` = that plus everything counted, pressure), `ksm`,
`cpu` (busy share over 2 s, target, `free_cpus`, CPU PSI, vCPUs and
ceiling), `admit_now` (how many more guests of `--mem`/`--vcpus`,
default 1792 and 4, by binary search over `plan()`: `queue_single`,
`queue_node` as evictable guests also held to the CPU target,
`single`, `node` as ordinary ones; all under the vCPU ceiling),
`queue_capacity` and `queues` (`queue_share.describe`: weight, `share`
= weight over the sum, `fair_share` now, `use`, guests, memory, CPUs,
`waiting`, queue dir, pid, user, start, target).  Without pooled
packing it prints only `error`.  `ltvm suite queue --status [DIR]
[--json]` (`queue_control.queue_status`) reads `queue.json` without the
runner's lock: `running` (the runner holds `.runner.lock`), weight,
target, `jobs` (done, running = assigned or running, waiting, failed),
`subtests` from the last attempts' counts, `machines` up now (single,
cluster, VMs in all), `work_left` from the job estimates less a running
attempt's unpaused time (`vm_minutes` counts a cluster job once per
node), `eta_s`/`eta` (per kind, the larger of the longest job left and
the work over the machines of that kind; null with no machine of a
kind that has work, or the runner stopped) and, with a target,
`machines_for_target` per kind (null when the longest job does not fit
the time left).  With no DIR it lists every queue in the registry.

`held` lists the machines not yet booted and why (`reason`, `label`,
`since`, `held_s`): `disk`, `memory` (the watcher, or create's own
memory check), `cpu`, `share` (fair share), `stagger`, `cluster_lock`
(another ordinary cluster's create), or `create` (making the VM).  A
fork's `waits` also has `inputs` (whether its template still matches
the tree, image and host; forks that ask together share one check, which
begins after they ask) and `launch_lock` (another machine's check), and
its `fork_startup_s` leaves all of its waits out; `fork_stages` splits
that time.  The queue's
gates set `waiting` in the machine's record (`Queue.held`) and add the
time to its `waits`; inside `ltvm create`, `launch_qemu` appends each
change of reason to `vms/<name>.waits`, named by `LTVM_LAUNCH_WAITS`
([ltvm_pkg/launch_waits.py](ltvm_pkg/launch_waits.py)).  The "up after"
log line and the summary's `wait_hours_by_reason` split the wait the
same way; `memory_wait_hours` keeps its old meaning, all of the time
before boot, whatever held it.

An eviction is the `evicted` verdict: `evict_attempt` requeues the
attempt's whole subtest list (nothing is collected from the killed
machine), `job["evictions"]` counts it, `tries()` leaves it out of
MAX_ATTEMPTS, and at `packing_evictions` (2) the job is `no_evict`.
Attempt dirs are `jobs/<job>`, `.retry`, then `.<n>`.  A setup that
fails within a build kill the watcher made is not counted against the
worker.  `summary.json` gains `memory_watch` (evictions, pauses,
evicted work and its share of test time, actions by kind) and each
attempt `paused_s` and `lost_s`.  The worker's ssh to a killed guest
returns only when its keepalives give up (about 45 s), so the requeue
comes that long after the kill.

**No KSM for one VM:** `--no-ksm` (`create`, `cluster create`; `vm set
--ksm on|off` on a stopped VM) is `NO_KSM` in the `.info` file, and
`qemu_run.mem_merge_arg()` adds `mem-merge=off` to `-machine`, so QEMU
never marks guest RAM MADV_MERGEABLE.  It is for timing runs: on a KSM
host a guest write to a merged page is a host page fault, which turned
a 0.29 s read into 2.6 s at random.  `VMInfo.unmerged_ram` (shared RAM
or `no_ksm`) is what `charged_mb` takes, so such a VM counts at
overcommit times its size, the rule shared-memory VMs already had,
and `live_headroom` takes what it has yet to fault in whole, not
divided by overcommit.
Nothing is added on macOS, which has no KSM; create and `vm set` say so.
`ltvm list` shows `no-ksm` (`no_ksm` in `--json`).  Checked on QEMU
9.2.2 (q35) and the system aarch64 QEMU 8.2.2 (virt): both list `mem-merge`
under `-machine <type>,help`.  Live, `/proc/<pid>/ksm_stat` of a
`--no-ksm` guest says `ksm_mergeable: no` and its RAM mapping has no
`mg` in VmFlags.

**Free page reporting:** every VM gets `-device
virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on`
(`page_reporting.py`), last of the devices so nothing else changes PCI
slot.  The guest kernel reports free blocks of pageblock_order (2 MiB on
x86_64) and QEMU discards them with MADV_DONTNEED, so memory a guest
frees goes back to the host instead of waiting for KSM to find it as
zero pages, which it never does for stale data.  The balloon is never
inflated.  The rocky9 and rocky10 kernels have `PAGE_REPORTING=y` and
`VIRTIO_BALLOON=m`; udev loads the module from the device's modalias,
so the image needs nothing.  The driver turns reporting off if the
guest poisons freed pages with a nonzero value and QEMU cannot be told
(it can: `page-poison` is on by default); `init_on_free=1` is
compatible.  `PAGE_REPORTING` in the `.info` file: `1`/`0` as
`--page-reporting`/`--no-page-reporting` asked (`create`, `cluster
create`; `vm set --page-reporting on|off|default` on a stopped VM),
empty for the host's default, `[memory] page_reporting` in
`/etc/ltvm.conf`, which is on unless set.  On macOS QEMU's discard frees
nothing, so it takes ltvm's own QEMU (`macos_qemu_releases` looks for a
string of `shmrdma/macos/qemu-hvf-release-ram.patch`), which swaps the
range for fresh memory; there a 1792 MiB fork running recovery-small
held 824 MiB on average against 1017.  On test queues it saved nothing with host
KSM on (KSM already merges freed guest memory as zero pages) and cut a
guest's hold from 72% to 63% of `-m` with KSM off; it cost no test
time either way.  A test guest frees little, because it keeps its
page cache.  Design docs:
`plans/ltvm-test-time/research/free-page-reporting.md`.

**Guest reclaim:** `guest_reclaim.kernel_args()` adds, after `quiet` and
before the user's `--kernel-args` (so they can override it),
`page_reporting.page_reporting_order=3` when the VM has the reporting
balloon and the kernel's `modules.builtin.modinfo` names that parameter
(or the kernel has no such file, as rocky8's 4.18 does not), and
`init_on_free=1` unless `unmerged_ram` or the host neither runs KSM nor
has ksmtuned to start it (checked at each start). About half of a test
guest's free memory sits in blocks under 2 MiB, because Lustre slab
fragments it, so order 9 reporting never hands it back. A freed page
also keeps its stale contents, which KSM cannot merge; zeroed, KSM's
zero page merging takes it. `GUEST_RECLAIM` in the `.info` file works
like `PAGE_REPORTING` (`--guest-reclaim`/`--no-guest-reclaim`, `vm set
--guest-reclaim on|off|default`, `[memory] guest_reclaim`, on unless
set; on macOS only the reporting order, with ltvm's QEMU). Measured on Sookie with KSM on, 2 GiB guests,
the review suites (`plans/ltvm-test-time/data/sookie-reclaim-1214`): a
single VM's PSS fell from 0.47 to 0.27 of `-m` (sd 0.11 to 0.07, p95
0.67 to 0.38) and a cluster node's from 0.28 to 0.22, with the same test
time and QEMU CPU. Order 3 alone gave 0.35 and `init_on_free` alone
0.41. DAMON_RECLAIM (`damon_reclaim.*`, paging out page cache idle for
30 s) made the hold worse alone and in every combination, so it is not
used.

**Page cache drop after the mount:** once the modules are loaded and
Lustre is mounted, the guest runs `sync -f /; echo 1 >
/proc/sys/vm/drop_caches` (`deploy.DROP_PAGE_CACHE`): after
`deploy-lustre --mount`, `ltvm llmount` and `cluster llmount` (every
node; the servers alone for `--server-only`), and in every suite run,
from the run's copy of auster between `setup_if_needed` and the suite
(`suite_run.DROP_CACHE_HOOK`, on every node through `do_nodes`; it
writes `drop-cache` in the run dir and never fails auster).  Every suite
run therefore runs a copy of auster, not only the queue's.  Deploy and
module load leave the module files (mostly DWARF) and the rest of the
build in the page cache, nothing reads them again, and guest reclaim
returns only free memory, so they stayed for the VM's life on suites
that never drop caches themselves (recovery-small, replay-single,
conf-sanity).  Measured on Sookie (rocky9, 2 GiB, 2 MDT + 4 OST, KSM
on): after deploy and mount a guest held 690 MB of page cache and its
QEMU 1.2 GB of host RSS; the drop took 0.6 s in the guest (0.8 s with
the ssh) and 30 s later RSS was 0.6 GB.  A job that reloads the modules
refilled 340 MB; with the hook, recovery-small held 0.6 GB of RSS a
minute in against 0.9 GB.  Page cache only: dropping slab as well
(`echo 3`) freed another 8 MB.  A drop before the mount does not hold,
since loading the modules reads them back, and a test that reloads
modules mid-suite (conf-sanity) fills the cache again until the next
job.  The run record's probe reads only the head of each module for its
build id and evicts the file (`posix_fadvise`); it used to read every
module in full at each job's end.

**Telemetry site ID:** `[telemetry] install_id` in `/etc/ltvm.conf`, a
uuid4 the admin generates once, is the install ID for every user on the
host, ahead of the per-user one minted into `config.json`, and is never
written there (`telemetry._site_install_id`; anything but a uuid4 is
ignored, since a uuid1 carries the MAC).  With it set no notice prints,
and `[telemetry] state_dir`, if absolute, holds `telemetry.json` and
`counters.json` in place of `XDG_STATE_HOME`, written 0644 and with no
chown of the directory, so users who start from an empty home every time
(Patch Watcher's run containers) share one weekly schedule and one set
of counters.  `state_dir` is ignored without the ID.  `ltvm telemetry
status` names both.  `[telemetry] enabled = false` still overrides all of
it.

**Waiting for SSH:** create and start wait `LTVM_SSH_TIMEOUT` (120s)
for the guest's sshd, and longer, up to five times that, while the
guest's serial console is still growing: on a loaded host a boot runs
past two minutes and is fine.  `cluster create` waits 400s per node instead (its nodes boot at once
and share the host), and `LTVM_SSH_TIMEOUT` overrides both.
`cluster create` echoes each node's
create output as it comes, prefixed with the node's name, and gives
each node a backstop of that cap plus the kdump seeding budget
(`KDUMP_SEED_BUDGET`) plus headroom, so it never kills a node that is
up and seeding kdump.

**Stopping:** `stop` ends QEMU (SIGTERM, then SIGKILL), which flushes
QEMU's own caches but not the guest's page cache, so it first runs
`sync -f /` in every running guest over ssh, in parallel
(`_sync_guests`; also before a snapshot or restore stops the VM).
Root's filesystem only: a whole `sync` on a Lustre client whose
servers are gone would hang.  An unreachable guest is warned about and
stopped anyway; `--force` skips the sync.

**Guest tick:** guests boot tickless, the kernel's default.  In
November a periodic tick (`nohz=off`) made a fixed sanity subset on
Sookie 22% faster, because tickless idle reprograms the TSC deadline
timer (a trapped MSR write) on every idle entry and exit.  But whole
suites (sanity 0a..103a, recovery-small, sanity-quota, sanity-lnet) ran
as fast tickless and took 8% less host CPU, and a periodic idle 4-vCPU
guest takes 0.15 of a host CPU instead of 0.01
([docs/VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md)).
`[host] tick = periodic` in /etc/ltvm.conf gives x86_64 KVM guests
`nohz=off` (`qemu_run.periodic_tick`); `--kernel-args nohz=off` does it
for one VM (the last `nohz=` wins).

**Guest clock:** an x86_64 KVM guest boots with `clocksource=tsc
tsc=reliable` when the host's own clock is the TSC
(`qemu_run.tsc_clock`).  QEMU's `-cpu host` leaves out the invariant
TSC flag, so the guest otherwise chooses kvm-clock, and each time read
costs 3 to 13 ns more in the kernel; with Lustre's full debug logging,
which stamps every message, that was 11 to 21% of a message on Sookie
([docs/VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md)).  `[host] clock =
kvm-clock` in /etc/ltvm.conf keeps the guest's own choice, `tsc` skips
the look at the host, and `--kernel-args clocksource=kvm-clock` does it
for one VM.  `--timewarp` needs kvm-clock and switches the guest to it.

**Host cpufreq:** `ltvm doctor` reports a load-following governor
(schedutil, ondemand, conservative, powersave) and `--fix` sets
performance, now and at boot (`/etc/tmpfiles.d/ltvm-cpufreq.conf`;
[ltvm_pkg/host_cpufreq.py](ltvm_pkg/host_cpufreq.py)).  A vCPU runs in
bursts on whichever CPU it lands, so schedutil never clocks one up: on
Sookie performance took the sanity subset from 185 s to 152 s.  `ltvm
install` sets it too, also at boot on a host already at performance, and
`[host] cpufreq = leave` in /etc/ltvm.conf opts out of both.  intel_pstate
and amd-pstate-epp (active mode) are not touched.  `tests/conftest.py`
points the module at an empty sysfs.

**Host KSM:** KSM merges only what it has scanned, so ltvm sets it up to
keep up with dense guests, not just on
([ltvm_pkg/host_ksm.py](ltvm_pkg/host_ksm.py)).  `ltvm install` and
`ltvm doctor --fix` write, now and at boot
(`/etc/tmpfiles.d/ltvm-ksm.conf`), `advisor_mode=scan-time` where the
kernel has it (6.9+, Ubuntu's 6.8) or else a `pages_to_scan` that scans
the host's memory in 200 s at the current `sleep_millisecs`, then
`use_zero_pages=1`, then `run=1` last.  The advisor refuses writes to
`pages_to_scan`, so ltvm writes one or the other.  The boot file holds only
what no other tmpfiles.d file already sets the same way (two lines for
one path make systemd-tmpfiles log an error; a file sorting first that
sets a different value is named in the fix message) and is not rewritten
when it already says the same, hand-written or not.  `ltvm doctor`
reports KSM off; on, whoever started it (Ubuntu's qemu-kvm turns it on
at 100 pages every 200 ms, which on Sookie on 2026-12-14 merged nothing
for 16 2 GiB guests), it reports a full scan of the QEMU processes'
resident memory (the host's MemTotal when none runs) taking over 300 s,
`use_zero_pages=0`, and settings not kept at boot.  `[host] ksm = leave`
turns all of these into notes.  A host where ksmtuned is active is left
to it (it writes `run` and `pages_to_scan` itself) with a note of what
ltvm would set, and both suggest installing ksmtuned where it is
missing.  ksmtuned finds guests with `pgrep -f '^qemu-system.*-enable-kvm'`,
so under KVM ltvm execs QEMU with its bare name as argv[0] and passes
`-enable-kvm` (`qemu_run.ksmtuned_visible`); before that ksmtuned saw no
ltvm guests and kept KSM off (Sookie, 2026-12-14).  With 30+ 3 GB rocky9 guests on Sookie, KSM left about 40 GB
free.  The reserved count counts each guest at its `-m`, so under
`[memory] packing = reserved` with `overcommit` unset, a refusal says
whether KSM is on and suggests 1.2-1.25 to the admin.  `tests/conftest.py` points the module
at a directory with no KSM, and its tmpfiles.d and /proc at empty ones.

**Host mapping limit:** a fork's QEMU maps fresh memory over each range
its guest reports free, which splits the private mapping of the template's
RAM: up to 32 mappings per MiB (32 KiB ranges, guest reclaim's reporting
order).  At `vm.max_map_count` the next mmap fails and QEMU aborts, and
the kernel's default is 65530.  `ltvm install` and `ltvm doctor --fix`
raise it to 1048576, now and at boot
(`/etc/sysctl.d/00-ltvm-map-count.conf`;
[ltvm_pkg/host_map_count.py](ltvm_pkg/host_map_count.py)), enough for a
guest of 31.5 GiB.  A higher value is never lowered: ltvm's file sorts
ahead of the others and systemd-sysctl lets the last setting win, and it
is not written where another sysctl.d file sets the limit; one that sets
less is named, since ltvm's could not win.  There is no opt-out, as a
limit costs nothing until it is used.  Where /proc/sys is read-only (most
containers) doctor prints a note and install goes on.
`vm_fork._restore` warns once per guest size (`warn_fork`) when a fork
could pass the host's limit.  `tests/conftest.py` points the module at a
directory with no max_map_count, which reads as macOS.

**Waiting in line:** VM starts (memory, CPUs), new VMs' disk space and
build slots each count their own room; the wait is one piece of code,
[ltvm_pkg/host_wait.py](ltvm_pkg/host_wait.py).  A command that finds no
room joins the line for that kind of room (`vm`, `whpx`, `disk`,
`build`), an
`l-<line>-*.json` in the queue registry that it holds an flock on, with
what it wants, and looks again every few seconds.  The longest waiting
is first (`Wait.first`; for disk space, on each filesystem), and a later
waiting command goes ahead of it only when there is room for both:
`qemu_run._line_shortfall`, `whpx_launch._shortfall(first_mb=)`,
`disk_reserve.in_line` and `build_budget.plan(first=)` decide that, each
by its own count.  Before this, freed room went to whichever command
looked first, and a big start waited while small ones passed it for
hours.  Nothing is held for a VM start or a disk that wants more than
`HELD_SHARE` (a quarter) of the host's memory (or 8 GiB) or of the
filesystem, nor for a place not renewed for `STALE_SECONDS` (a command
stopped with Ctrl-Z).  A command without `--wait` neither joins nor is
held.  A suite queue's guests are in no line: they wait by share (Suite
queues share the host).  A new kind of room should use `Wait` too.

**A cluster gets its room whole:** its nodes are started one by one, by
an `ltvm create` each, so `cluster create`, `cluster start` and a
snapshot's restore wrap them in `qemu_run.room_for`: it waits until the
host has room for every node that is down, then reserves it
(`launch_hold.reserve`, an `r-*.json` in the registry) until the block
ends.  `_running_vms` counts a reserved VM that does not run yet, and
its own start, if no bigger than reserved, skips the room checks.  An
ltvm older than this counts no reservation.  Two waiting clusters that each
held some nodes used to wait on each other for the rest.  Nodes on
other hosts (`--node-host`) and whpx nodes are checked one by one as
before.

**Starts overlap:** `launch_together` takes `_launch_lock` only to check
for room, take a hold on its VMs
([ltvm_pkg/launch_hold.py](ltvm_pkg/launch_hold.py)) and record what no
other start may choose (pinned cores, L3 group, a fork's SSH port).
QEMU starts outside it.  A hold is a flock on
`sockets/.<name>.launch.lock` that the starting process keeps until the
pid is recorded, so a failed or killed start and a host reboot release
it.  Whatever counts running VMs must count held ones: use
`_running_vms`, which gives them pid 0, or ask `launch_hold.held` before
loading the `.info`.  The lock is two files.  `.admit.lock` is exclusive
for the check.  `.launch.lock` is shared by every start until its pids
are recorded, because an older ltvm starts QEMU with that one held
exclusively and knows no holds: it waits until no newer start is under
way, and newer ones wait for it.  What sleeps or is slow is done before
the lock: the CPU samples, the forks' PSS and the search of /proc for
QEMUs (`mem_pool.qemu_pids`).  A bridge address is probed before the
host-wide address lock is taken (`bridge_addresses.probe`), and again
under it when the probe is over 30 s old or another create took the
address.  Remaking an ended fork network has a lock of its own
(`fork_net.rejoin`), and a whpx start holds the launch lock throughout.

**vCPU pinning:** `--pin` (`create`, `cluster create`; `vm set --pin
on|off|default` on a stopped VM) is `PIN` in the `.info` (1, 0, or empty
for the host's `[host] pin = on|off` in /etc/ltvm.conf, off unless set).
At each start [ltvm_pkg/vcpu_pin.py](ltvm_pkg/vcpu_pin.py) gives every
vCPU thread a physical core of its own and QEMU's other threads those
cores' SMT siblings: thread ids from QMP `query-cpus-fast`, the rest
from `/proc/<pid>/task`, set with `sched_setaffinity` (`sudo taskset -p`
for a root QEMU).  QEMU starts under `taskset` on the chosen CPUs, so
guest memory faults in on their node.  Cores are allocated and recorded
inside `_launch_lock`: `PIN_CPUS` in the `.info` of a VM that runs or is
being started holds its cores, `kill_qemu` clears it, and a VM whose
QEMU is gone (crash, host reboot) holds nothing whatever it says.  Among
cores no other pinned VM holds, it takes the least busy over half a
second of `/proc/stat`, on the one NUMA node whose best cores are least
busy (`--host-node`'s, if set), across nodes only when no node has
enough, and with too few free starts the VM unpinned with a warning.
Unpinned VMs and other processes are not kept off pinned cores.  macOS
and WSL2: nothing, with a note when the VM asked by name.  `ltvm list`
shows `pinned=<cpus>`.  On Sookie, with the performance governor and a
pinned and an unpinned guest side by side, the sanity subset of
[docs/VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md) took 153 s pinned
against 178 s on 4-vCPU guests (251 host CPU-s against 300), and 185 s
against 183 s on 2-vCPU ones: pin VMs of 4 vCPUs or more.

**L3 binding:** every VM's QEMU runs on the CPUs of one L3 cache group
(an EPYC CCX), by default on a bare-metal Linux host with more than one
([ltvm_pkg/l3_bind.py](ltvm_pkg/l3_bind.py)).  `--l3-bind` /
`--no-l3-bind` (`create`, `cluster create`; `vm set --l3-bind
on|off|default` on a stopped VM) is `L3_BIND` in the `.info` (1, 0, or
empty for the host's `[host] l3_bind = on|off` in /etc/ltvm.conf, on
unless set).  The groups come from
`/sys/devices/system/cpu/cpu*/cache/index3/shared_cpu_list`, less CPUs
outside ltvm's own affinity.  Inside `_launch_lock` each start takes a
group on a NUMA node that has memory (a node whose `MemTotal` is 0, its
DIMMs missing or failed, is taken only when no other group fits, since
every guest access from it is remote), then the group with the fewest
vCPUs of ltvm VMs bound to it, running or being
started (`L3_CPUS` in their `.info`, which `kill_qemu` clears; a pinned
VM counts against each group its `PIN_CPUS` touch), then one whose NUMA
node has the guest's memory free (`MemFree` in the node's sysfs
`meminfo`), then the least busy over 0.2 s of `/proc/stat`, within
`--host-node`'s node if set.  QEMU starts under `taskset -c <group>`
(with `--host-node` and a QEMU without libnuma, `numactl --physcpubind
--membind`), so every thread, vCPUs included, inherits it from the start
and guest memory faults in on the group's node while that node has free
memory (it is not bound there: a full node spills to another, as for any
process, which is why the choice looks at free memory); nothing is moved
afterwards.  Not bound: a `--pin` VM (pinning is finer and wins), a VM
with more vCPUs than a group has CPUs, and any VM on macOS, on a host
that is itself a VM (`l3_bind.host_is_vm`, the `hypervisor` cpuinfo
flag: WSL2, cloud, nested) or on a host with one group; a note says so
only when the VM asked by name.  `ltvm list` shows `l3=<cpus>`
(`l3_cpus` in `--json`), and the start prints the group.  A snapshot
restore starts QEMU through the same path, so the VM is bound again
(`L3_BIND` and `L3_CPUS` are not part of the config a restore compares).
On Sookie (16 groups of 4 cores, 8 threads), with about two 4-vCPU VMs
per group running whole suites, bound VMs took 9% less QEMU host CPU and
5% less wall time than unbound ones, and 16% less CPU bound and tickless
([docs/VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md), which also has
the sanity 101h repeat that cleared binding as a default: a rare flake
after 101g's remount, bound or not).

**NMI:** an x86 guest boots with the NMI panic knobs set
(`qemu_run.NMI_PANIC_ARGS`: `unknown_nmi_panic` and `sysctl.kernel.*`
on the cmdline, which needs 5.8; create and start also write
`/etc/sysctl.d/90-ltvm-nmi.conf` for rocky8's 4.18), so `ltvm vm nmi`
panics a guest with no ssh, which is when it is needed.
`vm nmi` still sets them over ssh for a guest booted before that, and
refuses only when that fails and the QEMU's cmdline lacks them.

**io_uring:** the EL9 and EL10 kernels default
`kernel.io_uring_disabled` to 2 (off for everyone) in the source, with
no config option, so create and start write
`/etc/sysctl.d/90-ltvm-io-uring.conf` setting it to 0 wherever the
guest's kernel has the sysctl (`vm_commands._io_uring_script`). Lustre's
sanity test_906 runs fio on io_uring and fails with EPERM without it.

**Crash dumps:** QEMU dumps a guest that panics from the host
([ltvm_pkg/host_dump.py](ltvm_pkg/host_dump.py)), so the guest reserves
no `crashkernel=` and its kdump units are masked on the cmdline
(`systemd.mask=kdump.service ...`).  Every VM has `-device vmcoreinfo`
(the dump carries VMCOREINFO, so crash and drgn read it); QEMU also gets
`-device pvpanic` on x86 (the ISA device; EL kernels bind it with pvpanic-mmio,
and have no PCI driver) with `-action panic=none`, and a second QMP
socket, `<vm>.watch.qmp`.  `launch_qemu` starts a watcher
(`python -m ltvm_pkg.host_dump <vm>`, in a scope of its own like QEMU)
that holds that socket.  On GUEST_PANICKED, or "Kernel panic - not
syncing" on the console where there is no pvpanic (aarch64, a panic
before udev), it stops the guest, has QEMU write `kdump-raw-zlib`
(QEMU 8.2+; else `kdump-zlib`) through an fd it opened itself, fills in
the header's utsname that QEMU leaves blank (drgn needs it), writes the
console since boot as `vmcore-dmesg.txt` (makedumpfile cannot read
QEMU's dumps), then `system_reset` and `cont`.  Dumps live in
`/opt/qemu-vms/crash/<vm>/<date>/` (mode 1777, like `claims/`; a
user's `~/.local/state/ltvm/crash/` where that cannot be written) and go
with `destroy`.  The guest boots `panic=20 oops=panic`: with no watcher
it reboots without a dump, and `oops=panic` keeps what kdump-tools set
on Debian and Ubuntu.  `ltvm-power off` (FAILURE_MODE=HARD), when it has
to crash the node for want of the host power service (Clusters, below),
logs `ltvm-power: off` to the console first, and the watcher leaves that
panic alone.  A QMP RESET event starts its view of the console over, and
a node whose power was cut during its dump is not booted after it.
`crash-collect`, `suite queue`'s crash saving and
`--trigger` read the host's dumps; `--kdump` (`create`, `cluster
create`, `vm set`, or `[crash] kdump = on` in /etc/ltvm.conf) is the
old path: `crashkernel=512M` (256M under 2 GB), `panic=1`, kdump to
`/var/crash`, no watcher.  Which one a running guest has is read from
its QEMU's cmdline (`host_dump.booted_with`).

**NUMA:** `--numa-nodes N` (`create`, `cluster create`, `vm set`) is
`NUMA_NODES` in the `.info` file, and `qemu_run.smp_args()` turns it into
`-smp V,sockets=N,cores=V/N`, one `memory-backend-ram` and one `-numa
node` per node at every start: equal vCPUs (N must divide them) and
memory in 2 MB units, the last node taking the remainder so the backends
sum to `-m`.  For Lustre CPT testing; works under KVM and HVF, x86_64 and
aarch64.

`--numa-dist MATRIX` or `--numa-dist-file FILE` (same three commands;
`vm set --numa-dist default` drops it) is the distance table, `NUMA_DIST`
in the `.info` in `numa_dist.format_matrix` form (`10,15;15,10`), and
`smp_args` adds one `-numa dist,src=S,dst=D,val=V` for every
off-diagonal entry.  All of them, because QEMU fills in only the reverse
of a missing pair, which is wrong for an asymmetric table, and real ones
are asymmetric.  The file is `numactl -H` output, or only its `node
distances:` block (`numa_dist.parse_numactl`).  `numa_dist.problem`
refuses a table that is not N x N, a diagonal other than 10, and an
off-diagonal value outside 11-255: QEMU takes 10 there, but the guest
kernel then drops the whole table and uses 10/20.  `vm set` with a new
`--numa-nodes` refuses a stored table that no longer fits.  `cluster
create` reads the file once and passes `--numa-dist=<table>` to each
node.  VM-proven 2026-11-03 on aarch64 HVF: the six-node asymmetric
table in `tests/fixtures/numa/numactl-6node.txt` comes back exactly from
the guest's `numactl -H`.

**Extra NICs:** `--nic TYPE[:key=value,...]` (`create`, `cluster
create`) is parsed once, by `nic_spec.NicSpec.parse`, into a frozen
`NicSpec`; `VMInfo.nics` holds those, and `NICS=` in the `.info` file
holds their `str()`, which parses back to the same spec.  A key is one
`_KEYS` entry (field, NIC types that take it, converter); an unknown
key, a key the type does not take, or one given twice is refused.  A
type may name a positional key: `passthrough:0000:85:00.1` is
`passthrough:bdf=0000:85:00.1`, and `str()` writes the positional form,
so an older ltvm still reads the `.info`.  The guest's `fc_nics=` keeps
its old `TYPE[;BDF]` entries (`NicSpec.cmdline_entry`); a key the guest
needs goes in a parallel `fc_*` parameter of its own, so an older image
ignores it rather than misreading `fc_nics`.  `cluster create` parses
the specs before it makes any node and hands each node the canonical
spelling.

**NIC link speed:** every virtio-net NIC gets `speed=N,duplex=full`
(`nic_spec.speed_device_opts`), 100000 Mbps unless the NIC's `speed=`
key or eth0's `--eth0-speed` (`ETH0_SPEED` in the `.info`) says
otherwise; 0 or `none` emits nothing, so the guest reports Unknown.
socklnd sizes `conns_per_peer` from the ethtool speed and uses 1 for a
NIC with none.  None in `NicSpec.speed` and `VMInfo.eth0_speed` means
the default, so an older `.info` gets it at its next start.
Passthrough takes no key: a real device reports its own.  Nor does
shmnet: the daemon does not offer `VIRTIO_NET_F_SPEED_DUPLEX`, so its
NICs report Unknown and socklnd uses one connection per peer unless
`conns_per_peer` is set by hand.

**NIC NUMA node:** `--nic tcp:node=N` (also softroce, shmnet and shmrdma; not passthrough,
whose device need not be ethN) gives the NIC's PCI device guest NUMA
node N.  `nic_spec.numa_problem` refuses a node outside `--numa-nodes`
at create, cluster create and `vm set` (a smaller `--numa-nodes`).  The
host passes `fc_nic_numa=` (one entry per extra NIC, empty for none,
omitted when no NIC has a node) and rc.local, before any extra NIC gets
an address, writes the node to `/sys/bus/pci/devices/<bdf>/numa_node`,
unbinds and rebinds the driver (the new netdev takes the device's node,
which is what LNet's `dev cpt` reads), then `udevadm settle`s.  The
kernel logs "[Firmware Bug]: Overriding NUMA node" and sets taint W.
An address added while NetworkManager was still taking over a rebound
NIC went missing once, hence rebind-all-then-settle.  Create and start
read the nodes back over ssh (`_check_nic_numa`) and warn when an image
built before `fc_nic_numa` ignored them.

Why not `pxb-pcie,numa_node=N`, the QEMU way: tried 2026-11-03 on
aarch64 HVF.  ltvm boots aarch64 with a device tree, and a DT kernel
sees the pxb host bridges as plain endpoints and never scans the buses
behind them, so the NICs vanish.  With UEFI (`-bios
edk2-aarch64-code.fd`) the guest boots ACPI and does see the right
`numa_node`, but that changes the boot path of every aarch64 VM, and
the pxb buses enumerate before bus 0, so eth0 is no longer the mgmt
NIC.  x86 q35 boots ACPI through SeaBIOS and pxb may work there; it is
untested, so both arches use the guest path.

**Kernel arguments:** `--kernel-args 'slub_debug=FZPU page_owner=on'`
is stored in the `.info` file as `KERNEL_ARGS` and appended after
ltvm's own parameters on every boot, so a parameter whose last
occurrence wins (`crashkernel=`) takes the user's value.  `root=`,
`console=` and `fc_*` are refused: the VM boots and logs through
ltvm's values, and rc.local configures the guest from `fc_*`.  Fixed at
create time like the disks; `cluster create` applies it to every node.

**Nested KVM on Apple Silicon:** off unless asked for, since with EL2
sanity takes 40% longer and three times the host CPU.  `create --nesting`, `cluster create --nesting`
and `vm set --nesting on` save `NESTING=1` in the VM's `.info` file;
`DISABLE_NESTING` is the WHPX opt-out.  `accel_options` then checks the
host's EL2 capability and the QEMU at boot (macOS 15+, M3 or later, QEMU
11.1+) and warns when the guest cannot have it.  Such a guest runs on
Apple's GIC.  Inside an Apple-hosted Linux VM, `qemu_machine_for_arch`
gives KVM guests `its=off` (`vm_state._nested_kvm_on_apple`). This
uses wired INTx to avoid a virtio interrupt hang observed under
UTM's Apple Virtualization backend. See the setup and benchmarks in
[docs/NESTED_VIRTUALIZATION.md](docs/NESTED_VIRTUALIZATION.md).

**Naming:** `<hh><N>-<role>`, where `<hh>` is the first two consonants
of the host's short name (`bl` on buildhost, `ts` on testnode) and N is unused
on that host.  Older VMs and the examples here use `co<N>`, from when N
was the Lustre checkout number; ltvm has no rename, so they keep it.

**Root:** a host has one of two layouts, and
[ltvm_pkg/rootless.py](ltvm_pkg/rootless.py) says which applies to the
current user.

*Shared* (what `ltvm install` sets up now): `/opt/qemu-vms`, its
`overlays/`, `sockets/` and `hosts.d/` are `root:ltvm` 3775, QEMU's
bridge helper is setuid root (a `dpkg-statoverride` on apt hosts, so
package upgrades keep it) and its ACL allows `fcbr0`: the path compiled into
the helper (`rootless.bridge_acl`), `/etc/qemu/bridge.conf` for QEMU's own
build and `/etc/qemu-kvm/bridge.conf` for AlmaLinux 9's qemu-kvm.
Members of the `ltvm` group then run the whole VM lifecycle, clusters
included, with no root: QEMU runs as the user with `-netdev bridge`,
disks and state files are created directly, and VM names go to
`hosts.d/`, which dnsmasq watches (`hostsdir=`), instead of
`/etc/hosts`.  `/etc/hosts` is still updated when that needs no password.
Root must not create files in a directory every group member can plant
symlinks in, so under `sudo` a `create` continues as `$SUDO_USER` and a
`start` as the VM's owner, whose QEMU it is; `stop` and `destroy` only
signal and unlink, and stay root.  Root code that does write there opens
files `O_NOFOLLOW` (`priv.chmod_regular`, `priv.ensure_lock_file`,
`host_setup._write_root_file`).  A NIC on a
host device (`tcp:lan=IFACE`, `passthrough:BDF`) needs root to set up, and
`ltvm install --allow-nic` does that once
([ltvm_pkg/host_nics.py](ltvm_pkg/host_nics.py)): macvtap ports whose
`/dev/tapN` the group may open, a line in the bridge helper's ACL, or the
device bound to vfio-pci with its `/dev/vfio/GROUP` given to the group.
A systemd unit runs a root-owned script that repeats it at boot.  A
`lan=` NIC the host was not told of is refused with the command to run;
a `passthrough` one takes the classic path below, with a root QEMU.
**No VM command may need sudo, on this host or a remote one: a new step
that needs root goes into install.**

*VMs on other hosts* (`create --host`, `cluster create --node-host`,
[ltvm_pkg/remote_host.py](ltvm_pkg/remote_host.py)): the record here is a
copy, so nothing may act on such a VM through `pid`, `log_path`, the QMP
socket or the overlay.  `remote_host.forward()` runs the command on the
node's host before the handler here sees it; a new VM command goes in its
tables, or reaches the guest over ssh, or refuses.  Ask `host_of(vm)`,
and `node_up()` or `node_gone()` in place of `is_running()`.  A create
there is *tied* to its ssh (it ends when its stdin closes), because sshd
leaves a command running when its client goes away.  Whatever makes VMs
does it inside `interrupts.handled()`
([ltvm_pkg/interrupts.py](ltvm_pkg/interrupts.py)) and undoes them when
it does not finish.

*Shared* on macOS: `ltvm install` makes the same directories and the
`ltvm` group (`dseditgroup`), but there is no helper -- QEMU connects
to socket_vmnet's socket, which launchd creates `root:staff` 0770.
Homebrew's dnsmasq has no inotify for `hostsdir=`, so it reads
`hosts.d/` as `addn-hosts=`, and the `io.github.ltvm.dnsmasq-reload`
LaunchDaemon, with `WatchPaths` on the directory, runs `launchctl kill
SIGHUP` on the dnsmasq job when a file comes or goes.  It runs a fixed
command and reads nothing a user wrote.  The command is a root-owned
script, `/Library/Application Support/ltvm/ltvm-dnsmasq-reload`, so that
Login Items names the job `ltvm-dnsmasq-reload` and not `launchctl`.
macOS caps `setgroups()` at 16 groups, so dropping from root there goes
through `initgroups()`.

*Classic* (no bridge helper, or the user is not in the group): only
`update`, `cluster create` and `cluster destroy` need the whole command
under root -- and not `cluster create --dry-run`, which only reads.
Single-VM lifecycle -- `create`, `start`, `stop`, `destroy`, `doctor` --
runs as the invoking user and elevates the individual operations that
need it.  QEMU itself is launched under sudo, because it writes its
pidfile and QMP socket into the root-owned `/opt/qemu-vms/sockets`
(0755); the log is created there as root once and handed to the user,
and the pidfile and QMP socket are handed over after launch.
Everything the user then touches is theirs: `.info` and `.log` 0644,
`.pid` and `.qmp` 0600.

`doctor` reports which layout applies and why the shared one is
unavailable.  Once sudo has refused, later elevations in the same
process use `sudo -n`.

`build *`, `target *` except `export`, `deploy-lustre`, `llmount`,
`list`, and the `vm` and `cluster` actions that do not start, stop or
signal a QEMU need nothing, with two exceptions.  `vm set` writes the
VM's `.info` through sudo, and `cluster deploy` writes the `.cluster`
file through sudo when the deploy settings recorded there change.
`target export` needs sudo for losetup and mount on
any host.  `cluster start` and `cluster stop` elevate as `start` and
`stop` do, and so does `vm snapshot` of a running VM.  Memory snapshots
are refused on a classic host.

Verified 2026-09-11 by running the whole lifecycle as a non-root user.

### WSL2: the whpx backend

`--backend whpx` on `ltvm create` and `ltvm cluster create` runs the
guest as a Windows QEMU on the Windows Hypervisor Platform rather than
as a KVM guest nested in WSL: about twice as fast on sanity, 2.6 times
on metadata.  Code specific to it goes in the `ltvm_pkg/whpx*.py`
files, and shared code calls them in one line where the two backends
differ: `whpx.py` (the Windows host, the store, QMP and the switch),
`whpx_launch.py` (start), `whpx_create.py` (create, set and admission),
`whpx_snapshot.py`, `whpx_state.py` (its keys in the `.info`),
`whpx_report.py` (list, doctor, prune), `whpx_failover.py`,
`whpx_shm.py` and `whpx_placement.py` (Windows CPUs).
[docs/WHPX.md](docs/WHPX.md) describes setup, snapshot support and
limits.
The backend runs ltvm's
own QEMU for Windows, fetched into the store on first use: upstream
plus the patches in `ltvm_pkg/host-config/whpx/qemu/` (memory given
back to Windows, NMI), built by `build-qemu.sh` there and pinned by
version and sha256 in `whpx.py`.  `whpx.qemu_features()` says what the
QEMU in use can do; gate on it, not on the version.  A VM's `.info` carries `BACKEND=whpx`; code that must differ
branches on `vm.backend`, never on the host, since native and whpx VMs
share a host.  Its disks are in the store on a Windows drive
(`VMInfo.overlay_path` and `disk_dir_path` answer for it), its QMP is
TCP (`qmp.connect` resolves that from the path it is given), and its
NICs are ports on `ltvm-vswitch` with one uplink tap on the bridge.
Tests: `tests/test_whpx.py`.

### Host network (Linux)

`install --network` makes `fcbr0` (`qemu-bridge.service`, which also adds
the iptables NAT and FORWARD rules) and runs ltvm's **own** dnsmasq,
`ltvm-dnsmasq.service`, on it: `/etc/ltvm/dnsmasq.conf`,
`/run/ltvm-dnsmasq.pid`, `leasefile-ro`.  It reads nothing of the host's
`/etc/dnsmasq.conf` or `/etc/dnsmasq.d`, as on macOS.  apt hosts get
only `dnsmasq-base` (the binary), not Debian's `dnsmasq`, which would
enable a host-wide service.

The host's own dnsmasq is left as it is, apart from one drop-in,
`/etc/dnsmasq.d/ltvm-fcbr0.conf` (`except-interface=fcbr0`), written
when that directory exists.  Without it a host instance running
`bind-interfaces` takes the bridge address when it starts after the
bridge, and one running `bind-dynamic` takes it the moment it appears;
libvirt's Debian drop-in does the same for `virbr0`.  The host service
is restarted only when it holds the bridge's sockets.

An older ltvm instead wrote `/etc/dnsmasq.d/qemu-vms.conf` into the
host's dnsmasq, with process-wide options (`interface=`, `no-resolv`,
`except-interface=lo`) that took over everything else it served.
Re-running `install --network` migrates it
(`_hand_over_from_host_dnsmasq`): the file goes, and a host
`dnsmasq.service` that was serving the bridge is stopped if it was not
enabled (EL: ltvm started it, and it never came back after a reboot) or
restarted otherwise.  On Ubuntu that restart fails -- systemd-resolved
holds port 53, so the service only ever ran with ltvm's settings -- and
install says so and names `systemctl disable dnsmasq` rather than
disabling a host service itself.  Until then `reload_dns` and `install
--verify` still recognise that layout; otherwise `reload_dns` signals
only ltvm-dnsmasq, never whatever `pgrep dnsmasq` finds.

Under SELinux, dnsmasq_t may not set an inotify watch on `usr_t`
(anything under `/opt`), and the denial is dontaudit: no AVC, just
"failed to create inotify ... Permission denied" in dnsmasq's log, and
no `hosts.d/` name ever resolves.  Install labels `hosts.d`
`dnsmasq_etc_t` with `semanage fcontext`.

With **ufw or firewalld** running, the plain iptables rules are not
enough: ufw's INPUT policy drops the guests' DNS and DHCP to the host,
and firewalld filters from its own nftables table, which an iptables
ACCEPT cannot overrule.  `ltvm_pkg/host_firewall.py` has the active one
trust fcbr0 in its own persistent configuration (ufw `allow in on` and
`route allow in/out on`; firewalld's `trusted` zone), and `install
--verify` reports it.  ufw is detected from `ENABLED=` in
`/etc/ufw/ufw.conf`, not `systemctl is-active ufw`, which is "active"
whenever the oneshot unit has run.

Verified 2026-10-09 on stock Rocky 9.8 (SELinux enforcing) and Ubuntu
24.04 cloud images: fresh install, migration from the old layout, a
host dnsmasq in real use (and libvirt's), firewalld and ufw, each
across a reboot.

### Running ltvm inside a VM it built

`deploy-lustre` runs on the build host and pushes Lustre
*into* a VM over ssh.  The `make-*` commands are the other
direction: ltvm running **inside** a machine it produced --
an ltvm VM, or a cloud node booted from `ltvm target export
--format gce` -- installing Lustre onto that machine's own
root filesystem.

```bash
# on the node, from a Lustre checkout:
ltvm make-install --lustre-tree ~/lustre-release
ltvm make-uninstall
ltvm make-reinstall --lustre-tree ~/lustre-release
```

The build still happens in the target's build container
(the VM image ships the runtime packages, not the
toolchain), so the node needs podman plus a
`ltvm target fetch <target>` first.

On an EL8/EL9 image the distro `python3` (3.6 / 3.9) is
below ltvm's 3.10 floor, and ltvm restarts itself under
the 3.11 the image now ships:

```bash
dnf install -y podman            # not in the image
/path/to/ltvm make-install --lustre-tree .
```

Images built before this was added need
`dnf install -y python3.11 python3.11-pyyaml` too.

**Two preconditions**, both enforced for all three
commands: you must be on a machine ltvm built, and inside
a Lustre source tree.  They unpack a tree onto `/`, and
the machine where you'd most likely type one by accident
is your build host.  `--force` overrides the first.

Being an ltvm machine is established by any of three, in
order:

1. `/etc/ltvm-image.json`, baked in by `ltvm build image`
   -- authoritative, and the only one that names the
   variant and kernel;
2. ltvm's kernel cmdline (`fc_ip=` / `fc_name=`), which
   `qemu_run` passes -- this is what identifies every VM
   from an image built before the stamp existed;
3. ltvm's setup scripts under `/usr/local/sbin` -- what
   identifies a cloud node, which gets no ltvm cmdline.

Target resolution prefers the stamp, then `--target`, then
an `/etc/os-release` guess -- and an ambiguous guess
(rocky9 vs rocky9-64k) is an error asking for `--target`,
not a coin flip.  A derived target on the same OS and arch
(rocky10-kasan) loses to its base, which is what an unstamped
machine came from.  Without a stamp the kernel is matched to
whatever is **running** rather than the target's default,
since modules built for the wrong release won't load.

`make-uninstall` works from the manifest at
`/var/lib/ltvm/lustre-install.json` that install writes, not
from `make uninstall` (the node has no configured source
tree), so it removes exactly what ltvm put there.  It
unloads Lustre modules first and refuses if they won't
unload; `--no-unload` and `--force` override.

Verified end-to-end by the three scripts under `tests/e2e/`
(deliberately not named `test_*.py`, and excluded from pytest
collection -- they write to `/`, so run them only in a
throwaway machine):
[local_install_rootfs.py](tests/e2e/local_install_rootfs.py)
(any Linux rootfs),
[make_install_vm.py](tests/e2e/make_install_vm.py) (a real
Lustre DESTDIR in a real ltvm VM: depmod, `modprobe
lustre`, then unloading it again), and
[export_pipeline_rootfs.py](tests/e2e/export_pipeline_rootfs.py)
(the real `target export` pipeline).

### Clusters

A node spec is `roles:vm[:disks[:osts]]`.  The disk count is the
node's MDTs or OSTs; a node with both the mds and oss roles takes that
many of each, or with a fourth field that many OSTs
(`mgs+mds+oss:co3-srv:2:4`: 2 MDTs, then 4 OSTs, which local.sh names
after the MDTs).  An MGS alone on its node, or beside an OSS, has the MGT
on a disk of its own; beside an MDS, MDT0 holds it, unless `cluster create
--mgt-disk` adds a disk for it after that host's MDTs (`mgt_disk` in the
cluster record, `ClusterNode.own_mgt`), which is Autotest's
combinedmdsmgs=false.

A cluster may mix targets (`--node-target VM=TARGET`, and
`--node-kernel VM=KERNEL` for one of that node's own target's kernels,
`--node-variant VM=VARIANT` for one of its variants, checked against
the node's target before any node is made: `_node_variants`).
Its nodes share one cluster block naming Lustre's directory (LUSTRE,
RLUSTRE, RPWD), which the framework also uses on the other nodes, and
Debian-family targets install under /usr/lib/lustre while the rest use
/usr/lib64/lustre.  So when a cluster mixes them, `cluster deploy`
links each node's directory under the other name
(`_link_lustre_libdirs`), refusing to replace a real directory there;
each node is still deployed with its own family's paths.

```bash
sudo ltvm cluster create co2 mgs+mds:co2-mds:1 oss:co2-oss:3
sudo ltvm cluster create co3 mgs+mds+oss:co3-srv:2:4 client:co3-c1
ltvm cluster deploy co2 --mount
ltvm cluster exec co2 oss 'lctl dl'    # runs on EVERY oss node
ltvm cluster exec co2 co2-oss 'lctl dl'   # or one node by name
ltvm cluster ssh co2 mds               # interactive; one node
ltvm cluster status co2
ltvm cluster list
sudo ltvm cluster destroy co2
```

`cluster deploy --server-only` and `--client-only` build for and deploy
to the MGS/MDS/OSS nodes, or the pure clients, alone
(`vm_cluster._deploy_scope`): the rest keep the Lustre they
have, so two trees share a cluster (2.15 servers, a master client).
Every node still gets local.sh, /etc/hosts and pdsh.  `--server-only`
used to mean only `llmount.sh --server-only` and required `--mount`,
while still building the tree for every node's target, the client's
included; with `--mount` it still mounts the servers only.
`cluster deploy --node VM` (repeatable) does the same for any nodes.
A deploy unloads Lustre on the nodes it touches, so
unmount first (`cluster llumount`).  No deploy formats anything without
`--mount`; `cluster llmount --no-format` mounts what the disks hold
(`NOFORMAT` in the environment, since 2.15's llmount.sh takes no
options).

`cluster deploy --image-lustre` (`_deploy_image_lustre`) builds and
installs nothing: the nodes run the Lustre their images carry.  It runs
`_IMAGE_LUSTRE_PROBE` on every node first (lustre.ko's version, the
server modules on a server, the test scripts, and no
`/var/lib/ltvm/deployed-files`, which any deploy leaves), then the same
`_configure_cluster` a tree deploy ends with.  `cluster create
--image-lustre [--mount]` calls it after the create.  The run record
reads the same deploy marker on each node for `lustre_from`.  `suite
queue --image-lustre` plans from the image's tests, copied out of the
image file with `debugfs rdump` into `<state>/image-scripts/<hash>/`
(`image_lustre_from_args`, `scripts_tree`).

**Backends per target kind.**  `cluster deploy --fstype` is every
target's; `--mdt-fstype`, `--ost-fstype` and `--mgt-fstype` name another
for those targets (`--fstype ldiskfs --ost-fstype zfs`; `_backends`).
They become the framework's MDSFSTYPE, OSTFSTYPE and MGSFSTYPE in the
cluster block, are kept in the cluster record (`fstypes`) and by later
deploys, and go when one gives `--fstype` or `--zfs`.  ZFS is shipped
when any target is on it.  FSTYPE in a job's environment still wins, for
all of them.  `wbcfs` is Lustre's experimental in-memory OSD: it uses no
disk, a target is empty again after a restart, and MDT0 has to hold the
MGT where they share a host.  conf-sanity's setup fails on it: the
framework gives every wbcfs target one label, `wbcfs-target`, and waits
for an import of that name.  Give it `mdts=1`: a striped mkdir fails on
two MDTs, so sanity test_1 does.  The queue's shape settings are `mdt_fs`,
`ost_fs` and `mgt_fs`, and `suite_shape._fold_backends` spells each set
one way (`mdt_fs=zfs,ost_fs=zfs` is `zfs=1`), so it has one timing key.

With at least two client nodes, every deploy, including
`--userspace-only`, exports `/export/shared` from the first client (`local_node()`) to the
other nodes' management addresses and mounts it at `/mnt/shared` via
`/etc/fstab`; on the client itself that path is a symlink. The
generated local.sh defaults `SHARED_DIRECTORY` to it only after every
node mounts it. sanity-pcc, sanity-hsm and recovery-*-scale check for
it, the last on the servers too, which they then power off:
so the share cannot be on a server.

The generated local.sh defaults `LOAD_MODULES_REMOTE` to true, so the
framework loads the modules on every node with its own options, and
unloads them and checks for leaks at cleanup.  The stock file has set it
false by the time the cluster block runs, so the block first goes back
to the value the environment gave (`ENV_SAVED`); `LOAD_MODULES_REMOTE=false`
in the environment still turns it off, except on an IPv6 cluster
(`FORCE_LARGE_NID=true`), where the block sets it true after the
default, as the stock file does for `FORCE_LARGE_NID`: a node that
loads its modules on mount configures LNet without `--large` and comes
up on IPv4.  Autotest leaves it false outside its IPv6 sessions, where
the servers load their modules on mount.

A servers-only mount (`cluster deploy --server-only --mount`, `cluster
llmount --server-only`) runs on the MGS node with the servers' own test
scripts, since the clients may hold another tree or none
(`_SERVER_ONLY_MOUNT`).  llmount.sh took `--server-only` in 2.15.56; an
older one, every 2.15.x release included, hands it to init_test_env,
which prints its usage and exits 0 with nothing mounted.  So when the
node's llmount.sh lacks the option, ltvm sources test-framework.sh
and runs `formatall; setupall server_only` itself, which setupall has
long supported.  Every cluster mount is then checked
(`_check_mounted`): the targets mounted across the server nodes must
number `expected_targets()` and, unless servers-only, the node it ran
on must have a client, or the command fails.  llmount.sh's exit status
alone proves nothing: master's prints its usage and exits 0 on an
option it does not know.

**MDT placement.**  With more than one MDS node, `generate_local_sh`
writes the MDTs round-robin across them (`vm_state.mdt_layout`), as
Autotest does: its review-dne sessions (2 MDS hosts, 4 MDTs) put mds1
and mds3 on the first host and mds2 and mds4 on the second.  Each
node's MDTs still use its own disks from /dev/vdb in order; a node
with fewer disks drops out of the rotation when they run out.  Until
2026-12 ltvm filled each node in turn, so MDT0 and MDT1 shared the
first host and sanity 48f skipped ("needs different host for mdt1
mdt2").  `cluster deploy --mdt-placement consecutive` gives that
layout back; it is kept in the cluster record (`mdt_placement`, absent
for round-robin) like `--ost-count`, and `cluster_failover.node_facets`
reads the facets from the same block, so a failover moves the right
MDTs.  The queue's cluster shapes take `mdt_placement=consecutive`
(passed to deploy, and in the timing tag only when set).

`ltvm cluster krb5 <name>` sets up Kerberos for sanity-krb5
([ltvm_pkg/cluster_krb5.py](ltvm_pkg/cluster_krb5.py)): a KDC on the
first MDS node, each node's lustre_{mgs,mds,oss,root} and host keys in
its own /etc/krb5.keytab, password principals for the test users.  The
guest-side work is `krb5-node.sh` and `krb5-kdc.sh` beside it, piped to
`bash -s`.  Every node, the KDC included, may be rhel- or debian-family
(Ubuntu, Debian), and `family_problem` checks them all before anything
runs; suse is refused.  On Debian the KDC is `krb5-kdc` (kdc.conf in
/etc/krb5kdc, database in /var/lib/krb5kdc), and the images keep it and
kadmind disabled until `cluster krb5` enables the KDC.  An Ubuntu server
needs Lustre's `lsvcgss.service`, which `l_getauth` restarts lsvcgssd
through: configure installs systemd units only when `pkg-config systemd`
answers, and Debian moved systemd.pc into `systemd-dev`, which the
package maps add to the build containers.  VM-proven 2026-12-16 on
aarch64: sanity-krb5 from an ubuntu2404 client on a rocky9 server, and
on ubuntu2604-server with MGS, MDS, OSS and client on their own nodes
(22 pass; test_102 is a known flake).

The framework runs every remote command through pdsh.  The rocky10
and mainline images take it from the epel-10 branch (their 10.1 base
pins an EPEL branch without it), and `cluster deploy` installs it on a
node whose older image lacks it (`_ensure_pdsh`).

`cluster exec <role>` fans out across every node holding the role and
exits non-zero if any node did; `cluster ssh <role>` opens a session on
the first, since it execs a single interactive ssh.

**Failover pairs.**  `cluster create --failover PARTNER=PRIMARY` adds a
server node with no disks of its own (role `failover`,
`failover_for=PRIMARY`).  The flag repeats, but a primary has at most
one partner.  ltvm creates the partners last, with `ltvm create
--disks-from PRIMARY`.  Both QEMUs open the primary's disks.  Thus both
guests see the same `/dev/vd*` names (`qemu_run.data_disk_args`).
`generate_local_sh` writes the `<facet>failover_HOST` lines, and
`probe_mgs_lnet` adds the partner's NID to `MGSNID`.  The test framework
does the rest: `--failnode` (MMP on) and the move on `fail <facet>`.

- Both QEMUs need `share-rw=on` and `cache=none`.  QEMU refuses a mix.
  With host caching, one QEMU does not see the writes of the other.
- `_validate_failover_disks` limits a share to 2 VMs.
- `_refuse_orphaned_partners` stops `destroy` of a primary alone.  Its
  partner would keep writing to unlinked images.
- MMP stops a second mount, but not a raw write.
- VM-proven on ldiskfs: replay-single 0a 0b 0c 1 2a on an MDS pair
  (2026-10-18), and replay-ost-single 19/0/1 on an OSS pair
  (2026-10-19).
- `cluster deploy` installs `ltvm-power.sh` (`POWER_DOWN`/`POWER_UP`,
  for `FAILURE_MODE=HARD`) and `ltvm-zpool.sh` (`ZPOOL`) on every node.
  A ZFS partner must reread the partitions that mkfs.lustre made after
  it booted, or `zpool import` finds no pool.
- VM-proven on ZFS (2026-10-19): replay-ost-single 19/0/1 on an OSS
  pair, and replay-single 0a 0b 0c 1 2a on an MDS pair.
- HARD mode VM-proven on ZFS (2026-10-19): replay-single 0a 0b 1, 5
  pass.  `ltvm-power` crashed and restarted both MDS nodes and an OSS.
  With the power cut through the host, on ldiskfs (2026-12-29, x86_64
  under TCG): replay-single 0a and 1, each `fail` moving both targets of
  a combined server to its partner or back.
- `ltvm-power` cuts a node's power through the host
  ([ltvm_pkg/power_api.py](ltvm_pkg/power_api.py), the act itself in
  [ltvm_pkg/vm_power.py](ltvm_pkg/vm_power.py), which `ltvm vm power`
  uses too).  Off is QMP `stop`, `system_reset`, then `set_link` down on
  every netdev, in the QEMU that is there; its run state is then
  `prelaunch`, which is the only record that a VM is off.  On is links up
  and `cont`.  The reset belongs to off: a `cont` from anywhere then
  boots the node, and never wakes a server whose targets its partner has.
  Killing QEMU instead would need admission to come back, ends a suite
  queue's fork for good, and looks to the queue like a lost machine.
  Hence **nothing may send QMP `cont` to a VM that could be off**: the
  memory watcher's pause and resume leave out such nodes
  (`suite_queue.Ops._powered`).
- The service is one process per cluster, the deploying user's, on the
  bridge address with a port of its own.  `cluster deploy` starts it and
  writes `/etc/ltvm-power.conf` (address, token) to the nodes;
  `_start_vms` and `suite_run.start` start it again on the same port
  (`refresh`).  Port and token are in `~/.local/state/ltvm/power/`, its
  log beside them.  A failure to start is a warning, since the helper
  falls back to crashing the node.
- A suite queue's fork has no way to the bridge (`restrict=on`).  Its
  `user` netdev forwards 10.77.0.4:8080 (10.78.0.4 in a cluster) with
  `guestfwd=...-cmd:` to a `power_api fork VM` per connection, on stdin
  and stdout.  QEMU gives it the connection as stderr too, so it must
  print nothing.  The helper takes that address whenever it has one of
  those networks, since the fork also has its template's conf.
- `cluster failover/failback` (`cluster_failover.py`) put the fault on
  the host and move facets with `failover-facets.sh` on the first
  client.  That script must run `RPC_MODE=true init_test_env`: without
  it, init_test_env deletes `$TMP/*active` and probes the dead node.
  It runs from a file, detached: pdsh's ssh eats a script on stdin.
- Neither action waits for recovery.  `cluster status
  --wait-recovery` waits on request, for `not_ready()` in
  `cluster_lustre_state.py`: expected targets from `node_facets`, one
  holder each, out of recovery; client and MDT OSP imports FULL or
  IDLE.  An unreachable node passes only as the failed half of a pair
  whose partner holds all its targets.  Plain `cluster status` only
  shows the state, for tests that watch recovery itself.
- `failover-facets.sh drop` takes the pool name from `zpool_name`:
  an MDT pool is `lustre-mdt1`, not `lustre-<facet>`.
- `require_no_moved_facets` gates `suite run` and `_run_llmount`.
  Their `init_test_env` deletes `$TMP/*active`, and they then act on
  the primaries.  A record that names a partner with nothing mounted
  passes, because a deploy unloads Lustre on every node.
- A failed failback mount leaves the record on the primary, mounted
  nowhere; `_failback_hint` then names the retry (failback again) and
  `cluster llmount`.  An odd number of `fail`s in a suite leaves the
  targets on the partner (fb-46a5ae8c6b1c).
- With LNet on a data NIC (`--nic tcp:net=...`) a pair does not fail
  over on a Lustre tree without LU-21336 (Gerrit 71489, open): the
  framework's `--failnode` takes the partner's NIDs from `hostname -I`,
  eth0's first, and the client keeps retrying that address, which LNet
  cannot reach, so recovery never completes.  It is a test framework
  bug: no local.sh setting gives a facet's failover NID except an IP in
  `<facet>failover_HOST`, which breaks the name lookups.  With 71489
  the NIDs come from `lctl list_nids` on the partner (LNet is up there
  when llmount formats), and `cluster failover --how kill` recovered
  with the client FULL over the data NIC (2026-12-18).
- `split-brain` must fail to take over.  Its exit status is 0 only
  when MMP refused every mount.
- `freeze` refuses macOS.  There, SIGSTOP stalls socket_vmnet for every
  VM.  QMP stop pauses the guest's clock, so MMP missed the takeover,
  and both nodes kept the targets (ldiskfs and ZFS).
- Failover and failback VM-proven 2026-10-19: umount, kill, panic and
  split-brain (named netdrop then) on ZFS.  Kill also on ldiskfs.
  `freeze` on a Linux host is UNRUN.

Each action is a real subparser, so `ltvm cluster <action> --help`
works and every action's flags validate and tab-complete.  Three
consequences worth knowing:

- **`cluster exec` takes its command as a REMAINDER**, so everything
  after the role is passed through untouched (`lctl dl -t` keeps its
  `-t`).  The price is that ltvm's own flags must come *before* the
  role: `cluster exec co2 --timeout 30 oss uptime`, not after it.
- **A pass-through positional's dest is `exec_command`, never
  `command`**, which the top-level subparsers own.  Named `command`,
  argparse wrote the user's argv over the subcommand name, and `vm
  exec`, `cluster exec` and `cluster ssh <node> <cmd>` all died in
  `_writes_artifacts` with "cannot use 'list' as a dict key" while
  `cluster ssh <node>` printed the top-level usage.  A test walks the
  parser tree so nothing else can claim it
  (tests/test_ltvm_cli.py::TestSubcommandDestIsNotShadowed).
- **`create`'s specs are one `nargs="+"` positional** -- they have to
  be, or argparse would assign a bare positional TARGET the first spec.
  argparse matches positionals in contiguous runs, so an option between
  two specs ends the run and leaves the rest unrecognized; `parse_cli()`
  in `ltvm` appends those leftovers to `specs` for any subcommand that
  sets `_EXTRA_POSITIONALS_DEST`, so options go anywhere.  An unknown
  option among them is still an error.

A malformed cluster command line now exits 2 with a usage message rather
than ltvm's own error (a JSON envelope under `--json`), which is what
every other subcommand already did.

**Names inside a cluster.**  `cluster create`, and every `cluster
deploy`, write a `# --- ltvm cluster <name>` block naming every member
into each member's `/etc/hosts`.  pdsh, ssh and the `*_HOST` lines of
the cluster's local.sh all use names, and the guests' first nameserver
is the host's bridge address, which only ltvm's own dnsmasq is sure to
answer at once: a dnsmasq that forwards a bare name upstream (Patch
Watcher's run containers did, without `domain-needed`) makes each lookup
wait out the resolver's 5 s timeout, and its AAAA query for a name it
holds only an A record for does the same.  With the block, A lookups
and `getaddrinfo` never reach DNS; a lookup for IPv6 only (`getent
hosts`) still does.

### Running a suite

`ltvm suite run|status|collect`
([ltvm_pkg/suite_run.py](ltvm_pkg/suite_run.py)) starts one Lustre test
suite detached in the guest and reads it back.  The value is the recipe
in the generated `run.sh`, each line of which a burndown run got wrong
without: `CLEANUP_DM_DEV=false` in cfg/local.sh, `llmountcleanup.sh`
first, `auster -k -v -r -H`, launched under `setsid nohup keyctl session
-`.  The module docstring says why each one.  A run lives in
`/root/ltvm-suite/<run-id>/` on the VM, or on a cluster's
`ClusterInfo.local_node()` (first client, else the MGS -- where
`cluster llmount` runs too).  `status` is "running" while run.sh's pid
is alive, "done" once it wrote `done`, "died" otherwise; a node whose
boot_id is not the one recorded at the run's start crashed under it,
unless `ltvm-power` rebooted it.  A node that `ltvm-power` had to crash
rather than power off is a warning (`RunStatus.crashed_off`).  `collect`
rsyncs the run dir back without `*.debug_log.*` and parses results.yml
line by line (a killed suite leaves invalid YAML).  `--debug-logs` (on
`collect` and on `run --wait`) copies the debug logs too; without it
the summary counts the ones left in the guest (`debug_logs_skipped`
under `--json`); the queue does not count them.  The run dir stays in
the guest after `suite run`, so `collect` can copy it again.  The queue
deletes a job's run dir once the job passed and is settled in its state
(`Ops.remove_run`), so a kept VM's root disk does not fill with them;
it keeps failed, crashed and timewarp runs, and mount runs.  `--start-at`, `--stop-at`, `--except` and `--only`
become auster's own options: auster's `run_suites()` unsets ONLY,
EXCEPT, START_AT and STOP_AT before each suite, so `run` takes them out
of `--env` and passes them as options (`suite_run.split_selection()`).

**Requested subtests and `--require`**
([ltvm_pkg/suite_require.py](ltvm_pkg/suite_require.py)).  results.yml
has a row for the framework's setup and cleanup, and none for a name
the suite does not have or a subtest the run never reached, so `--only
"24H 100 99999"` on one VM used to exit 0 with "2 pass, 2 skip" while
nothing asked for ran.  `summarize` now counts setup and cleanup rows
under `framework`, not in `counts` (a failed setup is still a failure;
the queue's per-job counts change the same way).  A run with an
explicit selection (`--only`, or `ONLY=`/`<suite>_ONLY=` in `--env`)
reads the suite's script and `.ltsh` files from the target before it
starts (`deployed_subtests`, one ssh; a wrapping suite's too),
resolves the words as build_test_filter does (a bare number takes its
lettered subtests, `N-M` a numeric span), narrows them by `--except`,
`--start-at` and `--stop-at`, warns at once about a word naming no
subtest, and keeps the result as `requested.json` in the run dir (and
the collected dir), so `suite collect` judges it too.  The summary's
`requested` (null for a run without a selection) gives each requested
subtest as passed, failed, skipped (with the framework's reason) or
missing (an unknown name, or the run ended first), its counts and
`not_passed`; the text summary prints `requested: N of M passed` and a
warning listing the rest.  A suite whose subtests cannot be listed
takes each word as a name and matches rows as the framework would.
A `--wait` run with a selection exits 5 (`EXIT_UNMET`) when the
requested subtests are not met, by default: `--require pass` (the
default) wants every one passed, `--require ran` accepts a skip but
not a missing one, and `--require none` only reports (the exit status
before this check).  `--require pass` or `ran` given explicitly is
refused without `--wait` or without a selection.  A failed subtest, a
died run or a failed setup still exits 1, which wins over 5.  JSON
adds `require` and `unmet` to a run with a selection.  Runs without a
selection (whole suites, spans) behave as before: their skips are
legal.

Collected results go to `./ltvm-suite/<target>/<run-id>/` under the
working directory (`suite_run.results_root()`), where people look for
them.  `--results-dir DIR` (on `collect`, where `--dest` is its old
spelling, and on `run --wait`) puts one run's results in DIR instead,
for a caller standing in a git tree that should not get them.  `run` names the place, as an absolute path, when it starts and
the summary names it again at the end; `run --wait` checks it is
writable before launching, not after the suite.  `status` prints
`collected to <dir>` (`results_dir` under `--json`) for a run found
under the working directory, or in `$XDG_STATE_HOME/ltvm/suite/`
(`suite_run.state_root()`), where collects went for a while on
2026-10-13; nothing migrates or prunes them.  `run --wait` waits in
the guest (`wait_for`: a loop there that looks every 2 s, one ssh per 30
s window), so it notices the end at once.

Every collect also feeds the **timing store** (`suite_run.learn`,
`suite_plan.TimingStore`): the last 5 durations per fstype, suite and
subtest, in `$XDG_STATE_HOME/ltvm/suite-timings.json`
(`LTVM_SUITE_TIMINGS` moves it), written read-merge-replace under a
flock.  run.sh records the run's fstype (from cfg/local.sh) for it, and
a results.yml already read is not counted twice.  `ltvm suite timings
[SUITE] [--import DIR]` shows it and adds old results to it.

**What a run used: `inputs.json`**
([ltvm_pkg/run_record.py](ltvm_pkg/run_record.py)).  Every collect of
an ended run (`run --wait`, `collect`, and the queue's, before it
destroys the machine) writes it beside the results, so a rerun, a bisect
step or a crash analysis can use the same inputs.  It holds the
subtests the `out` file shows starting, in order and with repeats; the
auster command line and its `--env`; the backend; each node as ltvm
made it (OS, kernel, disks, cluster roles); the allowlisted settings,
hosts and devices from cfg/local.sh after sourcing it; and per node,
from one ssh running a python3 probe, the kernel release, Lustre
version and commit, the GNU build ID of every Lustre, ldiskfs and ZFS
module (loaded from /sys/module/*/notes, else from the installed file,
with `match` when both), compared with the staging of the tree the VM
was deployed from, and SHA-256 of the test scripts.  Known random inputs
are resolved under `random_inputs`: conf-sanity 32a to 32d each upgrade
from one image picked in rotation (LU-20869), so 32d alone uses a
different one than after 32a to 32c; the record names each test's image
from its `Upgrading from` line, with the `T32IMAGE=` that pins it.
Inputs it cannot resolve (bash `$RANDOM`) are listed as `unknown`.  A
field it cannot read goes under `errors`; a record never fails a run.
The queue logs how a retry's inputs differ from its first attempt's
(`run_record.diff`); `suite run` has no retry to compare.

**Short timeouts: `--short-timeouts`** on `suite run` and `suite queue`
(the queue keeps it in its config, so `--resume` does too) is the
profile for patch-level runs; branch and batch runs keep the default.
`start` writes `options ptlrpc ldlm_enqueue_min=20` to
`/etc/modprobe.d/ltvm-short-timeouts.conf` on every node, in the ssh
that reads its boot_id, and llmountcleanup's module reload applies it.
It adds `RECOVERY_TIMEOUT=5` to auster's environment unless `--env` sets
one, which `set_recovery_timeout()` makes obd_timeout in the recovery
suites (10 by default).  A run without it removes the file, so a VM never
carries the profile into a default run.  Measured side by side:
recovery-small 10a to 22 took 679 s against 1,047 s, replay-vbr 1a to
7a 734 s against 915 s, replay-single 0a to 34 588 s against 605 s, with
the same passes.  Its runs stay out of the timing store (run.sh carries
`# ltvm short timeouts`), which keeps the default profile's durations.

**Real NIDs: `--real-nids`** on `suite run`, `suite queue`, `suite
flake` and `bisect` makes a node reach itself through its LND instead of
`0@lo`, so a single VM tests socklnd or o2iblnd.  `start` writes `options
lnet local_nid_dist_zero=0` to `/etc/modprobe.d/ltvm-real-nids.conf` on
every node (a run without the option removes it).  The parameter alone
still leaves imports on `0@lo` on a node that is its own MGS, so the
Lustre needs the LNetDist() change that ranks `0@lo` last with it
(LU-21736).
`REAL_NIDS_HOOK`, sourced in the run's auster copy after
`setup_if_needed`, reads `current_connection` of every import into
`real-nids` in the run dir and exits 1 when one is `0@lo` or it read
none, so a run never tests `0@lo` by mistake.  Its runs stay out of the
timing store (run.sh carries `# ltvm real nids`), and it is in a fork
template's key.  Timewarp ignores TCP connections to any of the guest's
own addresses (`external_peer` in the module, `own_addresses` in
guest.py).  Before that, a guest with two LNet NICs skipped 7 s of a run
where it now skips 173 s.  [docs/REAL_NIDS.md](docs/REAL_NIDS.md).

**Timewarp: `--timewarp`** on `create`, `suite run` and `suite
queue` (single x86_64 Rocky 8/9/10, Debian 13, mainline or Ubuntu 26.04
server VMs, or aarch64 Rocky 9/10 ones on arm64 Linux or macOS, off by
default) skips guest time while every vCPU is
idle and nothing is in flight, so sleeps and recovery windows cost
little wall time while the guest sees them pass in full.  The guest
module is `timewarp/ltvm_timewarp.c`, built on first use against the kernel artifact's build tree and cached per
user; `timewarp/guest.py` runs the suite under it and undoes every
guest change afterwards.  Without the option the ordinary paths are as
before, apart from two file tests in `/run` before a launch and one
refusing an ordinary collection into a directory of timewarp
results.  Recovery-small ran about 5 times faster and replay-single
and sanityn about 3.5 times, with the same results.  A hung test
cannot run the clock away: each setup, subtest and cleanup may skip
at most `--timewarp-budget` guest seconds (1800 by default) between
test-framework progress lines, enforced as a ceiling in the module's
idle decision; at the cap the supervisor records the phase under
`guard` in timewarp.json and returns the run to ordinary time.
Design, the meaning of idle, blind spots and limits:
[docs/TIMEWARP.md](docs/TIMEWARP.md).

**Random order: `--random-order`, `--random-seed N`** on `suite run`
and `suite queue` ([ltvm_pkg/random_order.py](ltvm_pkg/random_order.py)).
A suite script calls run_test in file order and ONLY only filters, so
the order is changed inside the one suite process rather than by one
auster per subtest: on a 4 vCPU single VM with Lustre left mounted, 12
sanity subtests took 85 s and 93 s as 12 invocations against 13 s and
6 s as one, about 7 s more per subtest.  run.sh writes the hook
(`random_order.HOOK`) into the run dir and appends `CONFIG_LINE` to
the deployed cfg/local.sh once; the line sources the hook only when
the auster command line sets `LTVM_RANDOM_HOOK`, so other runs read
local.sh as before, and the user's tree is not touched.  init_test_env
sources the config after test-framework.sh defined run_test and
complete_test, so the hook wraps them, for the suite named in
`LTVM_RANDOM_SUITE` only (`TESTSUITE`; sanity inside sanity-compr keeps
file order in `suite run`, and in a queue is the suite shuffled): run_test records the name, message and `ERROR_TYPE`
(run_test_must_fail), and complete_test, which every suite calls once
at its end, first takes the `.ltsh` subtests not yet taken
(ltsh_run_before), then runs every recorded subtest through the
original run_test with `LTSH_RUNNING` set, sorted by sha256 of
`SEED:SUITE:NAME` (python3 in the guest, else sha256sum).  ONLY,
EXCEPT, START_AT and STOP_AT behave as before: the original run_test
filters each, and the spans are exclusions from the script's list
before any subtest runs.  Top-level code between run_test lines now
runs before every subtest, and that and every other order dependency
the shuffle uncovers belong to the suites.  A suite that only runs
another's script (parallel-scale-nfsv3) keeps file order.  Because the
order is a sort by key, two subtests keep their relative order in any
selection with the same seed: a narrower `--only`, a queue job, a
retry.  ltvm computes the same order (`random_order.order`) on the
host.  With no seed it picks one (`new_seed`, below 10^9), prints it on
stderr with the replay command (the command line with `--random-seed
N` in place of `--random-order`, less `--results-dir`), and keeps
`random-order.json` (seed, suite, planned order of the requested or
listed subtests, replay) in the run dir; the hook writes
`random-order`, every subtest it ordered.  `summarize` adds
`random_order` (`report`: applied, and whether the subtests the `out`
file shows starting followed the plan); the text summary prints the
seed, the check and the replay, and warns when the order differs or
the hook did not run.  inputs.json has the seed and hook state under
`random_inputs.subtest_order` and the variables in `env`;
`run_record.diff` compares the seed but not the per-run paths.  Results
are scored by name, so the order changes no count.

In the queue the seed is the queue's (`config.random_order`, kept by
`--resume`, which refuses a new one) and the shuffle is within a job:
chunking, `--dial`, `--must-run`, subtest needs and placement pick each
job's subtests in file order first, so `tests`, `only` and the plan's
spans stay in file order, and `order` in the job is its run order.
Every job's run gets the seed (a job run whole too), and the worker's
progress and `remainder` read the attempt's subtests in run order
(`run_order`): a crash retries from the interrupted subtest and the
rest of the run order, a hang or loss from the one after.  Kept mounts
and snapshots are unchanged: the mount-state check still decides
whether a mount is reused.  Mandatory subtests are judged by name, so
`--require` checks them whatever the order.  Each attempt's check is in
summary.json (`jobs[].attempts[].random_order`), and `random_order`
there has the seed, the replay and `not_as_planned` jobs; the job's
`random-order.json` replays it alone as `ltvm suite run VM SUITE --only
'<its subtests>' --random-seed N`.

**Wait census: `--wait-census` and `ltvm suite waits`**
([ltvm_pkg/wait-census.sh](ltvm_pkg/wait-census.sh),
[ltvm_pkg/wait_census.py](ltvm_pkg/wait_census.py),
[ltvm_pkg/wait_report.py](ltvm_pkg/wait_report.py)).  With
`--wait-census` on `suite run` or `suite queue`, `start` installs
`/var/tmp/ltvm-waits/census.sh` on every node, hooks it into
cfg/local.sh (which rpc.sh sources on the servers) and starts a 1 s
/proc/stat sampler; run.sh sources it before auster.  It exports a bash
`sleep` function that logs each call with TESTNAME and the call stack,
using builtins only, so the wrapped sleep costs no fork beyond the real
one.  `collect` brings each node's `waits/` back to `<dest>/waits/<node>/`
and stops the samplers once the run is over.  Measured overhead: sanity
0a to 65n took 944 s plain and 952 s with the census, same results.
Only bash's `sleep` is seen: sleeps in C, perl, or `sh -c` on a guest
whose sh is dash are not.  `ltvm suite waits DIR...` splits wall time
into sleep, other idle (every node under `--idle-cpu` CPUs) and busy, per
suite and subtest, and ranks call sites and framework helpers; `--source
TESTS_DIR` reads each site's line, which also marks sleeps sized by a
timeout.  Without `--wait-census` nothing in the run changes.  It is
refused with `--timewarp`, whose guest clock skips idle time.

**Many suites: `ltvm suite queue`**
([ltvm_pkg/suite_queue.py](ltvm_pkg/suite_queue.py), planner in
[ltvm_pkg/suite_plan.py](ltvm_pkg/suite_plan.py)).  `suite_queue` runs
the jobs; its siblings are `queue_command` (options, start, resume),
`queue_plan`, `queue_watch` (memory and disk), `queue_control`
(`--status`, `--set`, `--stop`), `queue_summary`, `suite_dial`,
`suite_timings` and `queue_base`, which they share.  Use it rather than
a VM per suite: a static split kept every VM up until the slowest suite
ended (47% busy in December), and the burndown queue packed by CI
estimates that are 0.2x to 0.9x off locally.

```bash
ltvm suite queue sanity sanity-pfl sanity-sec:SHARED_KEY=true \
    --lustre-tree ~/lustre-release --max-vms 6 --prefix sk2q \
    --chunk-minutes 40 [--zfs] [--dry-run]
ltvm suite queue sanity --subtests sanity=0a..48e ...   # a range of run order
ltvm suite queue --subtests-key single ...  # bundled cluster-subsets.json
ltvm suite queue --subtests-key split --max-vms 6 --max-clusters 2 ...
ltvm suite queue --review --subtests-key split --timewarp --dry-run ...
ltvm suite queue --resume ./ltvm-suite/queue-<date>-<time>
```

Queue `--timewarp` applies to jobs on single VMs of the targets
`--timewarp` supports. Clusters and unsupported single VMs, including
NVMe PI shapes, use ordinary time. The dry run labels each job with its clock
mode. Resume keeps the plan, and ordinary jobs still train the
timing store. The option defaults to off.

A new queue forks eligible jobs from mounted templates. On a cold cache,
a job waits for its template. Template builders count against the same
VM and cluster limits as workers. The queue probes QEMU once and reports
which jobs skip mounted templates in one note. Those clusters use the
same boot sharing rules as `cluster create`, including for ZFS. Template
builders and snapshot jobs boot independently. `--no-fork` disables
both mounted templates and boot sharing. The queue still accepts
`--fork` for compatibility. Resume uses the saved
setting, so queues written before this default keep their original
behavior. An explicit `--no-fork` on resume turns off forking for
pending jobs. Timewarp jobs fork as well: the template is mounted in
ordinary time and each worker loads its own clock module. The create
options in the template key keep timewarp and ordinary templates apart.

A host forks guests of its own arch (`suite_fork.host_arch`): x86_64 or
aarch64 under KVM on Linux, aarch64 on an Apple silicon Mac, for
clusters as for single VMs. On macOS:

- HVF maps the template's RAM file copy-on-write, so ltvm's QEMU needs
  no patch for it and `host_problem` checks only that a machine starts.
- A guest with `virtualization=on` hung in 5 of 9 restores, so
  `accel_options` leaves it out when the VM has `fork_ram`.
- Saving the GIC's state calls Objective-C in the process `-daemonize`
  forked, which macOS aborts, so `_fork_env` sets
  `OBJC_DISABLE_INITIALIZE_FORK_SAFETY`.
- There is no PSS, so every budget is the guest's whole `-m`. That is
  also what a fork comes to hold: 1.8 GB of 1792 MiB a minute into
  recovery-small.
- Disks are copied with `cp -c`, an APFS clone.
- Shapes with shared RAM (shmrdma, shmnet) get ordinary VMs.

A job's VMs decide whether it can fork (`suite_fork.job_problem`), not
what its suite does: in an ordinary run auster also mounts Lustre
before the suite starts, and a suite that formats, reboots or power
cycles nodes (conf-sanity, `FAILURE_MODE=HARD`) does so on the fork's
own disks, inside the same QEMU. `_ORDINARY_TESTS` lists the subtests
that a fork's timing breaks, with why.

A cluster created with `--shmrdma`, `--nic shmrdma` or `--nic shmnet`
forks with shared RAM, which shmrdmad needs. Each fork network starts
its own daemon in its `.fn-*` directory (`shmrdma.fork_daemon`), since
all forks of a template have the same addresses, and stops it when the
network ends. QEMU starts paused on an empty memfd, and the template's
RAM is copied into it after memory admission, before the device state
loads. Such a node counts at its whole `mem`, not the measured PSS. In
the guest the private segment is eth1 and extra NICs start at eth2
(`VMInfo.first_extra_nic`). NICs off the daemon's switch, or with a
subnet, node or socket of their own, still use ordinary VMs, and so do
single VMs.

Jobs of every suite share a template when their shape, mount environment
and `--short-timeouts` agree (`suite_fork.group`, `inputs`): the
template's mount is auster's own, made before any suite runs, and the
suite's setup, `MOUNT_2` and SLOW come from the forked job.
A run on a forked or kept mount also gets the variables auster's setup
exported when it mounted (`suite_run.MOUNT_EXPORTS`), since a suite
inherits them: without `ost2_FSTRIM` its first start of ost2 trims it,
which hid a race in conf-sanity 71a.

Single VM shapes with one to three jobs each (`BASE_MAX_JOBS`) fork an
unmounted base template instead (`suite_fork.use_bases`), when at least
two such shapes have the same node. It has the disks of every shape
(`suite_shape.base_spec`). They are blank and of one size, so a shape
takes the first of them and its targets have the device names of an
ordinary VM. The rest are the fork's `spare_disks`; a shape with bigger
disks grows them all. Each job writes its own `cfg/local.sh` and
mounts, as on a new VM, which takes about 20 s longer than a mounted
fork, where a mounted template takes about a minute to build.

The nodes of a cluster fork are let through as one, all of them or none
(`qemu_run.launch_together`), so clusters come up side by side and none
waits for memory with half of its nodes up.
Admission wants the PSS of every running fork, about 30 ms each on a
busy host, so `launch_together` reads them before it takes the lock
(`mem_packing.recent_pss_mb`).

A failover pair forks too.  Two QEMUs cannot write one qcow2, so its
disks are sparse raw copies of the frozen ones, a few MiB each, not
overlays; both nodes attach the same files.  The test framework makes
failover NIDs of `hostname -I`, whose first address on a cluster fork is
the management one, where LNet does not listen, so the template of a
failover shape hides it (`vm_fork.hide_management_address`).  mmp 1 and
5 passed on such a fork 2026-12-22, each node's kernel naming the other
in its MMP failure, and conf-sanity 124 failed mds2 over to the partner.
Shapes with extra LNet NICs still get ordinary VMs.

A template is used only while a deploy would neither rebuild nor
refresh its staging (`suite_fork._staging`, on deploy's own
`staging_is_fresh` and `needs_refresh`). Otherwise the key is stale and
matches no template, and the template builder's deploy brings the staging
up to date. The check runs once per tree in a planning pass and again
before each fork. A job whose tree was edited after the plan gets an
ordinary VM, as does a group whose staging is still stale after one
template build.

Every VM, single or cluster node, gets 4 vCPUs unless `--vcpus` or a
shape's `vcpus=` says otherwise.  Fewer CPUs hide races, so 4 is the
default even though most suites run as fast on fewer; a lower count is
allowed but loses that coverage.

Single VMs default to 1792 MiB on ldiskfs and 2048 MiB on ZFS
(`SINGLE_MEM_ZFS`), and cluster nodes to 1536 MiB.  These are for
guests that dump from the host and reserve no crash kernel; on a host
with `[crash] kdump = on` every default and memory floor is 512 MiB
more (`KDUMP_MEM`).  The sizes were 2048, 2560 and 2048 while every
guest reserved 512 MiB for kdump, and on Sookie (2026-12-20, sanity 0a
to 103a without 51f, recovery-small, replay-single on a cluster) the
new ones give the same results as the old: ldiskfs sanity passed 516
at 1792 MiB in two runs and at 2048, with at least 329 MiB available
against 578; ZFS sanity passed 502 at 2048 and at 2560, with 298 MiB
against 640; recovery-small passed 130 on both backends (264 MiB left
at 1536 on ldiskfs, 349 at 2048 on ZFS); and replay-single's nodes at
1536 MiB kept 812 MiB.  ldiskfs at 1536 MiB failed a read-ahead
subtest in each of two sanity runs (101c, then 101h, which never fail
in CI), with as little as 110 MiB available.  ZFS at 2048 MiB has the
memory the old 2560 MiB VM had under kdump, which ran the ZFS review
set with no OOM kills or memory failures, where 2048 MiB under kdump
had four OOM kills and three crashes (`lustre_design_docs`
plans/ltvm-test-time, `data/sookie-zfs2560-1215`).  `--mem` sets a
single VM's memory and a shape's `mem=` sets its memory.  Admission
and the summary's GB-hours use each VM's actual size.

A single VM has 2 MDTs and 4 OSTs unless `--mdt-disks` and
`--ost-disks` say otherwise.  Autotest runs nearly every review suite
in its DNE groups, with 4 MDTs on 2 MDS hosts and 8 OSTs, and a single
VM with 1 MDT and 2 OSTs skipped about 300 subtests per backend that
those groups run.  Running sanity, 2 MDTs and 4 OSTs used about 70 MB
more guest memory on average than 1 and 2 (65 MB ldiskfs, 80 MB ZFS)
and each subtest took about 13% longer; 4 MDTs and 8 OSTs on every VM
would cost about 200 MB (ldiskfs) and 240 MB (ZFS) and 30% longer
(`lustre_design_docs` plans/ltvm-test-time,
`research/right-sizing-audit.md`).

Subtests that need 3 or 4 MDTs run on a 4-MDT copy of the job's
single shape, and nothing else does, since a 4-MDT VM holds more
memory for its whole life.  Which ones those are comes from the
tree's own scripts (`ltvm_pkg/suite_mdts.py`), not from a table that
goes stale: a guard in the subtest's function that skips on MDSCOUNT
(`[ $MDSCOUNT -lt 4 ] && skip`, `(( MDSCOUNT >= 3 )) || skip`), or
`requires: mdtcount: N` in an `.ltsh` header, the subtest's own over
its file's.  The message is not read: sanity 310a and 310b say "needs
>= 4 MDTs" but check for 2.  A count over 4 (sanity-ltsh 8b's 1000)
is a subtest meant to skip and stays put, and an entry in
SUBTEST_NEEDS wins over a shell guard (recovery-small 145 needs mds2 and
mds3 on separate hosts, so it goes to `MDS2`).  An `.ltsh` header
wins over SUBTEST_NEEDS for each field it states
(`ltvm_pkg/suite_needs.py`): mdtcount, ostcount, mdsnodes, ossnodes,
clientcount, remote_client, remote_mds, remote_ost, remote_nodes,
failover, ipv6, memory, nics, devices, mgs and the target
sizes under `requires:` all place the subtest.  A header whose `fstype`
(or `mds1_fstype`, `ost1_fstype`) allows only ZFS puts the subtest of an
ldiskfs queue on a copy of its shape with `zfs=1`, and so does `zfs` in
SUBTEST_NEEDS.  `nettype: [o2ib]`, or `rdma` in SUBTEST_NEEDS, puts one on
a copy with `rdma=1`: `--shmrdma` machines, whose deploy writes
NETTYPE=o2ib to local.sh, where the host can make them
(`queue_plan.rdma_shape_problem`; the queue names the subtests where it
cannot).  A ZFS machine is deployed with `--zfs` and is never a
fork.  It takes a Lustre build that has ZFS already
(`queue_plan.zfs_shape_problem`), since a deploy would otherwise
rebuild the tree in the middle of the queue.  Without one, and for a
ZFS queue's ldiskfs-only subtests, nothing is placed: the framework
reports the skip, and the queue names the ZFS-only ones when it plans.
A header's `duration` is the estimate for a subtest that has neither a
local time nor one from CI.  `docs/SKIPPED_TESTS.md` lists what a review
still skips.  The `mdt4` preset
is the same VM, so `replay-single@mdt4` runs a whole suite there and
shares its timings; with `--subtests-key split`, cluster-subsets.json
redefines `mdt4` with a separate MGT (`single:mgs=1,mdts=4`).  With `--image-lustre` the scripts are the
image's.  The 4-MDT VM keeps the single VM's memory: at 1792 MiB on
ldiskfs (rocky9, 2026-12-20) replay-single's 16 subtests that need it
all passed with at least 690 MiB available, where the 2-MDT VM kept
705 MiB through 47 of the suite's other DNE subtests.

The few subtests that need more than that, or less, are in
`suite_shape.SUBTEST_NEEDS`: per suite and subtest, either bounds
(`mem>=MIB`, `mdts>=N`, `osts>=N`, `disk>=SIZE`, or `<=` of any:
sanity 300m and 300ui want one MDT) or a cluster SPEC.  `remote` is a
combined server and one client (sanity 27T, 78, 100: a client apart
from the servers; with `disk>=5G` for sanity 300k, whose client
fail_loc must not reach the MDS), and `MDS2` two MDS hosts (sanity
24H, 48f: MDT1 on another host).  A cluster need takes the vCPUs,
MDTs and OSTs per host, NICs, target and disk size it does not name
from the single VM; memory stays the cluster default.  After subtest
selection the planner copies the job's single shape with the need
applied (`fit_need`), reusing a shape of the same settings when the
queue has one, so `osts>=8` lands on sanity-ec's `single-osts8` and
`remote` on the subtests file's `c2`.  A suite's subtests moved to
one shape run there together in their order, cut at the job length
like any run, and the rest of the suite runs as if they had been left
out.  Those jobs are placed, so a skip there is reported in the
summary.  A subtest whose shape already meets its need stays where it
is, except that a memory floor at or above the shape's memory still
gets a job of its own on that shape.  For example, a queue at the
default memory, ldiskfs or ZFS, runs sanity 51f and 398c in one
`single-mem2560` job, and a queue at `--mem 2560` in one `single`
job.  A cluster takes only the memory and disk floors, on every node:
51f ran a 1536 MiB client out of memory.  The floors were 3072 MiB under kdump's reserve; at 2560 on a
fresh VM 51f and 398c passed with at least 721 MiB available on
ldiskfs and 496 on ZFS, and sanityn 16k with 1169 and 1092.  A placed job holding a subtest with a memory floor is marked
`fresh` (`mark_fresh`) and runs only on a VM that has run no other
job (`ran` in its machine record): a VM that has run one leaves it to
a new VM (`pending_for`), and a new VM takes it first.  At 3072 MiB
less kdump's 512 MiB reserve, as it was then, on ZFS sanity 51f ran
out of memory after 470 other subtests on one VM,
and on a later run after a passing sanity job whose mount the floor
job reused; on a fresh VM it passed.  sanity 857 has no floor although
its LBUG, LU-21428, is more likely with less memory (on ZFS, with
kdump's 512 MiB reserved, 2 of 5 runs at 2560 MiB, none of 5 at 3072,
2 of 2 at 2048): the crash
depends on what the lu_site cache holds, and on a fresh 3072 MiB VM it
crashed in all 12 runs after 51f and in none of 9 without it, on both
backends.  Cluster jobs ignore the table.  A single-VM sanity-compr
job gets 3072 MiB (`SUITE_MEM`) when a suite it invokes was not cut out
of it (Suites inside a subtest, below).

Jobs default to 40 minutes (`--chunk-minutes`).  Each job pays setup
and teardown outside its subtests, which the plan carries as the job's
`setup` and adds to its `est`: `MOUNT_JOB_SECONDS` (46 s) for the first
job of each suite, environment and shape, which formats and mounts, and
`KEPT_MOUNT_JOB_SECONDS` (7 s) for its later jobs, which run on the
mount the one before left (every job mounts where the shape does not
keep mounts).  Measured on Sookie, December 2026: 22 to 24 s for a VM's
first job, 46 s for one that formats after another suite, 6 to 7 s on a
kept mount.  The planner cannot tell which job a VM runs first, so a
suite split across more VMs than one pays more mounts than it counts.
A remainder requeued after a failure runs on a remade machine, so it
gets `MOUNT_JOB_SECONDS`.  Longer jobs pay setup less often, at the
price of coarser packing at the end of a queue, which longest-first
dealing mostly absorbs.

The planner lists a suite's subtests from its run_test lines merged
with `<suite>.d/*.ltsh` the way ltsh.sh merges them (`merge_ltsh`,
`sort_key`). It cuts contiguous jobs without splitting a bare number
from its lettered subtests (ONLY=56 runs every 56*). With neither
option given, `cut_for_resources` compares cuts up to the default
40-minute chunk length and chooses the earliest projected finish.
It tries cutting singles and clusters independently. For equal
projected finishes, it reduces splittable jobs that would occupy
more than two thirds of the queue and then prefers fewer jobs.
`--target-minutes M` takes the first cut projected to finish within M,
starting with the coarsest. If none meets M, it takes the fastest.
Use `--chunk-minutes` separately to fix a nominal chunk length.
The projection uses the shared resource estimates, measured bring-up
overhead, and reuse of machines and mounts.

The requested shape's local median comes first. For unseen subtests
the planner uses the bundled CI mean times a local/CI ratio, then
single-VM timings if available, then 10 s. `--no-ci` skips CI.
The timing store omits skips. `ltvm_pkg/suite-data/ci-timings.json`
is a snapshot that ships with ltvm; ltvm never asks a CI service at
run time.  `suite-data/cluster-subsets.json` is the subtests file for
`--subtests-key split` (each suite's `single` and `cluster` lists and
its extra `shapes`, and a top-level `_shapes` with the spec of each
shape those name, such as `"c2": "cluster:servers=combined,clients=1"`),
used when `--subtests-key` is given without `--subtests-file`.  A suite whose
subtests cannot be listed runs whole unless the caller supplies their
names.  The planner needs those names to apply subtest needs.  `--subtests`,
`--except-subtests` and `--subtests-file` (`{suite: [...]}`, or with
`--subtests-key` `{suite: {key: [...]}}`) select per suite, and so do
a spec's `ONLY=`, `EXCEPT=`, `START_AT=` and `STOP_AT=`
(`sanity:START_AT=27a,STOP_AT=60`); every selection given applies.  A
group number (`56`) names its subtests.  A file's unknown names are
dropped, the command line's refused.  A job runs with `--only` (and
`--except` for a lettered sibling of a bare-number subtest it left
out, since ONLY=185 runs 185a too); for a suite run whole, the
selection goes to auster as options, since auster clears those
variables from the environment.

**A queue over several hosts** (`--host`,
[ltvm_pkg/queue_hosts.py](ltvm_pkg/queue_hosts.py)).  The plan is made
once, here, and each host runs its suites as an ordinary queue, started
as a bisect starts one ([bisect_hosts.py](ltvm_pkg/bisect_hosts.py)), so
nothing in the runner knows of other hosts.  The follower only copies
trees out and results back.  At the end `Spread.merged()` puts the hosts'
job records into one state, with `dest` under `hosts/NAME/`, and
`summarize()` reports it like any queue's: a new per-attempt path must be
rewritten there too.  What a host needs is checked by `report()`, which
runs on it (`--probe-host`, hidden).

**Suites inside a subtest** (`suite_nested.py`).  sanity-compr's
subtests sanity and sanityn, and sanity-dom's, each run that whole
suite with settings of their own.  The queue cuts the inner suite into
jobs (`sanity-compr.sanity.3of21`) and leaves the outer suite's other
subtests in jobs of the outer suite.  A job of an inner suite runs the
outer subtest through auster, with `SANITY_COMPR_ONLY=sanity` to select
it and `SANITY_ONLY=...` for the job's share, so the outer script still
sets the layout and environment.  A plain `--only sanity` would also
reach sanity-compr's inner suite as `ONLY=sanity`, which then runs
nothing and passes.

- `find` reads the subtest list from the outer script (sanity-dom's
  `testlist`), and accepts only the statements it understands.  A
  subtest with any other statement around the inner run stays whole,
  and the plan prints a note with the reason.  dne_sanity stays whole:
  it runs copies of sanity at the same time, which is its test.  So does
  a list that depends on the server's version when the servers run
  another Lustre.  sanity-compr's fsx passes a fixed `ONLY`, so it is an
  ordinary subtest.
- Trees since LU-21643 start the inner suite with `run_nested_suite`,
  which keeps its rows out of results.yml, in
  `SUITE.TEST.INNER.yml` beside it.  `suite_run.read_results` puts them
  back after the outer subtest's row, so read a results.yml with it
  rather than with `parse_results`.
- Needs, headers, PI and memory floors are the inner suite's.  Its
  `split` entry in a subtests file places its subtests.
- `--subtests sanity-compr=sanity` and `--except-subtests` select the
  outer subtest.  `sanity-compr:SANITY_ONLY=0a 1` narrows the inner
  suite, and replaces sanity-dom's list as it does in the script.
  `--subtests sanity=...` applies to the plain suite alone.
- Reports, summary.json and the timing store name the inner suite
  `sanity-compr/sanity`.  Estimates start from the plain suite's times
  and use its own once it has them.  A retry goes on from the inner
  subtest.
- The outer subtest gets one result over all its jobs (`outer_results`;
  `nested` in summary.json, and one count in the outer suite's row).  It
  fails if anything inside failed or did not run, whatever the script
  returned: sanity-compr's sanityn always returns 0.

The dispatcher reserves the longest job that fits the host resource
target and gives a blocked head cluster an estimated reservation.
It starts single VMs and clusters up to 85% of the memory and CPU room
remaining after host admission, adjustable with `--resource-target`.
`--max-vms` and `--max-clusters` add optional caps. New queues have no
default count. Workers make machines with this checkout's `ltvm create`
and `deploy-lustre`, or `cluster create` and `cluster deploy`. The create
waits still use host admission. Each worker starts its assigned job with
`suite_run.start`, waits with `wait_for`, collects and reuses the machine
when its next job fits. A saved queue from before resource scheduling
keeps its fixed worker behavior when resumed. A crash (died with a new boot_id), a
VM that does not answer for 10 minutes, a run that dies, or one past
its limit (`--job-timeout`, default 4x the estimate and at least an hour
over it) saves the crash dmesg, the VM's dumps (the host's and the
guest's /var/crash) and the console tail, remakes
the VM.  After a crash that reboots the guest, it retries from the
interrupted subtest once.  After a hang, it retries once from the next
subtest.  When the guest stops answering or the run dies, it requeues
the suffix after the last subtest seen starting, even if an earlier
attempt also died.  That subtest still counts as unfinished if the
queue could not collect a result.  When no progress is known, it
retries the same selection once.  A suite that skips itself
(lnet-selftest without `lst`) counts as done.  Each queue makes its VMs
as its own owner (`suite-queue:<dir>`,
whatever `LTVM_OWNER_ID` says), and deploys to and destroys only VMs of
that owner: `ltvm create` on a name that exists converges on that VM.
A VM it cannot destroy stays in the state and its worker stops.
Ctrl-C leaves the guests' runs and the ltvm children going (they run
in their own sessions) and stops the workers changing the state.  The
queue dir holds `queue.json` (rewritten on every change; `--resume`
follows runs still going on its VMs that are up, or that do not answer
(they may be rebooting from a crash), and destroys its other VMs the dead runner
left), `queue.log`, job results in `suite collect`'s layout under
`jobs/<job>/`, `jobs/<job>.retry/` or `jobs/.attempts/<job>/<attempt>/`, and
`summary.json` with per suite pass/fail/skip, unfinished and planned
subtests with no result (`not run`, which fail the queue), per job wall
time,
and VM-hours, vCPU-hours and GB-hours from each VM's QEMU start
(`last_boot`; create's wait for host memory is reported apart) to its
destroy, with the busy share.
Under `[memory] packing = pooled` (the default) the queue also runs
the memory watcher (Pooled packing, above): it holds creates while the
host is short and may pause or evict the queue's own machines, never
anything else.  An evicted
job reruns whole and its retry is untouched.  It also shares the host
with the other queues running there by `--weight` (Fair share between
queues, above), and `--status` reports its progress.

**Limits while it runs: `--set DIR`.**  `ltvm suite queue --set DIR
--resource-target PERCENT` or a cap or disk floor option writes
`control.json` in the queue dir (`CONTROL`); the runner's main loop
(`Queue.run`, which looks once a second) renames it aside, checks it
(`control_values`), applies it to the config, saves and logs `--set:
max_vms 36 -> 20`.  Worker slots are tracked per kind in `Queue.slots`:
a raised cap or target lets the dispatcher start more machines as room
allows. After a decrease, running jobs finish before excess machines
return their room. A worker waiting to create can retire when above its
machine cap.
With no runner, `--set` writes queue.json itself under the runner lock,
for `--resume`, which still takes `--max-vms` too.  `--status` shows
`limits` and `pending_set` (asked, not yet taken), and `short`: what
the scheduler lacks for the next machine and since when.  A lack of disk
also goes to the log once it has lasted a minute.

**Free disk: the floor** ([ltvm_pkg/disk_floor.py](ltvm_pkg/disk_floor.py),
`DiskWatch`; `ltvm create`'s own check is under VM Management).  On 2026-12-17 a queue at `--max-vms 36` filled Sookie's
295G root filesystem, which held `/opt/qemu-vms/overlays`, to 0 bytes:
QEMU paused every guest on the host, other users' included, in its
io-error state, and the workers died with ENOSPC tracebacks.  Every
create now waits (`Queue.disk_hold`, ahead of the memory gate, whatever
the packing mode) until each filesystem its disks go on -- the one
holding `vm_state.OVERLAYS`, and a `--disk-dir` passed in
`--create-opt`/`--cluster-create-opt` -- keeps the floor free after the
new machine and the queue's running ones have grown to what they are
expected to hold, less what their files hold now (`st_blocks`).
The queue uses disk history when available and pooled forecasts for
standard sparse ldiskfs layouts without history. For other layouts
without history, the queue uses the same allowance as `create` for
sparse disks, including local NVMe drives. It counts disk size and
count overrides in `--create-opt` and `--cluster-create-opt`.
With `--disk-prealloc`, the queue always reserves the full data disk
capacity because QEMU needs that space before the test starts.
The disk watcher reclaims idle fork templates before evicting a running
job near the floor.
A machine that outgrows its forecast owes a quarter more than it holds
(at least 128 MiB, `disk_floor.outgrown`), not its whole virtual disk:
of 193 machines in one night's queues 32 outgrew it, the largest holding
6 GiB of 57.  One with no forecast still owes its whole disk.
A machine let through is marked `disk_admitted` and counts from then,
so two creates never take the same room.  Once its gates let it through
(and again after the cluster create lock), a create checks that it
still has work (`Queue.still_wanted`): if the jobs it was claimed for
ran meanwhile on machines already up, so pending jobs of its shape no
longer outnumber the other machines being made, it is not made
(`NoWork`, record result `not made`).  Its claim goes back at once, so
of two waiting for one job one is still made, and its disk room is
published as free at once (`DiskWatch.unreserve`).  A bisect round
whose jobs all finished during a 4 minute disk wait used to make,
deploy and destroy the second VM anyway.  The room is the host's:
`admit` holds the host lock (`disk_reserve`), counts every other
queue's and create's reservation on the filesystems the new machine
uses, and publishes the queue's counted
machines as its own; the tick refreshes it.  The floor is `--disk-floor`,
else `[storage] vm_free_floor` in /etc/ltvm.conf, else 15G; nothing
assumes where the VM dir is.  The watcher's thread looks every 10 s
(`DISK_POLL_S`): it logs once when a filesystem falls below the floor
and once when it is back, and asks each of the queue's running guests
for QEMU's run state (`vm_commands.run_state`).  A guest paused on a
write error (`io-error`) is logged, kept in `state["disk"]` for
`--status`, counted as paused by the job's follow loop (no lost-node
or timeout clock), and sent QMP cont once the filesystem is above the
floor; one the memory watcher paused is left to it.  Only the queue's
own guests: other users' VMs are never asked or resumed.  The queue
passes its `--disk-floor` on to `create` and `cluster create`.

A full filesystem no longer kills a worker: `Queue.save` keeps the state
in memory and writes it on the next save, `Queue.log` drops the file
line with one notice, an ltvm child whose log cannot be opened runs
without it (a destroy is what frees the space), and ENOSPC in a worker
puts its job back to pending without the attempt (not counted, as after
an eviction) and destroys the machine, which is made again when the
disk gate lets it.

**Stopping the runner: `--stop DIR`.**  `_lock` writes the runner's pid,
start time (`proc_start`) and host into `.runner.lock`; `--stop` checks
all three and that the lock is held, sends SIGTERM, and waits up to a
minute for the lock to go.  `_run` turns SIGTERM into the Ctrl-C path
(`_Stopped`, a KeyboardInterrupt): the state is saved, runs in the
guests and ltvm children go on, and `--resume DIR` follows them.  It
replaces `pkill -f`, whose pattern matched the caller's own ssh command
line and killed it.

**A patch's run: `--review`.**  It adds the suites Autotest's review
testing runs on a patch for the backend (`suite_plan.review_suites`,
the `review` lists in full-suites.json): on ldiskfs the full groups'
suites plus sanity-selinux, less sanity-lsnapshot and the performance
and scale suites (performance-sanity, sanity-benchmark, parallel-scale
and its NFS variants, obdfilter-survey).  Those suites are in the optional
review-dne-part-9 group, which runs on about 12% of review builds.  Use it to
test one patch as Autotest does; `--full` is the batch run.

**A full run: `--full`.**  It adds every suite Autotest's full groups
ran to the suites given (`queue_plan.with_full`), the ZFS groups'
(`full-zfs-part-N`) with `--zfs` and the ldiskfs groups'
(`full-part-N`) without; a suite already given plainly, or with a
shape, is not added twice, while one given only with its own
environment (`sanity-sec:SHARED_KEY=true`) still gets its plain run.
The list is `ltvm_pkg/suite-data/full-suites.json`
(`suite_plan.full_suites`), seeded offline from a session export like
the CI timings: ltvm does not ask CI at run time.  It reaches
suites nobody names, such as sanity-lsnapshot (which `--review --zfs`
adds too).  That suite is ZFS only (it skips itself on ldiskfs, counted as done), runs on the
default single VM, and skips its test 4 there and on any cluster with
the MGS on the MDT, as Autotest does.  Test 4 needs a separate MGT
(`single:mgs=1`), where it fails today (LU-17209).

**Interop: `--server-tree DIR`.**  Servers run DIR's Lustre and
clients `--lustre-tree`'s, whose test scripts drive every suite, as in
Autotest's interop testing: the suite lists, `merge_ltsh` listing,
estimates and dial key all read the client tree, as they read the
queue's one tree otherwise.  `interop_from_args` keeps the pair in
`cfg["interop"]` (server tree, `--server-target`, `--server-kernel`, both
trees' versions from `lustre_version.tree_version`, which writes
nothing, and a `label` of their releases, `s2.17.60-c2.15.8`).  Every
job runs on a cluster: the default shape is the `interop` preset
(`servers=combined,clients=1`, one server holding the 2 MDTs and 4
OSTs, and a client), a split's `single` list goes to it, and a job left
on a single shape is refused. An explicit `--max-vms` caps clusters
unless `--max-clusters` is supplied.
`cluster_default` puts the label in every cluster shape as `interop`, a
setting no SPEC may give, which keys the timings
(`ldiskfs@cluster:clients=1,servers=combined,interop=s2.17.60-c2.15.8`),
so the store's same-version durations stay clean.  A machine is made
with `--node-target`/`--node-kernel` for its server nodes
(`suite_shape.server_nodes`; failover partners follow their primary)
and deployed twice (`Ops.deploy_argvs`): `cluster deploy --server-only`
from the server tree with `--zfs`, which records the backend in the
cluster, then `--client-only` from the client tree, which takes it from
there.  Each tree is built once for all the clusters, by the deploy
build turn.  The plan and summary name both sides, and summary.json's
`interop` records both trees, targets and versions.  Mounting stays
with the run's llmountcleanup and auster, from the client.

`--server-tree mds=DIR`, `oss=DIR` and `mgs=DIR` give one role's nodes a
tree of their own (Autotest's mdsversion and ossversion), and
`--server-target` and `--server-kernel` take the same `ROLE=`.  A role
left out runs the plain `--server-tree`, or `--lustre-tree` without one.
The default shape is then `cluster`, the label names every role
(`mds2.17.60-oss2.16.1-c2.15.8`), and each tree is one `cluster deploy
--node ...`, the clients' last (`suite_shape.tree_nodes`).  A shape whose
servers share a host is refused, and `mgs=` wants `mgs=separate`: an MGS
beside the MDT runs the MDS's.

**Upgrade and downgrade chains: `ltvm suite upgrade CHAIN --old TREE
--new TREE`** ([ltvm_pkg/suite_upgrade.py](ltvm_pkg/suite_upgrade.py)).
It makes one cluster, then for each step moves some nodes to one of the
two builds, mounts the file system the disks already hold, tests it and
unmounts it. Cluster creation shares a boot across compatible nodes by
default. Pass `--no-fork` to boot each node independently.

```bash
ltvm suite upgrade clean --old ~/lustre-2.15 --old-target rocky8 --new ~/lustre-release
ltvm suite upgrade rolling --old ~/lustre-2.15 --old-target rocky8 \
    --new ~/lustre-release --new-target rocky9 --new-kernel 5.14-rhel9.8 \
    --suite 'sanity=0a 1 17a' --zfs
ltvm suite upgrade all=old,servers=new,clients=new --old ... --new ...
```

`clean` and `rolling` are Autotest's chains, their steps under its names
(`clean-upgrade-init`, `rolling-upgrade-oss`).  A rolling upgrade goes
OSS, MDS, client1, client2, and the downgrade in the opposite order,
client2 first, which is the order Autotest's sessions were submitted in.
Any other chain is `NODES=old|new,...` (`parse_chain`).  A build is a
tree, a target and a kernel.  A node whose target or kernel changes
gets a new root disk (`vm reimage`), and its `/etc/hostid` back, without
which a ZFS server's pools do not import; on the same ones the deploy
replaces the Lustre in place.  Both trees are built before the first VM
is made.

- Each step's nodes are deployed to with `cluster deploy --node`.  The
  file system is down while they move: a step tests that the versions
  work together on the same disks, not that clients ride through the
  move.  Autotest also provisions its nodes between steps.
- After the first step the mounts are `cluster llmount --no-format`, and
  suites run with `suite run --no-reformat`.  A suite that formats
  (conf-sanity) destroys what the chain carries.
- `upgrade-files.sh` stands in for Autotest's `file_creation` (1000
  small files) and `file_creation_validation` (one md5 over them), which
  are not in the Lustre tree.  In every step each client checks every
  set of files written so far, then writes one: the small files, one
  file of each layout, attributes, links and, with several MDTs, a
  striped directory.  The records, with each file's md5 and layout, are
  kept on the host in `files/`.  The layout is `trusted.lov` less the
  bytes that hold a generation or a stripe offset, which 2.15 and 2.17
  clients return differently for the same file.
- Suites are driven from client1, so from `rolling-upgrade-client1` on
  they are the new tree's tests.
- `/sys/fs/lustre/version` is read on every node after each mount, and a
  node not on its build's version ends the chain.
- A move or a mount that fails ends the chain; later steps are "not
  run", with the failed step as the reason.  A file check or suite that
  fails fails its step alone.  `upgrade.json` holds each step's result
  and is rewritten as the chain goes.
- There is no writeconf, as in Autotest's upgrade steps: a reimaged VM
  keeps its addresses, so the servers' NIDs do not change.

It is not a kind of `suite queue` job because the queue reorders jobs and
remakes machines that break, which would lose the disks.  It takes the
queue's cluster shapes (`--shape`) and its `Ops`; a shape with a setting
the steps would lose (SSK, Kerberos, IPv6, a target of its own; the list
kept is `CARRIED`) is refused.  Timings go to the chain's own
directory: mixed versions must not teach the queue's planner.

**The next job of a suite runs on the Lustre its last one left
mounted**, as Autotest runs a whole suite on one setup.  Cleanup,
format and mount were most of the time outside subtests on Sookie
(about 35 s of a single VM job's 53, 75 s of a cluster job's 105).  In
a queue run (`keep_mounted`) the run's copy of auster has a no-op last
`cleanup_if_needed`, so a suite that passes leaves Lustre mounted.  When a machine's last job was the same suite and environment
and ended with rc 0 and no failure (`run_key`, kept as the machine
record's `mounted`), the next job of it runs with `reuse`: run.sh skips
llmountcleanup.sh when `REUSE_CHECK` finds the client mounted and
`lfs check servers` clean, and sources the exports auster's setup
would have left (each ldiskfs target's `<facet>_dev` is its dm-flakey
mapper, `export_dm_dev`), which a suite finding Lustre mounted
otherwise takes as the raw disk (sanity 39r).  The facet device
variables a suite sees were checked identical either way.  A check that
fails cleans up and formats, as every job did before; `reused` in the
run dir says which.  `take` prefers a pending job of that suite when it
is at least half as long as the longest pending job of the shape, so
long jobs still go first.  Failover shapes always clean up, and
`--no-keep-mounted` turns it off.  The cleanup a job no longer does at
its end is done by the next job of another suite, before it starts.
Module state that tests change and a reload resets comes along too.
The one found so far is the debug buffer: sanity 63c sets it to 512
MB, and its cleanup (`set_default_debug`) puts the size back only from
`DEBUG_SIZE`.  On a 2 GiB ZFS VM that filled buffer failed sanity
101c, 101g and 103b in the next job on the mount every time.  On 2 GiB
ldiskfs VMs running sanity 56rf to 64i, the buffer filling in the 64
grant tests left about 30 MiB available, and two of three runs ran
out of memory in 64i or the cleanup after it; with `DEBUG_SIZE` set,
three runs kept at least 233 MiB available and none did.  So every run exports `DEBUG_SIZE` as libcfs's default, 5 MB
per possible CPU (`DEBUG_SIZE_EXPORT`), which test-framework applies
to every node as it loads the modules or finds Lustre mounted; a
`DEBUG_SIZE` in the suite's environment wins.

A passing job is not taken as leaving the mount clean
([ltvm_pkg/mount_state.py](ltvm_pkg/mount_state.py)).  The queue's
auster copy samples a list of settings (`mount_state.PARAMS`: debug
mask, buffer and fail_loc, timeouts, jobid, client RPC, checksum,
grant and readahead settings, a few server ones) on every node with
one `lctl get_param` each, after its setup (`state.start`) and when the
suite passes (`state.end`).  On a single VM a sample reads 118 values
and took 10 to 40 ms on a busy host.  A job whose end sample differs
from the one taken after the mount was made (its own, or the one the
queue carries from the job that mounted it) does not hand the mount
on: the next job cleans up and formats.  The
attempt's `mount_state` records each change, its job, and the subtests
whose ltsh `modifies:` lists a setting; `summary.json`'s
`mount_state_changes` lists them all.  Nothing is written back.
Settings one sample lacks are recorded, not counted as a change, and a
run without samples (an auster the hook does not match) is reused as
before.

**`--snapshots` starts every job of a machine from a memory snapshot
of its first mount** (opt in; docs/CLUSTER_SNAPSHOTS.md, "In the suite
queue").  On the machine's first job the queue formats and mounts with
the job's environment through its auster copy, stopped right after
`setup_if_needed` and the settings sample (`RunOptions(mount_only=True)`,
collected to `mounts/<machine>/`), saves snapshot `queue-mounted`, and
runs the job on that mount.  Before each later job it restores the
snapshot and runs the job with `reuse`, whichever suite the last job
ran, unless the last job left a mount kept for this one (a kept mount
is faster than a restore; not for `fresh` jobs): jobs share the
snapshot when their `env` matches (`snapshot_key`), and others format.  Restore and snapshot
happen in `launch` before the attempt is `running`, so the memory
watcher leaves them alone; the attempt's time includes them.  A
machine a job crashed, hung or lost is kept and restored rather than
remade (`keep_for_restore`; not an evicted one), and `fresh` jobs may
take a restored machine.  A queue resumed on a host `mem_snapshot.host_problems` refuses (one a
remote `ltvm bisect` wrote) runs without snapshots, with a note.
Failover shapes, `--no-keep-mounted`, and
shmrdma, shmnet, passthrough, p2pmem or `--ost-pi` create options run as
without the flag (`snapshot_shape_refusal`; the plan prints
`snapshots:` lines), as does a machine `mem_snapshot.unsupported`
refuses.  A failed mount, snapshot, or a restore refused before it
stopped anything leaves the machine to format; a restore that leaves
nodes stopped requeues the job uncounted and remakes the machine
(`RestoreLost`), and two of those turn snapshots off for the shape.
DiskWatch reserves each machine's snapshot with it (`snapshot_room`:
RAM plus expected data, in `disk_reserve.Machine.snap_dir`), and a
hand-run snapshot reserves through `disk_reserve.admit` too.  Each
attempt's `start` (`snapshot`, `restore`, `mounted`, `format`) is in
queue.json, the summary and inputs.json.  Measured on single node
suites, a restore saves about 30 s on each job that would format, a
few percent of a queue's total (the doc's "Measured").

**Shapes** ([ltvm_pkg/suite_shape.py](ltvm_pkg/suite_shape.py)).  Each
job carries a `shape`, a name the queue's config resolves to every
setting (`config.shapes`, kept in queue.json so `--resume` makes the
same machines), and the shape's `kind`, single or cluster.  `single` is
the `--vcpus`/`--mem`/`--mdt-disks` VM; `cluster` is the October
burndown layout, `mgs+mds:<c>-mds1:2 oss:<c>-oss1:4 client:<c>-c1
client:<c>-c2` at 4 vCPU (`--vcpus`), 1536 MB (512 more with `[crash]
kdump = on`) and 3G disks a node.  `--shape
NAME=SPEC` defines or redefines one (`cluster:clients=3,mds=2`,
`cluster:mgs=separate|disk|oss`, `cluster:failover=mds+oss`,
`cluster:mds=2,mdt_placement=consecutive`, `cluster:ost_fs=zfs`,
`cluster:servers=combined,clients=1`,
`single:mgs=1,mdts=4`, `single:fs2=1`, `single:disk=3G`,
`single:numa=2`, `single:cgroup1=1` (the memory controller on cgroup v1),
`cluster:ipv6=1`, `cluster:ssk=1`, `cluster:krb5=1` (`cluster krb5`
after the deploy; sanity-krb5 gets it by default),
`cluster:target=ubuntu2404,server_target=rocky9` (one Lustre tree on two
distros), and `nics=2`, `slow=1`, `rdma=1`,
`selinux=1` and `target=rocky8` on either); `SUITE@NAME` puts a suite
on it, `--default-shape` the suites given none.  A single VM's `disk` is its
disk size, in place of the queue's `--disk-size`.  A single VM's `mgs=1` is one more MDT-slot disk that the
job names as `MGSDEV` with `MDSCOUNT` one lower (`single_env`): deploy
writes no MGSDEV, so the environment's value stands.  `fs2=1` is one
more MDT-slot disk and two more OST-slot disks, named as `fs2mds_DEV`,
`fs2ost_DEV` and `fs3ost_DEV` with `MDSCOUNT` and `OSTCOUNT` set back:
conf-sanity's second file system then sits on block devices, which
its ldiskfs tests 21e, 24a, 24b, 33a, 36, 43b and 77 need (with loop
images beside a block-device MDT they skip).  `nics=N` is LNet
interfaces: above 1, every node gets N `--nic tcp:net=tcp0` NICs, all
on tcp0, and eth0 carries only ssh (setup-lnet-config.sh takes LNet
off eth0 once a node has an extra NIC, so one extra NIC alone still
gives LNet one interface).  `slow=1` runs the shape's jobs with
`SLOW=yes` (auster `-s`), for subtests a suite leaves out without it, and
`suite queue --slow` sets it on every shape.  Without it the queue plans
those subtests at no time and names them (`suite_slow.py`, from
EXCEPT_SLOW and `slow: true` in an `.ltsh` header), and its summary
lists those it left out;
it and `fs2` key their own timings.  `ipv6=1` (clusters only) puts the
NIDs on IPv6: every node gets the `nics=N` tcp NICs, at least one
(eth0 has no IPv6 address), and `cluster deploy` runs with
`--ip-family ipv6` (`suite_shape.deploy_args`), which writes
`FORCE_LARGE_NID=true` and the MGS's IPv6 NID into local.sh
([docs/IPV6.md](docs/IPV6.md)).  `selinux=1` boots a cluster's
clients with `--node-variant <client>=selinux` and leaves its servers on
the base image, as Autotest's review-dne-selinux-ssk clients are
enforcing and its servers have SELinux disabled; on a single VM it is
`--variant selinux`.  `ssk=1` (cluster only) puts `SHARED_KEY=true`
ahead of the job's own environment (`suite_shape.env`).  The subtests
that need shared keys or any GSS (`ssk` in `suite_shape.SUBTEST_NEEDS`,
or `requires: security: [ssk]` or `gss` in an `.ltsh` header) get
`cluster:clients=1,ssk=1` by themselves (`SSK_SPEC`), machines no other
subtest uses.  Every Lustre build has GSS and SSK unless its container
lacks the libraries; `ssk_shape_problem` looks for `lgss_sk` in the
staging, and without it the plan names the subtests that will skip.  `target=NAME`
makes the shape's machines on that target instead of the queue's
`--target`, and then leaves out the queue's `--kernel`, which names a
kernel of the queue's target.  `variant=NAME` boots one of that target's
image variants (`mofed-24`, the OFA stack).  The server nodes take
`server_target`, `server_kernel` and `server_variant`, and `mds_`, `oss_`
and `mgs_` with the same words set them for the nodes of one role
(`suite_shape.own_build`, passed as `--node-target`, `--node-kernel` and
`--node-variant`): `server_variant=selinux` is enforcing servers,
`mds_kernel=5.14-rhel9.8,oss_target=rocky8` a mixed server side, and
`variant=mofed-24,server_variant=base` OFA clients alone.  A role with its
own target takes no `server_kernel` or `server_variant`.  `mds_` and
`oss_` need hosts apart, `mgs_` needs `mgs=separate`.  A cluster of mixed
builds is never a fork.  `run_from=mds1` (`mdsN`, `ossN`, or `mgs` of its
own) runs the suites on that server, Autotest's `facet=`: the node gets
the client role too, which makes it the cluster's first client and
mounts one more client there.  ssk, krb5, an interop queue and a failover
partner for that node are refused.  `ipv6`, `selinux`, `ssk` and `target`
key their own timings.
`suite_shape.PRESETS` names shapes a suite may use without `--shape`,
added to `config.shapes` only when a suite or `--default-shape` names
them, and a `--shape` of the same name replaces one.  `ipv6` is
Autotest's review-dne-ipv6 layout (`cluster:mds=2,mdts=2,osts=8,ipv6=1`:
2 MDS hosts with 2 MDTs each, an OSS with 8 OSTs, 2 clients), so `ltvm
suite queue sanity@ipv6 sanity-lnet@ipv6` runs that group.
`dne-selinux-ssk` is
`cluster:mds=2,mdts=2,osts=8,selinux=1,ssk=1,target=rocky8`,
Autotest's review-dne-selinux-ssk-part-1 and -part-2 layout.  Before
it makes anything, a queue checks that each variant its shapes name, and
each server's own target and kernel, is declared and has an image
(`check_variants`), naming the `ltvm build image` to run.  `o2ib` is
`cluster:servers=combined,clients=1,rdma=1`, so `sanity@o2ib` runs a
suite with LNet on o2ib; `check_rdma` refuses it before making anything
where the host has no shmrdma.  sanity's NVMe PI subtests go to
`pi-rdma`, a single VM, where Lustre's own traffic is on 0@lo.
`servers=combined` puts the MDS
and OSS roles on one host, `mgs+mds+oss:<c>-srv:<mdts>:<osts>` (or
`mds+oss` beside `mgs=separate`): with `clients=1` that is two VMs, a
server node holding every target and a client, for the subtests that
need only the client apart from the servers (nodemap, SSK, client and
server fail_locs kept apart), and with `clients=2` three.  It takes one
MDS and one OSS and no failover; the targets keep their counts, so
MDSCOUNT and OSTCOUNT are the same as on the 4-node cluster.  It keys
its own timings (`cluster:clients=1,servers=combined`).  SOFT failover
(ltvm's) stops and starts one target on the shared host and leaves the
others up; HARD failover powers the host off, so subtests that use it
stay on separate hosts.

Single VMs are named `PREFIX<n>`. Cluster names use `PREFIX-cl<n>`,
with nodes such as `PREFIX-cl<n>-mds1`. The resource dispatcher counts
a whole cluster before starting it and can run multiple cluster shapes
alongside single VMs. A VM or cluster can run later jobs of its shape
on the same machine until its capacity is needed elsewhere. A cluster is made with
`cluster create --wait` (the host memory check covers every node) and
`cluster deploy`, run from its local node like `suite run`, and on a
crash, timeout or loss every node's crash dump and console tail go to
`jobs/<job>/<node>/`.  The run lives on client 1, so a server that
crashes leaves it going: the queue asks for every node's boot_id on
each look (`query(report_done=True)`, which also checks a run that has
just ended) and a node that rebooted while the run went is a crash
(saved, machine remade, rest retried); one found as the run ended keeps
the results but the machine is still remade, and its times stay out of
the store.  Cluster creates run one at a time
(`Queue.cluster_create`): two that each got part of their nodes would
wait on each other for memory. The queue passes `--require-new` when
creating a single VM or a single VM template. If another VM has taken
the name since the queue checked it, create leaves that VM alone.
The owner check covers every node. A cluster is
the queue's only when its record's owner and every VM of its names,
the record's or the shape's (a failed create can leave some), are the
queue's; destroy is `cluster destroy` and then `destroy` of any node of
its names left that is the queue's.  Each ltvm child runs in its own
session (a Ctrl-C does not kill a create midway); its process group is
kept in the machine's record (`child`, with its start time against pid
reuse) while it runs, a create or deploy past its limit is killed with
its whole group (a cluster create's per-node creates included; a
failover shape gets two create waits), and `--resume` stops a dead
runner's children before it tears anything down, so an old create's
rollback cannot destroy nodes a new one holds.  Cost is per shape and in all:
`vm_hours` counts each node, vCPU-h and GB-h sum the nodes, busy share
is of the machine's own time.

Timings are per shape: the queue's single VM's under the fstype, as
always, any other's under `<fstype>@<tag>` (`suite_shape.tag`: the kind
and the layout settings that differ from the queue's single VM or the
default cluster, `ldiskfs@cluster`, `ldiskfs@single:mdts=4`).  Siblings
a job excluded (recorded as 0 s skips), and auster's setup and cleanup
when they pass, are left out of the store and the counts.
A cluster shape estimates from its own, then CI's (which come from
clusters), then the single VM's.  `ltvm suite timings --shape cluster`
shows them.

A suite that needs more OSTs than its shape has runs on a copy of the
shape with them (`suite_shape.SUITE_OSTS`, `queue_plan.fit_shapes`):
sanity-ec, which skips most subtests below 8, goes from `single` to
`single-osts8` and from `cluster` to `cluster-osts8` (a cluster's OSTs
spread over its OSS hosts).  The copy is added to the queue's shapes
and keys its own timings (`single:osts=8`).  `sanity-ec:OSTCOUNT=7`
still runs fewer, as Autotest's full groups do.

A suite that skips itself on the default single VM names its own shape
in `suite_shape.SUITE_SHAPE` and the settings it needs in `SUITE_ENV`,
so `suite queue recovery-mds-scale` is enough: parallel-scale and its
NFS and CIFS variants get a cluster, lfsck-performance and
scrub-performance SLOW, sanity-selinux the selinux image, and the
recovery-*-scale suites three clients (recovery-double-scale five),
failover pairs, HARD failures and 30 minutes instead of 24 hours.
`SUITE@SHAPE`, `--default-shape`, a split file's
entry and an interop queue each win over the shape, and
`SUITE:VAR=VAL` (`recovery-mds-scale:DURATION=86400`) over a setting;
`queue_plan.own_shape` adds the shape to the queue's.  Where the
target has no selinux image, sanity-selinux runs and skips on the
default shape, with a note, so a review does not stop for it.
`suite run` uses neither table: it takes the machine it is given.

`--subtests-key split` reads the cluster subsets file
(`{suite: {single, cluster, unsure, whole_suite_on_cluster, shapes}}`,
keys may carry the suite's environment, `sanity-sec:SHARED_KEY=true`)
and, after reading each list against the suite's subtests (a group
number stands for its lettered subtests, so overlaps are between
subtests, not spellings), makes a spec per shape: `Selection(only=single)` on `single`,
`Selection(only=list)` for each `shapes: {NAME: [...]}` list on that
queue shape (defined by the file's `_shapes` or by `--shape`, which
wins for the same name), and
`Selection(exclude=single + those lists)` on `cluster`.  The last is the
complement of the others by construction, so no subtest is dropped or
run twice.  A `shapes` list wins over the other lists and a name may be
in only one of them; a name in the single list and the cluster or
unsure list counts as cluster; subtests in no list go to the cluster
with a note (`unclassified`).  `whole_suite_on_cluster`, or an empty
single list, runs the rest whole on the cluster, without `--only`
unless a `shapes` list takes some out.  A suite script that only runs
another (parallel-scale-nfsv3.sh runs parallel-scale-nfs.sh) lists that
one's subtests, so when the `shapes` lists take all of them there is no
rest job; a suite whose subtests cannot be listed keeps its rest, run
whole with the placed ones excepted.

A subtest the file put on a shape that skips there usually means the
shape is too small for it (a second client it lacks, MDS and OSS on one
host), and a skip is not a failure.  So with `--subtests-key split` the
queue counts such a skip as an error (`--placed-skips-fail`, default on
for split runs; `--no-placed-skips-fail` turns it off): the summary
lists them (`placed_skips` in summary.json, `SKIP@<shape>` lines) and
the queue exits non-zero.  Only the `shapes` lists count, not `single`
or the cluster's rest, and skips by the run's own exclusions
("skipping excluded test", ALWAYS_EXCEPT, SLOW) do not.  A placed job
whose suite skips itself before any subtest counts too.  The sibling
`--except` still applies per job, so `75` on a
single VM excludes the cluster's `75a`.  A suite given `@NAME`, or with
no entry, runs on its shape whole.

**The dial** (`--dial PCT`, off unless given).  `suite_plan.plan` works
in two passes: `_resolve_specs` settles every spec's subtests and
estimates, then the jobs are cut.  Between them `apply_dial` acts on all
the specs at once, whatever selections, splits or shapes made them.
Each subtest the bundled `suite-data/dial-values.json` has a value for
(estimated bugs caught per run, by backend, from a year of Autotest
review testing; made in lustre_design_docs
`plans/test-selection-dials/`) costs its estimated seconds times its
shape's GB of RAM over all nodes (`suite_shape.size`).  They are taken
by value over cost until PCT% of their total GB-hours is spent; one
that does not fit is left out and the next tried.  Subtests the file
lacks, suites it lacks and suites run whole always run, outside the
budget.  A left-out subtest leaves its spec limited, so its jobs get
`--only`, and the bare-number rule above puts a left-out `185a` in the
job's `--except` when `185` runs.  `--dial-rotate N` runs a left-out
subtest anyway when sha1 of `key\tsuite\tsubtest` is 0 mod N, the key
being the tree's HEAD commit or `--dial-key`, so each commit runs a
fixed slice of the rest.  The record (`Dial.record`: shares of GB-hours
and of estimated catches kept, the always-run counts, `left_out_by`
spec tag, and a `curve` of the GB-hour and catch shares `--dial` 10 to
100 would give the same selection, from the same budget rule) goes in
queue.json as `dial`, into the `--json` dry run and summary.json, and is
printed with the plan; `--resume` reads it and the jobs from the state,
so it neither replans nor takes `--dial`.  One row per subtest of the
plan (`Dial.rows`, `DIAL_TABLE_COLUMNS`: estimate and its source, cost,
value, rank, cumulative shares in rank order, decision) goes to
`dial-table.tsv` and `.json` in the queue dir, not into queue.json,
which is rewritten on every change; a dry run writes them with
`--dial-table FILE` or prints them under `--json`.  `ltvm suite dial`
(`dial_explanation`) explains all of this in plain words, with the
values file's window, alpha and date.

**Mandatory subtests** (`--changed-since REV`, `--must-run SUITE=LIST`).
`suite_changes.since` diffs the tree's working tree against its merge
base with REV: a changed `<suite>.d/*.ltsh` makes every subtest it
defines mandatory; in `<suite>.sh` functions are compared by body (so a
moved one is no change) and a changed `test_X` or `run_test X` line,
X being a run_test name, is mandatory.  Changed helpers (non-subtest
functions, lines outside functions, test-framework.sh functions) are
only listed, with the script's subtests that call them.  The commits'
Test-Parameters are parsed as data (shlex, never run): ONLY words with
a testlist are mandatory in each listed suite; a bare testlist and
every other directive are reported as not used.  `suite_plan.MustRun`
carries these; `mark_must_run` (in `plan`, before `apply_dial`) marks
them in each spec, and `apply_dial` sets them aside as `mandatory` rows
(with a `why` column) outside the ranking and budget, so PCT% is of
the rest; `dial.record["mandatory"]` has their count and GB-hours.  The
record (`subtests` with reasons and specs, `not_planned` with why,
`helpers`, `notes`) is printed with the plan, goes into the `--json`
dry run and queue.json as `must_run` (older queues wrote `required`,
which `must_run_record` still reads); a `--must-run` name not in the
plan is refused.  Neither option goes with `--resume`.

**Mandatory subtests are checked in the run** (`mandatory_report`,
which uses `suite_require.outcome`, `tally` and `unmet`).  For each
mandatory subtest and each queued selection (spec tag) that runs it,
the summary judges the last word of the jobs that hold it: passed,
failed, skipped (with the reason; a suite that skipped itself counts
as skipped) or missing.  Each job's outcome is logged when the job
ends (`mandatory 123ac skipped (...); the queue fails`), and
summary.json carries `mandatory` (`require`, `tests`, `counts`,
`not_passed`, `unmet`) and each job's own under `jobs[].mandatory`.
The queue's `--require` (`pass` by default, `ran`, `none`; kept in
`config.require`, and `--resume` may change it) says what fails: an
unmet one adds `mandatory subtest not passed` to `fail_reasons`, and a
skip allowed by `ran` is still printed as a warning.  summary.json's
`result` is `fail` when `fail_reasons` holds anything (`a job failed`,
a placed skip, or the mandatory check); the queue exits 5 when the
mandatory check is the only reason and 1 otherwise (`queue_exit`).
Ordinary planned subtests keep their handling: a skip is legal, no
result fails the job.

**The plan's cost** (`plan_cost`, `cost_lines`).  The plan prints, and
the `--json` dry run carries as `plan_cost`, the whole queue's estimate
in GB-hours of guest RAM (each job's `est` times its shape's memory
over all nodes), split into the subtests the dial ranked and kept, the
mandatory ones, those that always run (all the rest without a dial),
and the jobs' fixed setup (each job's `setup`); each shape's
line gives its own total.  The dial's own line counts only the ranked
share: at `--dial 25` the ldiskfs split review plan ranks and keeps
9.3 of the 25.2 GB-hours the queue costs (54.9 at `--dial 100`).

**A flaky subtest: `ltvm suite flake`**
([ltvm_pkg/suite_flake.py](ltvm_pkg/suite_flake.py), statistics in
[flake_stats.py](ltvm_pkg/flake_stats.py), capture in
[suite_capture.py](ltvm_pkg/suite_capture.py); the user's view is
[docs/FLAKE_FARM.md](docs/FLAKE_FARM.md)).  The farm passes its machine options to
`queue_command.config_from_args`. The queue's `Ops` creates, deploys and
retires machines owned by `suite-flake:<dir>`. Each worker uses the same
start, wait, status and collection methods as a queue job. The farm sets
`ONLY_REPEAT` and `ONLY_MINUTES` for each batch. It uses
`keep_mounted` and `reuse` as the queue's same-suite jobs use them, and
`stop_on_error` (auster's `--stop-on-error`: the suite exits with
`STOP_NOW_RC` 111 at the first failure, skipping cleanup).
`judge()` turns a batch into pass, failure, crash (a node's boot_id
changed), skipped or infra.  Every iteration is its own results.yml
entry under ONLY_REPEAT, so `batch_rows` counts them, with the
framework's setup and cleanup entries left out.  `follow` waits in
`WAIT_WINDOW` windows; between them it reads the live count
(`suite_run.iteration_counts`), checks the farm's stop flag (and stops the run's
session with `suite_run.stop_run` when the rule says so), and treats a node
whose QEMU is gone, or that is silent for `LOST_SECONDS`, as a lost
machine.  That includes a cluster server dying under a run that goes
on waiting on its client.  A failure or crash goes to `Farm.freeze`:
collect with debug logs, `capture_node` per node, QMP stop, and with
`--dump` `dump_memory` per node (one at a time, `dump_lock`).  The
machine is marked `keep` before any of that can fail, and nothing
destroys a kept machine.  A frozen worker is replaced by a new machine
(`Farm.replace`) while the rule wants more reproductions.  A batch in
which no iteration ends for `--hang-minutes` is a hang, frozen too.  A
stop the farm sent counts only when the run did not end on its own
first (rc 111 or 0), so a failure that raced the stop is kept.  One
runner per directory (`flock` on `.runner.lock`); `--thaw` during a run
goes through `control.json`, and thaw checks each node's QEMU pid
against the one recorded at the freeze.  The stop rule is checked by the main
thread each second over the summed tallies (`flake_stats.stop_reason`);
`batch_repeat` sizes each batch to its share of an iteration cap.  The
QEMU command line carries `-device vmcoreinfo` for these dumps: without
it drgn refuses a dump-guest-memory core.

### Bisecting commits: `ltvm bisect`

`ltvm bisect commits` ([ltvm_pkg/bisect.py](ltvm_pkg/bisect.py), the
search in [bisect_search.py](ltvm_pkg/bisect_search.py), hosts in
[bisect_hosts.py](ltvm_pkg/bisect_hosts.py)) finds the first commit a
test fails on, testing `--ways` commits a round instead of one, so an 8
way split takes about 4 rounds over 3,000 commits where halving takes 12.

```bash
ltvm bisect commits --lustre-tree $CO/9 --good v2_17_50 --bad origin/master \
    --suite sanity --only '64d 64e' --judge 64e --fail-rate 0.5 --ways 6 \
    --host local:vms=2,prefix=co110-b \
    --host sookie:ssh=paf@sookie.dilger.ca,port=22163,dir=/var/cache/ltvm/paf/bisect,ltvm=/var/cache/ltvm/paf/bisect/ltvm/ltvm,vms=8
ltvm bisect commits ... --script check.sh      # a script instead of a suite
ltvm bisect status|resume|stop DIR
```

**A round.**  `CommitSearch.next_round` picks the commits
(`split_points`: `--ways` of the untested commits between the last good
and the first bad, cutting them into equal parts; commits still short of
a verdict first).  `Bisect.assign` spreads them over the hosts by `vms=`,
all of one commit's runs on one host so it is built once, and a commit
built before stays where it was built.  A host where no run of its last
round finished on a VM (`lost_hosts`: no verdict in `VERDICTS`, so a
commit that does not mount does not count against it) gets no more
commits until a `resume`, unless that would leave no host.  Per host
(`host_round`, a thread): the commits reach the host's repository (`Git.ensure`), each is
checked out in a worktree (`worktree_for`: the one already holding it,
else the free one holding the nearest commit, so later rounds build
incrementally; `wt-bisect-<id>-<n>` beside the checkout here,
`DIR/<id>/wt-<n>` on a remote host, where `<id>` is the bisect dir's
name and a random part, and a path that exists already is skipped;
`Git.worktree` refuses a path that is not a worktree of the repository,
and `remove_worktree` leaves anything git will not remove), and built
with `ltvm build lustre`, `builds=` at once (default 2), each still
waiting for the host's build slot (memory and make jobs).  Builds are
cheap after the first: the tree is mounted at /lustre in the container
whatever the worktree, so ccache hits across worktrees, and the
configure cache skips configure; a fresh worktree built in 20 s to 80 s
here.  A build reused on resume is checked first (`Git.holds`: HEAD is
the commit and no tracked file changed).  Then the commits that
built get their runs as jobs of one `ltvm suite queue` on the host:
`make_queue` writes its queue.json (one shape per commit, the default
single VM or `--shape SPEC`, with a `lustre_tree` key, which
`Ops.deploy_argvs` deploys instead of the queue's tree) and
`start_queue` runs `ltvm suite queue --resume QDIR` detached, so the
queue's admission, disk floor, memory watcher, fair share with the
host's other queues, crash capture and inputs.json all apply.  The
queue's own `lustre_tree` is a path that does not exist: an ltvm that
does not know shape trees fails its deploys rather than test the wrong
commit.  Jobs carry `max_attempts: 1` (`finish_attempt` honours it: no
retry after a crash, a hang or a dead run, which would mix a second run
into the first's outcome; `prepare_resume` keeps such a job's attempt
once it has a verdict, rather than run it again), `keep_mounted` is off
(each run formats) unless snapshots are on (below), and `--fresh-vm`, or `--fail-rate`, marks them
`fresh`: runs that share a boot are not the independent trials the
confidence assumes.  **Fresh runs start from a memory snapshot** by
default (`Bisect.snapshot_refusal`, `--no-snapshots` turns it off): the
queue gets `snapshots` and `keep_mounted`, so each machine (one per
commit's shape) formats and mounts on its first job, saves itself, and
restores before every later job of that commit, as `--snapshots` does
for any queue.  A fresh job never takes a kept mount, so every run
after the first starts from a restore.  Restores of one snapshot do
not repeat the guest's random numbers: /dev/urandom read after each of
two restores differed on rocky8 and rocky9 guests.  A queue with no
more runs than the host's VMs takes none, since each run then has a
machine of its own and a snapshot only costs its first job about 20 s.
Runs that may share a VM (no `--fresh-vm` or `--fail-rate`, `subtests
--reuse-vm`) take no snapshot.  A shape `snapshot_shape_refusal`
refuses (failover, `--ost-pi`, shmrdma and the rest) or a local host
`mem_snapshot.host_problems` refuses runs as before, with one note in
bisect.log; a remote host that cannot take snapshots turns them off in
its queue on `--resume`, with a note in the queue's log, and a machine
the queue refuses formats as in any queue.  A state from before
`snapshots` resumes without them.  The deploys get no `--configure` (the build had
it; deploy given any `--configure` builds again on every job, which
would also drop a `--script`).  Deploy rebuilds only staging that is
stale or for another kernel; a rebuild there would use the target's
default configure, a known gap with `--configure`.  The queue is recorded in the
state before it starts, with its launch count and time, so a stop in
between never plans it again over itself and a resume waits out the
start grace before starting it again.  The grace runs from when the
launch returned, and a launch that failed (its reply may be lost after
the runner started) is left to the polls rather than closing the round.
A copy is recorded with the queue's end in one save, and checked on
resume (`copied_whole`: state and every collected attempt's directory),
so a damaged copy is fetched again.  `follow_queue` polls every 30 s (`queue_state`: summary.json
written, or the runner's flock held; a lock it cannot test is an
error, not a live runner), resumes a queue whose runner died (3 times),
and rsyncs a remote one back to `rounds/<n>/<host>/`.  When a host
cannot be polled 10 times running, or its queue copied back in 3 tries,
`QueueLost` leaves the round open and the runner exits 1, to be resumed
when the host answers; the round is not judged on what is missing.  A
host that fails before its queue starts (the transfer, a worktree)
charges each of its commits one infra run.  One whose queue runs but
cannot launch VMs charges every run, so with more runs a commit than
`--infra-retries` its commits are `unclear` after that one round.

**Outcomes** (`judge_attempt`, on the `--judge` subtests, default
`--only`'s; a bare number stands for each of its lettered subtests, and
a span, 60-70, for each subtest in it, as ONLY takes them (`matches`);
a span holding a subtest that skips still makes the run a `skip` when
none failed, so name the subtest that matters with `--judge`;
only the job's own suite's results count, `suite_blocks`, and
`--suite sanity.sh` is taken as `sanity`, the name results carry):
`fail` (one has status FAIL in this attempt's results, however the run
then ended: copied whole, and from an attempt that ran, not a launch
that failed; or the guest crashed or hung past the job limit while one
had started and had no status: a row with none, or, since results.yml
gets a row only when a subtest ends, the last `== SUITE test NAME:`
marker of the job's suite in the crashed guest's `crash-dmesg.txt`,
`crashed_in`, when that subtest has not written all its iterations: a
crash after it ended, in cleanup, is infrastructure), `pass` (every one has a result and
passed, `--iterations` times each, and the suite wrote its status),
`skip` (one skipped, or the suite skipped itself), `missing` (the run
ended and one has no result: not at that commit; also a `setup-fail`
whose setup passed with no row for any, as ONLY naming nothing leaves),
and `infra` (create or deploy failed, the run died or was lost with no
failure written, its results were not copied whole (the attempt's
`collected`, which `finish_attempt` now records), a status line cut
short, fewer iterations than asked, no suite status, auster's setup
failed (a `fail` with `--setup-fail-is-bad` only when no judged subtest
has a row and the setup step failed or never wrote one, as a mount
failure before logging leaves), the suite failed with no subtest
failed (it stopped part way), the generated `--script` suite found
its script missing, the build failed on the host, or the host
failed before its queue ran).  A run is one trial whatever
`--iterations`: the iterations share a boot.  A failed build is the
commit's (`build-failed`, skipped like `git bisect skip`) only when this
build's part of its log (read from the offset before it) shows a
configure error, a compiler error at a file and line, or an undefined
symbol, and nothing of the host's (a full disk, out of memory, an I/O
error, permission denied); anything else, make giving up on its own
included, is the host's and is retried (`build_failure`).

**Verdicts** (`verdict`): `bad` on any failure, `good` after `needed`
passing runs, `build-failed`/`skip`/`missing` untestable, `unclear`
after more than `--infra-retries` infra runs (or `Policy.max_runs` runs
without a verdict), else `pending`.  A failure is taken as proof, so
the test must not fail on good commits: the first round runs the good
and bad endpoints as often as any good verdict needs, and stops
(`ends_problem`, exit 3) as soon as the good one fails, the bad one
passes, or either cannot be tested, whatever the other has shown yet.
`--no-check-ends` skips that.  The result (`result`): `found` (exit 0),
`ambiguous` (exit 4: untestable commits between the last good and the
first bad, listed with why), `inconsistent` (exit 4: a commit judged
good above the first bad one, with `--fail-rate` only after it was run
to `final_needed` passes too, so not one regression, or a failure rarer
than `--fail-rate`, or with `--fail-rate 1` a commit that both passed
and failed; no confidence is claimed, and none is printed while such a
conflict stands), `stopped` (exit 3).

**Flaky failures.**  `--fail-rate P` (the chance one run fails on a bad
commit) and `--confidence C` (0.95) set `needed` to
`flake_stats.runs_for(P, C)` and the runs per commit to match;
`--repeats N` alone sets both to N.  Per commit confidence is not
enough: a search judges many commits, and with P = 0.5 one search in
five over 120 commits went wrong in simulation (`test_bisect_search.py`).
Given one regression and a test that never fails on a good commit, the
answer is wrong only when the last good commit is itself bad.  Which
commit ends as the last good one depends on the outcomes, so the bound
is taken over every commit that could (K, all but the bad endpoint):
before the search ends `confirm` runs that commit, and any judged good
above the first bad one, until
K (1 - P)^n <= 1 - C (`final_needed`, computed in logs by
`passes_for` so a tiny 1 - C does not round away).  The first n runs of any one bad
commit all pass with chance (1 - P)^n however the search came to run
it, so this holds over the whole search.  A bound over the commits
judged good, which the first version used, does not: the review found
a case that went wrong 7.7% of the time at C = 0.95.  For 120 commits
at P = 0.5 the last good commit needs 12 passes; the simulation went
wrong 0 times in 200 (10 stops on a bad endpoint that passed all its
runs).  A confirmation whose runs keep telling nothing (more lost,
skipped or missing runs on that commit than `--infra-retries`) stops the
search
(`confirm_stuck`) rather than claiming the boundary.  With `--repeats`
alone the report gives the failure rate p with K (1 - p)^n = 1 - C
(`rate_bound`), unless runs of a commit could share a VM (no
`--fresh-vm`): then they are not independent and no bound is printed.
`ONLY_REPEAT` or `ONLY_MINUTES` in `--env` is refused, so the judge
knows how many iterations to expect.  `flake_stats.py` is the flake farm's (PR #131), copied
unchanged.

**Hosts** (`--host NAME[:KEY=VAL,...]`, default `local`).  A remote host
needs `ssh=`, `dir=` (absolute) and `ltvm=` (a checkout with bisect: the
queue there runs it), and takes `port=`, `vms=` (its queue's
`--max-vms`, default `--max-vms`), `clusters=`, `builds=`, `prefix=`
(VM names, default `ltvmb`), `repo=` (default `DIR/lustre.git`, made
bare) and `seed=URL` (its branches fetched before the first transfer,
with `--no-tags`: an unrelated tag there could clash, and the version
tags come from here).  Commits get
there as a git bundle (`Git._bundle`, made in a scratch bare repository
in the bisect dir that borrows the checkout's objects through
alternates, since a bundle needs refs and the user's refs are not
touched), less what the host's refs already reach; `git push` is not
used.  The bundle also carries the tags LUSTRE-VERSION-GEN describes
each commit by (`git describe --match "[0-9]*"`), so a build there gets
the version it gets here rather than a fallback (the first real run
built 2.17.61 there against 2.17.61_139_gb70f27e here).  git, rsync and
flock are needed on every host (`check_tools`, at the start), and git,
rsync and ssh here when a host is remote (`check_controller`).  ssh,
rsync and git failures, timeouts included, are `HostError`s, so they
take the retry paths.

**State** (`bisect.json` in the bisect dir, `--dir`, default
`./ltvm-suite/bisect-<time>`; `version` 2, and a bisect started under
other judging rules is refused rather than resumed): the commits, the hosts, every build
(`builds[sha]`: host, ok, kind, seconds, log, tree, round), every run's
judged record (`runs`: commit, round, host, job, outcome, why, dest), the rounds (runs per commit, hosts, queues with their start and
end, build seconds) and the worktrees.  Tallies are recomputed from
builds and runs (`Bisect.tallies`), so `resume` neither rebuilds nor
reruns a decided commit: a round not yet judged is taken up where it
stopped (builds recorded in it are kept, a queue started is followed),
and judging a round replaces whatever records that round had, so a stop
in the middle of judging counts nothing twice.  `resume` takes the
runner lock before it reads the state.
`stop` SIGTERMs the runner only, and exits 1 if it still runs a minute
later; the round's queues finish and destroy their VMs, and `--queues`
stops them too (exit 1 naming any it could not reach).  The endpoints:
`--good` must be on the first-parent line of `--bad` (`commit_range`
checks the oldest commit's first parent), and the search runs on that
line.  `--arch` is refused, and a `--shape` whose target is not
`--target` too.  At the end the worktrees are
removed (`--keep-worktrees` keeps them) and `report.json` written:
result, confidence, per commit verdict, tally, build and runs (with each
run's results directory), and per round its wall time, longest build
and longest queue.

### Finding the subtests a failure needs: `ltvm bisect subtests`

`ltvm bisect subtests` ([ltvm_pkg/bisect_deps.py](ltvm_pkg/bisect_deps.py),
the search in [bisect_ddmin.py](ltvm_pkg/bisect_ddmin.py)) finds a
small set of earlier subtests that a subtest fails only after (sanity
857 crashes after 51f and passes on a fresh VM without it).  It is a
mode of `ltvm bisect`, not a command of its own, because everything but
the search is the commit bisect's: hosts, builds in worktrees, one suite
queue per host and round, `judge_attempt`, the policy and its
confidence, the state file, `resume`, `status` and `stop`
(`runner_for` picks the runner by the state's `kind`).

```bash
ltvm bisect subtests --lustre-tree $CO/9 --commit origin/master \
    --suite sanity --subtest 857 --candidates '51a..51f 56a..56c' \
    --fail-rate 0.9 --mem 3072 --host local:vms=2,prefix=co110-d
```

**Cases.**  A case is some of the candidates (`--candidates`, names
and `A..B` ranges of the suite's order, default every subtest before
`--subtest`; `suite_order` reads the order from the commit's own
scripts with `git archive`, and those after the subtest are dropped),
run as `ONLY='<case> <subtest>'`, so in the suite's order, with any
lettered subtests a bare number would also run put in EXCEPT
(`siblings_ran`), and judged on the subtest's own row alone (`exact`:
`185` is not `185a`).  `case_key` names it by a hash of its subtests; the
run records carry it (`case`, from the job's `bisect.case`), and
`Deps.tallies` counts by it.  Each run is on a fresh VM unless
`--reuse-vm`: a VM that ran a case keeps its cache and its debris
(refused with `--fail-rate`, whose bound assumes independent runs).
Every case runs on the one commit, so after a machine's first job each
case starts from a restore of its snapshot (the commit bisect's
snapshots above) rather than a new VM.  The
commit is built once (`build_key` is `sha@host`), in the same worktree
each round.  It runs on one `--host`: a failure one host shows and
another does not would make cases disagree, and nothing checks that
hosts agree.  Refused, as they would change what a case runs or proves:
`--setup-fail-is-bad` (a setup failure comes before any candidate),
`--env` setting ONLY, EXCEPT, START_AT, STOP_AT, ALWAYS_EXCEPT, a
per-test `ONLY_<n>`/`EXCEPT_<n>` or the suite's own `<SUITE>_ONLY`,
`_EXCEPT`, `_START_AT` or `_STOP_AT` (`selection_env`), an empty
`--candidates`, a `--subtest` that is not one of the suite's names, and
`resume --ways`.  A state from before the cases carried the suite's
order is refused rather than resumed (`runner_for`).  The report's
rerun line gives the EXCEPT the cases ran with.

**The search** (`Reducer.plan`, replayed from the tallies on every
call, so resume needs no search state).  Round 1 runs the subtest after
every candidate and alone: if it fails alone, or passes after all of
them (`needed` times), or either cannot be tested, it stops (exit 3),
as soon as either shows it.  With `--fail-rate 1`, a case that both
passed and failed ends the search as inconsistent (exit 4).
Then ddmin: cut the set into n parts in order (`chunks`); a part that
fails becomes the set (n = 2); else a complement that fails (n - 1);
else, while n < the set's size, double n.  All of a step's cases run in
one round.  A case that skipped, was missing or unclear counts as not
failing; when one of the final single removals could not be tested,
that subtest is reported as unresolved rather than needed.  One needed
subtest among N takes about log2 N reduction rounds; k needed ones
more, since parts stop failing and n grows.

**Confirmation** (`Reducer._confirm`).  The set ddmin stops on depends
on the outcomes, so the passes that let it stop are not a fixed sample:
of the many cases tried, one that does fail can pass its runs by
chance, the problem the commit bisect's final confirmation handles.  So
once the set is fixed, each single removal (the set less one subtest)
is run again under a key of its own (`case_key(case, "confirm")`, so
only runs made after the set was chosen count), until every removal has
n passes.  A removal that fails there is a smaller failing set, and
the search goes on from it (the empty set failing ends it: the subtest
fails alone).  Each confirmation may wrongly accept a set, so the j-th
gets the share (1 - C) / (j (j + 1)) of the error (`allowance`), fixed
before any outcome, and needs |set| (1 - P)^n <= that share
(`confirm_needed`); the shares sum to 1 - C, so the search as a whole
names a subtest that is not needed with chance at most 1 - C, however
many confirmations it takes (the review found that giving each one the
whole 1 - C reached 5.2% at C = 0.95).  A removal that cannot get its n
fresh passes (its runs keep telling nothing) leaves its subtest
unresolved: kept in the sequence, listed as not shown to be needed, and
no confidence is claimed (the step shows such a removal as `short`, not
`good`).  With `--fail-rate 1`, a case that both passed and failed in
any phases together ends it as inconsistent, naming the case.  The set's runs are topped up to the
policy's count under a third key (`final`), so they never change a step
already decided, and the report counts its passes and failures from
every phase, with runs that told nothing apart.  A
failure is taken as proof, as in `bisect commits`, so the subtest must
pass alone (round 1 checks it).  With `--reuse-vm`, no failure rate is
claimed to be ruled out.

## Target Configuration

Targets live in [targets/targets.yaml](targets/targets.yaml).
Per-target keys:

| Key | Example | Description |
|---|---|---|
| os_family | rhel | Package manager family |
| os_name / os_version | rocky / 9.7 | Distro + version |
| container_image | rockylinux:9 | Build-container base |
| lustre.mode | server_ldiskfs | Compat gate mode |
| zfs.version | 2.4.4 | ZFS release `--zfs` builds (does not enable it) |
| kernels.default | 5.14-rhel9.9 | Default kernel |
| kernels.available | [5.14-rhel9.9, ...] | Buildable kernels |
| kernels.config | {CONFIG_XEN_PVH: y} | Per-target config overrides (null whites out a shared entry) |
| kernels.arch_config | {aarch64: {CONFIG_NFP: n}} | Overrides for one arch's kernel, on top of kernels.config; moves only that arch's kernel hash |
| variants | {mofed-24: {...}} | Optional add-on variants |

### Local targets

A target that only some hosts or users need lives outside the checkout,
so it is not an uncommitted edit that `git pull` and `ltvm update` stop
on (`target_config.local_target_dirs`).  Two layers, each a directory
holding a `targets.yaml` with a `targets:` mapping and a `<name>/`
directory per target, laid out as in `targets/`:

- the host's: `[targets] local = /etc/ltvm/targets.d` in
  `/etc/ltvm.conf`, for every user;
- the user's: `LTVM_LOCAL_TARGETS`, else `$XDG_CONFIG_HOME/ltvm/targets.d`
  (`~/.config`) when it exists.  It wins a name both define, and an
  empty `LTVM_LOCAL_TARGETS` turns it off.

`_load_registry` merges them in and records each one's directory under
`LOCAL_DIRS_KEY`, which is all `TargetConfig.target_dir` reads, so every
command sees them.  A local entry may only add a target: one that names
a checkout target is ignored with a warning.  The build context is still
`targets/`, so a local target's Dockerfiles COPY from `common/` and the
checkout's target directories (as rocky10-16k's reads rocky10's package
lists), not from their own directory.  Its input hashes do not depend on
where it lives, so moving a target out of the checkout leaves what it
built current.  Artifacts are keyed by name only: a user's override of
a host target builds into the same shared `artifacts/<name>/`, and the
two definitions rebuild over each other, so give an override its own
name unless it replaces the host's for everyone using that tree.  On
macOS the directories must be ones the podman machine mounts (under
`/Users`).

### Package Lists

Shared in `targets/common/`:
`packages-base.txt` (every image),
`packages-server.txt` (every image, client-mode targets included),
`packages-test.txt`, `packages-debug.txt`,
`packages-dev.txt` (build container only).
Per-target `packages-os.txt` adds OS-specific packages.
Non-RHEL targets add `package-map.txt` to translate names.

Format: one package per line, `#` comments, blanks OK.

### /etc/hosts

The Debian and Ubuntu base images have no `/etc/hosts`, or an empty
one, so their `image.Dockerfile` COPYs `targets/common/hosts` over it.
Rocky and openSUSE bases ship a real one, which is kept.  The first ssh
of `vm create`/`vm start`, and a cluster deploy, write the same lines
into a guest whose file is missing or empty (images built before this).

## Adding a New Target OS

1. Add a `targets.yaml` entry (required keys above).
2. Create `targets/<name>/` with `container.Dockerfile`,
   `image.Dockerfile`, `packages-os.txt`.
3. `package-map.txt` if non-RHEL.
4. `ltvm build all <name> --lustre-tree <path>`.

For a new kernel minor on an **existing** OS, just add
the short name to `kernels.available` (which makes nothing
already built stale) -- no Dockerfile
changes needed as long as the Lustre tree has the
`.target` / `.series` / `.config` for it.

### Variants

A target may declare `variants:` in `targets.yaml` --
overlay Dockerfiles (under `targets/<name>/variants/`)
that layer on top of the base container/image, pinned
to a specific kernel.  See rocky9's `mofed-24` for the
canonical example: an overlay container/image pair plus
a kernel pin and `params:` consumed by the Dockerfile.

rocky8's and rocky9's `selinux` variant is image only, one overlay for
both (`targets/common/selinux.image.Dockerfile`): the targeted policy,
setools-console and `SELINUX=enforcing`.  An image whose
`/etc/selinux/config` turns SELinux on is labelled when it is built
(`image_build._selinux_labels`): a `podman run` of the finished image
looks up every path's label in its own policy, as restorecon would,
and a script under the extract's fakeroot sets them (fakeroot keeps
`security.selinux` for mke2fs -d to write) and removes `/.autorelabel`.
A relabel at first boot took 8 minutes on a loaded host, on every VM.
Images without SELinux get an empty map and are built as before.  The
macOS build runs in a container and is not labelled, so it keeps
`/.autorelabel` and its first boot relabels and reboots, with a
drop-in that prints to the console every 20 s so create's ssh wait
sees it still booting.  The overlay adds no
policy module: the stock policy does not let unconfined_r change to
user_r or guest_r, so sanity-selinux test_4 skips, as in Autotest.  An
image-only variant builds Lustre in the base container and shares its
staging (`container_variant_for`), so a cluster that mixes it with base
nodes builds Lustre once.

## Development

### Test suite

`uv run pytest` passes with no failures on two quite different
machines, and keeping both green is the standard:

- a **provisioned host** (`sudo ltvm install` has run): everything runs;
- a **bare checkout** with no `zstd`, `rsync`, `fakeroot`, `mke2fs` and
  no `ltvm` on PATH: the tests that genuinely drive those tools skip,
  naming what is missing, and nothing fails.

Two rules keep that true, and both came from tests that quietly wanted a
configured host:

- A **unit** test must not depend on a host tool.  When the code under
  test sits behind a presence preflight (`image_build._check_mke2fs`,
  `release_package._check_zstd`), neutralize the preflight -- otherwise
  the test fails on the preflight having never reached its subject, and
  what it reports is "fakeroot missing" rather than anything about the
  behaviour it covers.
- An **integration** test that really builds and unpacks assets needs
  the real binaries, since mocking tar and zstd would leave it asserting
  nothing about the tarballs it exists to check.  Those carry
  `@needs_host_tools` (tests/test_package.py) and skip with a reason
  naming the tool and the remedy.

Never let a test shell out to `ltvm` itself for real.  One did, and
passed only because the child failed; on a host where it would have
succeeded the suite was one check away from starting an actual Lustre
build (tests/test_deploy.py::test_legacy_staging_triggers_clear_error).

To assert that something is **absent** -- a hostname, a username, a path
-- substitute a sentinel and look for that, rather than searching for the
machine's real value.  The telemetry leak test did the latter and was
wrong in both directions: it failed on a host named `vm` because "vm" is
inside the key `ltvm_version`, and it would have failed on one named
`ubuntu` or `x86_64` by colliding with a legitimate value, while
narrowing the match enough to dodge that left it blind to a real leak on
the short-named host.  A sentinel collides with nothing, so the whole
payload can be searched and the answer is the same on every machine.
Better still where it fits: assert the output does not *change* when the
identity does (`test_payload_does_not_depend_on_the_machine_name`).

The suite also runs on macOS on Apple Silicon, so a test that assumes a
Linux x86_64 host says so with
[tests/host_marks.py](tests/host_marks.py): the `x86_host` fixture for
the x86_64 default targets, `needs_gnu_sed`, `needs_bash4` and
`needs_bash5` for guest-side shell run on the host (macOS has bash 3.2),
`needs_proc` for /proc.  No test may reach the real `sudo`,
which prompts in a terminal and fails without one: stub
`_vm_privileges`, `sudo_prime` or `sudo_run` where the code under test
elevates.

`tests/conftest.py` holds the autouse isolation that keeps the suite out
of the developer's real state: XDG config and state, `LTVM_TELEMETRY=0`,
and `LTVM_COMPLETION_ROOT`.  Add to it rather than patching per test
whenever a new code path writes outside the repo.

That isolation runs for every one of more than 7000 tests, so keep it cheap.
It replaces functions with plain stubs (`_returns`) rather than
MagicMocks, which cost more to make than most tests take to run, and
takes its scratch directories with `_scratch`, not
`tmp_path_factory.mktemp`: mktemp scans every directory it has made
before to pick a number, and five calls per test made setup quadratic:
most of the suite's time.

`tests/goldens/` pins what a launch, a memory snapshot, a fork and a
failover do to the host: QEMU's argv in order, the QMP commands, signals
and host commands.  [tests/golden_host.py](tests/golden_host.py) is the simulated
Linux or macOS host they run on.  The order of QEMU's devices decides
the guest's PCI addresses, so a changed golden is a behaviour change.
When it is meant, regenerate and review the diff in the same commit:

```bash
LTVM_UPDATE_GOLDENS=1 uv run pytest --no-cov \
	tests/test_launch_goldens.py tests/test_qmp_goldens.py
```

`make test` and `make test-fast` run the suite in parallel
(pytest-xdist, up to eight workers: about 20 s, against a minute
serially), and so does CI.  Each worker collects the whole suite
itself, so a collection hook runs once per worker on every item, the
e2e skip hook included: keep such hooks cheap.  A plain `uv run pytest` stays serial.  Tests
running side by side share the checkout, so a test must not write into
it, not even to restore it afterwards: one that briefly edited a real
file under `targets/` made other tests see another input hash.  Copy
what it needs into `tmp_path` and patch the path (`TARGETS_DIR`,
`ARTIFACTS_DIR`) instead.  Nor may a test hold a host-wide lock or name,
such as a podman image name, without making it unique to its process.
A test that waits on a real clock (a stall limit, a poll interval) gets
the limit patched down or a fake clock, never a sleep of seconds.

### Interactive container shell

```bash
ltvm build shell rocky9
```

### Cross-building Lustre

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release
```

Builds inside the target's build container against the
target's kernel build tree.  Output goes to the Lustre
tree's `.ltvm-staging/<target>/<arch>/<kernel>[/<variant>]/`.

A cross build (`--arch aarch64` on x86_64, or the reverse) keeps two
things between runs, both under `~/.cache/ltvm/`:

- `cross-sysroot/<container tag>-<image id>-<host arch>/`, mounted at
  `/sysroot-<arch>`: the target arch's -devel packages and the
  WhamCloud e2fsprogs.  It is filled once, under a flock, and marked
  `.ltvm-ready`; a rebuilt container gets a new one and the old one is
  removed.  Filling it took most of a cross build's setup; it used to
  happen on every build, inside a container that was then discarded.
- `cross-host-tools/<target>-<arch>-<kernel>-<input hash>-<host arch>/`:
  host programs for a kernel tree built on the other arch.  A release
  kernel published from an arm64 host carries arm64 fixdep, modpost,
  genksyms, sign-file and resolve_btfids, which an x86_64 container
  cannot run, so the first Lustre probe failed.  For a cross build the
  tree is mounted as a throwaway overlay (`:O`), and
  `targets/common/cross-host-tools.sh` rebuilds those programs in it
  (`modules_prepare`, then resolve_btfids), puts the tree's own
  include/config and include/generated back (syncconfig rewrites them
  for the cross compiler), and caches what it built.  The artifact
  itself is never written.

On macOS the kernel tree is a podman volume, not a bind mount, so
neither applies there.

configure gets `--with-o2ib=yes` (the in-kernel ko2iblnd, for
SoftRoCE), which fails outright on a kernel without InfiniBand.  Every
kernel gets IB from the shared overlay (above), so one without it is
either meant to be (its target sets `CONFIG_INFINIBAND` or
`CONFIG_INFINIBAND_ADDR_TRANS` to n, or whites one out with null, in
kernels.config or a shared fragment) or wrong: built before the
overlay, or the overlay missed it.  The kernel build records the first
as `infiniband_opt_out` in meta.json (`kernel_build.infiniband_opt_out`).
`lustre_build.o2ib_configure_flag` reads the build-tree -- rdma_cm's
`rdma_destroy_id` in Module.symvers, else `CONFIG_INFINIBAND` and
`CONFIG_INFINIBAND_ADDR_TRANS` in .config or autoconf.h -- and for a
kernel without IB configures `--with-o2ib=no` with a one-line note when
the opt-out is recorded, and otherwise refuses the build, naming the
cause (no record, predates the overlay, or the `config_overlay_missed`
entry) and the fixes.  A refusal rather than a quiet `=no`, because a
Lustre built without ko2iblnd surfaces much later, as an o2ib or
SoftRoCE LNet setup with no LND.  An o2ib setting in configure_args or
`--configure` skips all of it; it is appended after the default and
wins.  Every Lustre build goes through it: `build lustre`/`all`,
deploy-lustre, cluster deploy and make-install.

`--lnds kfi,efa` (on `build lustre` and `deploy-lustre`; `all` for
both) builds the two hardware LNDs whose code lives outside the kernel,
for compile-checking: `ltvm_pkg/lnd_deps.py`.  `kfi` builds only the
core `kfabric.ko` of HPE's shs-kfabric (pinned `KFABRIC_COMMIT`,
fetched by commit id) in the build container, cached per kernel under
`kernels/<k>/lnds/kfabric-<commit12>/` (or `~/.cache/ltvm/lnds/...`
for a user who does not own the kernel, by ZFS's rules), mounted at
`/kfi` for `--with-kfi=/kfi`; kfabric's own `kfi_cxi_ext.h` satisfies
configure's kfi_cxi probes, so the CXI provider and cxi-ss1 are not
built.  `efa` fetches `efa_verbs.h` from amzn-drivers (pinned
`EFA_COMMIT` and sha256) into `~/.cache/ltvm/lnds/efa-<commit12>/`,
mounted at `/efa` for `--enable-efa=/efa`.  The pins go into the
configure stamp (`configure_stamp_hash`'s `lnd_id`; a build without
`--lnds` hashes as before), and `kfabric.ko` is installed into the
staging under `extra/kfabric/` so kkfilnd can load.  Opt-in, not
default: neither LND can run in a VM.  kfilnd accepts only the CXI
provider (it takes the NIC from a `struct kcxi_addr` and opens the CXI
fabric and domain ops), which needs cxi-ss1 and a Cassini NIC or HPE's
netsim, which is not public; efalnd needs an EFA device, and nothing
emulates one.  Cross-arch builds refuse `kfi`.

The container runs under `podman run --timeout`, as the ZFS and
MOFED-kmod builds do ([ltvm_pkg/build_timeout.py](ltvm_pkg/build_timeout.py)):
3600s for Lustre, 1800s for the other two.  `LTVM_BUILD_TIMEOUT`,
then `[build] timeout` in `/etc/ltvm.conf`, override all three, and
`0` drops the flag.  podman reports a stop only as rc=255, so a build
that failed after running for the limit names it and both settings
instead of dumping config.log.  It was 600s for Lustre, which a first
build overran on a macOS podman machine shared by several builds.

**Host build budget** ([ltvm_pkg/build_budget.py](ltvm_pkg/build_budget.py)):
every Lustre, ZFS, MOFED and kernel build container takes a slot before it
starts, shared by every ltvm process and every user on the host.  A
build used to size itself from the whole host (one job per CPU, capped
by MemAvailable at 512 MB a job), so fifty builds started together each
took the same large -j and nothing bounded their memory; one -j128
build hung Sookie for six hours.  A slot is a JSON file in `[build]
slots` (default `/var/tmp/ltvm-build-slots`, created 1777;
`LTVM_BUILD_SLOTS` moves it, and `tests/conftest.py` points it at
scratch), flocked by its holder for the life of the build, so a dead
holder frees it: a file whose lock can be taken is skipped and removed.
Admission runs under `.admit` in the same directory.  A directory this
user cannot use falls back, with a warning, to a per-user one in the
cache dir.  A build registers as waiting, waits `SETTLE_SECONDS` so
builds started together see each other, then asks `plan` for jobs: its
fair share of `[build] max_jobs` (default the usable CPUs, or in a slot
`build release` pins, all its slots' CPUs together, which it passes in
`LTVM_BUILD_RUN_CPUS`) among the builds running and waiting, at least
`min_jobs` (4), at most `max_jobs_per_build` (default `max_jobs` when
that is set, else the usable CPUs) and the jobs free; and memory, where
MemAvailable less `reserve` (10% of MemTotal, 1 to 4 GiB; MiB, NM, NG or
N%) less the charges of the running builds must hold `base +
jobs * job_mb` (`job_mb` 512; base 1 GiB, 6 GiB for a kernel, whose
pahole alone passed 5 GiB).  Running builds count at their whole charge although part of it is already out
of MemAvailable, which errs towards fewer builds, never more.  A build
alone always runs, at -j1 at worst; otherwise one that cannot get
`min_jobs` waits in line, printing who holds what every ten minutes.
What the first in line wants is left for it.  `--jobs`
and `LTVM_KERNEL_JOBS` are granted as given and wait until they fit.
`container_command` puts JOBS and OMP_NUM_THREADS (coreutils nproc
follows it, which keeps Lustre configure's `TEST_JOBS` probes inside
the grant), `--memory`/`--memory-swap` at the charge (`[build]
memory_limit = off` drops them; so does a podman without the memory
cgroup controller), and an `--entrypoint` that runs the build under a
bash that turns a failure after an OOM kill in its own cgroup into exit
137: the kernel usually kills one cc1 and make then exits 2.
`Slot.run` runs a 137 once more at half the jobs and, under a limit, at
up to twice that limit, as far as MemAvailable (on macOS the podman
machine's memory) less the reserve and the other builds' charges has it.
Not covered: a holder killed with SIGKILL frees its slot while its
container runs on, and a local user can hold `.admit` or plant slots to
stall others' builds.

Uncompiled installs -- test scripts, cfg files, man pages,
headers -- are also kept in step without a rebuild: the build
records which source each verbatim-installed staged file came
from (`.ltvm-staging-sources.json`, matched by identical
content), and every `deploy-lustre` compares the pairs by
content and copies across what changed, `--userspace-only`
included (`ltvm_pkg/staging_sources.py`).  Sources come from
`git ls-files --cached --others --exclude-standard` in a git
tree, so gitignored build output (files generated from `.in`)
is never a source; ELF, `!<arch>` archives, `.a`/`.la`/`.pc`
and anything under `.libs/` are left out either way.  A staging
from before the manifest still gets `lustre/tests/` checked by
path.  Refresh writes its temp files in a
`.ltvm-refresh-*` dir beside the staging tree, never inside the
one deploy streams.  Mtimes are not trusted for this: an
mtime-preserving copy slips past the `find -newer` fast path.
`--userspace-only`'s warning about sources it cannot ship
counts only files git tracks.

Each staging dir has a flock beside it (`.<kernel>[__<variant>].lock`,
`lustre_build.staging_lock`): `build lustre` and a refresh that copies
take it exclusive, and streaming into VMs (`deploy-lustre`, `cluster
deploy`) takes it shared, so deploys of one tree stream side by side but
never while another rewrites the staging.  A deploy looks for stale
staged sources (`staging_sources.stale_sources`) under the shared lock
and takes it exclusive only if it finds some: otherwise each deploy that
starts while others stream waited for all of them to finish.  A deploy holds no lock while its
child `build lustre` runs -- that child's exclusive request would wait
on it forever.

What a deploy holds instead is its build turn (`lustre_build.build_turn`,
`.<kernel>[__<variant>].build.lock`), across the freshness check
(`cli.deploy.staging_is_fresh`) and the build.  Deploys that start
together then build a stale staging once: the rest wait and find it
fresh.  Before, a suite queue's fourteen deploys each found it stale
and built in turn.  `cluster deploy` makes the same check per build
group and skips a fresh staging; it used to build every time, and
without ZFS, which on a tree a ZFS queue shared reconfigured away the
ZFS build, so every ZFS deploy after it rebuilt.  A deploy without
ZFS takes a staging built with it (it has ldiskfs too).

What `ltvm target fetch` replaces has a lock of its own,
`artifacts/.use-<target>-<arch>.lock` ([ltvm_pkg/artifact_lock.py](ltvm_pkg/artifact_lock.py),
which also gives the order of all these locks).  Fetch downloads and
unpacks everything and loads the container first, then holds it
exclusive while it tags the container, renames aside what `--replace`
replaces and installs the files, so until then the old release is whole.
What it renamed aside it deletes after the lock; the next fetch removes
what an interrupted delete left.  (An
archive saved by name moves the tag as it loads, so that one loads under
the lock, with a time limit.)  Whatever reads or builds into
`artifacts/<target>/<arch>` holds it shared: the kernel, ZFS, MOFED,
kfabric, Lustre, image and container builds (`build all` from its first
step to its last, `build release` per target and kernel), `make
install`, the timewarp module build, publish until it has packed,
export, a deploy that streams a bundled Lustre or a ZFS, and `create`
from choosing the kernel until the VM's record names it.  A new command that does either
must take it (`using`, or `@uses_artifacts`).  Shared holders do not
hold each other off, so it is no protection between two builds, nor
between a build and `ltvm clean`.  A fetch can wait an hour for a
kernel build; it names the holder and says so again every five minutes.

Copying a staging tree into a VM only adds and replaces.  Beyond the
modules and the wildcard-installed test files, each deploy records what
it installed in the guest's `/var/lib/ltvm/deployed-files`
(`deploy.DEPLOYED_FILES`), and the next removes what that record names
and the new staging lacks, never a file a package owns.  A VM with no
record yet has nothing removed by it.

`deploy-lustre` without `--lustre-tree` deploys the bundled Lustre from
`ltvm fetch` (`kernels/<kver>/lustre-artifacts[/<variant>]/`, marked by
`.ltvm-snapshot.json`) for the kernel the VM boots, straight from the
artifacts dir, with nothing written there but the lock file below: on a
shared host or in a Patch Watcher run that dir is read-only, and a
deploy there goes on without the lock.  It used to look under
the target's default kernel whatever the VM booted, and to mirror the
snapshot into a staging dir beneath itself, which failed with EROFS.
With no bundle for the VM's kernel it falls back to the current
directory, and if that is no Lustre tree, the error names the kernels
that do have one.

Incremental by default: repeating the command rebuilds
only what changed.  `make distclean` runs for `--force`,
or when `.ltvm-last-build` -- a claim stamp naming the
`<target> <arch> <variant> <kver>` the tree's shared
autoconf state (config.h, config.cache, `.deps`, staged
ldiskfs sources) currently belongs to -- names anything
other than the build about to run.  So switching targets
in one source tree distcleans on each switch, and staying
on one target never does.  autogen + configure re-run on
a narrower condition still (`_needs_reconfigure`).

When configure does run, it goes through the configure cache
(`configure_cache_block` in lustre_build.py): each configure's
`config.status` is kept in `/ccache/ltvm-configure/`, keyed on
the configure script with its version masked, the flags, the
kernel (`.config`, `Module.symvers`, release), the container
image and libtool, and a later configure with the same key
replays it through `./config.status` -- about 1s instead of
20-60s.  That is what a fresh tree pays on its first build,
and Patch Watcher clones one per run.  The replay puts the new
version back (the string, and the four numbers
`config/lustre-version.m4` derives) and checks config.h; an
entry whose numbers do not match its own version's derivation
is not replayed.  Cross and ZFS builds configure for real;
`LTVM_CONFIGURE_CACHE=0` turns it off.

The Lustre version is decided on the host
(`ltvm_pkg/lustre_version.py`): `git describe` fails in the
container for a git worktree (its gitdir is not mounted) and
for a rootful build (safe.directory), and LUSTRE-VERSION-GEN
then falls back to DEFAULT_VERSION, which skips every
version-gated test.  The host writes LUSTRE-VERSION-FILE,
which LUSTRE-VERSION-GEN reads when its own describe fails.
autoconf cannot see a version change (it arrives through
`m4_esyscmd`), so an autogen run whose `configure` carries
another version removes it and `autom4te.cache` first.  A
version nothing can determine (no tags, no version file) is a
WARNING at the start and the end of the build.

A checkout that lacks the newest tag describes itself from an older
one: without `2.17.90`, the tree that tag sits on builds as 2.17.61,
and subtests gated on 2.17.90 skip (replay-single 0e, 33c, 93c).
The commit each release tag sits on also sets DEFAULT_VERSION in
LUSTRE-VERSION-GEN, so a described release older than the tree's own
DEFAULT_VERSION means the tag is missing (`stale_tags_warning`): the
build warns, and so do `deploy-lustre` and `cluster deploy` when they
skip the build (`version_warning`), naming `git fetch --tags`.  Those
deploys also warn when the last build's release (config.h) differs
from what git describes now: tags fetched after a build change no
source, so the staging looks current and keeps the old version until
`ltvm build lustre` runs.  It runs git locally and never fetches.

A build that skips configure would keep the last configure's
version, so after a commit the tools report the old one.
`refresh_configured_version` puts HEAD's in place without a
reconfigure: it rewrites the version and `LUSTRE_FIX` in config.h
and config.status (an LU-21490 tree's `lustre_build_version.h`)
with their mtimes kept, since every object depends on config.h.
It then touches only the sources that show the version at run time
(`VISIBLE_PREFIXES`): obdclass's `obd_sysfs.c` and `class_obd.c`
(`lctl get_param version`, the version ioctl) and the userspace
tools under `lib/`, `lustre/utils/` and `lnet/utils/` (`lctl
--version`, `lfs --version`, mkfs.lustre, mount.lustre), so a
one-commit build costs a few seconds more, not a rebuild.  Every
other compiled-in use stays stale until the next real configure:
each module's MODULE_VERSION (what `modinfo` shows; obdclass's is
current), the `ocd_version` sent in connect data, and the generated
Makefiles, spec and .pc files.  It reconfigures instead when
MAJOR.MINOR.PATCH changed, or when FIX moved from or to 0 or across
an `OBD_OCD_VERSION(M, m, p, F)` the tree compares against, since a
conditional could then flip.  A `_dirty` change alone is left be.

### Compile check across targets (CI build stage)

```bash
ltvm build check --lustre-tree ~/lustre-release \
    --targets rocky9,rocky10:6.12-rhel10.2,ubuntu2404 [--json]
```

Compiles one Lustre tree against each target's kernel build tree, in
that target's build container, and reports pass or fail per target:
the time taken, the first errors from its log, and the log's path.
The exit status is 0 only when every target passed.  It produces no
image, no package and no staging: nothing a later deploy, image build
or publish reads is written.

Each target is a child `ltvm build lustre <t> --kernel <k>
--compile-only --force` on its own copy of the tree, so there is one
build path.  The child is the `ltvm` beside the running code, not
REPO_ROOT's, which LTVM_ROOT can point at another checkout.  `--compile-only` (also usable on its own) runs configure
and make and stops: no `make install`, no /staging mount, no staging
lock, meta or manifest.  The tree's own stamps are still written, so
a later full build of the same tree skips straight to the install.
The script writes a token of this build to `.ltvm-compiled` after
make succeeds, and the macOS cleanup-EOF recovery takes that token as
proof of success, not the presence of new .ko files (make leaves
those as it goes, so a make that failed half way has some).  A
compile that configure says builds modules and that leaves none
fails.  The children run under
`release_build.Runner` (each in its own session, stopped on Ctrl-C or
SIGTERM, and after 60 minutes without output), and `run_parallel`
schedules them; the container's own `--timeout` still bounds each
build.

The copy (`build_check.copy_tree`) takes what `git ls-files --cached
--others --exclude-standard` lists, so uncommitted edits come along
and the source tree's build output and `.ltvm-*` state do not.  The
copy has no `.git`, so the version git describes in the source is
written to its LUSTRE-VERSION-FILE.  A non-git tree is copied whole
less `.ltvm-*`, and `--force` distcleans it.  Copies go in
`<work-dir>/trees/<run>-<target>-<kernel>-<arch>` and are removed when
their build ends (`--keep-trees` keeps them); their shared parent
holds the `.ltvm-ccache` every run reuses, and with it the configure
cache, so a second run is much faster than the first (here a rocky9
server build went from 3m20s to under a minute).  `--work-dir`
defaults to `<artifacts>/.build-check/<user>`, and may not be inside
the Lustre tree, which every target copies.  Logs and `summary.json`
go in `<work-dir>/logs/<run>/` unless `--log-dir`; a reused
`--log-dir` has each target's log started afresh, and two runs at
once may not share one (a lock refuses the second).  `--prepare`'s
output goes in `<name>.prepare.log`, apart from the build's log, whose
errors are the result.  The run id is the time, the pid and a random
suffix, since runs in different containers can share a pid, and a
run holds `trees/<run>.lock` for its life.  Each run prunes tree
copies (and their `.files` lists) of runs that have ended, are older
than 12 hours and were not `--keep-trees`, and, of the logs in the
default location, those of such runs beyond the newest 20.

Before anything builds, each target is resolved: an unknown target or
kernel fails the whole command at once.  A target whose container is
not in podman (or saved in artifacts, which is loaded) or whose kernel
has no `build-tree/Module.symvers` is reported `not-ready` with the
commands that would build them (with `--arch`, and `--force` for a
build tree left without Module.symvers, which `build kernel` would
otherwise take as current), and is not built.  `--prepare` runs those
commands (`build container`, `build kernel`; never `build image` or
`all`) before any Lustre build starts, one at a time, since a kernel
build takes every CPU; the kernel build is given the source tree,
which it only reads for its patch series.  A kernel given as
TARGET:KERNEL that is neither built nor declared in targets.yaml is an error, except for an upstream
target, which takes any kernel.org version.  For a short kernel name
whose newest build is incomplete (an interrupted kernel build), the
newest complete build of that name is used.  Specs that resolve to
the same target, kernel and arch (`rocky9` and `rocky9:<its
default>`) build once, checked again after `--prepare`.

How many build at once (`build_check.plan_slots`): one per 4 CPUs,
at most the number of targets, or `--jobs`, and one at a time where
there is no MemAvailable (macOS, whose podman machine's memory this
cannot see, as `build release` does); the CPUs are shared out
as make -j, no more than the host build budget's `max_jobs_per_build`
(`--make-jobs` overrides both), and each build also waits for a slot
in that budget.  Fewer run when MemAvailable
(or the headroom under a cgroup v2 memory limit on this process's
cgroup or a parent, if lower) cannot hold each at 1 GiB plus 256 MiB
per make job (measured: three builds at -j7 took about 4.5 GiB
together).  It refuses to start when the work dir's filesystem has
less than 2 GiB per build at once, or per target with `--keep-trees`
(a built server tree is about 1.3 GiB).  `build check` is one of the
artifact writers (`_ARTIFACT_WRITERS` in `ltvm`), so on a
group-shared artifacts tree its work dir stays group-writable.

Errors (`build_check.extract_errors`) are compiler `file:line: error:`
lines with the container's `/lustre/` taken off, linker undefined or
multiple definitions, modpost errors, `configure: error:` lines, and
the compiler's location-less errors (`cc1: error:` for a bad option),
the compatibility gate's `[refuse]`/`[error]`; make's `*** Error`
line only when there is nothing better.  The config.log tail ltvm
quotes after a failed configure, and anything in a conftest, are
skipped: those are probes meant to fail.  ltvm's own final `error:`
line becomes the result's message.

Server or client: per targets.yaml's `lustre.mode` unless
`--enable-server` or `--disable-server`, and `build lustre`'s
compatibility gate checks the mode actually built (a client build
against the ChangeLog's client kernels).  Warnings are errors by
Lustre's own default, as in its CI (`-Wall -Werror` from
LTC_CONFIG_ERROR, on x86_64 and i686 targets only; an aarch64 build
has none until LU-16518 lands).  There is deliberately no switch to
turn that off: Lustre's `--disable-strict-errors` adds
`-Wno-error=incompatible-function-pointer-types`, which only clang
knows, so with any GCC (8 through 14 tried) configure's mpitests probe
fails ("mpitests requested, but cannot be built").  `--configure`
adds flags after the target's own `configure_args`; server flags in
it are refused, since the gate and the report would not see them.  Not covered: `--zfs`,
`--lnds`, variants, and RPM or deb packaging.

### Building on macOS: volumes, not virtiofs

On macOS podman runs in a Linux VM and every bind mount crosses
virtiofs, which a kernel-module build is the worst case for: each
compile stats thousands of kernel headers.  A rocky9 Lustre build took
332 s there against 137 s in a Linux VM, and doubling the machine's
CPUs gained nothing.  So `build lustre` mounts two of its inputs from
podman volumes on the machine's own disk
([ltvm_pkg/build_volumes.py](ltvm_pkg/build_volumes.py)), which brings it
to 160 s:

- **The kernel build-tree**, copied in once per kernel artifact with
  `tar | podman volume import` (92 s for 1.8 GB, against 254 s for a cp
  across virtiofs).  The name hashes the artifact's path, meta.json,
  kernel.release, .config, Module.symvers (its size and mtime) and
  whether vmlinux is linked in, so a changed kernel never reads an old
  copy.  A marker written after the copy is what makes a volume
  usable, so an interrupted copy is redone, not used.
- **ccache**, as `ltvm-build-ccache-<tag>` -- deliberately not the
  `ltvm-ccache-*` name of the volumes 0e4c1c9 moved away from, whose
  root podman machine 5.x made unwritable.  Every build checks the
  volume is writable and falls back to the host directory if not, and
  passes `CCACHE_MAXSIZE=5G` (ccache's own default, made explicit) only
  with the volume.

The volumes follow the artifacts they copy, so nothing outlives what it
was made from.  Each is labelled `ltvm.kind` and, for a kernel,
`ltvm.build-tree` -- the path it was copied from -- and every decision
reads the label, never the name: a kernel volume is dead once that path
is gone or now maps to another volume, which any ltvm checkout on the
Mac judges the same way (matching names against one checkout's
artifacts would let `clean --apply` in one delete another's).  Making a
volume removes the older ones from the same build-tree; `ltvm clean
[--apply]` removes the dead ones, within the target named if one is,
and those of the kernels it deletes in the same run; `ltvm target
clean` removes those of the arch dir it wipes; `ltvm doctor` shows what
they hold and counts dead ones as an issue.  None of them uses
`podman volume rm -f`, which removes the containers using a volume too:
a volume in use is kept, and said so.  The scans run on any Mac, even
with the volumes turned off, and report "not checked" rather than
"none" when podman cannot be asked -- doctor in particular never starts
a stopped podman machine to look.

Any failure falls back to the bind mount it replaces, with a warning.
The Lustre tree stays a bind mount: it is edited on macOS and deploy
reads staging from it.  Moving it too would take the build to 139 s,
at the price of keeping a copy in sync with the user's edits.

`LTVM_MACOS_BUILD_VOLUMES=0` turns the volumes off.
`tests/conftest.py` tells build_volumes it is not on a Mac for the whole
suite -- otherwise a test that mocks only the build's own `podman run`,
or runs clean or doctor, would create and list real volumes on a Mac.  `LTVM_PODMAN_AUTOSTOP=0` keeps the podman machine up for
good; otherwise the first build after an idle stop pays ~12 s to start it.

`ltvm install` gives the machine `build_budget.KERNEL_BUILD_MB` (8192
MiB: what a kernel build is charged at -j4), or half of the Mac's memory
if that is less (`host_setup.podman_machine_target_mib`).  It raises a
smaller machine in place with `podman machine set --memory`, stopping and
starting a running one, but only under the exclusive usage lock and with
no container of the user's own running; otherwise it prints the commands.
`ltvm doctor` reports a machine install would enlarge, and only notes one
that is as large as a small Mac allows.  `build_budget.check_kernel_machine`
runs before a kernel build, and before `build all` and `build release`
start: under `PAHOLE_MB` (6144) the build is refused, unless `[build]
memory_limit = off`, and between that and 8192 it warns.

The stop is not immediate: a successful build starts a detached waiter,
`python -m ltvm_pkg.podman_idle` (`host_setup.schedule_idle_stop`),
which stops the machine once no ltvm has used podman for
`LTVM_PODMAN_IDLE_STOP` seconds (1800; `0` is the old stop-at-once).
Every hold of the usage lock touches `ltvm-podman-<uid>.last-use`
beside it, at the hold and again at exit, and the waiter stops only
under the exclusive lock with that file still old enough; one waiter
serves every build (`.idle.lock`), its log is `.idle.log`.  Stopping at
each build's end restarted the machine 25-35 times a day here.

Each of those starts could fail: `podman machine start` that times out
waiting for the guest's sshd kills gvproxy and leaves vfkit running, so
the machine lists as running and refuses every connection (22 hours of
"Cannot connect to Podman", 2026-11-07).  The preflight therefore asks
a running machine `podman info`, three times 10 s apart in case
another start is still finishing (at once when gvproxy's pid file names
a dead process), and stops and restarts it when it never answers.  The
first start after a stop fails about half the time -- podman's ssh
check through gvproxy beats the guest's sshd and gets "handshake
failed: EOF" -- so a failed start is stopped and tried again, up to
`PODMAN_START_TRIES` (4) with a growing pause, and a final failure
leaves the machine stopped rather than half up.  Repairs and starts
run under `ltvm-podman-<uid>.repair.lock`, and whoever gets it next
looks again before acting, so two sessions never restart the machine
at once; each retry and give-up (with gvproxy.log's tail) goes to
`ltvm-podman-<uid>.repair.log`.  A machine that answers is never
restarted, so nothing kills a running build's container.  Zincati is
off in the machine: the boots are ltvm's own starts.

Those boots are also what made the starts fail every time
(2026-11-13).  Fedora CoreOS's `coreos-ignition-write-issues.service`
searches the journal for the first boot's Ignition run, and pam_nologin
refuses `core` -- the user podman's start check logs in as -- until it
ends.  journald's default cap (10% of the 100 GB disk, up to 4 GB) let
the journal reach 3.7 GB over 1183 boots, the search took ~25 s, and
podman gave up at ~25 s.  So after every start `_tune_machine_boot`
masks the unit (it writes only /etc/issue banners), caps the journal at
`PODMAN_JOURNAL_MAX` with a journald.conf.d drop-in, and the first time
prunes it and runs fstrim, which hands the blocks back to the host's
sparse disk file.  A machine already that slow cannot be reached once
podman gives up -- it kills gvproxy -- so the last start try
(`_start_rescuing`) logs in as root, which pam_nologin lets in, while
podman is still waiting, and masks the unit then.

Parallel builds share the machine through a flock,
`$TMPDIR/ltvm-podman-<uid>.lock` (`host_setup.hold_podman_usage`):
every ltvm process takes it shared before its first podman command --
the preflight that finds or starts the machine included -- and keeps it
until it exits.  The auto-stop converts its own hold to exclusive
without waiting and keeps it through `podman machine stop`
(`podman_idle_lock`), so it stops nothing another ltvm is using, and a
build starting meanwhile waits and then starts the machine again.  A
hold taken only after the preflight let one build's stop land between
another's check and its first podman command ("server probably quit:
unexpected EOF", "Cannot connect to Podman").  A bare `podman` command
outside ltvm holds nothing; the `podman ps` guard sees it only while a
non-ltvm container runs.

## Release Manifest Schema

Each published release carries `"schema": "ltvm-release/<N>"`
in its `manifest-*.json`.  Fetch refuses any version it
doesn't explicitly recognize -- no forward/backward-compat
muddling.

Source of truth: `SCHEMA_VERSION` in
[ltvm_pkg/release_package.py](ltvm_pkg/release_package.py).
Writer and fetch-side check both read it, so they can't
drift.

**Bump when** an older ltvm couldn't consume the new
release: asset renames, content/compression changes,
manifest shape changes, per-variant scoping changes,
extraction-path changes, module-injection changes.

**Don't bump for** additive changes an old fetcher can
safely ignore (optional manifest fields, new target OSes,
new variants under existing scheme).

**Procedure:** edit `SCHEMA_VERSION`, add a one-line entry
to the bump-history comment above it, republish every
release that should stay fetchable.  Old clients get a
clear "upgrade ltvm" error and (interactive) an update
prompt via [ltvm_pkg/update_check.py](ltvm_pkg/update_check.py).

The manifest's top-level `ltvm_version` and `ltvm_commit`
are real fields; `producer` stays debugging only.  A
release's notes carry `ltvm-<field>:` lines (target, arch,
declared kernel, variant, schema, version, commit) that
fetch, promote, pruning and `build release` decide by.
Release tags carry a key of the publishing checkout's
inputs, the schema version and `BUILD_GENERATION`
(`rel-...-<key>`); a schema bump moves every key.  Replace
`BUILD_GENERATION` (release_package.py) with a new
`"YYYY-MM-DD-<reason>"` value with any change to ltvm's build
Python that changes what kernels or images contain without
moving an input hash: they record it, and another value reads
as stale.  Never increment it: independent bumps must conflict.  A branch publishes
drafts; `ltvm target promote` on the default branch makes
them public.  The tag scheme, the notes, the choice between
releases and pruning live in
[ltvm_pkg/release_tags.py](ltvm_pkg/release_tags.py), and
docs/RELEASING.md describes them.

## Landing changes

New features go to master through a pull request on
`lustre-tools/lustre-test-vms`: a branch, a PR whose description says
what it adds and how it was tested, and CI passing before it merges.
A feature is anything that adds a command, option, role or behaviour,
or changes what an existing one does.  Bug fixes, test fixes and
documentation corrections may be pushed straight to master.  A change
that makes an existing command give the result it claims (a run that
reports success for tests that never ran, a plan that drops the tests
it was asked for, admission that overcommits the disk) is a bug fix,
even when the fix needs a new option.  When in doubt, open a PR.

## Code Review Guidance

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

## Issue Tracking

Two trackers, by scope:

- **`bd` (beads)** -- local, session-scoped work (bugs
  mid-task, short-lived TODOs).  Fast, doesn't clutter
  the public tracker.  State syncs via JSONL committed
  to git.  Exports to `.beads/issues.jsonl`.
- **GitHub Issues** on `lustre-tools/lustre-test-vms` --
  longer-term work, feature requests, external-visible.

Rule of thumb: under a week → bead.  Month-plus → GH
issue.  Migrate beads to GH issues when they age out.

```bash
bd ready / bd show <id> / bd update <id> --claim / bd close <id>
gh issue list / view <n> / create --title ... --body ...
```

## See Also

- [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) --
  first-time setup walkthrough.
- [docs/IPV6.md](docs/IPV6.md) -- a cluster's NIDs on IPv6,
  with `cluster deploy --ip-family`, and the suite queue's `ipv6`
  shape for Autotest's review-dne-ipv6.
- [docs/RELEASING.md](docs/RELEASING.md) -- rebuilding the
  pre-built QEMU tarballs.
- [docs/UPSTREAMING.md](docs/UPSTREAMING.md) -- which of
  ltvm's QEMU patches could go upstream, and in what order.
- [docs/NESTED_VIRTUALIZATION.md](docs/NESTED_VIRTUALIZATION.md)
  -- running ltvm under a nested hypervisor.
- [docs/SOFTROCE_SETUP.md](docs/SOFTROCE_SETUP.md) -- LNet
  o2iblnd over SoftRoCE.
- [docs/VM_EXIT_OVERHEAD.md](docs/VM_EXIT_OVERHEAD.md) -- what a
  guest costs the host in KVM exits and polling, and what changes it.
- [docs/CLUSTER_SNAPSHOTS.md](docs/CLUSTER_SNAPSHOTS.md): memory
  snapshots of VMs and clusters.
- [docs/FLAKE_FARM.md](docs/FLAKE_FARM.md): `ltvm suite flake`.
- [docs/SHMRDMA.md](docs/SHMRDMA.md): RDMA between guests over
  shared memory.
- [docs/REAL_NIDS.md](docs/REAL_NIDS.md): `--real-nids`, testing the
  LND on a single VM.
- [docs/TIMEWARP.md](docs/TIMEWARP.md): skipping guest idle time.
- [docs/VM_OWNERSHIP.md](docs/VM_OWNERSHIP.md) -- the
  advisory `owner_id` a VM records, and who sets it.
