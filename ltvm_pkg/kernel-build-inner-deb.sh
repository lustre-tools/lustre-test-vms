#!/bin/bash
# kernel-build-inner-deb.sh -- runs INSIDE the build container.
#
# Extracts kernel source from a deb linux-source package, applies
# the microvm config fragment, and builds vmlinux + bzImage.
# Used for Debian/Ubuntu targets where kernels come from apt
# rather than SRPMs.
#
# Expected environment:
#   JOBS              -- parallel make jobs (default: nproc)
#   KERNEL_DEB_SOURCE -- deb package name (e.g., linux-source-6.8.0)
#   KERNEL_DEB_CONFIG_DIR -- optional; a distro kernel config per
#                        arch (config-amd64, config-arm64) staged by
#                        the container, used instead of defconfig
#
# Expected bind mounts:
#   /input/staging/config.fragment   -- microvm config overrides
#   /input/staging/series            -- patch filenames (optional)
#   /input/staging/patches/          -- patch files (optional)
#   /output/                         -- where we install results
#
# Outputs written to /output/:
#   vmlinux       -- unstripped ELF (crash/drgn + QEMU boot)
#   vmlinuz       -- compressed bzImage (kdump)
#   build-tree/   -- full kernel build tree (Lustre module builds)

set -euo pipefail

JOBS="${JOBS:-$(nproc)}"
KERNEL_DEB_SOURCE="${KERNEL_DEB_SOURCE:-linux-source-6.8.0}"
TARGET_ARCH="${TARGET_ARCH:-x86_64}"
BUILD=/build/kernel-src

# Source the shared cross-compile env helper (see kernel-build-inner.sh
# for the full list of exports it provides).
# shellcheck disable=SC1091
source /input/staging/cross-compile-env.sh
source /input/staging/kernel-config-overlay.sh
source /input/staging/kernel-build-common.sh
source /input/staging/kernel-modules-trim.sh

print_build_header kernel-build-inner-deb.sh \
	"Source package: ${KERNEL_DEB_SOURCE}"

cross_ensure_toolchain

echo "    GCC: $(gcc --version | head -1)"

# ------------------------------------------------------------------
# 1. Extract kernel source from deb package
# ------------------------------------------------------------------

echo "--- Extracting kernel source..."

# The linux-source-X.Y.Z package installs a tarball under /usr/src/
SRC_TAR=$(find /usr/src -name "linux-source-*.tar.bz2" \
	-o -name "linux-source-*.tar.xz" \
	-o -name "linux-source-*.tar.gz" 2>/dev/null | head -1)

if [[ -z "$SRC_TAR" ]]; then
	echo "ERROR: No linux-source tarball found in /usr/src/" >&2
	echo "       Expected from package: ${KERNEL_DEB_SOURCE}" >&2
	ls -la /usr/src/ >&2
	exit 1
fi
echo "    Source: $(basename "$SRC_TAR")"

extract_source "$SRC_TAR"

# ------------------------------------------------------------------
# 2. Apply patches (if any)
# ------------------------------------------------------------------

apply_patch_series "patches"

# ------------------------------------------------------------------
# 3. Configure kernel
# ------------------------------------------------------------------

echo "--- Configuring kernel..."

DISTRO_CONFIG="${KERNEL_DEB_CONFIG_DIR:-/nonexistent}/config-${DEB_ARCH}"

# Use the Ubuntu default config as starting point.
# Ubuntu's config is in debian.master/config/ or we can use the
# running config from the deb package.
# For a clean build, use the arch default + ubuntu annotations,
# or just use the distro config shipped with linux-source.
# Try debian.master/config/<arch>/config.flavour.generic
UBUNTU_CONFIG2=$(find "$BUILD" -path "*/debian.master/config/${DEB_ARCH}/config.flavour.generic" \
	2>/dev/null | head -1)
# Try the annotations-based approach
UBUNTU_ANNOTATIONS=$(find "$BUILD" -path "*/debian.master/config/annotations" \
	2>/dev/null | head -1)

if [[ -f "$DISTRO_CONFIG" ]]; then
	echo "    Using the container's distro config: $DISTRO_CONFIG"
	cp "$DISTRO_CONFIG" .config
	trim_modules
elif [[ -n "$UBUNTU_ANNOTATIONS" ]] && [[ -f "$BUILD/debian.master/config/annotations" ]]; then
	echo "    Using Ubuntu annotations-based config..."
	# Ubuntu 24.04 uses an annotations file + config script to
	# generate the actual .config. Use make defconfig as base
	# then apply the fragment.
	make "${MAKE_ARCH_FLAGS[@]}" defconfig 2>&1 | tail -3
elif [[ -n "$UBUNTU_CONFIG2" ]] && [[ -f "$UBUNTU_CONFIG2" ]]; then
	echo "    Using Ubuntu flavour config: $UBUNTU_CONFIG2"
	cp "$UBUNTU_CONFIG2" .config
	trim_modules
else
	echo "    No Ubuntu config found, using defconfig as base"
	make "${MAKE_ARCH_FLAGS[@]}" defconfig 2>&1 | tail -3
fi

trim_config_for_virt DRM SOUND MEDIA_SUPPORT WLAN WIRELESS NFC CAN BT \
	USB_GADGET PCI_ENDPOINT CORESIGHT HWTRACING MTD SPI I2C \
	GPIO_SYSFS HWMON REGULATOR MFD_CORE IIO

overlay_apply

merge_config_fragment

echo "--- Force-applying config fragment overrides..."
force_config_fragment /input/staging/config.fragment
echo "    Applied overrides from config fragment"

# Ensure key options for Lustre client modules
for opt in CONFIG_NETWORK_FILESYSTEMS CONFIG_LNET CONFIG_LUSTRE_FS; do
	if ! grep -q "^${opt}=" .config; then
		echo "${opt}=m" >> .config
	fi
done

run_olddefconfig
verify_config_fragment
trim_report

# ------------------------------------------------------------------
# 4. Build
# ------------------------------------------------------------------

build_image
echo "--- Build complete"
install_image
build_modules
echo "--- Modules complete"
prepare_modules
# --no-inc-recursive: with incremental recursion rsync can get ahead of
# itself on a large built tree (6.12) and fail a mkdir whose parent is
# not there yet.
populate_build_tree --no-inc-recursive
install_modules
print_build_summary
