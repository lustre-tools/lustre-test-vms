# Saved boots: VMs that start without booting

`ltvm create` and `ltvm cluster create` start a VM from the saved state of
one like it that has already booted. That takes about 4 seconds in place of
6 to 14, and the VM uses less memory, because it shares what the saved one
had in its RAM until it writes to it.

Nothing needs to be turned on. The VM has its own name, addresses, SSH host
keys and disks, and everything works on it as on any other: deploys, suites,
`vm exec`, timewarp, snapshots, stop and start. There is no Lustre in a saved
boot, so you deploy or mount it afterwards as usual.

## When a boot is saved

* `ltvm target fetch`, `ltvm build all`, `ltvm build image` and, where there
  is an image for it already, `ltvm build kernel` save one at their end, for
  the VM that `ltvm create` makes of that target without other options. This
  takes about 15 seconds the first time.
* The first create of any other kind of VM saves one, and takes a few
  seconds longer for it.

If a boot cannot be saved, because the host has no KVM or too little memory
or disk, the fetch, build or create says why and succeeds all the same.

A kind is all that the guest can see while it boots: the image, the kernel
and its arguments, `--mem`, `--vcpus`, the number of data disks, the devices,
the QEMU and the host's CPU and kernel. When one of them changes, the next
create saves another boot.

## What they use, and when they go

A saved boot takes 250 to 450 MB on disk, in `overlays/.saved-boots-<uid>`
beside the disks of the VMs. Each user has their own. A create that saves one
removes those that nothing can start from any more, those that no VM has
started from for 7 days, and the oldest once they use more than 32 GiB or a
tenth of the disk. `ltvm clean` lists what is left of them after `--template-days`.

Removing one does not harm the VMs that started from it.

## VMs that always boot

Use `--no-fork` to boot a VM from the start:

* to test the boot itself. In the other VMs, `fc_name` and `fc_ip` in
  `/proc/cmdline` are of the VM that was saved (`hostname` and `ip addr` are
  right), and `uptime` and `dmesg` start with its boot.
* to measure how fast something is. The RAM of a VM that started from a
  saved boot has no huge pages on the host, and its first write to a page
  copies it. Its guest also keeps time with kvm-clock, where a VM that boots
  has the faster TSC on most hosts: with all of Lustre's debug messages on,
  kvm-clock made each one 11 to 21% slower
  ([VM_EXIT_OVERHEAD.md](VM_EXIT_OVERHEAD.md)).
  After `ltvm stop` and `ltvm start` it is as any other VM: a start boots from
  the VM's own disk.

These boot without the option:

* VMs with `--nic`, `--nvme`, `--ost-pi`, `--shmrdma`, `--p2pmem`,
  `--numa-nodes`, `--host-node`, failover disks or kdump
* all VMs on macOS, on an arm64 host, of another architecture than the
  host's, and where KVM, the patched QEMU or the setup for VMs without root is
  missing

If a VM cannot start from its saved boot, ltvm says so, removes that saved
boot and boots the VM. If it starts but its guest does not answer, the create
fails, as it does for a VM that boots, and the saved boot is removed too.

## Suite queues

`ltvm suite queue` has templates of its own, which have Lustre mounted
([Forked suite workers](../README.md#forked-suite-workers)). Its jobs that
cannot use one are created as above, unless the queue has `--no-fork` or
snapshots.
