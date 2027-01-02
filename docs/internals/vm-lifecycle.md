# VM commands: create, start, stop, set, claims, crash dumps

Read this before changing `vm_commands.py`, `vm_state.py`,
`vm_claim.py`, `vm_owner.py`, `node_state.py`, `remote_host.py`,
`host_dump.py`, `interrupts.py`, or adding a VM command.  Disks are in
[vm-disks.md](vm-disks.md), what QEMU is started with in
[vm-launch.md](vm-launch.md) and [vm-devices.md](vm-devices.md), and
whether the host has room in [memory-admission.md](memory-admission.md).

## The commands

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

VMs are named `<hh><N>-<role>`, where `<hh>` is the first two consonants
of the host's short name (`bl` on buildhost, `ts` on testnode) and N is
unused on that host.  Older VMs and the examples here use `co<N>`, from
when N was the Lustre checkout number; ltvm has no rename, so they keep
it.

## Owner metadata

New VMs persist an advisory opaque `owner_id`. Agent controllers should
export `LTVM_OWNER_ID=<durable-session-id>` before running normal create
commands.  (If you do run create under sudo anyway, use `sudo -E`: plain
sudo drops the variable and the VM silently takes the `pid:` fallback.)
`--owner ID` / `--owner-id ID` override the environment; otherwise LTVM
uses `pid:<invoking-ltvm-pid>`. Cluster create resolves once and applies
the same owner to every member. Discover it through `ltvm list --json`;
legacy VMs report `owner_id: null`. See
[docs/VM_OWNERSHIP.md](../VM_OWNERSHIP.md).

## Claims

`ltvm_pkg/vm_claim.py` records which session is using a VM (`ltvm
claim`/`release`, files in `VM_DIR/claims/`, mode 1777, rewritten in
place under flock).  `vm_claim.require()`/`check()` gate deploy,
llmount, the lifecycle commands (in `_require_manageable`, and in the
CLI wrappers ahead of `_vm_privileges` so a refusal never prompts for
sudo), the `vm` actions and the cluster commands; `auto_claim()` claims
for a session owner on deploy.

Claims do not stop two deploys from one session, so `deploy_to_vm` also
holds `vm_claim.deploy_lock(vm)`, a flock on `claims/.<vm>.deploy`
naming the holder's pid.  A second deploy into the VM fails at once with
`DeployInProgress` naming that pid, rather than waiting: a deploy that
starts the moment the first ends lands over whatever the first was there
to do. `require_no_deploy` makes the same check before the build, for
deploy-lustre and for a cluster deploy's own nodes (so `--server-only`
and `--client-only` still run side by side).  Two at once had two tars
writing the same files ("Cannot open: File exists") and two ldconfigs
racing on `/etc/ld.so.cache~`, each run failing on the nodes the other
finished first.

Snapshot and restore (of memory or of the root disk), `start`, `stop`,
`reimage`, `set`, `power`, the start of a suite and a `create` that
starts a VM that is there take the same lock (`doing=` names which, one of `_DOINGS`,
written after the pid, for the refusal), so none runs on a VM another
has in hand.  A cluster deploy holds its
nodes' locks with `deploy_locks()` from their deploys until the cluster
record is written; a `deploy_lock()` of one of those nodes inside it,
from any thread of the process, passes.  Nothing waits on this lock, so
no lock order can deadlock on it.  `destroy` takes none, so that
cleaning up always works: whoever holds the lock checks that the VM is
still there before it starts it or writes its record
(`_refuse_destroyed`).  Tests:
`tests/test_snapshot_locks.py`. `tests/conftest.py` points `CLAIMS_DIR`
at a tmpdir and drops the session variables, since the suite often runs
under an agent.  Contract: docs/VM_OWNERSHIP.md#claims.

## Memory snapshots

In `ltvm_pkg/mem_snapshot.py`, with the QMP half in
`mem_snapshot_qmp.py`: every node paused, RAM saved by QMP migrate to a
file, root overlay by an internal qcow2 snapshot (a random suffix keeps
VM and cluster tags apart), raw data disks copied; restore starts each
QEMU with `launch_qemu(incoming=True)` (`-S -incoming defer`) and
resumes all together.  On macOS a hold on the netdevs (`net_hold.py`)
keeps the other VMs' network going meanwhile.  The manifest's `.info`
fields must match before anything is stopped.  Design, measurements and
the refusals:
[docs/CLUSTER_SNAPSHOTS.md](../CLUSTER_SNAPSHOTS.md).

## Records from earlier versions

A VM or cluster made by an earlier ltvm works after an update, with
nothing to convert: a field the record lacks means what ltvm did before
it had the field, and a command that only reads writes no record.
`tests/test_old_records.py` holds to that with records of an earlier
ltvm.  A new field needs a default that fits them.

## VMs on other hosts

