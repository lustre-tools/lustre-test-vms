# Shared by the nested SR-IOV and VFIO tests. Sourced by the test scripts.

nested_qemu_bin() {
    PYTHONPATH="$REPO" python3 -c '
from ltvm_pkg.qemu_config import QEMU_PREFIX, qemu_bin_dir
print(qemu_bin_dir(QEMU_PREFIX))
'
}

nested_artifacts() {
    local paths
    paths=$(cd "$REPO" && python3 - "$TARGET" "$KVER" <<'PY'
import sys

from ltvm_pkg.vm_state import resolve_os_artifacts

art = resolve_os_artifacts(sys.argv[1], kernel=sys.argv[2] or None)
print(art.kernel)
print(art.image)
PY
    ) || return
    VMLINUZ=${paths%%$'\n'*}
    BASE_IMG=${paths#*$'\n'}
    KVER=$(basename "$(dirname "$VMLINUZ")")
}

nested_whpx_start() {
    local -a args=(create "$OUTER_NAME" "$TARGET" --backend whpx
        --kernel "$KVER" --vcpus 2 --mem "$OUTER_MEM" --root-size "$1"
        --mdt-disks 0 --ost-disks 0 --no-update
        --kernel-args 'intel_iommu=on iommu=pt')
    if [[ -n "$OUTER_IP" ]]; then
        args+=(--ip "$OUTER_IP")
    fi
    (
        cd "$REPO"
        python3 - "${args[@]}" <<'PY'
import os
import runpy
import sys
from pathlib import Path

from ltvm_pkg import whpx
from ltvm_pkg.vm_state import SOCKETS

# Keep the emulated PCI devices specific to these tests. Use ltvm for
# the image, IP reservation, switch connection and Windows process.
if (SOCKETS / f"{sys.argv[2]}.info").exists():
    sys.exit(f"outer VM {sys.argv[2]} already exists")
if os.environ.get("NESTED_PCI_NEEDS_MMIO") == "1":
    if problem := whpx.host_problem():
        sys.exit(problem)
    whpx.ensure_qemu()
    if "nested-mmio" not in whpx.qemu_features():
        sys.exit("the WHPX outer VM needs a QEMU build with nested-mmio")
start = whpx.start

def start_with_pci(vm, argv, log, **kwargs):
    return start(vm, [
        *argv,
        "-device", "intel-iommu,caching-mode=on,intremap=on,eim=on",
        "-device", "pcie-root-port,id=rp1,chassis=1",
        "-device", "igb,bus=rp1,id=igb0",
    ], log, **kwargs)

whpx.start = start_with_pci
entry = str(Path("ltvm").resolve())
sys.argv[0] = entry
sys.exit(runpy.run_path(entry)["main"]())
PY
    ) || return
    OUTER_MANAGED=true
    OUTER_IP=$(cd "$REPO" && python3 -c '
import sys
from ltvm_pkg.vm_state import VMInfo
print(VMInfo.load(sys.argv[1]).ip)
' "$OUTER_NAME")
}

nested_outer_cleanup() {
    if [[ "$OUTER_MANAGED" == true ]]; then
        (
            cd "$REPO"
            ./ltvm vm console-log --no-update --lines 10000 "$OUTER_NAME" > "$WORK/console.log"
            ./ltvm destroy --no-update "$OUTER_NAME"
        )
    elif [[ "$BACKEND" == native ]]; then
        if [[ "$OUTER_STARTED" == true ]] && sudo test -f "$WORK/qemu.pid"; then
            sudo kill "$(sudo cat "$WORK/qemu.pid")" 2>/dev/null
        fi
        if [[ "$OUTER_TAP_CREATED" == true ]]; then
            sudo ip link del "$OUTER_TAP" 2>/dev/null
            sudo ip neigh flush "$OUTER_IP" dev fcbr0 2>/dev/null
        fi
    fi
}
