# Sourced by every kernel-build-inner*.sh, after cross-compile-env.sh and
# kernel-config-overlay.sh, whose variables and functions it uses.
#
# The steps the kernel families share.  The caller runs under
# "set -euo pipefail" and sets JOBS, TARGET_ARCH and BUILD.  Every
# function must be called as a plain command: in a condition or an
# "&&" list bash ignores "set -e" inside it, and a failed step would
# not stop the build.

# print_build_header SCRIPT [LINE...]
print_build_header() {
	local line
	echo "=== $1 ==="
	shift
	echo "    Jobs: ${JOBS}"
	echo "    Target arch: ${TARGET_ARCH}"
	for line in "$@"; do
		echo "    ${line}"
	done
	if [[ "$CROSSING" == "1" ]]; then
		echo "    Cross-compiling: ${HOST_ARCH} -> ${TARGET_ARCH}"
	fi
}

# Self-heal the ccache volume.  Rootless podman maps "root" inside
# the container to the host user's uid; if a previous build wrote
# to /ccache under a different uid namespace (e.g. because the
# storage backend was migrated, or a pre-rootless-mode build ran
# with a different mapping), the new container's root may see
# /ccache itself but not its entries -- mkdir /ccache/tmp then
# fails with "Permission denied" and every gcc invocation through
# the ccache wrapper aborts the build.  Probe by trying to write a
# canary; if it fails, blow away the whole tree and start over.
heal_ccache() {
	if [[ -d /ccache ]]; then
		if ! { mkdir -p /ccache/tmp && touch /ccache/.ltvm-canary; } 2>/dev/null; then
			echo "    Resetting unreachable ccache (uid-namespace drift)"
			find /ccache -mindepth 1 -delete 2>/dev/null || true
			mkdir -p /ccache/tmp
		fi
		rm -f /ccache/.ltvm-canary
	fi
}

# extract_source TARBALL: unpack a distro's linux-* tarball at the fixed
# path $BUILD, for predictable build-tree output, and cd there.
extract_source() {
	local src_dir
	mkdir -p /build/extract
	tar xf "$1" -C /build/extract

	src_dir=$(find /build/extract -maxdepth 1 \
		-name "linux-*" -type d | head -1)
	if [[ -z "$src_dir" ]]; then
		echo "ERROR: No linux-* directory after extraction" >&2
		exit 1
	fi

	mv "$src_dir" "$BUILD"
	echo "    Source dir: $BUILD"
	cd "$BUILD" || exit
}

# apply_patch_series WHAT: apply the staged series, trying --fuzz=2 for
# minor context issues, and stop the build if any patch is missing or
# fails.
apply_patch_series() {
	local series=/input/staging/series
	local count=0 failures=0 patch_name patch_file
	if [[ -s "$series" ]]; then
		echo "--- Applying $1..."
		while IFS= read -r patch_name; do
			[[ -n "$patch_name" ]] || continue
			patch_file="/input/staging/patches/${patch_name}"
			if [[ ! -f "$patch_file" ]]; then
				echo "WARNING: patch not found: $patch_name" >&2
				((failures++)) || true
				continue
			fi
			if patch -p1 --forward --silent \
					< "$patch_file" 2>/dev/null; then
				((count++)) || true
			elif patch -p1 --forward --fuzz=2 --silent \
					< "$patch_file"; then
				((count++)) || true
			else
				echo "ERROR: patch failed: $patch_name" >&2
				((failures++)) || true
			fi
		done < "$series"
		echo "    Applied $count patches"
		if [[ $failures -gt 0 ]]; then
			echo "ERROR: $failures patch(es) failed -- aborting build" >&2
			exit 1
		fi
	else
		echo "--- No patches to apply"
	fi
}

# trim_config_for_virt SYMBOL...: for cross-compiled aarch64, defconfig
# enables thousands of HW drivers we don't need in QEMU virt.  Disable
# entire subsystems that are irrelevant for a virtual machine to avoid
# broken drivers.
trim_config_for_virt() {
	local opt
	if [[ "$TARGET_ARCH" == "aarch64" && "$HOST_ARCH" != "aarch64" ]]; then
		echo "    Trimming config for QEMU virt (cross-compile)..."
		for opt in "$@"; do
			scripts/config --disable "$opt"
		done
	fi
}

# Apply the microvm config fragment on top.
# Use scripts/kconfig/merge_config.sh if available, otherwise append.
merge_config_fragment() {
	if [[ -f scripts/kconfig/merge_config.sh ]]; then
		KCONFIG_CONFIG=.config \
			./scripts/kconfig/merge_config.sh \
			-m .config /input/staging/config.fragment \
			2>&1 | tail -5
	else
		cat /input/staging/config.fragment >> .config
	fi
}

