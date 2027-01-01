# Building Lustre

Read this before changing `lustre_build.py`, `lustre_version.py`,
`lustre_tree.py`, `staging_sources.py`, `cross_compile.py`,
`lnd_deps.py`, `build_budget.py`, `build_timeout.py` or
`module_build.py`, or anything that starts a build container.  Streaming the result into a VM is in
[deploy.md](deploy.md), `ltvm build check` in
[build-check.md](build-check.md), and what differs on a Mac in
[macos-podman.md](macos-podman.md).

## `ltvm build lustre`

```bash
ltvm build lustre rocky9 --lustre-tree ~/lustre-release
```

Builds inside the target's build container against the
target's kernel build tree.  Output goes to the Lustre
tree's `.ltvm-staging/<target>/<arch>/<kernel>[/<variant>]/`.

`build all`, `target build`, `make-install` and `make-reinstall` build
Lustre with the same two functions in `cli/build.py`: `_gate_lustre`,
before anything is built, and `_build_lustre_as_asked`.  Their options
are the `lustre` and `zfs` parsers in `cli/shared_args.py`.  A new
option goes there.  `tests/test_lustre_build_options.py` lists the few
options that only some of them have, with the reason.

## Cross builds

A cross build (`--arch aarch64` on x86_64, or the reverse) keeps two
things between runs, both under `~/.cache/ltvm/`:

- `cross-sysroot/<container tag>-<image id>-<host arch>/`, mounted at
  `/sysroot-<arch>`: the target arch's -devel packages and the
  WhamCloud e2fsprogs.  It is filled once, under a flock, and marked
  `.ltvm-ready`; a rebuilt container gets a new one and the old one is
  removed.  Filling it took most of a cross build's setup; it used to
  happen on every build, inside a container that was then discarded.
  An image for the other arch has one too, `...-tools`, with fewer
  packages (`image_build._prebuild_tools_native`): with Lustre's own
  e2fsprogs in reach, the image's would be configured otherwise.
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

## o2ib

configure gets `--with-o2ib=yes` (the in-kernel ko2iblnd, for SoftRoCE),
which fails outright on a kernel without InfiniBand.  Every kernel gets
IB from the shared overlay ([kernel-builds.md](kernel-builds.md)), so
one without it is either meant to be (its target sets
`CONFIG_INFINIBAND` or `CONFIG_INFINIBAND_ADDR_TRANS` to n, or whites
one out with null, in kernels.config or a shared fragment) or wrong:
built before the overlay, or the overlay missed it.  The kernel build
records the first as `infiniband_opt_out` in meta.json
(`kernel_build.infiniband_opt_out`). `lustre_build.o2ib_configure_flag`
reads the build-tree -- rdma_cm's `rdma_destroy_id` in Module.symvers,
else `CONFIG_INFINIBAND` and `CONFIG_INFINIBAND_ADDR_TRANS` in .config
or autoconf.h -- and for a kernel without IB configures `--with-o2ib=no`
with a one-line note when the opt-out is recorded, and otherwise refuses
the build, naming the cause (no record, predates the overlay, or the
`config_overlay_missed` entry) and the fixes.  A refusal rather than a
quiet `=no`, because a Lustre built without ko2iblnd surfaces much
later, as an o2ib or SoftRoCE LNet setup with no LND.  An o2ib setting
in configure_args or `--configure` skips all of it; it is appended after
the default and wins.  Every Lustre build goes through it: `build
lustre`/`all`, deploy-lustre, cluster deploy and make-install.

## The hardware LNDs: `--lnds`

`--lnds kfi,efa` (on every command that builds Lustre, except
`cluster deploy`; `all` for both) builds the two hardware LNDs whose code lives outside the kernel,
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

## Time limit

The container runs under `podman run --timeout`, as the ZFS and
MOFED-kmod builds do ([ltvm_pkg/build_timeout.py](../../ltvm_pkg/build_timeout.py)):
3600s for Lustre, 1800s for the other two.  The small modules that other
commands build on their way have one too, or a wedged build would keep its
slot: 1800s for kfabric and shmrdma.ko, 180s for ltvm_timewarp.ko.
`LTVM_BUILD_TIMEOUT`, then `[build] timeout` in `/etc/ltvm.conf`,
override all of them, and `0` drops the flag.  podman reports a stop only as rc=255, so a build
that failed after running for the limit names it and both settings
instead of dumping config.log.  (A podman that is still there two minutes
later is killed by ltvm.)  It was 600s for Lustre, which a first
build overran on a macOS podman machine shared by several builds.

