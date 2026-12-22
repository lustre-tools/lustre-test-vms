"""Kernel command-line values for explicit extra-NIC networks."""

from __future__ import annotations

from ipaddress import ip_network

from .vm_state import PREFIX_LEN, PREFIX_LEN6, VMInfo


def prefixes(vm: VMInfo, *, ipv6: bool = False) -> str:
    """Keep each saved address aligned with its NIC's requested prefix."""
    addresses = vm.nic_ip6s if ipv6 else vm.nic_ips
    default = PREFIX_LEN6 if ipv6 else PREFIX_LEN
    result = []
    for index in range(len(addresses)):
        # Older records may have incomplete NIC metadata; keep their default.
        subnet = ""
        if index < len(vm.nics):
            nic = vm.nics[index]
            subnet = nic.subnet6 if ipv6 else nic.subnet
        result.append(str(ip_network(subnet).prefixlen if subnet else default))
    return ",".join(result)


def fork_nics(vm: VMInfo) -> str:
    """The NIC parameters of a cluster fork: eth1 is its private segment,
    and the VM's extra NICs follow it.  LNet runs where an ordinary VM has
    it, with eth1 in the place of eth0."""
    entries, nets = [], [nic.net for nic in vm.nics]
    for nic in vm.nics:
        entry = nic.cmdline_entry()
        # An unnamed tcp NIC beside --shmrdma stays out of LNet.
        entries.append(
            "none" if vm.shmrdma and entry == "tcp" and not nic.net else entry
        )
    eth1 = "shmrdma" if vm.shmrdma else "none" if vm.nics else "tcp"
    args = f" fc_nics={','.join([eth1, *entries])}"
    args += f" fc_nic_ips={','.join([vm.ip, *vm.nic_ips])} fc_nic_prefixes=24"
    if vm.nics:
        args += "," + prefixes(vm)
        args += f" fc_nic_ip6s=,{','.join(vm.nic_ip6s)}"
        args += f" fc_nic_ip6_prefixes=,{prefixes(vm, ipv6=True)}"
    return args + (f" fc_nic_nets=,{','.join(nets)}" if any(nets) else "")


def network_names(vm: VMInfo) -> str:
    """Return the parallel name parameter only for explicitly named NICs."""
    if not any(nic.net for nic in vm.nics):
        # Omit the new parameter so existing VM command lines stay unchanged.
        return ""
    return " fc_nic_nets=" + ",".join(nic.net for nic in vm.nics)
