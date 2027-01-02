#!/bin/bash
# Runs inside the target's build container.  Builds Lustre's kernel
# modules (and ZFS's) the way a node installing the DKMS packages does,
# and puts them in a staging tree in place of the ones make built.
#
# The packages are built as `make dkms-rpm` builds them, unpacked with
# rpm, and handed to dkms for the ltvm kernel.  Their dependencies and
# scriptlets are skipped: the container has no kernel package, and the
# scriptlets build for the kernel that is running.
#
# Inputs (env):
#   KVER    -- kernel release string
#   MODULE  -- lustre-all or lustre-client
#   OMP_NUM_THREADS -- parallel make jobs: dkms and Lustre's dkms.conf
#              take their -j from nproc, which honours it
#
# Mounts:
#   /kernel     (ro)  kernel build-tree
#   /lustre-src (rw)  a copy of the Lustre sources
#   /zfs        (ro)  built ZFS source tree (lustre-all only)
#   /staging    (rw)  the Lustre build's DESTDIR tree

set -euo pipefail

: "${KVER:?}" "${MODULE:?}"
ARCH=$(uname -m)
PKGS=/tmp/dkms-pkgs
mkdir -p "$PKGS"

echo "==> Installing dkms"
dnf -y --refresh install dkms rpm-build ncompress \
    libtirpc-devel libblkid-devel libuuid-devel libattr-devel \
    > /tmp/dnf.log 2>&1 || { cat /tmp/dnf.log >&2; exit 1; }
DKMS_VER=$(rpm -q --qf '%{VERSION}' dkms)

# $1 module, $2 version
dkms_build() {
    local log=/var/lib/dkms/$1/$2/build/make.log

    dkms add -m "$1" -v "$2"
    dkms build -m "$1" -v "$2" -k "$KVER" -a "$ARCH" || {
        echo "error: dkms build of $1 $2 failed; the end of $log:" >&2
        tail -n 100 "$log" >&2
        # Lustre's configure only points at its log, which goes with the
        # container.
        ! grep -q 'config\.log' "$log" || {
            echo "the last errors in ${log%/*}/config.log:"
            grep -E '(error|ERROR|Error)[: ]' "${log%/*}/config.log" |
                tail -n 20 | cut -c 1-300
        } >&2 || :
        exit 1
    }
    dkms install --force -m "$1" -v "$2" -k "$KVER" -a "$ARCH"
}

rm -rf "/lib/modules/$KVER"
mkdir -p "/lib/modules/$KVER"
ln -s /kernel "/lib/modules/$KVER/build"
ln -s /kernel "/lib/modules/$KVER/source"
cp /kernel/modules.order /kernel/modules.builtin* "/lib/modules/$KVER/" \
    2>/dev/null || :

ZFS_VER=
if [[ $MODULE == lustre-all ]]; then
    echo "==> Building the zfs-dkms package"
    cp -a /zfs /tmp/zfs
    cd /tmp/zfs
    make -s distclean > /dev/null 2>&1 || :
    ./configure --with-config=srpm > /tmp/zfs-conf.log 2>&1 ||
        { tail -n 50 /tmp/zfs-conf.log >&2; exit 1; }
    make rpm-dkms > /tmp/zfs-rpm.log 2>&1 ||
        { tail -n 50 /tmp/zfs-rpm.log >&2; exit 1; }
    cp zfs-dkms-*.noarch.rpm "$PKGS/"
    ZFS_VER=$(rpm -qp --qf '%{VERSION}' "$PKGS"/zfs-dkms-*.noarch.rpm)
    rpm -i --nodeps --noscripts "$PKGS"/zfs-dkms-*.noarch.rpm
    echo "==> Building ZFS $ZFS_VER with dkms $DKMS_VER for $KVER"
    dkms_build zfs "$ZFS_VER"
    with=(--with servers --with zfs --with ldiskfs)
else
    with=(--without servers)
fi

echo "==> Building the $MODULE-dkms package"
# As root's own files: `make dist` keeps their owner, and cannot when
# the host's group is not one the container knows.
cp -dR --preserve=mode,timestamps /lustre-src /tmp/lustre-src
find /tmp/lustre-src -type d -exec chmod g-s {} +
cd /tmp/lustre-src
[[ ! -f Makefile ]] || make -s distclean > /dev/null 2>&1 || :
{ sh autogen.sh && ./configure --enable-dist && make dist &&
    rpmbuild --define "_topdir /tmp/rpmbuild" --define "_sourcedir $PWD" \
        "${with[@]}" -bb lustre-dkms.spec; } > /tmp/lustre-rpm.log 2>&1 ||
    { tail -n 50 /tmp/lustre-rpm.log >&2; exit 1; }
cp /tmp/rpmbuild/RPMS/noarch/"$MODULE"-dkms-*.rpm "$PKGS/"
LUSTRE_VER=$(rpm -qp --qf '%{VERSION}' "$PKGS/$MODULE"-dkms-*.rpm)
rpm -i --nodeps --noscripts "$PKGS/$MODULE"-dkms-*.rpm
echo "==> Building $MODULE $LUSTRE_VER with dkms $DKMS_VER for $KVER"
dkms_build "$MODULE" "$LUSTRE_VER"

echo "==> Replacing the staged modules"
declare -A built=()
while IFS= read -r ko; do
    case $ko in
    *.xz) xz -d "$ko" ;;
    *.gz) gzip -d "$ko" ;;
    *.zst) zstd -q -d --rm "$ko" ;;
    esac
    name=${ko##*/}
    built[${name%%.ko*}]=${ko%.ko*}.ko
done < <(find "/lib/modules/$KVER" -path '*/build' -prune -o \
    -path '*/source' -prune -o -type f -name '*.ko*' -print)

replaced=()
while IFS= read -r ko; do
    name=${ko##*/}
    name=${name%.ko}
    [[ -n ${built[$name]:-} ]] || continue
    install -m 644 "${built[$name]}" "$ko"
    replaced+=("$name")
    unset "built[$name]"
done < <(find "/staging/lib/modules/$KVER" -type f -name '*.ko')
# ZFS's own, where its `make install` puts them: a deploy ships ZFS
# first and this tree over it.
for name in "${!built[@]}"; do
    install -D -m 644 "${built[$name]}" \
        "/staging/lib/modules/$KVER/extra/$name.ko"
    replaced+=("$name")
done

need=(lnet lustre ptlrpc)
[[ $MODULE != lustre-all ]] || need+=(zfs spl osd_zfs osd_ldiskfs ldiskfs)
for name in "${need[@]}"; do
    [[ " ${replaced[*]} " == *" $name "* ]] ||
        { echo "error: dkms built no $name.ko" >&2; exit 3; }
done

{
    echo "dkms=$DKMS_VER"
    echo "package=$MODULE-dkms-$LUSTRE_VER"
    [[ -z $ZFS_VER ]] || echo "zfs=zfs-dkms-$ZFS_VER"
    printf '%s\n' "${replaced[@]}" | LC_ALL=C sort | paste -sd' ' |
        sed 's/^/modules=/'
} > /staging/.ltvm-dkms
echo "==> dkms built ${#replaced[@]} modules"