## Host build budget

Every Lustre, ZFS, MOFED, kernel and module build container takes a slot
before it starts, shared by every ltvm process and every user on the host.  A
build used to size itself from the whole host (one job per CPU, capped
by MemAvailable at 512 MB a job), so fifty builds started together each
took the same large -j and nothing bounded their memory; one -j128 build
hung Sookie for six hours.

A slot is a JSON file in `[build] slots` (default
`/var/tmp/ltvm-build-slots`, created 1777; `LTVM_BUILD_SLOTS` moves it,
and `tests/conftest.py` points it at scratch), flocked by its holder for
the life of the build, so a dead holder frees it: a file whose lock can
be taken is skipped and removed. Admission runs under `.admit` in the
same directory.  A directory this user cannot use falls back, with a
warning, to a per-user one in the cache dir.

A build registers as waiting, waits `SETTLE_SECONDS` so builds started
together see each other, then asks `plan` for jobs: its fair share of
`[build] max_jobs` (default the usable CPUs, or in a slot `build
release` pins, all its slots' CPUs together, which it passes in
`LTVM_BUILD_RUN_CPUS`) among the builds running and waiting, at least
`min_jobs` (4), at most `max_jobs_per_build` (default `max_jobs` when
that is set, else the usable CPUs) and the jobs free; and memory, where
MemAvailable less `reserve` (10% of MemTotal, 1 to 4 GiB; MiB, NM, NG or
N%) less the charges of the running builds must hold `base + jobs *
job_mb` (base 1 GiB; `job_mb` 512, for a kernel 256).  A kernel is
charged 8 GiB at least, for linking `vmlinux` and writing its BTF, where
one pahole has passed 5 GiB; the compiles do not run beside that, so it
is not added to them.  RHEL 9.9 at -j28 peaked at 2.8 GB compiling and
2.1 GB linking.  While both were added up, at 512 MB a job, a kernel
alone on a 24 GB host got 10 or 11 of 28 jobs, and three at once on
Sookie 40 of 112. Running builds count at their whole charge although
part of it is already out of MemAvailable, which errs towards fewer
builds, never more.  A build alone always runs, at -j1 at worst;
otherwise one that cannot get `min_jobs` waits in line, printing who
holds what every ten minutes. What the first in line wants is left for
it.

A small rebuild (below) skips `SETTLE_SECONDS`, which was a fifth of its
time, and takes at most half of `max_jobs`, so that a build started with
it still finds room.

Whether podman can limit memory is read from this process's
`cgroup.controllers`, the file podman itself reads.  `podman info` is
asked only where that does not say yes: it takes 0.5 to 1 s.

`--jobs` and `LTVM_KERNEL_JOBS` are granted as given and wait until they
fit. `container_command` puts JOBS and OMP_NUM_THREADS (coreutils nproc
follows it, which keeps Lustre configure's `TEST_JOBS` probes inside the
grant), `--memory`/`--memory-swap` at the charge (`[build] memory_limit
= off` drops them; so does a podman without the memory cgroup
controller), and an `--entrypoint` that runs the build under a bash that
turns a failure after an OOM kill in its own cgroup into exit 137: the
kernel usually kills one cc1 and make then exits 2.

