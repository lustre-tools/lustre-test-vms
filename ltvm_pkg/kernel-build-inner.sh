#!/bin/bash
# kernel-build-inner.sh -- runs INSIDE the build container.
#
# Extracts a kernel SRPM, applies Lustre patches, merges the
# microvm config fragment, and builds vmlinux + bzImage.
#
# Expected environment:
#   JOBS         -- parallel make jobs (default: nproc)
#   LNXMAJ       -- kernel major version (e.g. 5.14.0) -- required
#   LNXREL       -- kernel release suffix (e.g. 503.el9_5) -- required
#   TARGET_ARCH  -- x86_64 or aarch64 (default: x86_64)
#
# Expected bind mounts:
#   /input/kernel.src.rpm    -- the kernel SRPM
#   /input/staging/kernel.config     -- base kernel .config
#   /input/staging/config.fragment   -- microvm config overrides
#   /input/staging/series            -- patch filenames, one per line
#   /input/staging/patches/          -- patch files
#   /output/                         -- where we install results
#
# Outputs written to /output/:
#   vmlinux       -- unstripped ELF (crash/drgn + QEMU boot)
#   vmlinuz       -- compressed bzImage (kdump)
#   build-tree/   -- full kernel build tree (Lustre module builds)

set -euo pipefail

JOBS="${JOBS:-$(nproc)}"
: "${LNXMAJ:?LNXMAJ must be set by the caller (ltvm kernel_build.py)}"
: "${LNXREL:?LNXREL must be set by the caller (ltvm kernel_build.py)}"
TARGET_ARCH="${TARGET_ARCH:-x86_64}"
BUILD=/build/kernel-src

# Source the shared cross-compile env helper.  It reads TARGET_ARCH
# and exports HOST_ARCH, CROSSING, KBUILD_ARCH, KERNEL_IMAGE,
# MAKE_TARGETS, CROSS_TRIPLE, CROSS_COMPILE, MAKE_ARCH_FLAGS,
# CONFIGURE_HOST, DEB_ARCH, IOZONE_TARGET.  The SRPM ships per-arch
# config files named by target_arch (aarch64, x86_64), which matches
# TARGET_ARCH verbatim -- no separate SRPM_CONFIG_ARCH mapping needed.
# shellcheck disable=SC1091
source /input/staging/cross-compile-env.sh
source /input/staging/kernel-config-overlay.sh
source /input/staging/kernel-build-common.sh
source /input/staging/kernel-modules-trim.sh
SRPM_CONFIG_ARCH="$TARGET_ARCH"

print_build_header kernel-build-inner.sh
heal_ccache
cross_ensure_toolchain

echo "    GCC: $(gcc --version | head -1)"

# ------------------------------------------------------------------
# 1. Extract SRPM
# ------------------------------------------------------------------

echo "--- Extracting SRPM..."
SRPM_DIR=/build/srpm
mkdir -p "$SRPM_DIR"
cd "$SRPM_DIR"
rpm2cpio /input/kernel.src.rpm | cpio -idm 2>/dev/null

# Find the kernel source tarball
SRC_TAR=$(find "$SRPM_DIR" \( -name "linux-*.tar.xz" \
	-o -name "linux-*.tar.gz" \) | head -1)
if [[ -z "$SRC_TAR" ]]; then
	echo "ERROR: No linux source tarball in SRPM" >&2
	exit 1
fi
echo "    Source: $(basename "$SRC_TAR")"

# ------------------------------------------------------------------
# 2. Extract source
# ------------------------------------------------------------------

echo "--- Extracting kernel source..."
extract_source "$SRC_TAR"

# ------------------------------------------------------------------
# 3. Apply Lustre patches
# ------------------------------------------------------------------

apply_patch_series "Lustre patches"

# ------------------------------------------------------------------
# 4. Configure kernel
# ------------------------------------------------------------------

echo "--- Configuring kernel..."
if [[ -s /input/staging/kernel.config ]]; then
	cp /input/staging/kernel.config .config
else
	# No Lustre-provided config -- extract from SRPM.
	# RHEL/Rocky SRPMs ship kernel-<arch>-rhel.config files.
	echo "    Extracting kernel config from SRPM (arch=$SRPM_CONFIG_ARCH)..."
	SRPM_CONFIG=$(find "$SRPM_DIR" -name "kernel-${SRPM_CONFIG_ARCH}-rhel.config" | head -1)
	if [[ -z "$SRPM_CONFIG" ]]; then
		# Fallback: any config for this arch, non-debug
		SRPM_CONFIG=$(find "$SRPM_DIR" -name "kernel-${SRPM_CONFIG_ARCH}*.config" \
			| grep -v debug | head -1)
	fi
	if [[ -z "$SRPM_CONFIG" ]]; then
		echo "ERROR: No ${SRPM_CONFIG_ARCH} kernel config found in SRPM" >&2
		echo "    Available configs:"
		find "$SRPM_DIR" -name "*.config" | head -20
		exit 1
	fi
	echo "    Using SRPM config: $(basename "$SRPM_CONFIG")"
	cp "$SRPM_CONFIG" .config
fi

trim_modules
overlay_apply

merge_config_fragment

echo "--- Force-applying config fragment overrides..."
force_config_fragment /input/staging/config.fragment
echo "    Applied overrides from config fragment"

