#!/bin/sh
# Build the QEMU that shmrdma and shmnet need on macOS (Apple Silicon),
# and package it the way ltvm publishes its own QEMU.
#
# Homebrew's QEMU is built without vhost-user, so it has no
# vhost-user-fs-pci and no -netdev vhost-user, and QEMU builds ivshmem
# only on Linux, so it has no ivshmem-plain for --p2pmem.  This builds
# the same release with both.  QEMU's meson turns vhost-user off by
# default outside Linux.  The patch next to this script fixes two things
# that break without eventfd: hw/net/vhost_net.c includes a Linux-only
# header, and vhost-user's SET_VRING_KICK writes a kick into the kick
# fd, which off Linux is the read end of a pipe (EBADF, and vhost start
# fails).  qemu-ivshmem-non-linux.patch builds ivshmem-plain where there
# is no eventfd: it maps a memory backend into a BAR and rings no
# doorbells, so it needs none (ivshmem-doorbell refuses its peers' fds).
# qemu-migration-zero-pages.patch keeps a guest restored from a file from
# holding its empty flash (128 MB), and qemu-hvf-release-ram.patch makes
# free page reporting give a guest's free memory back to macOS.
# qemu-hvf-cpu-on.patch lets a guest switch a vCPU off and on again,
# which crashed it.
# The -netdev stream patch, for the nodes of a forked cluster, is the
# Linux build's.
#
#   build-qemu.sh [OUTDIR]       default OUTDIR: .
#
# Writes OUTDIR/qemu-$VERSION-$REVISION-macos-arm64.tar.gz and its .sha256:
# bin/qemu-system-aarch64, share/qemu, and lib/ with the few Homebrew
# dylibs it loads (glib, pixman, libslirp, zstd and theirs), so it runs
# without Homebrew.  share/doc/ltvm-qemu/ lists each component's
# version, license and source, with the license files and the patches.
# The release should also carry the QEMU source tarball, the patches, and
# the source of each LGPL library (glib, gettext) with Homebrew's patch
# and formula for it; see the release notes of qemu-macos-11.1.3-1.
#
# ltvm installs it (`ltvm install`, or `ltvm doctor --fix --shmrdma`)
# from the GitHub release qemu-macos-$VERSION-$REVISION.  To publish a
# new build:
#
#   gh release create qemu-macos-$VERSION-$REVISION \
#       -R lustre-tools/lustre-test-vms <tarball> <tarball>.sha256
#
# The version is QEMU_MACOS_VERSION in ltvm_pkg/qemu_config.py, the
# same source version as Linux.  Bump its revision when the patches or
# configure flags change.  Set _QEMU_MACOS_SHA256 in
# ltvm_pkg/host_setup.py to the built digest.
#
# Needs: Xcode command line tools, and from Homebrew ninja, pkg-config,
# glib, pixman, libslirp and zstd (at build time only).
set -eu

here=$(cd "$(dirname "$0")" && pwd)
release=$(PYTHONPATH="$here/../.." python3 -c \
	'from ltvm_pkg.qemu_config import QEMU_MACOS_VERSION; print(QEMU_MACOS_VERSION)')
VERSION=v${release%-*}
REVISION=${release##*-}
outdir=$(cd "${1:-.}" && pwd)
src=${QEMU_SRC:-$PWD/qemu-$VERSION}
name=qemu-${VERSION#v}-$REVISION-macos-arm64

if [ ! -d "$src" ]; then
	git clone --depth 1 -b "$VERSION" \
		https://gitlab.com/qemu-project/qemu.git "$src"
fi
cd "$src"
set -- "$here/qemu-vhost-user-non-linux.patch" "$here/qemu-ivshmem-non-linux.patch" \
	"$here/qemu-migration-zero-pages.patch" \
	"$here/qemu-hvf-release-ram.patch" \
	"$here/qemu-hvf-cpu-on.patch" \
	"$here/../../scripts/qemu/0002-net-stream-let-NICs-offload-checksums-and-segmentati.patch"
for p in "$@"; do
	if ! git apply --reverse --check "$p" 2>/dev/null; then
		git apply "$p"
	fi
done
# Only the host features ltvm's guests use: no display, audio, USB,
# TLS, curl or ssh, so the package carries four Homebrew dylibs.
mkdir -p build-pkg
cd build-pkg
../configure \
	--prefix=/opt/qemu \
	--target-list=aarch64-softmmu \
	--without-default-features \
	--enable-hvf \
	--enable-vhost-user \
	--enable-vhost-net \
	--enable-slirp \
	--enable-zstd \
	--enable-pixman \
	--enable-fdt=internal \
	--disable-docs
ninja
stage=$(mktemp -d "${TMPDIR:-/tmp}/qemu-stage.XXXXXX")
trap 'rm -rf "$stage"' EXIT
DESTDIR="$stage" ninja install >/dev/null
python3 "$here/package-qemu.py" "$stage/opt/qemu" \
	"$src/accel/hvf/entitlements.plist" "$outdir/$name.tar.gz" \
	"$src" "$@"
