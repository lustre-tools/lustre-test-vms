# Sourced by the kernel-build-inner*.sh scripts that start from a distro's
# own config, after kernel-build-common.sh.
#
# A distro builds a module for nearly everything; kernel-modules.keep names
# the ones to keep.  The kernel's localmodconfig turns off every other
# symbol that is =m, as if the names were lsmod's output.  That can change
# the layout of core structures: a header can test whether a module is
# enabled (struct net_device's tipc_ptr), and hidden built-in options that
# only dropped modules select go with them (struct pci_dev's doe_mbs).  The
# report names each dropped symbol that a shared header tests.

MODULES_KEEP=/input/staging/modules.keep
TRIM_WORK=/build

# Run on the distro's .config, before the overlay and the fragment, so that
# a module those ask for needs no line in the list.
trim_modules() {
	local lsmod=$TRIM_WORK/lsmod before after
	[[ -s $MODULES_KEEP ]] || return 0
	echo "--- Keeping the modules in kernel-modules.keep..."
	make "${MAKE_ARCH_FLAGS[@]}" olddefconfig > "$TRIM_WORK/trim.log" 2>&1
	cp .config "$TRIM_WORK/config.distro"
	{
		echo "Module Size Used by"
		sed -e 's/#.*//' "$MODULES_KEEP" | tr -s ' \t' '\n\n' |
			sed -e '/^$/d' -e 's/$/ 1 0/'
	} > "$lsmod"
	# It asks about symbols that are new to the config: take defaults.
	if ! make "${MAKE_ARCH_FLAGS[@]}" LSMOD="$lsmod" localmodconfig \
		> "$TRIM_WORK/trim.log" 2>&1 < <(yes ""); then
		tail -20 "$TRIM_WORK/trim.log" >&2
		echo "ERROR: make localmodconfig failed" >&2
		return 1
	fi
	before=$(grep -c '=m$' "$TRIM_WORK/config.distro" || true)
	after=$(grep -c '=m$' .config || true)
	echo "    Modules: $after of the distro's $before"
}

# Run after the last olddefconfig.
trim_report() {
	local lost=$TRIM_WORK/trim.lost
	# Nothing was trimmed: the kernel starts from defconfig.
	[[ -s $TRIM_WORK/config.distro ]] || return 0
	comm -23 <(sed -n 's/=[my]$//p' "$TRIM_WORK/config.distro" | sort) \
		<(sed -n 's/=[my]$//p' .config | sort) > "$lost"
	# -w takes CONFIG_X out of CONFIG_X_Y but not out of CONFIG_X_MODULE,
	# which only a test for CONFIG_X too goes with.  Headers of dropped
	# drivers also match, which is why this reports and does not fail.
	{ grep -rhowFf "$lost" --include='*.h' include/linux include/net \
		kernel mm block drivers/base drivers/pci ||
		[[ $? == 1 ]]; } | sort -u > /output/config-trim-lost
	echo "    Options dropped: $(wc -l < "$lost")," \
		"$(wc -l < /output/config-trim-lost) of them in shared headers"
	sed 's/^/        /' /output/config-trim-lost
}
