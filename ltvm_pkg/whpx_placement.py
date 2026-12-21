"""CPU and NUMA placement of Windows QEMU processes from WSL."""

from __future__ import annotations

import contextlib
import functools
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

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
[DllImport("kernel32.dll", SetLastError=true)]
public static extern bool GetLogicalProcessorInformationEx(
    int relation, IntPtr info, ref uint len);
'@
$k = Add-Type -MemberDefinition $sig -Name Placement -Namespace Ltvm -PassThru
$node = [uint32]0
if (!$k::GetNumaHighestNodeNumber([ref]$node)) { throw 'GetNumaHighestNodeNumber failed' }
"node $node"
$len = [uint32]0
$nullPtr = [IntPtr]::Zero
$m = [Runtime.InteropServices.Marshal]
# RelationCache. Offsets are from SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX
# and CACHE_RELATIONSHIP on 64-bit Windows.
[void]$k::GetLogicalProcessorInformationEx(2, $nullPtr, [ref]$len)
$buf = $m::AllocHGlobal([int]$len)
$l3 = @{}
try {
    if (!$k::GetLogicalProcessorInformationEx(2, $buf, [ref]$len)) {
        throw 'GetLogicalProcessorInformationEx(RelationCache) failed'
    }
    for ($off = 0; $off -lt $len; $off += $size) {
        $size = $m::ReadInt32($buf, $off + 4)
        if ($m::ReadByte($buf, $off + 8) -ne 3) { continue }
        # Older Windows headers have one GroupMask and no GroupCount.
        $count = [Math]::Max(1, $m::ReadInt16($buf, $off + 38))
        for ($i = 0; $i -lt $count; $i++) {
            $entry = $off + 40 + 16 * $i
            $mask = $m::ReadInt64($buf, $entry)
            $group = $m::ReadInt16($buf, $entry + 8)
            for ($cpu = 0; $cpu -lt 64; $cpu++) {
                if ($mask -band ([int64]1 -shl $cpu)) {
                    $l3[(64 * $group + $cpu)] = $off
                }
            }
        }
    }
} finally {
    $m::FreeHGlobal($buf)
}
$len = [uint32]0
[void]$k::GetSystemCpuSetInformation($nullPtr, 0, [ref]$len, $nullPtr, 0)
$buf = [Runtime.InteropServices.Marshal]::AllocHGlobal([int]$len)
try {
    if (!$k::GetSystemCpuSetInformation($buf, $len, [ref]$len, $nullPtr, 0)) {
        throw 'GetSystemCpuSetInformation failed'
    }
    for ($off = 0; $off -lt $len; $off += $size) {
        $size = $m::ReadInt32($buf, $off)
        if ($m::ReadInt32($buf, $off + 4) -ne 0) { continue }
        $group = $m::ReadInt16($buf, $off + 12)
        $cpu = $m::ReadByte($buf, $off + 14)
        $core = $m::ReadByte($buf, $off + 15)
        $llc = $l3[(64 * $group + $cpu)]
        if ($null -eq $llc) { $llc = -1 }
        $numa = $m::ReadByte($buf, $off + 17)
        $eff = $m::ReadByte($buf, $off + 18)
        "cpu $group $cpu $core $llc $numa $eff"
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
    efficiency: int = 0

    @property
    def number(self) -> int:
        return self.group * 64 + self.index


def _parse_topology(text: str) -> tuple[int, list[Cpu]]:
    lines = text.splitlines()
    try:
        highest = int(
            next(s.split()[1] for s in lines if s.startswith("node "))
        )
        cpus = [
            Cpu(*map(int, s.split()[1:])) for s in lines if s.startswith("cpu ")
        ]
        indices = {(c.group, c.index) for c in cpus if 0 <= c.index < 64}
        if cpus and len(indices) == len(cpus):
            return highest, cpus
    except (ValueError, TypeError, IndexError, StopIteration):
        pass
    raise whpx.WhpxError("no Windows CPU topology returned")


_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


@functools.cache
def topology() -> tuple[int, list[Cpu]]:
    # The WSL boot ID invalidates the cache across Windows reboots too.
    cache = whpx.store() / "cpu-topology-l3"
    boot_id = ""
    with contextlib.suppress(OSError, UnicodeError, whpx.WhpxError):
        boot_id = _BOOT_ID.read_text().strip()
        cached_boot, _, text = cache.read_text().partition("\n")
        if boot_id and boot_id == cached_boot:
            return _parse_topology(text)

    text = whpx.powershell(_TOPOLOGY, timeout=10)
    result = _parse_topology(text)
    if boot_id:
        with (
            contextlib.suppress(OSError),
            tempfile.TemporaryDirectory(
                prefix=".cpu-topology-", dir=cache.parent
            ) as scratch,
        ):
            tmp = Path(scratch) / cache.name
            tmp.write_text(f"{boot_id}\n{text}")
            tmp.chmod(0o644)
            tmp.replace(cache)
    return result


def host_node_problem(node: int) -> str | None:
    if node < 0:
        return None
    try:
        highest, cpus = topology()
    except _PLACEMENT_ERRORS as e:
        return f"--host-node {node}: cannot read Windows NUMA topology: {e}"
    if highest == 0 and node == 0:
        return None
    if node >= 128 or node not in {cpu.node for cpu in cpus}:
        return f"--host-node {node}: Windows has no supported NUMA node {node} with CPUs"
    if "win32-numa" not in whpx.qemu_features():
        return f"--host-node {node}: the Windows QEMU bundle needs win32-numa"
    return None


_CPU_LOAD = r"""
$ErrorActionPreference = 'Stop'
$sig = '[DllImport("ntdll.dll")]
public static extern int NtQuerySystemInformation(uint kind, IntPtr buffer,
                                                  uint length, out uint needed);'
$k = Add-Type -MemberDefinition $sig -Name CpuLoad -Namespace Ltvm -PassThru
$m = [Runtime.InteropServices.Marshal]
$stride = 48 # SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION on x64
$len = $stride * $cpuCount
$buf = $m::AllocHGlobal($len)
function Read-Sample {
    $needed = [uint32]0
    # SystemProcessorPerformanceInformation
    if ($k::NtQuerySystemInformation(8, $buf, $len, [ref]$needed) -ne 0 -or $needed -ne $len) {
        throw 'Could not read per-CPU time'
    }
    for ($off = 0; $off -lt $len; $off += $stride) {
        $m::ReadInt64($buf, $off)
        $m::ReadInt64($buf, $off + 8) + $m::ReadInt64($buf, $off + 16)
    }
}
try {
    $a = @(Read-Sample)
    Start-Sleep -Milliseconds 100
    $b = @(Read-Sample)
    for ($i = 0; $i -lt $cpuCount; $i++) {
        $off = 2 * $i
        $idle = $b[$off] - $a[$off]
        $total = $b[$off + 1] - $a[$off + 1]
        if ($total -gt 0) { "$i $([int](100 * (1 - $idle / $total)))" }
    }
} finally {
    $m::FreeHGlobal($buf)
}
"""


def _busy(cpus: list[Cpu]) -> dict[int, float]:
    """Windows' sampled CPU load in processor group 0."""
    if {c.index for c in cpus} != set(range(len(cpus))):
        return {}
    try:
        text = whpx.powershell(
            f"$cpuCount = {len(cpus)}\n" + _CPU_LOAD, timeout=5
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
    except _PLACEMENT_ERRORS as e:
        if pin or vm.l3_bind:
            print(
                f"warning: {vm.name}: CPU placement unavailable: {e}",
                file=sys.stderr,
            )
        return None

    nodes = {c.number: c.node for c in cpus}
    fast = whpx.fast_core_mask()
    single_group = {cpu.group for cpu in cpus} == {0}
    busy = _busy(cpus) if single_group else {}
    if pin and single_group:
        by_core: dict[int, list[int]] = defaultdict(list)
        for c in cpus:
            by_core[c.core].append(c.index)
        cores = [tuple(sorted(siblings)) for siblings in by_core.values()]
        held = vcpu_pin.held_cpus(vm.name, vm.backend)
        rank = dict(busy or {})
        if fast:
            for c in cpus:
                if not fast & (1 << c.index):
                    rank[c.index] = rank.get(c.index, 0) + 2
        plan = vcpu_pin.choose(vm.vcpus, cores, nodes, held, rank, vm.host_node)
        if isinstance(plan, vcpu_pin.Plan):
            return plan
        print(
            f"warning: {vm.name} starts without vCPU pinning: {plan}",
            file=sys.stderr,
        )

    if pin and not single_group:
        print(
            f"warning: {vm.name}: --pin requires one Windows processor group",
            file=sys.stderr,
        )
    if not l3:
        return None
    by_cache: dict[int, list[int]] = defaultdict(list)
    for c in cpus:
        if c.llc >= 0:
            by_cache[c.llc].append(c.number)
    if not by_cache or (len(by_cache) == 1 and not vm.l3_bind):
        if vm.l3_bind:
            print(
                f"note: {vm.name}: Windows reports no L3 cache", file=sys.stderr
            )
        return None

    groups = sorted(tuple(sorted(g)) for g in by_cache.values())
    choice = l3_bind.choose(
        vm.vcpus,
        groups,
        l3_bind.group_load(vm.name, groups, vm.backend),
        busy,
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


_L3_AFFINITY = r"""
$ErrorActionPreference = 'Stop'
$code = @'
using System;
using System.Runtime.InteropServices;
public static class LtvmL3 {
    [StructLayout(LayoutKind.Sequential)]
    public struct GroupAffinity {
        public UIntPtr Mask;
        public UInt16 Group;
        public UInt16 Reserved0, Reserved1, Reserved2;
    }
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern IntPtr OpenThread(uint access, bool inherit, uint id);
    [DllImport("kernel32.dll")]
    public static extern uint GetProcessIdOfThread(IntPtr thread);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool SetThreadSelectedCpuSetMasks(
        IntPtr thread, GroupAffinity[] masks, ushort count);
    [DllImport("kernel32.dll")]
    public static extern bool CloseHandle(IntPtr handle);
}
'@
Add-Type -TypeDefinition $code
$masks = [LtvmL3+GroupAffinity[]]::new($groups.Count)
$i = 0
foreach ($group in $groups.Keys) {
    $mask = [LtvmL3+GroupAffinity]::new()
    $mask.Group = [uint16]$group
    $mask.Mask = [UIntPtr]$groups[$group]
    $masks[$i++] = $mask
}
$changed = @()
try {
    # THREAD_QUERY_LIMITED_INFORMATION | THREAD_SET_LIMITED_INFORMATION
    foreach ($id in $tids) {
        $h = [LtvmL3]::OpenThread(0x0c00, $false, $id)
        if ($h -eq [IntPtr]::Zero) { throw "could not open QEMU vCPU thread $id" }
        if ([LtvmL3]::GetProcessIdOfThread($h) -ne $ownerPid -or
            ![LtvmL3]::SetThreadSelectedCpuSetMasks($h, $masks, $masks.Length)) {
            [void][LtvmL3]::CloseHandle($h)
            throw "could not set CPU sets for QEMU vCPU thread $id"
        }
        $changed += $h
    }
} catch {
    foreach ($h in $changed) {
        [void][LtvmL3]::SetThreadSelectedCpuSetMasks($h, $null, 0)
    }
    throw
} finally {
    foreach ($h in $changed) { [void][LtvmL3]::CloseHandle($h) }
}
"""


def _mask(cpus: list[int] | tuple[int, ...]) -> str:
    # ProcessorAffinity takes a signed IntPtr, and SetThreadAffinityMask
    # takes an unsigned pointer. Preserve bit 63 in both APIs.
    value = sum(1 << c for c in cpus)
    return f"[Convert]::ToUInt64('{value:X}', 16)"


def set_process_affinity(pid: int, mask: int) -> None:
    try:
        whpx._host_tool(
            "affinity", str(pid), f"{mask:X}", timeout=10, build=False
        )
        return
    except _PLACEMENT_ERRORS:
        pass
    whpx.powershell(
        "$ErrorActionPreference = 'Stop'\n"
        f"$p = Get-Process -Id {pid}\n"
        f"$mask = [Convert]::ToUInt64('{mask:X}', 16)\n"
        "$p.ProcessorAffinity = [IntPtr][BitConverter]::ToInt64("
        "[BitConverter]::GetBytes($mask), 0)",
        timeout=10,
    )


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
            l3_tids = sorted(set(vcpu_pin.vcpu_threads(vm)))
            if not l3_tids:
                raise whpx.WhpxError("QMP returned no vCPU threads")
            by_group: dict[int, list[int]] = defaultdict(list)
            for cpu in plan.cpus:
                group, index = divmod(cpu, 64)
                by_group[group].append(index)
            masks = "; ".join(
                f"{group} = ({_mask(indices)})"
                for group, indices in sorted(by_group.items())
            )
            whpx.powershell(
                f"$ownerPid = {vm.backend_pid}\n"
                f"$tids = @({','.join(map(str, l3_tids))})\n"
                f"$groups = @{{{masks}}}\n" + _L3_AFFINITY,
                timeout=10,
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
