# Saved boots: how a create starts a VM without a boot

Read this before changing `saved_boot.py`, the steps of
`vm_create.create_nodes`, or `vm_fork.freeze_node` and `fork_nodes`.  What a
user sees is in [SAVED_BOOTS.md](../SAVED_BOOTS.md); a queue's templates, with
Lustre mounted, are in [queue-forks.md](queue-forks.md).

## The steps

`create_nodes` groups the VMs that can fork (`_forkable`) by kind
(`saved_boot.key_of`) and takes the saved boot of each (`saved_boot.take`).
For a kind without one, the first VM boots with its RAM in a memfd
(`vm_fork.memory_file`).  Once it answers, `freeze_node` stops it and writes
the devices' state, the root overlay and the RAM to a `.new-<key>-*`
directory, which `Boot.publish` renames.  Then every VM of the kind, the
first one too, starts from that (`fork_nodes`).

- The RAM is not in a file on disk while the VM boots: a guest with
  `init_on_free=1` touches all of it, and the host wrote 2 GB to disk for
  each first create, which took 19 s here in place of 11.
- Nearly all of it is zeros by then, so it is copied sparsely: 210 to 430 MB
  for 2 GiB.  A queue's templates get the same from `vm_fork.free_zeros`.
- Saving is best effort.  When it or the start of a fork fails, the VM gets a
  new root overlay and boots, and a saved boot that did not start is removed.
  Such a VM was admitted with the room that a fork takes, so it waits for the
  room of a boot first (`boot_after_all`).
- While one create saves a boot, others that want the same kind wait for it
  (an flock on the kind), and then fork.  They wait with no artifact locked.
- The one that saves keeps its own root overlay, so that a create which is
  killed leaves a VM that can boot.
- A guest that is saved, and so its forks, has `clocksource=kvm-clock`, as a
  queue's have.  It is an argument of this start only, so the next one from
  the disk has the clock of any other VM.

## What a kind is

`kind_of` lists it: the files by identity (QEMU, image, kernel, initrd), the
guest script, the host's CPU and kernel, the kernel's arguments, the machine
and the devices, the number of disks, and every field of the VM's record but
`_NOT_KIND`.  So a new field of `VMInfo` makes another kind until it is added
there: too many kinds cost a boot each, and too few would start a VM from a
guest that is not like it.  Ltvm's own code is not part of it, so raise
`FORMAT` when a change to ltvm makes what was saved before unusable.

## Before the first create

`vm_create.save_default_boot` makes and destroys the VM that `ltvm create`
makes by default.  Fetch and the builds call it last, with none of the
target's artifacts locked ([ltvm_pkg/artifact_lock.py](../../ltvm_pkg/artifact_lock.py):
never while a VM runs).  It never fails its caller, and goes on as the user
who typed `sudo`: root must not write where others can plant a link.

## Memory

A VM that starts from a saved boot counts as settled from its first second
([memory-admission.md](memory-admission.md)).  Measured on Sookie with 2 GiB
VMs, six suites for 15 minutes, PSS and swap: 158 MB each after the deploy
against 430 for booted ones, a mean of 419 against 517 while the suites ran,
and at most 1288 against all 2.1 GB, which a booting VM takes.  The
difference is gone once a VM is stopped and started, as it boots then.

Its RAM is a private mapping of a file, so the host gives it no huge pages.