`create --host` and `cluster create --node-host` make them
([ltvm_pkg/remote_host.py](../../ltvm_pkg/remote_host.py)).  The record here
is a copy, so nothing may act on such a VM through `pid`, `log_path`,
the QMP socket or the overlay.  `remote_host.forward()` runs the command
on the node's host before the handler here sees it; a new VM command
goes in its tables, or reaches the guest over ssh, or refuses.  start,
stop and destroy, and their cluster forms, take VMs of several hosts:
`on_each_host()` does each host's there, and this host's also when
another one fails, and reports all failures in one error.  A command
that changes the VM there takes its deploy lock here as well, since a
mount or a deploy from here holds only that one.  Ask
`host_of(vm)`, and `node_up()` or `node_gone()` in place of
`is_running()`.  A create there is *tied* to its ssh (it ends when its
stdin closes), because sshd leaves a command running when its client
goes away.  Whatever makes VMs does it inside `interrupts.handled()`
([ltvm_pkg/interrupts.py](../../ltvm_pkg/interrupts.py)) and undoes them when
it does not finish.

## Waiting for SSH

`create` and start wait `LTVM_SSH_TIMEOUT` (120s) for the guest's sshd,
and longer, up to five times that, while the guest's serial console is
still growing: on a loaded host a boot runs past two minutes and is
fine.  `cluster create` waits 400s per node instead (its nodes boot at
once and share the host), and `LTVM_SSH_TIMEOUT` overrides both.
It echoes what the `ltvm create` of a node on another host says as it
comes, prefixed with the node's name.

## Starting a VM that is there

`vm_commands._start_vms` is the only code that launches an existing VM's
QEMU, but for a memory restore, which loads its RAM too.  Its callers
hold the VM's lock:

- `start`, and `create` of a name that is taken, through `_start`.  A VM
  that runs is left alone, whoever has claimed it, also when it goes down
  a moment later: its lock was not taken.  One that is powered off is
  powered on.
  Several are launched one after another and boot at the same time, each
  waited for in a thread of its own.  A launch that fails ends the
  launches, not the boots before it, and one error has all the failures.
- A snapshot or restore of the root disk, and `reimage`, through
  `_while_stopped`: it stops the VM for the change and starts it again,
  also when the change fails, if it was running and powered on.  The VM's
  room on the host stays reserved meanwhile (`admission.keep_room`), so a
  host that fills up does not leave it down.  A fork needs more when it
  boots again, all of its RAM, and is not stopped before it has that.
  When the start fails too, one error names both failures and says
  whether the disk was changed.

The record is read again under the lock, and the owner, the claim and the
VM's identity are checked again (`_recheck`).  `reimage` leaves the VM
stopped when it has swapped the disk but could not write the record
(`_Unfit`): the old record would boot the new disk with the old kernel.

The command line asks `boot_privileges` (`cli/util.py`) first: for the
claims, then for root, and under sudo it goes on as the VMs' owner.  A
root disk command on a powered-off VM is refused, since its QEMU has the
disk open and a restart would power it on.  `tests/test_one_start.py`
runs each of these commands through the same cases; a new command that
starts a VM goes in its table.

## Stopping

`stop` ends QEMU (SIGTERM, then SIGKILL), which flushes QEMU's own
caches but not the guest's page cache, so it first runs `sync -f /` in
every running guest over ssh, in parallel (`_sync_guests`; also before a
snapshot or restore stops the VM). Root's filesystem only: a whole
`sync` on a Lustre client whose servers are gone would hang.  An
unreachable guest is warned about and stopped anyway; `--force` skips
the sync.

## Resizing

vCPUs and memory are not fixed: `ltvm vm set <name> --vcpus N --mem MB`
rewrites them in the stopped VM's `.info`, which `launch_qemu` reads on
every start, so the VM keeps its disks and installed state.  It refuses
a running VM, whose QEMU would keep the old size while `list` showed the
new one.  The host memory check runs at the next `start`, as for any VM.

## Another OS on the same disks

`ltvm vm reimage <name> --target T [--kernel K]` (`cmd_reimage`) stops a
VM, gives it a new root disk from T's image, and starts it.  Its name,
addresses, size, variant and data disks stay, so a Lustre server changes
distro with its targets as they are.  Everything on the old root disk
goes, its snapshots with it.  The new disk is made before the VM stops,
so a target without an image leaves the VM as it was, and so does a host
without room for a VM that was down.  In a cluster,
follow it with `cluster deploy --node <name>`, which writes the
cluster's configuration back.

## Kernel arguments

`--kernel-args 'slub_debug=FZPU page_owner=on'` is stored in the `.info`
file as `KERNEL_ARGS` and appended after ltvm's own parameters on every
boot, so a parameter whose last occurrence wins (`crashkernel=`) takes
the user's value.  `root=`, `console=` and `fc_*` are refused: the VM
boots and logs through ltvm's values, and rc.local configures the guest
from `fc_*`.  Fixed at create time like the disks; `cluster create`
applies it to every node.  A single VM also has what timewarp needs there
(`nohz=on`, `ibt=off` on x86_64), unless `--no-timewarp` or its own
arguments say otherwise.  `TIMEWARP=1` in the `.info` file is the switch
that `ltvm vm timewarp` sets; the line is there only while it is on.

## NMI

