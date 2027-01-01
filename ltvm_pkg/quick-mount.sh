#!/bin/bash
# Formats and mounts Lustre without the test framework: what runs in the
# guests for --quick-mount.
#
# quick_mount.py sends this to a node as root, once Lustre is unloaded, with
# the file system's settings and the node's own targets in front, and the
# functions for the node to call behind.
# shellcheck disable=SC2154

die() {
	echo "error: quick mount: ${HOSTNAME%%.*}: $*" >&2
	exit 1
}

# Call function $1 with each of the other arguments, all at once.
together() {
	local call=$1 arg pid rc=0
	local pids=()

	shift
	for arg in "$@"; do
		"$call" "$arg" &
		pids+=($!)
	done
	for pid in "${pids[@]}"; do
		wait "$pid" || rc=1
	done
	return $rc
}

load_client() {
	if [[ $LARGE_NID == true ]]; then
		modprobe -a lnet ksocklnd && lnetctl lnet configure -a -l ||
			die "cannot configure LNet for IPv6"
	fi
	modprobe ptlrpc || die "cannot load ptlrpc"
	# An MDT learns of a new OST this many seconds late.  The default is 5.
	modprobe mgc mgc_requeue_timeout_min=1
	modprobe lustre || die "cannot load lustre"
	# A single VM's cfg/local.sh may leave it to the framework.
	[[ -n $MGSNID ]] || MGSNID=$(lctl list_nids | head -n 1)
	[[ -n $MGSNID ]] || die "LNet has no NID"
}

# Load the modules for targets on the given backends.
load_server() {
	local fs halt=/sys/module/spl/parameters/spl_panic_halt

	load_client
	for fs in "$@"; do
		modprobe -a "${fs/zfs/spl}" "osd_$fs" ||
			die "cannot load the modules for $fs"
		[[ $fs == zfs ]] || continue
		# mkfs.lustre needs one for a pool that two nodes can import.
		[[ -s /etc/hostid ]] || zgenhostid "$(hostid)"
		[[ ! -w $halt ]] || echo 1 > "$halt"
	done
	modprobe -a mgs mdt ofd osp lod ||
		die "cannot load the server modules (a client-only build?)"
	# Since 2.17 there is no ost module.
	modprobe ost 2> /dev/null
	# Since 2.18 the MGS registers new targets only while this is on.
	lctl set_param -n allow_register=5m 2> /dev/null
	return 0
}

# The NIDs of a node that is loading its modules now.
nids_of() {
	local n nids

	for ((n = 0; n < 60; n++)); do
		nids=$(ssh -n -o ConnectTimeout=5 "$1" lctl list_nids 2> /dev/null |
			paste -sd ,)
		[[ -z $nids ]] || break
		sleep 0.5
	done
	[[ -n $nids ]] && echo "$nids"
}

format_one() {
	local t=$1 disk=${DISK[$1]} role=${ROLE[$1]} pool nids upcall out
	local args

	read -ra args <<< "$role"
	args+=(--reformat --backfstype="${BACKEND[$t]}"
		--param="sys.timeout=$TIMEOUT")
	[[ $role == *--mgs* ]] || args+=(--mgsnode="$MGSNID")
	if [[ $role == *--mdt* ]] && upcall=$(command -v l_getidentity); then
		args+=(--param="mdt.identity_upcall=$upcall")
	fi
	if [[ -n ${PARTNER[$t]} ]]; then
		nids=$(nids_of "${PARTNER[$t]}") || {
			echo "$t: its partner ${PARTNER[$t]} gives no NID" >&2
			return 1
		}
		args+=(--failnode="$nids")
	fi
	[[ -z ${SIZE[$t]} ]] || args+=(--device-size="${SIZE[$t]}")
	case ${BACKEND[$t]} in
	zfs) args+=("${DATASET[$t]}") ;;
	*) args+=(--mkfsoptions="-b 4096") ;;
	esac
	# mkfs.lustre does not make the file of a target that is on one.
	[[ $disk == /dev/* ]] || touch "$disk"
	out=$(mkfs.lustre "${args[@]}" "$disk" 2>&1) || {
		echo "$t: mkfs.lustre ${args[*]} $disk" >&2
		echo "$out" >&2
		return 1
	}
	[[ ${BACKEND[$t]} == zfs ]] || return 0
	# The pool stays imported, with the framework's settings.  multihost,
	# which older versions of Lustre turn on, makes the next import wait.
	pool=${DATASET[$t]%%/*}
	zpool set cachefile=none "$pool" &&
		zpool set failmode=panic "$pool" &&
		{ [[ -n ${PARTNER[$t]} ]] || zpool set multihost=off "$pool"; }
}

format() {
	together format_one "${!DISK[@]}" || die "cannot format the targets"
}

start_one() {
	local t=$1 from=${DISK[$1]} type=lustre
	local opts=()

	if [[ ${BACKEND[$t]} == zfs ]]; then
		from=${DATASET[$t]}
		zpool list -H "${from%%/*}" > /dev/null 2>&1 ||
			"$ZPOOL" import -f -o cachefile=none \
				-o failmode=panic -d "$(dirname "${DISK[$t]}")" \
				"${from%%/*}" || return 1
	elif [[ ! -b $from ]]; then
		opts=(-o loop)
	fi
	! grep -qw lustre_tgt /proc/filesystems || type=lustre_tgt
	mkdir -p "$MOUNT-$t" &&
		mount -t "$type" "${opts[@]}" "$from" "$MOUNT-$t"
}

# Mount the given targets, all at once.
start() {
	together start_one "$@" || die "cannot mount $*"
	# A target notes on its disk that it has registered.  If the node dies
	# before that is written, the MGS refuses the target on its partner.
	sync
}

# An MDT refuses clients until it has connected to the other targets, and a
# client that is refused asks again only after seconds.  $1 is how many
# connections this node's MDTs make.
wait_mdts() {
	local n full

	for ((n = 0; n < 600; n++)); do
		full=$(lctl get_param -n 'osp.*.state' 2> /dev/null |
			grep -c 'current_state: FULL')
		((full < $1)) || return 0
		sleep 0.05
	done
	echo "warning: ${HOSTNAME%%.*}: the MDTs have $full of $1 connections" \
		"after 30 s" >&2
}

mount_client() {
	local opts=()

	[[ -z $MOUNT_OPTS ]] || opts=(-o "$MOUNT_OPTS")
	mkdir -p "$MOUNT" &&
		mount -t lustre "${opts[@]}" "$MGSNID:/$FSNAME" "$MOUNT" ||
		die "cannot mount the client"
}
