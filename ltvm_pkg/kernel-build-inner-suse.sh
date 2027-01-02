#!/bin/bash
# kernel-build-inner-suse.sh -- runs INSIDE the build container.
#
# Builds a SUSE kernel the way SUSE/kernel-source's rpm/kernel-binary.spec
# does, from SUSE's expanded source for the release (SUSE/kernel's tag:
# the vanilla tree with series.conf applied) and its config/<arch>/default.
# Lustre's own kernel patches, when the .target names a series, go on
# top.  Then the microvm config fragment and the same outputs
# kernel-build-inner.sh produces.
#
# Expected environment:
#   JOBS            -- parallel make jobs (default: nproc)
#   KERNEL_RELEASE  -- SUSE release, e.g. 150700.53.66 -- required
#   TARGET_ARCH     -- x86_64 or aarch64 (default: x86_64)
#
# Expected bind mounts:
#   /input/kernel.tar.gz             -- SUSE/kernel's archive of the tag
#   /input/staging/kernel.config     -- SUSE's config/<arch>/default
#   /input/staging/config.fragment   -- microvm config overrides
#   /input/staging/series            -- Lustre patch filenames, one per line
#   /input/staging/patches/          -- Lustre patch files
#   /output/                         -- where we install results
#
# Outputs written to /output/:
#   vmlinux       -- unstripped ELF (crash/drgn + QEMU boot)
#   vmlinuz       -- compressed bzImage (kdump)
#   build-tree/   -- full kernel build tree (Lustre module builds)
#   modules/      -- modules_install tree

set -euo pipefail

JOBS="${JOBS:-$(nproc)}"
: "${KERNEL_RELEASE:?KERNEL_RELEASE must be set by the caller (ltvm kernel_build.py)}"
TARGET_ARCH="${TARGET_ARCH:-x86_64}"
BUILD=/build/kernel-src

# shellcheck disable=SC1091
source /input/staging/cross-compile-env.sh
source /input/staging/kernel-config-overlay.sh
source /input/staging/kernel-build-common.sh
source /input/staging/kernel-modules-trim.sh

print_build_header kernel-build-inner-suse.sh
heal_ccache
cross_ensure_toolchain

echo "    GCC: $(gcc --version | head -1)"

# ------------------------------------------------------------------
# 1. Extract source
# ------------------------------------------------------------------

echo "--- Extracting SUSE kernel source..."
mkdir -p "$BUILD"
tar xf /input/kernel.tar.gz -C "$BUILD" --strip-components=1
cd "$BUILD"

# ------------------------------------------------------------------
# 2. Apply Lustre patches
# ------------------------------------------------------------------

SERIES=/input/staging/series
if [[ -s "$SERIES" ]]; then
	echo "--- Applying Lustre patches..."
	count=0
	while IFS= read -r patch_name; do
		[[ -n "$patch_name" ]] || continue
		patch_file="/input/staging/patches/${patch_name}"
		if ! patch -p1 --forward --fuzz=2 --silent < "$patch_file"; then
			echo "ERROR: patch failed: $patch_name" >&2
			exit 1
		fi
		((count++)) || true
	done < "$SERIES"
	echo "    Applied $count Lustre patches"
else
	echo "--- No Lustre patches to apply"
fi

# ------------------------------------------------------------------
# 3. Configure kernel
# ------------------------------------------------------------------

echo "--- Configuring kernel (SUSE's config/<arch>/default)..."
cp /input/staging/kernel.config .config

# What kernel-binary.spec sets on top of the config.  The kABI check
# that SUSE_HAVE_STABLE_KABI enables is part of the rpm build, which
# this is not, so it goes off as it does there without reference data.
# The release keeps SUSE's -<release>-<flavor> shape, with the _lustre
# marker Lustre's own .target files put on a kernel they built.
./scripts/config \
	--set-str CONFIG_LOCALVERSION "-${KERNEL_RELEASE}_lustre-default" \
	--enable CONFIG_SUSE_KERNEL \
	--disable CONFIG_SUSE_KERNEL_RELEASED \
	--disable CONFIG_SUSE_HAVE_STABLE_KABI

trim_modules
overlay_apply

# The fragment is the common one plus the target's overrides, so a key
# can appear twice; the target's, which comes last, wins.
awk -F= '/^CONFIG_/ { if (!($1 in v)) k[++n] = $1; v[$1] = $0 }
	END { for (i = 1; i <= n; i++) print v[k[i]] }' \
	/input/staging/config.fragment > /build/config.fragment

./scripts/kconfig/merge_config.sh -m .config /build/config.fragment \
	2>&1 | tail -5

# olddefconfig can turn a =y back into =m; force the fragment's values in
# before and after it.
force_config_fragment /build/config.fragment

run_olddefconfig

echo "--- Verifying config overrides..."
while IFS= read -r line; do
	key="${line%%=*}"
	if [[ "$line" == *=n ]]; then
		grep -q "^${key}=[ym]" .config || continue
		actual=$(grep "^${key}=" .config)
	else
		actual=$(grep "^${key}=" .config || echo "NOT SET")
		[[ "$actual" == "$line" ]] && continue
	fi
	echo "    WARNING: $key override not preserved"
	echo "      wanted: $line"
	echo "      got:    $actual"
done < /build/config.fragment
force_config_fragment /build/config.fragment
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
populate_build_tree
install_modules
print_build_summary
