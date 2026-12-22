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
