#!/bin/bash
#
# The files `ltvm suite upgrade` carries through a chain, run on a client.
#
#   upgrade-files.sh create SET   write the files of SET, print their record
#   upgrade-files.sh verify SET   compare them with the record on stdin
#
# Autotest's file_creation writes 1000 small files and
# file_creation_validation compares one checksum over them all.  These
# add a file of each kind of layout, attributes and links, and the record
# holds each file's checksum and layout, so a difference names its file.
# Every layout here is one that 2.15 has.

action=$1
name=$2

mnt=$(awk '$3 == "lustre" && $1 ~ /:\// { print $2; exit }' /proc/mounts)
[[ -n $mnt ]] || { echo "no Lustre client is mounted" >&2; exit 1; }
dir=$mnt/ltvm-upgrade/$name

record() {
	cd "$dir" || return 1
	find . -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum || return 1
	find . -type f -printf 'attr %p %m %U:%G %n %s\n' | LC_ALL=C sort
	find . -type d -printf 'dir %p %m %U:%G\n' | LC_ALL=C sort
	find . -type l -printf 'link %p %l\n' | LC_ALL=C sort
	getfattr -d attrs | grep -v '^$' || return 1
	# The bytes of the layout: lfs getstripe prints it differently from
	# one release to the next.  Two bytes of each lov_mds_md are left out:
	# a client puts the stripe offset or the layout generation there, 0 on
	# 2.15 and -1 on 2.17.
	find . -type f -print0 | LC_ALL=C sort -z |
		xargs -0 getfattr -h -e hex -n trusted.lov | grep -v '^$' |
		sed -E 's/(d00bd[13]0b[0-9a-f]{52})[0-9a-f]{4}/\1----/g'
	return "${PIPESTATUS[2]}"
}

# data FILE: 5 MiB and a bit, past the first components of the layouts
data() {
	head -c 5251073 /dev/urandom > "$1"
}

create() {
	local i mdts

	set -e
	mkdir -p "$dir/small"
	cd "$dir"
	for ((i = 0; i < 1000; i++)); do
		head -c $((RANDOM + 1000)) /dev/urandom > small/f$i
	done

	lfs setstripe -c 1 one-stripe
	lfs setstripe -c -1 -S 1M all-osts
	lfs setstripe -C 8 -S 256K overstriped
	lfs setstripe -E 1M -c 1 -E 4M -c 2 -E -1 -c -1 progressive
	lfs setstripe -E 64K -L mdt -E -1 -c 1 data-on-mdt
	for i in one-stripe all-osts overstriped progressive data-on-mdt; do
		data $i
	done
	lfs mirror create -N -c 1 -N -c 1 mirrored
	data mirrored
	lfs mirror resync mirrored

	mdts=$(lfs df "$mnt" | grep -c 'MDT:')
	if ((mdts > 1)); then
		lfs mkdir -c "$mdts" striped-dir
		for ((i = 0; i < 100; i++)); do
			echo $i > striped-dir/f$i
		done
	fi

	echo attributes > attrs
	chmod 640 attrs
	chown 500:500 attrs
	setfattr -n user.ltvm -v upgrade attrs
	ln attrs hard-link
	ln -s attrs symlink
	sync -f .
	set +e
}

case $action in
create)
	create >&2
	record
	;;
verify)
	tmp=$(mktemp -d)
	trap 'cd /; rm -rf "$tmp"' EXIT
	cat > "$tmp/want"
	record > "$tmp/have" || exit 1
	diff -U0 --label recorded --label found "$tmp/want" "$tmp/have" |
		cut -c1-400 | head -40
	exit "${PIPESTATUS[0]}"
	;;
*)
	echo "usage: ${0##*/} create|verify SET" >&2
	exit 2
	;;
esac
