#!/usr/bin/env bash
set -euo pipefail

version=$1
jobs=$2
. /etc/os-release
case "$ID" in
	ubuntu|debian)
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq
		apt-get install -y --no-install-recommends build-essential \
			python3-venv ninja-build pkg-config libglib2.0-dev \
			libpixman-1-dev libfdt-dev libcap-ng-dev bison flex xz-utils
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
			pixman-devel libfdt-devel libcap-ng-devel bison flex xz \
			bzip2 tar gzip
		;;
esac

tar -xJf "/input/qemu-$version.tar.xz" -C /tmp
if [[ $ID == rocky && ${VERSION_ID%%.*} == 8 ]]; then
	# EL8's glib2 is older than QEMU's minimum.
	export PATH="/opt/rh/gcc-toolset-14/root/usr/bin:$PATH"
	dnf install -y libffi-devel pcre2-devel gettext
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
	export PKG_CONFIG_PATH=/tmp/glib/lib/pkgconfig
	printf '%s\n' '#!/bin/sh' 'exec /usr/bin/pkg-config --static "$@"' > /tmp/pkg-config
	chmod +x /tmp/pkg-config
	export PKG_CONFIG=/tmp/pkg-config
fi

mkdir /tmp/qemu-build
cd /tmp/qemu-build
"/tmp/qemu-$version/configure" --prefix=/opt/qemu --sysconfdir=/etc \
	--target-list=x86_64-softmmu,aarch64-softmmu \
	--without-default-features --enable-tools --enable-pixman \
	--enable-kvm --enable-tcg --enable-vhost-kernel --enable-vhost-net \
	--enable-vhost-user --enable-fdt=system --enable-cap-ng \
	--disable-docs
ninja -j "$jobs"
DESTDIR=/tmp/qemu-install ninja install
stage=/tmp/qemu-install/opt/qemu
strip "$stage/bin/qemu-system-x86_64" "$stage/bin/qemu-system-aarch64" \
	"$stage/bin/qemu-img" "$stage/libexec/qemu-bridge-helper"
tar -czf /output/asset.tar.gz -C "$stage" \
	bin/qemu-system-x86_64 bin/qemu-system-aarch64 bin/qemu-img \
	libexec/qemu-bridge-helper share/qemu
