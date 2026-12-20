"""CPU and NUMA placement of Windows QEMU processes from WSL."""

from __future__ import annotations

import functools
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass

from . import l3_bind, vcpu_pin, whpx
from .vm_state import VMInfo

# SYSTEM_CPU_SET_INFORMATION uses byte indices local to each processor group.
_TOPOLOGY = r"""
$ErrorActionPreference = 'Stop'
$sig = @'
[DllImport("kernel32.dll", SetLastError=true)]
public static extern bool GetSystemCpuSetInformation(
    IntPtr info, uint len, out uint ret, IntPtr proc, uint flags);
[DllImport("kernel32.dll", SetLastError=true)]
public static extern bool GetNumaHighestNodeNumber(out uint node);
'@
$k = Add-Type -MemberDefinition $sig -Name Placement -Namespace Ltvm -PassThru
$node = [uint32]0
if (!$k::GetNumaHighestNodeNumber([ref]$node)) { throw 'GetNumaHighestNodeNumber failed' }
"node $node"
$len = [uint32]0
$nullPtr = [IntPtr]::Zero
[void]$k::GetSystemCpuSetInformation($nullPtr, 0, [ref]$len, $nullPtr, 0)
$buf = [Runtime.InteropServices.Marshal]::AllocHGlobal([int]$len)
try {
    if (!$k::GetSystemCpuSetInformation($buf, $len, [ref]$len, $nullPtr, 0)) {
        throw 'GetSystemCpuSetInformation failed'
    }
    $m = [Runtime.InteropServices.Marshal]
    for ($off = 0; $off -lt $len; $off += $size) {
        $size = $m::ReadInt32($buf, $off)
        if ($m::ReadInt32($buf, $off + 4) -ne 0) { continue }
        $group = $m::ReadInt16($buf, $off + 12)
        $cpu = $m::ReadByte($buf, $off + 14)
        $core = $m::ReadByte($buf, $off + 15)
        $llc = $m::ReadByte($buf, $off + 16)
        $numa = $m::ReadByte($buf, $off + 17)
        "cpu $group $cpu $core $llc $numa"
    }
} finally {
    [Runtime.InteropServices.Marshal]::FreeHGlobal($buf)
}
"""
_PLACEMENT_ERRORS = (whpx.WhpxError, OSError, subprocess.TimeoutExpired)


@dataclass(frozen=True)
class Cpu:
    group: int
    index: int
    core: int
    llc: int
    node: int


@functools.cache
def topology() -> tuple[int, list[Cpu]]:
    lines = whpx.powershell(_TOPOLOGY, timeout=10).splitlines()
    try:
        highest = int(
            next(s.split()[1] for s in lines if s.startswith("node "))
        )
        cpus = [
            Cpu(*map(int, s.split()[1:])) for s in lines if s.startswith("cpu ")
        ]
        if cpus:
            return highest, cpus
    except (ValueError, TypeError, StopIteration):
        pass
    raise whpx.WhpxError("no Windows CPU topology returned")


def host_node_problem(node: int) -> str | None:
    if node < 0:
        return None
    try:
        highest, cpus = topology()
    except _PLACEMENT_ERRORS as e:
        return f"--host-node {node}: cannot read Windows NUMA topology: {e}"
    if highest == 0 and {cpu.node for cpu in cpus} == {0}:
        if node == 0:
            return None
        return f"--host-node {node}: Windows has only NUMA node 0"
    return (
        f"--host-node {node}: WHPX ltvm supports host node 0 on single-node "
        "Windows hosts. QEMU for Windows cannot bind guest RAM to a NUMA node"
    )


