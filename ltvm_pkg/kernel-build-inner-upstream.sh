#!/bin/bash
# kernel-build-inner-upstream.sh -- runs INSIDE the build container.
#
# Builds a vanilla kernel.org kernel from a source tarball.  Unlike the
# SRPM and deb paths there is no distro .config to start from and no
# Lustre kernel patch series to apply: a mainline kernel is taken as it
# ships, so that a Lustre build failure against it is attributable to
# Lustre or to the kernel, and never to a patch ltvm applied.
#
# Expected environment:
#   JOBS          -- parallel make jobs (default: nproc)
#   KERNEL_TARBALL-- basename of the tarball under /input/cache
#   KERNEL_VERSION-- upstream version, e.g. 7.2.3 or 7.3-rc1
#   TARGET_ARCH   -- x86_64 or aarch64
#
# Expected bind mounts:
#   /input/cache/<tarball>          -- kernel source tarball (ro)
#   /input/staging/config.fragment  -- microvm config overrides
#   /output/                        -- where results are installed
#
# Outputs written to /output/:
#   vmlinux       -- unstripped ELF (crash/drgn + QEMU boot)
#   vmlinuz       -- compressed image (kdump)
#   build-tree/   -- full kernel build tree (Lustre module builds)
#   modules/      -- installed modules for VM deployment

set -euo pipefail

JOBS="${JOBS:-$(nproc)}"
KERNEL_TARBALL="${KERNEL_TARBALL:?KERNEL_TARBALL is required}"
KERNEL_VERSION="${KERNEL_VERSION:-unknown}"
TARGET_ARCH="${TARGET_ARCH:-x86_64}"
BUILD=/build/kernel-src

# shellcheck disable=SC1091
source /input/staging/cross-compile-env.sh
source /input/staging/kernel-config-overlay.sh
source /input/staging/kernel-build-common.sh

print_build_header kernel-build-inner-upstream.sh \
	"Upstream version: ${KERNEL_VERSION}" \
	"Tarball: ${KERNEL_TARBALL}"

cross_ensure_toolchain

echo "    GCC: $(gcc --version | head -1)"

# ------------------------------------------------------------------
# 1. Extract
# ------------------------------------------------------------------

SRC_TAR="/input/cache/${KERNEL_TARBALL}"
[[ -f "$SRC_TAR" ]] || {
	echo "ERROR: tarball not found: $SRC_TAR" >&2
	exit 1
}

echo "--- Extracting $(basename "$SRC_TAR")..."
mkdir -p /build/extract
# -rc snapshots are .tar.gz, CDN releases are .tar.xz; tar sniffs both.
tar xf "$SRC_TAR" -C /build/extract

SRC_DIR=$(find /build/extract -maxdepth 1 -name "linux-*" -type d | head -1)
[[ -n "$SRC_DIR" ]] || {
	echo "ERROR: no linux-* directory after extraction" >&2
	ls -la /build/extract >&2
	exit 1
}
mv "$SRC_DIR" "$BUILD"
cd "$BUILD"
echo "    Source dir: $BUILD"

# ------------------------------------------------------------------
# 2. Configure
# ------------------------------------------------------------------

echo "--- Configuring (defconfig + ltvm fragment)..."
make "${MAKE_ARCH_FLAGS[@]}" defconfig 2>&1 | tail -3

trim_config_for_virt DRM SOUND MEDIA_SUPPORT WLAN WIRELESS NFC CAN BT \
	INFINIBAND USB_GADGET PCI_ENDPOINT CORESIGHT HWTRACING MTD SPI \
	I2C GPIO_SYSFS HWMON REGULATOR MFD_CORE IIO

# Rust is off in defconfig and the build containers ship no rustc or
# bindgen; say so rather than let a fragment silently turn it on.
scripts/config --disable RUST || true

overlay_apply

merge_config_fragment

# merge_config is advisory: olddefconfig can still drop a symbol whose
# dependencies are unmet.  Force each fragment line in, then verify
# after olddefconfig and report what did not survive.
echo "--- Force-applying config fragment overrides..."
force_config_fragment /input/staging/config.fragment

run_olddefconfig

echo "--- Verifying config overrides..."
unmet=0
while IFS= read -r line; do
	[[ "$line" =~ ^# ]] && continue
	[[ -z "$line" ]] && continue
	key="${line%%=*}"
	actual=$(grep "^${key}=" .config || echo "NOT SET")
	if [[ "$actual" != "$line" ]]; then
		echo "    WARNING: $key not preserved (wanted: $line, got: $actual)"
		((unmet++)) || true
	fi
done < /input/staging/config.fragment
# A mainline kernel can rename or retire a symbol the fragment still
# names.  That is information about the kernel, not a reason to stop,
# so report the count and keep going -- except for the two that decide
# whether the VM can boot at all.
echo "    $unmet fragment override(s) not satisfied"
for must in CONFIG_PVH CONFIG_BLK_DEV_INITRD; do
	if ! grep -q "^${must}=y" .config; then
		echo "ERROR: ${must}=y is required to boot this kernel under" >&2
		echo "       QEMU microvm but is not set in the final .config." >&2
		echo "       The kernel likely renamed or retired it; update" >&2
		echo "       targets/common/kernel-config.fragment." >&2
		exit 1
	fi
done

# ------------------------------------------------------------------
# 3. Build
# ------------------------------------------------------------------

build_image
install_image
build_modules
prepare_modules
populate_build_tree
install_modules

echo "=== Kernel build complete ==="
echo "    version:    $KVER (upstream $KERNEL_VERSION)"
echo "    vmlinux:    $(du -h /output/vmlinux | cut -f1)"
echo "    vmlinuz:    $(du -h /output/vmlinuz | cut -f1)"
echo "    build-tree: $(du -sh "$BUILD_TREE" | cut -f1)"