# force_config_fragment FRAGMENT: set each of its values with sed.
# merge_config.sh handles most cases but olddefconfig can revert =y back
# to =m due to dependency resolution.
force_config_fragment() {
	local line key
	while IFS= read -r line; do
		[[ "$line" =~ ^# ]] && continue
		[[ -z "$line" ]] && continue
		key="${line%%=*}"
		if grep -q "^${key}=" .config; then
			sed -i "s|^${key}=.*|${line}|" .config
		elif grep -q "^# ${key} is not set" .config; then
			sed -i "s|^# ${key} is not set|${line}|" .config
		else
			echo "${line}" >> .config
		fi
	done < "$1"
}

run_olddefconfig() {
	echo "--- Running olddefconfig..."
	make "${MAKE_ARCH_FLAGS[@]}" olddefconfig 2>&1 | tail -3
	overlay_report
}

# Report the forced values olddefconfig dropped or changed, and force
# them again.
verify_config_fragment() {
	local line key actual
	echo "--- Verifying config overrides..."
	while IFS= read -r line; do
		[[ "$line" =~ ^# ]] && continue
		[[ -z "$line" ]] && continue
		key="${line%%=*}"
		actual=$(grep "^${key}=" .config || echo "NOT SET")
		if [[ "$actual" != "$line" ]]; then
			echo "    WARNING: $key override not preserved"
			echo "      wanted: $line"
			echo "      got:    $actual"
			sed -i "s|^${key}=.*|${line}|" .config
		fi
	done < /input/staging/config.fragment
}

build_image() {
	echo "=== Building ${MAKE_TARGETS} (j${JOBS}) ==="
	make "${MAKE_ARCH_FLAGS[@]}" -j"$JOBS" $MAKE_TARGETS 2>&1
}

# Run right after build_image, before build_modules: 'make modules' may
# re-link vmlinux (e.g. via BTF/kallsyms passes) and change its build-id.
# The vmlinuz (bzImage) is built from the vmlinux at this point; we must
# save the matching vmlinux so crash/drgn analysis works correctly.
install_image() {
	echo "--- Installing outputs to /output/..."
	cp vmlinux /output/vmlinux
	cp "$KERNEL_IMAGE" /output/vmlinuz
}

# Modules populate the build tree for Lustre.
build_modules() {
	echo "=== Building modules (j${JOBS}) ==="
	make "${MAKE_ARCH_FLAGS[@]}" -j"$JOBS" modules 2>&1
}

# Prepare the tree for external module builds.  Sets KVER.
prepare_modules() {
	echo "--- Running modules_prepare..."
	make "${MAKE_ARCH_FLAGS[@]}" modules_prepare 2>&1 | tail -3

	KVER=$(make "${MAKE_ARCH_FLAGS[@]}" -s kernelrelease)
	echo "    Kernel version: $KVER"
}

# populate_build_tree [RSYNC_OPTION...]: create the build tree for Lustre
# module compilation.  Lustre needs the full source tree (not just
# headers) because ldiskfs builds from the ext4 source, but not the
# .o/.ko files, which are huge.  Sets BUILD_TREE.
populate_build_tree() {
	BUILD_TREE=/output/build-tree
	rm -rf "$BUILD_TREE"
	mkdir -p "$BUILD_TREE"

	echo "--- Populating build tree (full source)..."
	rsync -a "$@" \
		--exclude='*.o' \
		--exclude='*.ko' \
		--exclude='*.cmd' \
		--exclude='.tmp_*' \
		--exclude='vmlinux' \
		--exclude='vmlinuz' \
		--exclude='bzImage' \
		--exclude='*.a' \
		./ "$BUILD_TREE/"

	# Copy back the essential build artifacts that were
	# excluded by the .o filter
	cp Module.symvers "$BUILD_TREE/"
	cp .config "$BUILD_TREE/"
	# The Lustre build mounts the vmlinux here, for its modules' BTF.
	ln -sfn /vmlinux "$BUILD_TREE/vmlinux"
	if [[ -d scripts ]]; then
		rsync -a scripts/ "$BUILD_TREE/scripts/"
	fi
	if [[ -d tools/objtool ]]; then
		rsync -a tools/objtool/ "$BUILD_TREE/tools/objtool/"
	fi

	echo "$KVER" > "$BUILD_TREE/kernel-version"
}

# Install kernel modules to output for VM deployment.  Sets MODULES_DIR.
install_modules() {
	echo "--- Installing modules..."
	MODULES_DIR=/output/modules
	rm -rf "$MODULES_DIR"
	make "${MAKE_ARCH_FLAGS[@]}" INSTALL_MOD_PATH="$MODULES_DIR" \
		INSTALL_MOD_STRIP=1 \
		CONFIG_MODULE_SIG_ALL= \
		modules_install 2>&1 | tail -5
	# Remove build/source symlinks -- they point inside the container and
	# break scp -r during VM deployment.
	find "$MODULES_DIR" -maxdepth 3 \( -name build -o -name source \) -type l -exec rm -f {} +
	echo "    Modules: $(du -sh "$MODULES_DIR" | cut -f1)"
}

print_build_summary() {
	echo "=== Kernel build complete ==="
	echo "    vmlinux: $(du -h /output/vmlinux | cut -f1)"
	echo "    vmlinuz: $(du -h /output/vmlinuz | cut -f1)"
	echo "    build-tree: $(du -sh "$BUILD_TREE" | cut -f1)"
	echo "    modules: $(du -sh "$MODULES_DIR" | cut -f1)"
}
