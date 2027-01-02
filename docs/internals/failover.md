# Failover pairs and the power service

Read this before changing `cluster_failover.py`, `failover-facets.sh`,
`power_api.py`, `vm_power.py`, `ltvm-power.sh`, `ltvm-zpool.sh`,
`--failover`, `--disks-from`, or anything that sends QMP `cont` or
`stop`.

## A pair

`cluster create --failover PARTNER=PRIMARY` adds a server node with no
disks of its own (role `failover`, `failover_for=PRIMARY`).  The flag
repeats, but a primary has at most one partner.  ltvm creates the
partners last, with `ltvm create --disks-from PRIMARY`.  Both QEMUs open
the primary's disks.  Thus both guests see the same `/dev/vd*` names
(`qemu_run.data_disk_args`). `generate_local_sh` writes the
`<facet>failover_HOST` lines, and `probe_mgs_lnet` adds the partner's
NID to `MGSNID`.  The test framework does the rest: `--failnode` (MMP
on) and the move on `fail <facet>`.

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
  ([ltvm_pkg/power_api.py](../../ltvm_pkg/power_api.py), the act itself in
  [ltvm_pkg/vm_power.py](../../ltvm_pkg/vm_power.py), which `ltvm vm power`
  uses too).  Off is QMP `stop`, `system_reset`, then `set_link` down on
  every netdev, in the QEMU that is there; its run state is then
  `prelaunch`, which is the only record that a VM is off.  On is links up
  and `cont`.  The reset belongs to off: a `cont` from anywhere then
  boots the node, and never wakes a server whose targets its partner has.
  Killing QEMU instead would need admission to come back, ends a suite
  queue's fork for good, and looks to the queue like a lost machine.
  Hence **nothing may send QMP `cont` to a VM that could be off**: the
  memory watcher's pause and resume leave out such nodes
  (`queue_ops.Ops._powered`).
- **Whatever sends QMP `stop` takes `net_hold`'s hold first** and
  releases it after `cont`, or on macOS the paused guest stops every VM's
  network ([CLUSTER_SNAPSHOTS.md](../CLUSTER_SNAPSHOTS.md#network)).
  `mem_snapshot_qmp.pause` and `resume` do both.  Power off needs it only
  until its links are down.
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
- `require_no_moved_facets` gates `suite run` and every mount and
  unmount (`lustre_mount`).  Their `init_test_env` deletes
  `$TMP/*active`, and they then act on the primaries.  A record that names a partner with nothing mounted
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
