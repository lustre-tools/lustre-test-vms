# `ltvm build check`: compile one tree against several targets

Read this before changing `build_check.py`, `cli/check.py` or `build
lustre --compile-only`.  The build itself is in
[lustre-build.md](lustre-build.md).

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
REPO_ROOT's, which LTVM_ROOT can point at another checkout.
`--compile-only` (also usable on its own) runs configure and make and
stops: no `make install`, no /staging mount, no staging lock, meta or
manifest.  The tree's own stamps are still written, so a later full
build of the same tree skips straight to the install. The script writes
a token of this build to `.ltvm-compiled` after make succeeds, and the
macOS cleanup-EOF recovery takes that token as proof of success, not the
presence of new .ko files (make leaves those as it goes, so a make that
failed half way has some).  A compile that configure says builds modules
and that leaves none fails.  The children run under
`release_build.Runner` (each in its own session, and stopped after 60
minutes without output), and `run_parallel` schedules them.  The first
Ctrl-C, SIGTERM or hangup stops them all, and the ones after it are
ignored until that is done (`release_build.unattended`, for `build
release` too); the container's own `--timeout` still bounds each build.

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
kernel fails the whole command at once.  A target whose container is not
in podman (or saved in artifacts, which is loaded) or whose kernel has
no `build-tree/Module.symvers` is reported `not-ready` with the commands
that would build them (with `--arch`, and `--force` for a build tree
left without Module.symvers, which `build kernel` would otherwise take
as current), and is not built.  `--prepare` runs those commands (`build
container`, `build kernel`; never `build image` or `all`) before any
Lustre build starts, one at a time, since a kernel build takes every
CPU; the kernel build is given the source tree, which it only reads for
its patch series.  A kernel given as TARGET:KERNEL that is neither built
nor declared in targets.yaml is an error, except for an upstream target,
which takes any kernel.org version.  For a short kernel name whose
newest build is incomplete (an interrupted kernel build), the newest
complete build of that name is used.  Specs that resolve to the same
target, kernel and arch (`rocky9` and `rocky9:<its default>`) build
once, checked again after `--prepare`.

How many build at once (`build_check.plan_slots`): one per 4 CPUs,
at most the number of targets, or `--jobs`, and one at a time where
there is no MemAvailable (macOS, whose podman machine's memory this
cannot see, as `build release` does); the CPUs are shared out
as make -j, no more than the host build budget's `max_jobs_per_build`
(`--make-jobs` overrides both), and each build also waits for a slot
in that budget.  Fewer run when MemAvailable
(or, if lower, what a cgroup v2 memory limit on this process's cgroup or
a parent leaves, with its page cache counted as free as VM admission
counts it: `host_memory.own_available_mb`) cannot hold each at 1 GiB plus 256 MiB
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
LTC_CONFIG_ERROR, on x86_64 and i686 targets only; an aarch64 build has
none until LU-16518 lands).  There is deliberately no switch to turn
that off: Lustre's `--disable-strict-errors` adds
`-Wno-error=incompatible-function-pointer-types`, which only clang
knows, so with any GCC (8 through 14 tried) configure's mpitests probe
fails ("mpitests requested, but cannot be built").  `--configure` adds
flags after the target's own `configure_args`; server flags in it are
refused, since the gate and the report would not see them.  Not covered:
`--zfs`, `--lnds`, variants, and RPM or deb packaging.
