#!/usr/bin/env bash
# Install Whamcloud's e2fsprogs packages in place of the distro's: the
# builds Autotest puts on its test nodes, from
# https://downloads.whamcloud.com/public/e2fsprogs/.
#
# Whamcloud publishes them for EL 8, 9 and 10 (x86_64 and aarch64) and
# SLES 15 SP4 to SP7 and 16 (x86_64 only; Leap 15.N takes SLES 15 SPN's).
# Anywhere else the same tag is built from source by build-e2fsprogs.sh,
# as Debian and Ubuntu images do.
#
# The version is build-e2fsprogs.sh's DEFAULT_E2FS_TAG, so the build
# containers and the images carry the same e2fsprogs.
#
# Usage: install-e2fsprogs-wc.sh
set -euo pipefail

HERE=$(dirname "$0")
TAG=$(sed -n 's/^DEFAULT_E2FS_TAG="\(.*\)"$/\1/p' "$HERE/build-e2fsprogs.sh")
[[ -n "$TAG" ]] || { echo "e2fsprogs: no DEFAULT_E2FS_TAG" >&2; exit 1; }
VER=${TAG#v}		# 1.47.4-wc2
DIR=${VER/-wc/.wc}	# 1.47.4.wc2, as downloads.whamcloud.com names it
BASE=https://downloads.whamcloud.com/public/e2fsprogs/$DIR
ARCH=$(uname -m)
# shellcheck disable=SC1090
. "${OS_RELEASE:-/etc/os-release}"

# Packages always installed, and those replaced only when present (the
# distro's -devel would otherwise pin its own library version).
if command -v dnf >/dev/null; then
	SUB=el$(rpm --eval %rhel)
	REL=$SUB.$ARCH
	PKGS=(e2fsprogs e2fsprogs-libs libcom_err libss)
	IF_PRESENT=(e2fsprogs-devel e2fsprogs-static libcom_err-devel
		    libss-devel)
elif command -v zypper >/dev/null && [[ "$ARCH" == x86_64 ]]; then
	case "$VERSION_ID" in
	15.*)	SUB=sles15sp${VERSION_ID#15.} ;;
	16*)	SUB=sles16 ;;
	*)	SUB="" ;;
	esac
	REL=suse.$ARCH
	PKGS=(e2fsprogs libext2fs2 libcom_err2)
	IF_PRESENT=(e2fsprogs-devel libext2fs-devel libcom_err-devel)
fi

if [[ -z "${SUB:-}" ]]; then
	echo "e2fsprogs: no Whamcloud packages for $ID $VERSION_ID $ARCH;" \
	     "building $TAG from source"
	exec bash "$HERE/build-e2fsprogs.sh" "$TAG"
fi

for p in "${IF_PRESENT[@]}"; do
	if rpm -q --quiet "$p"; then
		PKGS+=("$p")
	fi
done
URLS=()
for p in "${PKGS[@]}"; do
	URLS+=("$BASE/$SUB/RPMS/$ARCH/$p-$VER.$REL.rpm")
done

echo "e2fsprogs: installing Whamcloud $VER ($SUB/$ARCH): ${PKGS[*]}"
if command -v dnf >/dev/null; then
	dnf -y install "${URLS[@]}"
	dnf clean all
else
	zypper -n --no-gpg-checks install --allow-unsigned-rpm "${URLS[@]}"
	zypper clean -a
fi

# Fail the build rather than ship an image whose tools are not the ones
# the packages named.
for p in "${PKGS[@]}"; do
	have=$(rpm -q --qf '%{VERSION}-%{RELEASE}' "$p")
	[[ "$have" == "$VER".* || "$have" == "$VER" ]] || {
		echo "e2fsprogs: $p is $have, not $VER" >&2
		exit 1
	}
done
mke2fs -V 2>&1 | grep -F "mke2fs $VER " || {
	echo "e2fsprogs: mke2fs is not $VER" >&2
	exit 1
}
