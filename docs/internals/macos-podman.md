# macOS: build volumes and the podman machine

Read this before changing `build_volumes.py`, `podman_idle.py`,
`podman_run.py`, or the podman machine's setup, start, stop and usage
locks in `host_setup.py`.

## Volumes, not virtiofs

On macOS podman runs in a Linux VM and every bind mount crosses
virtiofs, which a kernel-module build is the worst case for: each
compile stats thousands of kernel headers.  A rocky9 Lustre build took
332 s there against 137 s in a Linux VM, and doubling the machine's
CPUs gained nothing.  So `build lustre` mounts two of its inputs from
podman volumes on the machine's own disk
([ltvm_pkg/build_volumes.py](../../ltvm_pkg/build_volumes.py)), which brings it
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

`LTVM_MACOS_BUILD_VOLUMES=0` turns the volumes off. `tests/conftest.py`
tells build_volumes it is not on a Mac for the whole suite -- otherwise
a test that mocks only the build's own `podman run`, or runs clean or
doctor, would create and list real volumes on a Mac.
`LTVM_PODMAN_AUTOSTOP=0` keeps the podman machine up for good; otherwise
the first build after an idle stop pays ~12 s to start it.

## The machine's memory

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

## Idle stop

ltvm stops the machine when it is no longer used, but not at once: a
successful build starts a detached waiter, `python -m
ltvm_pkg.podman_idle` (`host_setup.schedule_idle_stop`), which stops the
machine once no ltvm has used podman for `LTVM_PODMAN_IDLE_STOP` seconds
(1800; `0` is the old stop-at-once). Every hold of the usage lock
touches `ltvm-podman-<uid>.last-use` beside it, at the hold and again at
exit, and the waiter stops only under the exclusive lock with that file
still old enough; one waiter serves every build (`.idle.lock`), its log
is `.idle.log`.  Stopping at each build's end restarted the machine
25-35 times a day here.

## Starts that fail

Each start after a stop could fail: `podman machine start` that times out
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

### The slow boot

The machine's many boots are also what made the starts fail every time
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

## The usage lock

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
