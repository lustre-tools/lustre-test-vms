# The quick mount: Lustre without the test framework

There are two ways to get Lustre formatted and mounted on a VM or a
cluster, and they do not set it up alike.

- **`--mount`** (and `ltvm llmount`) runs `llmount.sh`, the test
  framework's setup. What you get is what `sanity.sh` expects.
- **`--quick-mount`** (and `ltvm llmount --quick-mount`) formats and
  mounts the same disks at the same places directly. What you get is a
  small Lustre with its own defaults, like one at a site, in about half
  the time.

```bash
ltvm deploy-lustre bl1-single --lustre-tree <tree> --quick-mount
ltvm llmount bl1-single --quick-mount    # the build on the VM, formatted afresh
ltvm llumount bl1-single                 # takes down either kind
ltvm cluster deploy bl2 --build <tree> --quick-mount
ltvm cluster llmount bl2 --quick-mount
```

On a deploy it stands for `--mount`, so leave that out. Both reformat: the
files on the old mount are gone, unless `llmount` has `--no-format`.

## Which one to use

| You want to | Use |
|---|---|
| Edit, rebuild and run a reproducer, over and over | `--quick-mount` |
| Look at how Lustre behaves with its default settings | `--quick-mount` |
| Run `sanity.sh`, `auster` or one subtest by hand in the VM | `--mount` |
| Use `test-framework.sh` functions (`fail`, `stop`, `replay_barrier`) | `--mount` |
| Run suites with `ltvm suite run`, `queue` or `flake` | neither; they mount for themselves, over whatever is there |
| Time a mount, or test recovery and failover by hand | either; the quick mount has Lustre's default settings |

The quick mount takes what `--mount` does: clusters, ZFS and mixed
backends, `--ost-pi`, `--ost-count`, `--real-nids`, a separate MGT,
failover partners, `--server-only`, `--client-only`, IPv6. It refuses
`--fstype wbcfs`, and one node of a cluster: give it the cluster.

If a bug shows with one mount and not with the other, suspect the
settings below before the code.

## What is different

The targets are at `/mnt/lustre-mds1`, `/mnt/lustre-ost1` and so on, and
the client at `/mnt/lustre`, either way. They are formatted with the same
features, block size, `sys.timeout` and identity upcall. These settings
differ (2.18, every parameter compared):

| | `--mount` | `--quick-mount` |
|---|---|---|
| Debug mask | adds `super dlmtrace rpctrace vfstrace` | Lustre's default |
| `jobid_var` | `procname_uid` | `disable` |
| CPU partitions | 2 | Lustre's own choice |
| Wrong grant count on a server | LBUG (`lbug_on_grant_miscount`) | message |
| Recovery of a client on the server's node (`local_recovery`) | on | off |
| Hash of new striped directories | `crush` | `fnv_1a_64` |
| Object sequence width | small, so that it rolls over | Lustre's default |
| Device under each target | dm-flakey, `/dev/mapper/ost1_flakey` | the disk, `/dev/vdc` |
| `obdecho` | loaded | not loaded |

So for a debug log of a reproducer, set the mask yourself first:

```bash
ltvm vm exec bl1-single 'lctl set_param debug=+rpctrace+dlmtrace+vfstrace debug_mb=1000'
```

Without dm-flakey the framework's simulated power cut (`replay_barrier`)
does not work. To remount a target by hand, use the disk:
`mount -t lustre_tgt /dev/vdc /mnt/lustre-ost1` (`mount` shows which).

`sanity.sh` does start on a quick mount and simple subtests pass, but the
settings above are not what its subtests were written for, so do not
judge a failure from there.

With failover partners expect less of a gain. Targets that two nodes
share have multi-mount protection, and each mount of one waits about 6 s
for it, either way.

## When it fails

It stops at the first step that fails, with that step's own output and a
line starting `error: quick mount: <node>:`. What was mounted stays mounted;
`ltvm llumount`, or the next deploy, takes it down. `warning: <node>:
the MDTs have N of M connections after 30 s` means that an MDT there did
not reach every other target, so the client mount that follows may wait or
hang: look at `lctl get_param osp.*.state` on that node.

`cannot load the server modules` on a client-only target or build is
right: there are no servers to format there.