def _busy() -> dict[int, float]:
    """Windows' sampled CPU load in processor group 0."""
    try:
        text = whpx.powershell(
            "Get-CimInstance Win32_PerfFormattedData_Counters_ProcessorInformation "
            "| Where-Object Name -Match '^0,[0-9]+$' "
            '| ForEach-Object { "$($_.Name.Substring(2)) $($_.PercentProcessorTime)" }',
            timeout=10,
        )
        return {
            int(cpu): int(pct) / 100
            for cpu, pct in map(str.split, text.splitlines())
        }
    except (*_PLACEMENT_ERRORS, ValueError):
        return {}


def plan_for(vm: VMInfo) -> vcpu_pin.Plan | l3_bind.Choice | None:
    pin = vcpu_pin.site_default() if vm.pin is None else vm.pin
    l3 = l3_bind.site_default() if vm.l3_bind is None else vm.l3_bind
    if not (pin or l3):
        return None
    try:
        _highest, cpus = topology()
        if {cpu.group for cpu in cpus} != {0}:
            raise whpx.WhpxError(
                "placement requires a single Windows processor group"
            )
    except _PLACEMENT_ERRORS as e:
        if pin or vm.l3_bind:
            print(
                f"warning: {vm.name}: CPU placement unavailable: {e}",
                file=sys.stderr,
            )
        return None

    nodes = {c.index: c.node for c in cpus}
    fast = whpx.fast_core_mask()
    if pin:
        by_core: dict[int, list[int]] = defaultdict(list)
        for c in cpus:
            by_core[c.core].append(c.index)
        cores = [tuple(sorted(siblings)) for siblings in by_core.values()]
        held = vcpu_pin.held_cpus(vm.name, vm.backend)
        busy = _busy()
        if fast:
            for c in cpus:
                if not fast & (1 << c.index):
                    busy[c.index] = busy.get(c.index, 0) + 2
        plan = vcpu_pin.choose(vm.vcpus, cores, nodes, held, busy, vm.host_node)
        if isinstance(plan, vcpu_pin.Plan):
            return plan
        print(
            f"warning: {vm.name} starts without vCPU pinning: {plan}",
            file=sys.stderr,
        )

    if not l3:
        return None
    by_cache: dict[int, list[int]] = defaultdict(list)
    for c in cpus:
        by_cache[c.llc].append(c.index)
    if len(by_cache) < 2:
        if vm.l3_bind:
            print(
                f"note: {vm.name}: Windows has one L3 cache group",
                file=sys.stderr,
            )
        return None

    groups = sorted(tuple(sorted(g)) for g in by_cache.values())
    choice = l3_bind.choose(
        vm.vcpus,
        groups,
        l3_bind.group_load(vm.name, groups, vm.backend),
        _busy(),
        nodes,
        vm.host_node,
    )
    if isinstance(choice, l3_bind.Choice):
        fast_cpus = tuple(c for c in choice.cpus if fast & (1 << c))
        if len(fast_cpus) >= vm.vcpus:
            return l3_bind.Choice(fast_cpus, choice.node)
        return choice
    if vm.l3_bind:
        print(f"note: {vm.name} is not L3 bound: {choice}", file=sys.stderr)
    return None


