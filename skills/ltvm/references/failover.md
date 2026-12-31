# Failover pairs

To move a target between 2 servers (`fail mds1`, replay and recovery
tests with a real failover), give a server a failover partner:

```bash
ltvm cluster create co2 mgs+mds:co2-mds1:1 oss:co2-oss:2 client:co2-c \
    --failover co2-mds2=co2-mds1
ltvm cluster deploy co2 --build <tree>
ltvm suite run co2 replay-single --only '0a 0b' --wait
```

The partner is a new node (not a node spec) with the role `failover`. A
primary has one partner at most.  The partner's QEMU opens the primary's
MDT and OST disks, so `/dev/vdb` is the same MDT on both guests.
`cluster deploy` writes the partner into `cfg/local.sh` as
`mds1failover_HOST`.  When the primary is the MGS, it also writes
`mgsfailover_HOST` and puts both NIDs in `MGSNID`.  The framework formats
the target with `--failnode`, which turns on ldiskfs MMP.  MMP stops a
second Lustre mount on the partner with EBUSY after about 11 seconds.
MMP does not stop a raw `dd` to the device, so do not write to the device
from the passive node.  ZFS works too: `multihost=on` stops the second
import.

## Failing a server over by hand

To fail a server over by hand, use `cluster failover`, not a hand
mount.  It puts the fault on the host, then mounts the targets on the
partner through the test framework.  Thus the framework's record of
the active node stays correct for `cluster failback`:

```bash
ltvm cluster failover co2 co2-mds1 --how kill --json
ltvm cluster status co2 --json --wait-recovery 300
ltvm cluster failback co2 co2-mds1
```

`--how` is `umount`, `kill` (power loss), `panic` (vmcore, then a
reboot) or `freeze` (SIGSTOP, Linux hosts only).  The `split-brain`
method cuts the link of a primary that runs.  It then checks that MMP
refuses the takeover: exit 0 means MMP refused it.  Neither action waits
for recovery.  `cluster status --wait-recovery SECS` waits, and exits 1
if the cluster is not ready after SECS.  A failed primary that stays
down passes when its partner holds its targets; any other node that does
not answer, and a client import in REPLAY_WAIT, do not.

A suite deletes the framework's record of where each facet is.  Thus
`suite run` and `cluster llmount`/`llumount` refuse while a target is on
its partner, and name the failback to run.

## Hard failures in a suite

For suites with hard failures, add `--env FAILURE_MODE=HARD`.  The
framework then cuts a node's power through `ltvm-power`, which asks a
service on the host, and gives it back once the node is down.
`ltvm-power` logs this, so `suite status` reports only other reboots
as crashes.  If `suite status` warns that a node "was crashed, not
powered off", the service was out of reach: run `cluster deploy`
again.  From the host, `ltvm vm power <vm> off|on` does the same to
one VM; a VM that is off still has its QEMU, and `ltvm list` shows it
as `off`.  A cluster last deployed before that log existed still reports
these reboots: `cluster deploy` installs the new helper.

## Targets left on the partner

Each `fail` moves the targets: an odd number of them
(`ONLY_REPEAT=5` of a test that fails once) leaves the targets on the
partner, so run `cluster failback` after, or use an even repeat count.
When the failback's mount fails, the targets are mounted nowhere and
it says so: run the failback again, or `ltvm cluster llmount`.
