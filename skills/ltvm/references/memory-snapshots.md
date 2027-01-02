# Memory snapshots: skip cleanup and setup

A mounted cluster can be saved whole (every node's RAM, devices and
disks, all paused together) and restored in seconds, as many times as
wanted.  That replaces the cleanup and setup a test run pays (about 70
s on a small cluster), and gives a known state to retry a reproduction
or a bisect step from.

```bash
ltvm cluster deploy co2 --build <tree> --mount
ltvm cluster snapshot co2 mounted          # nodes paused ~2 s, then resume
ltvm cluster restore co2 mounted           # before each run; snapshot kept
ltvm cluster snapshot co2 --list           # or: cluster restore co2
ltvm cluster snapshot co2 --delete mounted
ltvm vm snapshot co1-single base --memory  # one VM that is not a cluster node
ltvm vm restore co1-single base --memory
```

- A restore refuses, before stopping anything, if a node's config
  (vCPUs, memory, NICs, disks, kernel) changed since the snapshot, or
  QEMU did, except to a newer one for a VM whose machine type ltvm
  recorded (`MACHINE=` in its .info).  Redeploying is fine: restore puts
  the old deploy back.
- Guest wall clocks resume from the snapshot's moment, so they lag the
  host by the snapshot's age.  Do not step them: Lustre would evict.
- Refused: `--p2pmem`, passthrough NICs, `--ost-pi`, `--nvme` disks on
  QEMU before 11.1, `--nesting` VMs on macOS, and a host not set up for
  unprivileged VMs.
  Failover pairs, shmrdma, shmnet, SoftRoCE and extra TCP NICs,
  `--disk-prealloc` and aarch64 guests are verified.
- A failed restore leaves the nodes stopped: restore again.
- `cluster destroy` and `destroy` delete the snapshots.  Details:
  docs/CLUSTER_SNAPSHOTS.md in the ltvm checkout.
- `ltvm suite queue --snapshots` does this for every machine: it mounts
  once, saves the mount, and restores it before each later job instead
  of cleaning up and formatting.  Shapes it cannot save (failover
  pairs, the refused devices above) format as before; the plan says
  which.
- Without `--memory`, `ltvm vm snapshot co1-single before-test` and `ltvm
  vm restore co1-single [tag]` (no tag: list them) save and put back the
  root disk alone, not the MDT and OST disks, and stop and restart a
  running VM to do it.
