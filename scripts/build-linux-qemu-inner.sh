#!/usr/bin/env bash
set -euo pipefail

version=$1
jobs=$2
package=$4
arch=$(uname -m)
if [[ -n ${3:-} && $arch != "$3" ]]; then
	echo "QEMU builder is $arch, expected $3" >&2
	exit 1
fi
. /etc/os-release
case "$ID" in
	ubuntu|debian)
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq
		apt-get install -y --no-install-recommends build-essential \
			python3-venv ninja-build pkg-config libglib2.0-dev \
			libpixman-1-dev libfdt-dev libcap-ng-dev libslirp-dev \
			libnuma-dev libaio-dev \
			bison flex patch xz-utils
		if [[ $VERSION_ID == 22.04 || $VERSION_ID == 12 ]]; then
			python3 -m venv /tmp/qemu-python
			/tmp/qemu-python/bin/pip install uv==0.9.26
			UV_PYTHON_INSTALL_DIR=/tmp/python UV_PYTHON_BIN_DIR=/tmp/python-bin \
				/tmp/qemu-python/bin/uv python install 3.12
			export PATH="/tmp/python-bin:$PATH"
		fi
		;;
	rocky)
		if [[ ${VERSION_ID%%.*} == 8 ]]; then
			repo=powertools
			compiler=gcc-toolset-14-gcc
		else
			repo=crb
			compiler=gcc
		fi
		dnf install -y --enablerepo="$repo" "$compiler" make python3.12 \
			python3.12-pip ninja-build pkgconf-pkg-config glib2-devel \
			pixman-devel libfdt-devel libcap-ng-devel libslirp-devel \
			numactl-devel libaio-devel \
			bison flex patch xz \
			bzip2 tar gzip zlib-devel
		;;
esac

tar -xJf "/input/qemu-$version.tar.xz" -C /tmp
for patch in /input/patches/*.patch; do
	patch -d "/tmp/qemu-$version" -p1 < "$patch"
done
if [[ $ID == rocky && ${VERSION_ID%%.*} == 8 ]]; then
	# EL8's glib2 is older than QEMU's minimum.
	export PATH="/opt/rh/gcc-toolset-14/root/usr/bin:$PATH"
	dnf install -y libffi-devel gettext
	pcre=pcre2-10.48
	pcre_sha=b6c68fdf6f3ac31388b50aa89ff0fc49c00c987c16e7b5146491d12003f2c8ed
	curl -fLSs "https://github.com/PCRE2Project/pcre2/releases/download/$pcre/$pcre.tar.bz2" \
		-o "/tmp/$pcre.tar.bz2"
	echo "$pcre_sha  /tmp/$pcre.tar.bz2" | sha256sum -c
	tar -xjf "/tmp/$pcre.tar.bz2" -C /tmp
	(
		cd "/tmp/$pcre"
		./configure --prefix=/tmp/pcre --disable-shared --enable-static \
			--with-pic --disable-pcre2grep --disable-tests
		make -j "$jobs" install
	)
	export PKG_CONFIG_PATH=/tmp/pcre/lib/pkgconfig
	glib=glib-2.86.5
	glib_sha=ce85a947bb8b3c0204dbeff79aec39bcb46371c6fafb64ba5b8726c71e038d5f
	curl -fLSs "https://download.gnome.org/sources/glib/2.86/$glib.tar.xz" -o "/tmp/$glib.tar.xz"
	echo "$glib_sha  /tmp/$glib.tar.xz" | sha256sum -c
	tar -xJf "/tmp/$glib.tar.xz" -C /tmp
	python3.12 -m venv /tmp/glib-venv
	/tmp/glib-venv/bin/pip install "/tmp/qemu-$version"/python/wheels/meson-*.whl
	/tmp/glib-venv/bin/meson setup /tmp/glib-build "/tmp/$glib" \
		--prefix=/tmp/glib --libdir=lib --buildtype=release \
		--default-library=static -Dtests=false -Dintrospection=disabled \
		-Dlibmount=disabled -Dselinux=disabled -Dsysprof=disabled
	ninja -C /tmp/glib-build -j "$jobs" install
	export PKG_CONFIG_PATH="/tmp/glib/lib/pkgconfig:$PKG_CONFIG_PATH"
	# Expose GLib's static dependencies without preferring static linkage
	# for unrelated QEMU utilities.
	glib_libs=$(pkg-config --static --libs glib-2.0)
	glib_libs=${glib_libs/-lglib-2.0/"/tmp/glib/lib/libglib-2.0.a"}
	glib_libs=${glib_libs/-lpcre2-8/"/tmp/pcre/lib/libpcre2-8.a"}
	sed -i -e '/^Libs.private:/d' -e '/^Requires.private:/d' \
		-e "s|^Libs:.*|Libs: $glib_libs|" /tmp/glib/lib/pkgconfig/glib-2.0.pc
fi

mkdir /tmp/qemu-build
cd /tmp/qemu-build
"/tmp/qemu-$version/configure" --prefix=/opt/qemu --sysconfdir=/etc \
	--target-list=x86_64-softmmu,aarch64-softmmu \
	--without-default-features --enable-tools --enable-pixman \
	--with-pkgversion="$package" --enable-slirp \
	--enable-kvm --enable-tcg --enable-vhost-kernel --enable-vhost-net \
	--enable-vhost-user --enable-fdt=system --enable-cap-ng --enable-numa \
	--enable-linux-aio --disable-docs
ninja -j "$jobs"
DESTDIR=/tmp/qemu-install ninja install
stage=/tmp/qemu-install/opt/qemu
strip "$stage/bin/qemu-system-x86_64" "$stage/bin/qemu-system-aarch64" \
	"$stage/bin/qemu-img" "$stage/libexec/qemu-bridge-helper"
tar -czf /output/asset.tar.gz -C "$stage" \
	bin/qemu-system-x86_64 bin/qemu-system-aarch64 bin/qemu-img \
	libexec/qemu-bridge-helper share/qemu
