# What a guest holds of the host's memory

Read this before changing `page_reporting.py`, `guest_reclaim.py`,
`--no-ksm`, `--page-reporting`, `--guest-reclaim`, or the page cache
drop after a mount.  Setting KSM up on the host is in
[host-setup.md](host-setup.md).

## No KSM for one VM: `--no-ksm`

`--no-ksm` (`create`, `cluster create`; `vm set --ksm on|off` on a
stopped VM) is `NO_KSM` in the `.info` file, and
`qemu_run.mem_merge_arg()` adds `mem-merge=off` to `-machine`, so QEMU
never marks guest RAM MADV_MERGEABLE.  It is for timing runs: on a KSM
host a guest write to a merged page is a host page fault, which turned a
0.29 s read into 2.6 s at random.  `VMInfo.unmerged_ram` (shared RAM or
`no_ksm`) is what `charged_mb` takes, so such a VM counts at overcommit
times its size, the rule shared-memory VMs already had, and
`live_headroom` takes what it has yet to fault in whole, not divided by
overcommit. Nothing is added on macOS, which has no KSM; create and `vm
set` say so. `ltvm list` shows `no-ksm` (`no_ksm` in `--json`).  Checked
on QEMU 9.2.2 (q35) and the system aarch64 QEMU 8.2.2 (virt): both list
`mem-merge` under `-machine <type>,help`.  Live, `/proc/<pid>/ksm_stat`
of a `--no-ksm` guest says `ksm_mergeable: no` and its RAM mapping has
no `mg` in VmFlags.

## Free page reporting

Every VM gets `-device
virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on`
(`page_reporting.py`), last of the devices so nothing else changes PCI
slot.  The guest kernel reports free blocks of pageblock_order (2 MiB on
x86_64) and QEMU discards them with MADV_DONTNEED, so memory a guest
frees goes back to the host instead of waiting for KSM to find it as
zero pages, which it never does for stale data.

The balloon is never inflated.  The rocky9 and rocky10 kernels have
`PAGE_REPORTING=y` and `VIRTIO_BALLOON=m`; udev loads the module from
the device's modalias, so the image needs nothing.  The driver turns
reporting off if the guest poisons freed pages with a nonzero value and
QEMU cannot be told (it can: `page-poison` is on by default);
`init_on_free=1` is compatible.

`PAGE_REPORTING` in the `.info` file: `1`/`0` as
`--page-reporting`/`--no-page-reporting` asked (`create`, `cluster
create`; `vm set --page-reporting on|off|default` on a stopped VM),
empty for the host's default, `[memory] page_reporting` in
`/etc/ltvm.conf`, which is on unless set.

On macOS QEMU's discard frees nothing, so it takes ltvm's own QEMU
(`macos_qemu_releases` looks for a string of
`shmrdma/macos/qemu-hvf-release-ram.patch`), which swaps the range for
fresh memory; there a 1792 MiB fork running recovery-small held 824 MiB
on average against 1017.

On test queues it saved nothing with host KSM on (KSM already merges
freed guest memory as zero pages) and cut a guest's hold from 72% to 63%
of `-m` with KSM off; it cost no test time either way.  A test guest
frees little, because it keeps its page cache. Design docs:
`plans/ltvm-test-time/research/free-page-reporting.md`.

## Guest reclaim

`guest_reclaim.kernel_args()` adds, after `quiet` and before the user's
`--kernel-args` (so they can override it),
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
set; on macOS only the reporting order, with ltvm's QEMU).
`INIT_ON_FREE` (`--init-on-free`/`--no-init-on-free`, `vm set
--init-on-free on|off|default`) decides that one argument by itself, off
for a VM that is rebooted over and over: zeroing all of a 4 GiB guest's
memory at boot took 9 of `ltvm start`'s 13.5 s.  Admission counts a guest
without it as one without guest reclaim.

Measured on Sookie with KSM on, 2 GiB guests, the review suites
(`plans/ltvm-test-time/data/sookie-reclaim-1214`): a single VM's PSS
fell from 0.47 to 0.27 of `-m` (sd 0.11 to 0.07, p95 0.67 to 0.38) and a
cluster node's from 0.28 to 0.22, with the same test time and QEMU CPU.
Order 3 alone gave 0.35 and `init_on_free` alone 0.41. DAMON_RECLAIM
(`damon_reclaim.*`, paging out page cache idle for 30 s) made the hold
worse alone and in every combination, so it is not used.

## Page cache drop after the mount

Once the modules are loaded and Lustre is mounted, the guest runs `sync
-f /; echo 1 > /proc/sys/vm/drop_caches` (`deploy.DROP_PAGE_CACHE`):
after `deploy-lustre --mount`, `ltvm llmount` and `cluster llmount`
(every node; the servers alone for `--server-only`), and in every suite
run, from the run's copy of auster between `setup_if_needed` and the
suite (`suite_run.DROP_CACHE_HOOK`, on every node through `do_nodes`; it
writes `drop-cache` in the run dir and never fails auster).  Every suite
run therefore runs a copy of auster, not only the queue's.  Deploy and
module load leave the module files (mostly DWARF) and the rest of the
build in the page cache, nothing reads them again, and guest reclaim
returns only free memory, so they stayed for the VM's life on suites
that never drop caches themselves (recovery-small, replay-single,
conf-sanity).

Measured on Sookie (rocky9, 2 GiB, 2 MDT + 4 OST, KSM on): after deploy
and mount a guest held 690 MB of page cache and its QEMU 1.2 GB of host
RSS; the drop took 0.6 s in the guest (0.8 s with the ssh) and 30 s
later RSS was 0.6 GB.  A job that reloads the modules refilled 340 MB;
with the hook, recovery-small held 0.6 GB of RSS a minute in against 0.9
GB.  Page cache only: dropping slab as well (`echo 3`) freed another 8
MB.  A drop before the mount does not hold, since loading the modules
reads them back, and a test that reloads modules mid-suite (conf-sanity)
fills the cache again until the next job.  The run record's probe reads
only the head of each module for its build id and evicts the file
(`posix_fadvise`); it used to read every module in full at each job's
end.
