# Testing the network on one VM: `--real-nids`

A Lustre node talks to itself over `0@lo`. LNet hands such a message
straight to the receiver, so on a single VM no socklnd or o2iblnd code
runs at all. `--real-nids` makes the node use its own NID instead. Every
RPC and bulk transfer then goes through the LND and back into the same
VM.

```bash
ltvm deploy-lustre co1-single --lustre-tree ~/lustre-release --mount --real-nids
ltvm llmount co1-single --real-nids
ltvm cluster deploy co2 --build ~/lustre-release --mount --real-nids
ltvm suite run co1-single recovery-small --real-nids --timewarp --wait
ltvm suite queue sanity recovery-small --lustre-tree ~/lustre-release --real-nids
```

`cluster llmount`, `suite flake` and `bisect` take it too. It works with
`--timewarp`, with one NIC or several, and over tcp or SoftRoCE.
Multi-Rail is not needed.

## It stays on

The option is a setting of the VM, or of every node of a cluster. Later
mounts, deploys and `suite run`s without the option keep it, and print a
line that says so. `--no-real-nids` turns it off. A VM on which an older
ltvm ran a suite with `--real-nids` may still have it on.

- A deploy needs `--mount` to turn it on, because only a mount can show
  whether the deployed Lustre uses real NIDs. Without `--mount` a deploy
  says that the setting is on, and `--no-real-nids` works.
- It is one setting for a whole cluster. A node that was made again or
  reimaged has lost it, and the next `cluster llmount` or suite run turns
  it on there and names the node. `llmount` and `deploy-lustre` of a single
  node do not take the option.
- `suite queue`, `suite flake` and `bisect` make their own VMs, where it is
  off. Give them the option each time; a queue's `--resume` keeps it.
- `ltvm export` records it for a setup that is mounted, and `ltvm import`
  then mounts the copy with them.

## What Lustre needs

The option loads LNet with `local_nid_dist_zero=0`. That parameter is
old, but it is not enough on a node that is also the MGS: the node is
registered under all its NIDs, `0@lo` included, and `LNetDist()` ranks
`0@lo` first. The deployed Lustre must have the change that ranks it last
when the parameter is 0 (LU-21736, Gerrit 73312).

With a Lustre that lacks it, a mount fails, takes Lustre down again and
puts the nodes' earlier setting back, and a suite run stops before the
suite. Both say why. Nothing tests `0@lo` by mistake.

Without a patched Lustre, this gives the same path on a test VM:

- LNet options `local_nid_dist_zero=0 lnet_peer_discovery_disabled=1`
- `MDS_MOUNT_OPTS=-onetwork=tcp0 OST_MOUNT_OPTS=-onetwork=tcp0`

`network=` keeps `0@lo` out of the list, and Lustre refuses it while
discovery is on. This turns off discovery and Multi-Rail, so ltvm does
not do it.

## What it covers

- The LND: connections, credits, bulk, retransmits, its error paths.
- LNet's send path: peers, NI choice, health, Multi-Rail.

What it does not cover:

- The NIC driver and the wire. The kernel sends traffic for its own
  address over the `lo` device, and rxe loops it back inside itself.
- Anything that needs two nodes: routing, a peer that goes away while
  the other stays up, version mismatches.

Tests that expect `0@lo` as the client's NID fail on a Lustre without the
matching test fix: sanity 154d, sanityn 76, conf-sanity 91 and 156, and
replay-single 160. replay-ost-single 13 has the same code.

## How it works

`ltvm_pkg/real_nids.py` has the setting: the file
`/etc/modprobe.d/ltvm-real-nids.conf` on each node, which is its only
record, and the commands that write it and read it.
`ltvm_pkg/mount_check.py` has the check: LNet on every node must have
loaded with the parameter at 0, no import may be on `0@lo`, and a node
with something mounted must have an import that is connected. A failover
partner that waits has none.

A mount (`lustre_mount._real_nids`) writes the file between taking the
old mount down and llmount.sh, while no Lustre module is loaded, and runs
the check after llmount.sh.

A suite run:

- `start` writes the file on every node, on or off. A run that was told
  neither `--real-nids` nor `--no-real-nids` reads it from every node
  first. llmountcleanup's module reload applies it.
- After auster's setup, the run does the same check on every node and
  keeps the answers in `real-nids` in the run directory. It fails there
  if a node has a problem or does not answer.
- `inputs.json` records `real_nids`, whether the option or the VM's
  setting turned it on. Such runs stay out of the timing store, which
  keeps the durations of ordinary runs.
- In the suite queue the option holds for the whole queue, `--resume`
  included, and it is part of a fork template's key.

## Timewarp

[Timewarp](TIMEWARP.md) may skip time only while nothing outside the VM is pending, so
an open TCP connection to another host holds the clock. It used to
treat two different addresses of the VM itself as another host. With two
NICs, Lustre's own connections then held the clock for the whole run.
Now a connection whose peer is one of the VM's own addresses does not
hold it. On recovery-small 10a, 17a, 50 and 57 with two NICs, a run
skipped 173 s instead of 7 s.

## Measured

One run each, rocky9, 4 vCPUs, December 2026:

| | `0@lo` | real NIDs |
|---|---|---|
| recovery-small, 16 subtests, timewarp | 115 s | 134 s |
| sanityn 17 to 40a, timewarp | 277 s | 349 s |
| 1 MiB direct I/O write / read, tcp | 363 / 508 MB/s | 333 / 485 MB/s |
