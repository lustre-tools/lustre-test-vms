#!/bin/bash
# Build ltvm's QEMU for Windows: upstream QEMU plus the patches in this
# directory, cross-compiled in the container QEMU's own tree defines,
# and packed with the DLLs and firmware it needs to run from any
# directory.  The result is published as the GitHub release
# qemu-windows-<version> and fetched by `ltvm install --whpx-qemu`
# (whpx.py pins its version and sha256).
#
# usage: build-qemu.sh [OUTPUT_DIR]      (default: the current directory)
# needs: git, podman, zip
set -euo pipefail

QEMU_TAG=v11.2.0
# Bump with any change to the patches or the build; whpx.py names it.
BUILD=5
VERSION="${QEMU_TAG#v}-$BUILD"
# What this build can do that upstream cannot; whpx.py reads it.
FEATURES="ram-discard nmi ivshmem-plain nested-virt nested-mmio snapshot snapshot-pmu shmrdma pause-clock direct-file-io"
FEATURES+=" shmrdma-regions shmrdma-reclaim shmnet-mq shmrdma-control freeze-failover"
FEATURES+=" aarch64-tcg win32-numa file-backed-ram"
FEATURES+=" win32-file-vector-io win32-file-sparse-zeroes"

here=$(cd "$(dirname "$0")" && pwd)
out=$(cd "${1:-.}" && pwd)
repo=$(cd "$here/../../../.." && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/ltvm-qemu-win.XXXXXX")
cleanup() {
	rc=$?
	if ((rc)); then
		for log in "$work/configure.log" "$work/build.log" "$work/install.log"; do
			if [[ -f $log ]]; then
				cat "$log"
			fi
		done
	fi
	rm -rf "$work"
}
trap cleanup EXIT

mkdir -p "$work/patches"
cp "$here"/*.patch "$work/patches/"
git clone -q --depth 1 --branch "$QEMU_TAG" \
	https://gitlab.com/qemu-project/qemu.git "$work/qemu"
mkdir -p "$work/shmrdma/"{daemon,include}
cp "$repo/shmrdma/daemon/"*.{c,h} "$work/shmrdma/daemon/"
cp "$repo/shmrdma/include/"*.h "$work/shmrdma/include/"
cd "$work/qemu"
git -c user.name=ltvm -c user.email=ltvm@localhost am -q "$work/patches"/*.patch
build_id=$(git rev-parse HEAD^{tree})

cmp include/hw/virtio/win32-shm-protocol.h "$work/shmrdma/include/win32-shm-protocol.h"

image=ltvm-qemu-win64-cross
podman build -q -t "$image" \
	-f tests/docker/dockerfiles/fedora-win64-cross.docker \
	tests/docker/dockerfiles > /dev/null

podman run --rm -v "$work:/work:z" -w /work/qemu \
	--env "LTVM_QEMU_BUILD_JOBS=${LTVM_QEMU_BUILD_JOBS:-8}" "$image" bash -euc '
	mkdir build && cd build
	../configure --cross-prefix=x86_64-w64-mingw32- \
		--target-list=x86_64-softmmu,aarch64-softmmu --enable-whpx --enable-slirp \
		--disable-docs --disable-sdl --disable-gtk --disable-opengl \
		--disable-rust --disable-werror --disable-guest-agent \
		--disable-tools --with-pkgversion="ltvm '"$VERSION $build_id"'" \
		--prefix=/qemu > /work/configure.log 2>&1
	ninja -j "$LTVM_QEMU_BUILD_JOBS" > /work/build.log 2>&1
	DESTDIR=/work/stage ninja -j "$LTVM_QEMU_BUILD_JOBS" install > /work/install.log 2>&1

	# The DLLs the executable loads, found by walking its imports.
	bundle=/work/bundle
	mkdir -p $bundle
	cp /work/stage/qemu/qemu-system-{x86_64,aarch64}.exe "$bundle/"
	x86_64-w64-mingw32-gcc -O2 -std=gnu11 -static -pthread \
		-o "$bundle/shmrdmad.exe" /work/shmrdma/daemon/shmrdmad.c \
		-lws2_32 -ladvapi32
	cp -r /work/shmrdma "$bundle/shmrdma-source"
	cp -r /work/stage/qemu/share $bundle/share
	# Built with QEMU rather than taken from the sysroot (libslirp).
	find /work/stage /work/qemu/build/subprojects -name "*.dll" -exec cp -n {} $bundle/ \;
	sysroot=/usr/x86_64-w64-mingw32/sys-root/mingw/bin
	todo=($bundle/qemu-system-{x86_64,aarch64}.exe $bundle/*.dll)
	while ((${#todo[@]})); do
		f=${todo[0]}; todo=("${todo[@]:1}")
		for dll in $(x86_64-w64-mingw32-objdump -p "$f" |
			     sed -n "s/^\tDLL Name: //p"); do
			[[ -f $bundle/$dll ]] && continue
			if [[ ! -f $sysroot/$dll ]]; then
				# Windows own DLLs are all upper or mixed case there.
				case ${dll,,} in
				lib*) echo "missing $dll, needed by $f" >&2; exit 1 ;;
				esac
				continue
			fi
			cp "$sysroot/$dll" $bundle/
			todo+=("$bundle/$dll")
		done
	done
'

bundle="$work/bundle"
printf 'version=%s\nbuild-id=%s\nfeatures=%s\n' "$VERSION" "$build_id" "$FEATURES" > "$bundle/LTVM-QEMU"
cp COPYING "$bundle/COPYING"
mv "$work/patches" "$bundle/"

asset="qemu-$VERSION-windows-x86_64.zip"
rm -f "$out/$asset"
(cd "$bundle" && zip -q -r -X "$out/$asset" .)
sha256sum "$out/$asset"