An x86 guest boots with the NMI panic knobs set
(`qemu_run.NMI_PANIC_ARGS`: `unknown_nmi_panic` and `sysctl.kernel.*` on
the cmdline, which needs 5.8; create and start also write
`/etc/sysctl.d/90-ltvm-nmi.conf` for rocky8's 4.18), so `ltvm vm nmi`
panics a guest with no ssh, which is when it is needed. `vm nmi` still
sets them over ssh for a guest booted before that, and refuses only when
that fails and the QEMU's cmdline lacks them.

## io_uring

The EL9 and EL10 kernels default `kernel.io_uring_disabled` to 2 (off
for everyone) in the source, with no config option, so create and start
write `/etc/sysctl.d/90-ltvm-io-uring.conf` setting it to 0 wherever the
guest's kernel has the sysctl (`vm_commands._io_uring_script`). Lustre's
sanity test_906 runs fio on io_uring and fails with EPERM without it.

## Crash dumps

QEMU dumps a guest that panics from the host
([ltvm_pkg/host_dump.py](../../ltvm_pkg/host_dump.py)), so the guest
reserves no `crashkernel=` and its kdump units are masked on the cmdline
(`systemd.mask=kdump.service ...`).  Every VM has `-device vmcoreinfo`
(the dump carries VMCOREINFO, so crash and drgn read it); QEMU also gets
`-device pvpanic` on x86 (the ISA device; EL kernels bind it with
pvpanic-mmio, and have no PCI driver) with `-action panic=none`, and a
second QMP socket, `<vm>.watch.qmp`.  `launch_qemu` starts a watcher
(`python -m ltvm_pkg.host_dump <vm>`, in a scope of its own like QEMU)
that holds that socket.  On GUEST_PANICKED, or "Kernel panic - not
syncing" on the console where there is no pvpanic (aarch64, a panic
before udev), it stops the guest, has QEMU write `kdump-raw-zlib` (QEMU
8.2+; else `kdump-zlib`) through an fd it opened itself, fills in the
header's utsname that QEMU leaves blank (drgn needs it), writes the
console since boot as `vmcore-dmesg.txt` (makedumpfile cannot read
QEMU's dumps), then `system_reset` and `cont`.

Dumps live in `/opt/qemu-vms/crash/<vm>/<date>/` (mode 1777, like
`claims/`; a user's `~/.local/state/ltvm/crash/` where that cannot be
written) and go with `destroy`.  The guest boots `panic=20 oops=panic`:
with no watcher it reboots without a dump, and `oops=panic` keeps what
kdump-tools set on Debian and Ubuntu.  `ltvm-power off`
(FAILURE_MODE=HARD), when it has to crash the node for want of the host
power service ([failover.md](failover.md)), logs `ltvm-power: off` to the console
first, and the watcher leaves that panic alone.  A QMP RESET event
starts its view of the console over, and a node whose power was cut
during its dump is not booted after it.

`crash-collect`, `suite queue`'s crash saving and `--trigger` read the
host's dumps; `--kdump` (`create`, `cluster create`, `vm set`, or
`[crash] kdump = on` in /etc/ltvm.conf) is the old path:
`crashkernel=512M` (256M under 2 GB), `panic=1`, kdump to `/var/crash`,
no watcher.  Which one a running guest has is read from its QEMU's
cmdline (`host_dump.booted_with`).

## WSL2: the whpx backend

`--backend whpx` on `ltvm create` and `ltvm cluster create` runs the
guest as a Windows QEMU on the Windows Hypervisor Platform rather than
as a KVM guest nested in WSL: about twice as fast on sanity, 2.6 times
on metadata.  Code specific to it goes in the `ltvm_pkg/whpx*.py` files,
and shared code calls them in one line where the two backends differ:
`whpx.py` (the Windows host, the store, QMP and the switch),
`whpx_launch.py` (start), `whpx_create.py` (create, set and admission),
`whpx_snapshot.py`, `whpx_state.py` (its keys in the `.info`),
`whpx_report.py` (list, doctor, prune), `whpx_failover.py`,
`whpx_shm.py` and `whpx_placement.py` (Windows CPUs).
[docs/WHPX.md](../WHPX.md) describes setup, snapshot support and limits.
The backend runs ltvm's own QEMU for Windows, fetched into the store on
first use: upstream plus the patches in
`ltvm_pkg/host-config/whpx/qemu/` (memory given back to Windows, NMI),
built by `build-qemu.sh` there and pinned by version and sha256 in
`whpx.py`.  `whpx.qemu_features()` says what the QEMU in use can do;
gate on it, not on the version.  A VM's `.info` carries `BACKEND=whpx`;
code that must differ branches on `vm.backend`, never on the host, since
native and whpx VMs share a host.

Its disks are in the store on a Windows drive (`VMInfo.overlay_path` and
`disk_dir_path` answer for it), its QMP is TCP (`qmp.connect` resolves
that from the path it is given), and its NICs are ports on
`ltvm-vswitch` with one uplink tap on the bridge. Tests:
`tests/test_whpx.py`.
