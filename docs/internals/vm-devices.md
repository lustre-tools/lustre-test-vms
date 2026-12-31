# NUMA, NICs and nesting in the guest

Read this before changing `numa_dist.py`, `nic_spec.py`, the other
`nic_*.py` files, or `--numa-*`, `--nic`, `--eth0-speed` and
`--nesting`.  RDMA and the shared-memory switch are in
[docs/SHMRDMA.md](../SHMRDMA.md), SoftRoCE in
[docs/SOFTROCE_SETUP.md](../SOFTROCE_SETUP.md).

## NUMA nodes

`--numa-nodes N` (`create`, `cluster create`, `vm set`) is `NUMA_NODES`
in the `.info` file, and `qemu_run.smp_args()` turns it into `-smp
V,sockets=N,cores=V/N`, one `memory-backend-ram` and one `-numa node`
per node at every start: equal vCPUs (N must divide them) and memory in
2 MB units, the last node taking the remainder so the backends sum to
`-m`.  For Lustre CPT testing; works under KVM and HVF, x86_64 and
aarch64.

### Distances

`--numa-dist MATRIX` or `--numa-dist-file FILE` (same three commands;
`vm set --numa-dist default` drops it) is the distance table, `NUMA_DIST`
in the `.info` in `numa_dist.format_matrix` form (`10,15;15,10`), and
`smp_args` adds one `-numa dist,src=S,dst=D,val=V` for every
off-diagonal entry.  All of them, because QEMU fills in only the reverse
of a missing pair, which is wrong for an asymmetric table, and real ones
are asymmetric.  The file is `numactl -H` output, or only its `node
distances:` block (`numa_dist.parse_numactl`).  `numa_dist.problem`
refuses a table that is not N x N, a diagonal other than 10, and an
off-diagonal value outside 11-255: QEMU takes 10 there, but the guest
kernel then drops the whole table and uses 10/20.  `vm set` with a new
`--numa-nodes` refuses a stored table that no longer fits.  `cluster
create` reads the file once and passes `--numa-dist=<table>` to each
node.  VM-proven 2026-11-03 on aarch64 HVF: the six-node asymmetric
table in `tests/fixtures/numa/numactl-6node.txt` comes back exactly from
the guest's `numactl -H`.

## Extra NICs

`--nic TYPE[:key=value,...]` (`create`, `cluster create`) is parsed
once, by `nic_spec.NicSpec.parse`, into a frozen `NicSpec`;
`VMInfo.nics` holds those, and `NICS=` in the `.info` file holds their
`str()`, which parses back to the same spec.  A key is one `_KEYS` entry
(field, NIC types that take it, converter); an unknown key, a key the
type does not take, or one given twice is refused.  A type may name a
positional key: `passthrough:0000:85:00.1` is
`passthrough:bdf=0000:85:00.1`, and `str()` writes the positional form,
so an older ltvm still reads the `.info`.  The guest's `fc_nics=` keeps
its old `TYPE[;BDF]` entries (`NicSpec.cmdline_entry`); a key the guest
needs goes in a parallel `fc_*` parameter of its own, so an older image
ignores it rather than misreading `fc_nics`.  `cluster create` parses
the specs before it makes any node and hands each node the canonical
spelling.

### Link speed

Every virtio-net NIC gets `speed=N,duplex=full`
(`nic_spec.speed_device_opts`), 100000 Mbps unless the NIC's `speed=`
key or eth0's `--eth0-speed` (`ETH0_SPEED` in the `.info`) says
otherwise; 0 or `none` emits nothing, so the guest reports Unknown.
socklnd sizes `conns_per_peer` from the ethtool speed and uses 1 for a
NIC with none.  None in `NicSpec.speed` and `VMInfo.eth0_speed` means
the default, so an older `.info` gets it at its next start. Passthrough
takes no key: a real device reports its own.  Nor does shmnet: the
daemon does not offer `VIRTIO_NET_F_SPEED_DUPLEX`, so its NICs report
Unknown and socklnd uses one connection per peer unless `conns_per_peer`
is set by hand.

### NUMA node of a NIC

`--nic tcp:node=N` (also softroce, shmnet and shmrdma; not passthrough,
whose device need not be ethN) gives the NIC's PCI device guest NUMA
node N.  `nic_spec.numa_problem` refuses a node outside `--numa-nodes`
at create, cluster create and `vm set` (a smaller `--numa-nodes`).  The
host passes `fc_nic_numa=` (one entry per extra NIC, empty for none,
omitted when no NIC has a node) and rc.local, before any extra NIC gets
an address, writes the node to `/sys/bus/pci/devices/<bdf>/numa_node`,
unbinds and rebinds the driver (the new netdev takes the device's node,
which is what LNet's `dev cpt` reads), then `udevadm settle`s.  The
kernel logs "[Firmware Bug]: Overriding NUMA node" and sets taint W. An
address added while NetworkManager was still taking over a rebound NIC
went missing once, hence rebind-all-then-settle.  Create and start read
the nodes back over ssh (`_check_nic_numa`) and warn when an image built
before `fc_nic_numa` ignored them.

Why not `pxb-pcie,numa_node=N`, the QEMU way: tried 2026-11-03 on
aarch64 HVF.  ltvm boots aarch64 with a device tree, and a DT kernel
sees the pxb host bridges as plain endpoints and never scans the buses
behind them, so the NICs vanish.  With UEFI (`-bios
edk2-aarch64-code.fd`) the guest boots ACPI and does see the right
`numa_node`, but that changes the boot path of every aarch64 VM, and
the pxb buses enumerate before bus 0, so eth0 is no longer the mgmt
NIC.  x86 q35 boots ACPI through SeaBIOS and pxb may work there; it is
untested, so both arches use the guest path.

## Nested KVM on Apple Silicon

Off unless asked for, since with EL2 sanity takes 40% longer and three
times the host CPU.  `create --nesting`, `cluster create --nesting` and
`vm set --nesting on` save `NESTING=1` in the VM's `.info` file;
`DISABLE_NESTING` is the WHPX opt-out.  `accel_options` then checks the
host's EL2 capability and the QEMU at boot (macOS 15+, M3 or later, QEMU
11.1+) and warns when the guest cannot have it.  Such a guest runs on
Apple's GIC.  Inside an Apple-hosted Linux VM, `qemu_machine_for_arch`
gives KVM guests `its=off` (`vm_state._nested_kvm_on_apple`). This uses
wired INTx to avoid a virtio interrupt hang observed under UTM's Apple
Virtualization backend. See the setup and benchmarks in
[docs/NESTED_VIRTUALIZATION.md](../NESTED_VIRTUALIZATION.md).