# QMP's vCPU IDs are Windows thread IDs. Check the owner before touching
# them, since Windows may reuse an ID after a thread exits.
_AFFINITY = r"""
$ErrorActionPreference = 'Stop'
$sig = @'
[DllImport("kernel32.dll", SetLastError=true)]
public static extern IntPtr OpenThread(uint access, bool inherit, uint id);
[DllImport("kernel32.dll", SetLastError=true)]
public static extern uint GetProcessIdOfThread(IntPtr thread);
[DllImport("kernel32.dll", SetLastError=true)]
public static extern UIntPtr SetThreadAffinityMask(IntPtr thread, UIntPtr mask);
[DllImport("kernel32.dll", SetLastError=true)]
public static extern bool CloseHandle(IntPtr handle);
'@
$k = Add-Type -MemberDefinition $sig -Name Affinity -Namespace Ltvm -PassThru
$original = $p.ProcessorAffinity
$changed = @{}
try {
    $bytes = [BitConverter]::GetBytes($processMask)
    $p.ProcessorAffinity = [IntPtr][BitConverter]::ToInt64($bytes, 0)
    $access = 0x0800 -bor 0x0020  # THREAD_QUERY_LIMITED_INFORMATION | THREAD_SET_INFORMATION
    foreach ($thread in $p.Threads) {
        $id = $thread.Id
        $mask = $otherMask
        if ($vcpuMasks.ContainsKey($id)) { $mask = $vcpuMasks[$id] }
        $h = $k::OpenThread($access, $false, $id)
        if ($h -eq [IntPtr]::Zero) { continue }
        if ($k::GetProcessIdOfThread($h) -ne $p.Id) {
            [void]$k::CloseHandle($h)
            continue
        }
        $old = $k::SetThreadAffinityMask($h, [UIntPtr]$mask)
        if ($old -eq [UIntPtr]::Zero) {
            [void]$k::CloseHandle($h)
            throw "SetThreadAffinityMask failed for thread $id"
        }
        $changed[$id] = @($h, $old)
    }
    foreach ($id in $vcpuMasks.Keys) {
        if (!$changed.ContainsKey($id)) { throw "QEMU vCPU thread $id is missing" }
    }
} catch {
    $p.ProcessorAffinity = $original
    foreach ($entry in $changed.Values) {
        [void]$k::SetThreadAffinityMask($entry[0], $entry[1])
    }
    throw
} finally {
    foreach ($entry in $changed.Values) { [void]$k::CloseHandle($entry[0]) }
}
"""


def _mask(cpus: list[int] | tuple[int, ...]) -> str:
    # ProcessorAffinity takes a signed IntPtr, and SetThreadAffinityMask
    # takes an unsigned pointer. Preserve bit 63 in both APIs.
    value = sum(1 << c for c in cpus)
    return f"[Convert]::ToUInt64('{value:X}', 16)"


def apply(vm: VMInfo, plan: vcpu_pin.Plan | l3_bind.Choice) -> bool:
    p = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$p = Get-Process -Id {vm.backend_pid}\n"
    )
    cpus = vcpu_pin.format_cpulist(plan.cpus)
    try:
        if vm.backend_pid <= 0:
            raise whpx.WhpxError("Windows QEMU PID is unknown")
        if isinstance(plan, l3_bind.Choice):
            whpx.powershell(
                p + f"$mask = {_mask(plan.cpus)}\n"
                "$p.ProcessorAffinity = [IntPtr][BitConverter]::ToInt64("
                "[BitConverter]::GetBytes($mask), 0)"
            )
            vm.update_l3_cpus(cpus)
            print(
                f"{vm.name}: QEMU bound to {l3_bind.describe(plan.cpus, plan.node)}"
            )
            return True
        tids = vcpu_pin.vcpu_threads(vm)
        if len(set(tids)) != len(plan.vcpu_cpus):
            raise whpx.WhpxError(f"QMP returned {len(tids)} vCPU thread IDs")
        mapping = "; ".join(
            f"{tid} = ({_mask((cpu,))})"
            for tid, cpu in zip(tids, plan.vcpu_cpus, strict=True)
        )
        whpx.powershell(
            p + f"$processMask = {_mask(plan.cpus)}\n"
            f"$otherMask = {_mask(plan.rest)}\n$vcpuMasks = @{{{mapping}}}\n"
            + _AFFINITY,
            timeout=10,
        )
    except (*_PLACEMENT_ERRORS, RuntimeError, ValueError, KeyError) as e:
        print(
            f"warning: {vm.name}: could not apply CPU placement: {e}",
            file=sys.stderr,
        )
        return False
    vm.update_pin_cpus(cpus)
    print(
        f"{vm.name}: vCPUs pinned to host CPUs "
        f"{','.join(map(str, plan.vcpu_cpus))}, QEMU's other threads to "
        f"{vcpu_pin.format_cpulist(plan.rest)}"
    )
    return True
