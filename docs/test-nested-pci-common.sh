# Shared by test-nested-sriov.sh and test-nested-passthrough-e2e.sh, which
# set REPO, TARGET and KVER and source this file.

nested_qemu_bin() {
    PYTHONPATH="$REPO" python3 -c '
from ltvm_pkg.qemu_config import QEMU_PREFIX, qemu_bin_dir
print(qemu_bin_dir(QEMU_PREFIX))
'
}

# Set VMLINUZ, BASE_IMG and the full KVER for TARGET. KVER may be a kernel
# name or prefix; empty means the target's default kernel.
nested_artifacts() {
    local paths
    paths=$(cd "$REPO" && python3 - "$TARGET" "$KVER" <<'PY'
import sys

from ltvm_pkg.vm_state import resolve_os_artifacts

try:
    art = resolve_os_artifacts(sys.argv[1], kernel=sys.argv[2] or None)
except FileNotFoundError as e:
    sys.exit(str(e))
print(art.kernel)
print(art.image)
PY
    ) || return
    VMLINUZ=${paths%%$'\n'*}
    BASE_IMG=${paths#*$'\n'}
    KVER=$(basename "$(dirname "$VMLINUZ")")
}

# Create the outer VM on WHPX with MEM MiB of RAM and a ROOT-sized disk.
nested_whpx_start() {
    local mem=$1 root=$2

    (cd "$REPO" && python3 - create "$OUTER_NAME" "$TARGET" --backend whpx \
        --kernel "$KVER" --ip "$OUTER_IP" --vcpus 2 --mem "$mem" \
        --root-size "$root" --mdt-disks 0 --ost-disks 0 --no-update \
        --kernel-args 'intel_iommu=on iommu=pt' <<'PY'
import runpy
import sys
from pathlib import Path

from ltvm_pkg import whpx
from ltvm_pkg.vm_state import SOCKETS

# ltvm makes the VM; only its PCI devices are special to these tests.
if (SOCKETS / f"{sys.argv[2]}.info").exists():
    sys.exit(f"outer VM {sys.argv[2]} already exists")
start = whpx.start


def start_with_pci(vm, argv, log, **kwargs):
    return start(vm, [
        *argv,
        "-device", "intel-iommu,caching-mode=on,intremap=on,eim=on",
        "-device", "pcie-root-port,id=rp1,chassis=1",
        "-device", "igb,bus=rp1,id=igb0",
    ], log, **kwargs)


whpx.start = start_with_pci
sys.argv[0] = str(Path("ltvm").resolve())
sys.exit(runpy.run_path(sys.argv[0])["main"]())
PY
    ) || return
    OUTER_CREATED=true
}

nested_whpx_cleanup() {
    [[ -n "${OUTER_CREATED:-}" ]] || return 0
    (
        cd "$REPO" || exit
        ./ltvm vm console-log --no-update --lines 10000 "$OUTER_NAME" \
            > "$WORK/console.log"
        ./ltvm destroy --no-update "$OUTER_NAME"
    )
}
