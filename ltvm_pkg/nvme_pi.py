"""Stable device names and mount verification for NVMe PI OSTs."""

from __future__ import annotations

import hashlib
import shlex

from .vm_net import run_ssh


def layout_problem(mode: str, osts: int) -> str | None:
    if mode not in ("512", "4096", "mixed"):
        return "--ost-pi wants 512, 4096 or mixed"
    if osts < (2 if mode == "mixed" else 1):
        return f"--ost-pi {mode} requires {'at least two OSTs' if mode == 'mixed' else 'an OST'}"
    return None


def interval(mode: str, ost: int) -> int:
    if mode == "mixed":
        return 4096 if ost % 2 else 512
    return int(mode)


def serial(vm: str, ost: int) -> str:
    digest = hashlib.blake2s(f"{vm}:{ost}".encode(), digest_size=8)
    return "ltpi" + digest.hexdigest()


def device(vm: str, ost: int) -> str:
    return f"/dev/disk/by-id/nvme-QEMU_NVMe_Ctrl_{serial(vm, ost)}_1"


def config_lines(vm: str, ost: int, mode: str, facet: int) -> list[str]:
    return [
        f"OSTDEV{facet}={device(vm, ost)}",
        f"LTVM_PI_INTERVAL[{facet}]={interval(mode, ost)}",
    ]


def require_devices(ip: str, vm: str, osts: int) -> None:
    paths = " ".join(device(vm, n) for n in range(1, osts + 1))
    result = run_ssh(
        ip,
        f"""for path in {paths}; do
    if [[ ! -b "$path" ]]; then
        echo "NVMe PI namespace $path is missing" >&2
        exit 1
    fi
done""",
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(f"{vm}: {result.stderr.strip()}")


FLAKEY_CONFIG = (
    "export FLAKEY=false",
    'replay_barrier() { skip_env "replay_barrier requires dm-flakey"; }',
    'replay_barrier_nodf() { replay_barrier "$@"; }',
    'replay_barrier_nosync() { replay_barrier "$@"; }',
)


def suite_problem(suite: str) -> str | None:
    normalized = suite.replace("-", "_")
    if (
        normalized.startswith(("replay_", "recovery_"))
        or normalized == "recovery"
    ):
        return (
            f"{suite} requires dm-flakey, which is disabled on NVMe PI shapes"
        )
    return None


# Executed after setup by auster, or after llmount with the same framework
# configuration. Check the mounted source as well as the namespace itself.
_DEVICE_CHECK = r"""
device=$(readlink -e -- "$1") || exit 1
source=$(findmnt -nro SOURCE --mountpoint "$2") || exit 1
if [[ $(readlink -e -- "$source") != "$device" ]]; then
    echo "$2 mounted $source, expected $device" >&2
    exit 1
fi
integrity=/sys/block/${device##*/}/integrity
format=$(cat "$integrity/format") || exit 1
interval=$(cat "$integrity/protection_interval_bytes") || exit 1
if [[ $format != T10-DIF-TYPE1-CRC || $interval != "$3" ]]; then
    echo "$device has $format at $interval bytes, expected T10-DIF-TYPE1-CRC at $3 bytes" >&2
    exit 1
fi
echo "$device $format $interval"
"""


def mount_check(*, server_only: bool = False) -> str:
    checksums = (
        ""
        if server_only
        else r"""
    suffix=512
    [[ $expected == 4096 ]] && suffix=4K
    types=$("$LCTL" get_param -n "osc.${target}-osc-[^mM]*.checksum_type") || {
        echo "NVMe PI $target: could not read client checksum_type" >&2
        exit 1
    }
    while IFS= read -r type; do
        if [[ ! $type =~ \[t10(crc|ip)${suffix}\] ]]; then
            echo "NVMe PI $target: expected active T10 for $expected bytes, got $type" >&2
            exit 1
        fi
    done <<< "$types"
    echo "NVMe PI $target: $types"
"""
    )
    return (
        r"""
(
if (( ${#LTVM_PI_INTERVAL[@]} == 0 )); then
    echo "NVMe PI: no OSTs configured in cfg/local.sh" >&2
    exit 1
fi
for n in "${!LTVM_PI_INTERVAL[@]}"; do
    facet=ost$n
    expected=${LTVM_PI_INTERVAL[n]}
    disk=OSTDEV$n
    printf -v target '%s-OST%04x' "$FSNAME" "$(facet_index "$facet")"
    if ! do_facet_vp "$facet" bash -c """
        + shlex.quote(_DEVICE_CHECK)
        + r""" ltvm-pi "${!disk}" "$(facet_mntpt "$facet")" "$expected"; then
        echo "NVMe PI $target: direct mount or block integrity check failed for ${!disk}" >&2
        exit 1
    fi
"""
        + checksums
        + "done\n) || exit 1\n"
    )


def verify_mount(ip: str, libdir: str, *, server_only: bool = False) -> str:
    result = run_ssh(
        ip,
        f"cd {shlex.quote(libdir)}/tests || exit 1\n"
        f"export LUSTRE={shlex.quote(libdir)}\n"
        ". ./test-framework.sh\n"
        "init_test_env >/dev/null || exit 1\n"
        'OST_INDICES=($(hostlist_expand "$OST_INDEX_LIST"))\n'
        + mount_check(server_only=server_only),
        timeout=60,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip() or "NVMe PI mount check failed"
        )
    return str(result.stdout).strip()
