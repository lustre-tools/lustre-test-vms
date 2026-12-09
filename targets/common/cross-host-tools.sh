#!/usr/bin/env bash
# Give a kernel build tree that was built on another architecture host
# programs that run on this one: fixdep, modpost, genksyms, sign-file
# and resolve_btfids, which every external module build runs.  A
# release kernel published from an arm64 host has arm64 ones, so an
# x86_64 cross build of Lustre against it fails at its first probe.
#
# KERNEL must be a scratch overlay of the tree: the programs are
# rebuilt in place.  The rebuilt files are kept in CACHE, and a later
# build only copies them in.  The tree's include/config and
# include/generated are put back afterwards: syncconfig regenerates
# them for the cross compiler, and modules must see the kernel's own.
#
# usage: cross-host-tools.sh KERNEL CACHE KBUILD_ARCH CROSS_COMPILE
set -euo pipefail

kernel=$1
cache=$2
karch=$3
cross=$4
here=$(dirname "$0")

cd "$kernel"
rc=0
python3 "$here/foreign-elf.py" check scripts/basic/fixdep || rc=$?
(( rc != 3 )) || exit 0
(( rc == 0 )) || { echo "foreign-elf.py failed: rc=$rc" >&2; exit 1; }

if [[ -f $cache/done ]]; then
	echo "--- Kernel host programs for $(uname -m): from the cache"
	cp -a "$cache/tree/." "$kernel/"
	exit 0
fi

echo "--- Rebuilding the kernel tree's host programs for $(uname -m)"
saved=$(mktemp -d)
cp -a include/config include/generated "$saved/"
python3 "$here/foreign-elf.py" strip scripts tools
touch "$saved/stamp"
make ARCH="$karch" CROSS_COMPILE="$cross" -j"$(nproc)" \
	modules_prepare > "$saved/make.log" 2>&1 ||
	{ tail -20 "$saved/make.log"; exit 1; }
if grep -q '^CONFIG_DEBUG_INFO_BTF_MODULES=y' .config &&
   [[ -d tools/bpf/resolve_btfids ]]; then
	make ARCH="$karch" CROSS_COMPILE="$cross" -j"$(nproc)" \
		-C tools/bpf/resolve_btfids > "$saved/btf.log" 2>&1 ||
		{ tail -20 "$saved/btf.log"; exit 1; }
fi
rm -rf include/config include/generated
cp -a "$saved/config" "$saved/generated" include/

tmp=$cache.tmp.$$
mkdir -p "$tmp/tree"
find scripts tools -newer "$saved/stamp" -type f -print0 |
	tar --null -T - -cf - | tar -xf - -C "$tmp/tree"
touch "$tmp/done"
# Two builds racing here make the same files: the first rename wins.
mv -T "$tmp" "$cache" 2>/dev/null || rm -rf "$tmp"
rm -rf "$saved"