run_olddefconfig
verify_config_fragment
trim_report

# ------------------------------------------------------------------
# 4b. SBAT data (RHEL 9.8+)
# ------------------------------------------------------------------
# RHEL 9.8 kernels embed an SBAT (Secure Boot Advanced Targeting)
# section in the x86 boot stub.  With CONFIG_EFI_SBAT=y plus
# CONFIG_EFI_SBAT_FILE="kernel.sbat", arch/x86/boot/compressed/sbat.o
# takes that file (path relative to the top of the tree) as a
# prerequisite and .incbin's it.  kernel.spec generates it during
# %prep from Source83 (kernel.sbat.template); we build straight from
# the source tarball, so nothing writes it and the build dies with
#   No rule to make target 'kernel.sbat'
# Only the x86_64 config turns CONFIG_EFI_SBAT on, which is why
# aarch64 builds of the same kernel are unaffected.
if grep -q '^CONFIG_EFI_SBAT=y' .config; then
	SBAT_FILE=$(sed -n 's/^CONFIG_EFI_SBAT_FILE="\(.*\)"$/\1/p' .config)
	if [[ -n "$SBAT_FILE" && ! -f "$SBAT_FILE" ]]; then
		echo "--- Generating ${SBAT_FILE} (SBAT data)..."
		mkdir -p "$(dirname "$SBAT_FILE")"
		SBAT_KVER="${LNXMAJ}-${LNXREL}.${TARGET_ARCH}"
		# sbat_suffix is "rhel" for both RHEL and CentOS/Rocky.
		SBAT_TEMPLATE=$(find "$SRPM_DIR" -name kernel.sbat.template | head -1)
		if [[ -n "$SBAT_TEMPLATE" ]]; then
			sed -e "s,@KVER,${SBAT_KVER}," \
				-e "s,@SBAT_SUFFIX,rhel," \
				"$SBAT_TEMPLATE" > "$SBAT_FILE"
		else
			printf '%s\n' \
				'sbat,1,SBAT Version,sbat,1,https://github.com/rhboot/shim/blob/main/SBAT.md' \
				"kernel.rhel,1,Red Hat,kernel-core,${SBAT_KVER},mailto:secalert@redhat.com" \
				> "$SBAT_FILE"
		fi
	fi
fi

# ------------------------------------------------------------------
# 4c. scripts/bin2c (RHEL 4.18 + IKCONFIG on non-x86)
# ------------------------------------------------------------------
# 4.18/el8 kernels generate kernel/config_data.h (CONFIG_IKCONFIG, on
# in our fragment) by piping through scripts/bin2c -- but bin2c is
# gated on CONFIG_BUILD_BIN2C, a promptless symbol that only x86's
# KEXEC_FILE selects.  On aarch64 nothing selects it, olddefconfig
# drops any attempt to force it from the fragment, and the build dies
# with "scripts/bin2c: No such file or directory".  5.x kernels
# .incbin the config directly and don't care.  Prebuild the tiny
# standalone host tool so the config_data.h rule finds it.
if grep -q '^CONFIG_IKCONFIG=y' .config \
	&& ! grep -q '^CONFIG_BUILD_BIN2C=y' .config \
	&& [[ -f scripts/bin2c.c && ! -x scripts/bin2c ]]; then
	echo "--- Prebuilding scripts/bin2c (IKCONFIG without BUILD_BIN2C)..."
	"${HOSTCC:-gcc}" -O2 -o scripts/bin2c scripts/bin2c.c
fi

# Set EXTRAVERSION from LNXREL so kernel version matches the SRPM
# e.g., 5.14.0 becomes 5.14.0-611.13.1.el9_7_lustre
if [[ -n "$LNXREL" ]]; then
	EXTRAVER="-${LNXREL}_lustre"
	sed -i "s/^EXTRAVERSION.*/EXTRAVERSION = ${EXTRAVER}/" Makefile
	echo "    EXTRAVERSION set to: ${EXTRAVER}"
fi

# The RHEL kernel source ships two top-level files that case-fold to
# the same name: `Makefile` (the real kernel Makefile, 2000+ lines,
# what kbuild and Lustre's `include Makefile` probe expect) and
# `makefile` (a 16-line RH dist wrapper whose `include Makefile`
# self-references and triggers infinite make recursion if it ever
# stands in for the real one).
#
# They coexist fine on Linux (case-sensitive) -- the build uses
# `Makefile` and `makefile` is inert.  But when the build tree gets
# rsynced to /output (bind-mounted from a macOS host with a
# case-insensitive filesystem) the two paths collapse and the
# smaller `makefile` silently overwrites the real `Makefile`.  The
# kernel build has already finished at that point so it succeeds,
# but Lustre's configure then dies in a Makefile:2 loop with
# "Too many open files.  Stop." when it `include Makefile`s.
#
# Removing the dist wrapper before the rsync avoids the collision.
# It is only used by RH's `make dist-*` targets which we never run.
rm -f makefile

# ------------------------------------------------------------------
# 5. Build
# ------------------------------------------------------------------

build_image
echo "--- Build complete"
install_image
build_modules
echo "--- Modules complete"
prepare_modules
populate_build_tree
install_modules
print_build_summary
