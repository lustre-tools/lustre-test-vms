#!/usr/bin/env bash
# Install Whamcloud's SLES 16 e2fsprogs packages in place of Leap 16's,
# as common/install-e2fsprogs-wc.sh does for the other SUSE and EL
# images.
#
# That script installs through zypper, which fails here: Whamcloud's
# sles16 RPMs list every library and program twice, under /lib64 and
# /usr/lib64, /sbin and /usr/sbin, and on SLES 16's merged /usr (/lib64
# and /sbin are links into /usr) each pair is one file, which rpm then
# refuses to unpack ("conflicts between attempted installs" of the same
# package).  rpm --excludepath drops the /lib64 and /sbin halves; the
# files arrive through their /usr names.  Kept apart from the common
# script so that no other image's input hash moves.
#
# Usage: install-e2fsprogs-wc.sh  (from the directory holding
# build-e2fsprogs.sh, for its DEFAULT_E2FS_TAG)
set -euo pipefail

HERE=$(dirname "$0")
TAG=$(sed -n 's/^DEFAULT_E2FS_TAG="\(.*\)"$/\1/p' "$HERE/build-e2fsprogs.sh")
[[ -n "$TAG" ]] || { echo "e2fsprogs: no DEFAULT_E2FS_TAG" >&2; exit 1; }
VER=${TAG#v}		# 1.47.4-wc2
DIR=${VER/-wc/.wc}	# 1.47.4.wc2, as downloads.whamcloud.com names it
ARCH=$(uname -m)
BASE=https://downloads.whamcloud.com/public/e2fsprogs/$DIR/sles16/RPMS/$ARCH

PKGS=(e2fsprogs libext2fs2 libcom_err2)
for p in e2fsprogs-devel libext2fs-devel libcom_err-devel; do
	if rpm -q --quiet "$p"; then
		PKGS+=("$p")
	fi
done

# e2fsprogs requires info, which a --no-recommends image lacks
zypper -n install --no-recommends info

mkdir -p /tmp/e2fsprogs-wc
for p in "${PKGS[@]}"; do
	curl -fsSL -o "/tmp/e2fsprogs-wc/$p.rpm" \
		"$BASE/$p-$VER.suse.$ARCH.rpm"
done
echo "e2fsprogs: installing Whamcloud $VER (sles16/$ARCH): ${PKGS[*]}"
rpm -Uvh --excludepath=/lib64 --excludepath=/sbin /tmp/e2fsprogs-wc/*.rpm
rm -rf /tmp/e2fsprogs-wc
zypper clean -a

for p in "${PKGS[@]}"; do
	have=$(rpm -q --qf '%{VERSION}-%{RELEASE}' "$p")
	[[ "$have" == "$VER".* || "$have" == "$VER" ]] || {
		echo "e2fsprogs: $p is $have, not $VER" >&2
		exit 1
	}
done
mke2fs -V 2>&1 | grep -q "$VER" || {
	echo "e2fsprogs: mke2fs is not $VER" >&2
	exit 1
}