`Slot.run` runs a 137 once more at half the jobs and, under a limit, at
up to twice that limit, as far as MemAvailable (on macOS the podman
machine's memory) less the reserve and the other builds' charges has it.

Every module that is built outside the kernel's tree, and Lustre's DKMS
packages, are built by `module_build.run`, which has the slot, the time
limit and the cleanup after a Ctrl-C, takes the kernel through a volume on
macOS, and returns why a build failed.  It also tells a build that
finished from one that was cut short when podman on macOS loses its
connection.  Build another module through it.  The make of kfabric,
shmrdma.ko and ltvm_timewarp.ko has no -j, so they ask for one job.  ltvm_timewarp.ko does not wait
(`slot(wait=False)`): a VM is up for it and its deploy lock is held, and
the line can be many minutes long.  Its slot is granted over the budget
when there is no room, and counted by the builds that come after it.
`tests/test_module_build.py` lists every function that puts together a
`podman run`; one that takes no slot gives its reason there.

A suite queue builds ltvm_timewarp.ko in a worker thread, and Python
handles signals in the main thread only.  There `run_podman_with_cleanup`
removes the container as the process exits, which is how the queue
answers a Ctrl-C or a SIGTERM.

In the main thread it removes the container on a Ctrl-C, a SIGTERM and a
hangup (not one that nohup has ignored), also when the signal comes while
podman is still making the container: it waits up to 5 s for the id.
podman itself can hang, so ltvm stops a container two minutes after its
time limit as well.  A command that stops builds must not set these
signals to SIG_IGN: a build that one of its threads starts at that moment
would inherit it (`interrupts.handled(children=False)`).

Not covered: a holder killed with SIGKILL frees its slot while its
container runs on (until the time limit), and a local user can hold
`.admit` or plant slots to stall others' builds.

## Files installed without compiling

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

## The staging lock and the build turn

Each staging dir has a flock beside it (`.<kernel>[__<variant>].lock`,
`lustre_build.staging_lock`): `build lustre` and a refresh that copies
take it exclusive, and streaming into VMs (`deploy-lustre`, `cluster
deploy`) takes it shared, so deploys of one tree stream side by side but
never while another rewrites the staging.  A deploy looks for stale
staged sources (`staging_sources.stale_sources`) under the shared lock
and takes it exclusive only if it finds some: otherwise each deploy that
starts while others stream waited for all of them to finish.  A deploy
holds no lock while its child `build lustre` runs -- that child's
exclusive request would wait on it forever.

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

## Incremental builds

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

### What a rebuild installs

`make install` copies some 1,000 files and 400 MB, which took longer
than all of make in a build with nothing to compile.
`ltvm_pkg/lustre-install-inner.sh` does the install, in the build
container.

**`changed`** copies only the modules whose content changed.  It is
tried when the staging holds this same build's last install
(`_staging_is_last_install`: the same kernel, config, exports, vmlinux
and configure flags, by the staging's meta) and configure did not run.
It lists the files in the tree whose change time is later than
`.ltvm-installed`, a marker in the staging, and does a full install
unless it knows every one of them:

- a module that is staged is copied, if it differs
- a file in the staged-sources manifest (a script, a man page, a header)
  is left to the host, which runs `staging_sources.refresh` afterwards
- sources and compiler output are not installed, so they are skipped
- the mount plugins (`lustre/utils/*.so`) are compared with the staged
  ones: every make relinks them, because their rules name a `.la` that
  they never create
- anything else (a program, a library, a new header, a Makefile) means a
  full install, and so does an installed source that is gone

So a file nobody thought of costs time and is not missed.

It relies on two things about Lustre's `make install`, and checks both on
the tree itself, so that a change in Lustre turns the shortcut off
rather than shipping a wrong module.  After each full install the script
compares every staged module with the one built, and leaves the marker
only if all are plain copies with mode 0644 and no two have one name (an
external o2ib and the in-kernel one both make a `ko2iblnd.ko`).  Before
each shortcut it looks for staged files of the kinds it skips, and
refuses if there is one that is no copy of a source.
`LTVM_INSTALL_CHANGED=0` turns the shortcut off.

**`all`** is `make install` into an emptied staging.  Automake visits
the subdirectories one by one, so the script runs `lustre/tests`,
`Documentation` and the top directory beside the others.  `lib`,
`lnet/utils` and `lustre/utils` stay in order, because liblustreapi is
relinked against what the first two install.  If that fails, it empties
the staging again and runs plain `make install`.

**2.17.0 and before** have another layout (`lustre` and `lnet`
themselves in `SUBDIRS`, not `lustre/tests`).  They get plain `make
install` every time and never the marker, so neither the shortcut nor a
small rebuild applies to them.

Change times, not modification times: a file copied in with its old
mtime counts.  The marker is written in the container, on the clock that
stamps what make writes.  It goes away before the first copy, and when a
source was saved during the build, since that build's output is then
dated back.

### Small rebuilds

When the staging holds this build's last install, and only a few `.c`
files, test scripts or man pages were edited since
(`_little_to_compile`), the build skips the slot's
settling wait and runs ccache in depend mode.  An edited file misses the
cache, and depend mode then does not run the preprocessor first to look
for the same code under another path or version.  Other builds keep that
lookup, which is what makes a fresh tree's build cheap.

## The configure cache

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

## The Lustre version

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

### Missing tags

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

### Without a reconfigure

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

## Interactive container shell

```bash
ltvm build shell rocky9
```
