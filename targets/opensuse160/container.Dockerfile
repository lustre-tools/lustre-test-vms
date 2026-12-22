ARG BASE_IMAGE=registry.opensuse.org/opensuse/leap:16.0
FROM ${BASE_IMAGE}

# openSUSE Leap 16.0 build container for SLES 16 kernel and Lustre
# client builds.  SUSE builds the SLES 16 kernels with GCC 13
# (GCC_VERSION in rpm/config.sh of SUSE/kernel-source), where Leap 16's
# default gcc is 15; see the gcc-13 links below.

# Install build packages from the shared common/packages-dev.txt,
# translating RHEL names through package-map.txt ("-" means skip).
# --no-recommends: crash and friends recommend a kernel-default, which
# would put a distro kernel in a container that builds its own.
COPY common/packages-dev.txt      /tmp/packages-dev.txt
COPY opensuse160/package-map.txt /tmp/package-map.txt
# The base image can carry a library newer than the -devel package the
# repos have for it, so the install must be allowed to downgrade:
# --force-resolution, then check that zypper kept every package rather
# than dropping one to resolve.
RUN zypper -q --gpg-auto-import-keys refresh \
    && zypper -n install --no-recommends findutils \
    && cat /tmp/packages-dev.txt \
        | grep -v '^\s*#' | grep -v '^\s*$' \
        | sort -u \
        | awk 'NR==FNR { \
                 if ($0 ~ /^[[:space:]]*#/ || $0 ~ /^[[:space:]]*$/) next; \
                 rhel=$1; \
                 sub(/^[^[:space:]]+[[:space:]]+/, ""); \
                 map[rhel]=$0; \
                 next \
               } \
               { if ($1 in map) { if (map[$1] != "-") print map[$1] } \
                 else print $1 }' \
            /tmp/package-map.txt - \
        | tr ' ' '\n' \
        | sort -u > /tmp/packages.txt \
    && printf '%s\n' zstd gcc13 gcc13-c++ >> /tmp/packages.txt \
    && xargs zypper -n install --no-recommends --force-resolution \
        < /tmp/packages.txt \
    && xargs rpm -q --whatprovides < /tmp/packages.txt > /dev/null \
    && zypper clean -a \
    && rm -f /tmp/packages-dev.txt /tmp/package-map.txt /tmp/packages.txt

# GCC 13 as gcc, cc and g++, so the kernel and Lustre (which must build
# its modules with the kernel's compiler) both get it.  /usr/local/bin
# comes after ccache's directory on PATH and before /usr/bin.
RUN for t in gcc cc g++ c++ cpp gcc-ar gcc-nm gcc-ranlib gcov; do \
        src=/usr/bin/${t}-13; \
        case $t in cc) src=/usr/bin/gcc-13 ;; c++) src=/usr/bin/g++-13 ;; esac; \
        ln -sf "$src" "/usr/local/bin/$t"; \
    done \
    && /usr/local/bin/gcc --version | grep -q ' 13\.'

# Whamcloud-patched e2fsprogs (needed for Lustre userspace tools).
COPY common/build-e2fsprogs.sh /tmp/build-e2fsprogs.sh
RUN bash /tmp/build-e2fsprogs.sh && rm /tmp/build-e2fsprogs.sh

# configure's default libdir is ${exec_prefix}/lib.  EL's
# /usr/share/config.site makes it lib64 for prefix /usr, which is where
# SLES's Lustre packages install too, and a cluster's rocky and SUSE
# nodes share one cfg/local.sh naming it.  SUSE's equivalent is in
# site-config, which only a login shell's CONFIG_SITE points at.  Not
# at /usr/share/config.site: the SUSE file sources that one itself.
# Leap 16 names the file <arch>-pc-linux-gnu, where 15.6 had
# <arch>-unknown-linux-gnu; a dangling link would quietly give lib.
RUN zypper -n install --no-recommends site-config \
    && cd /usr/share/site \
    && ln -s "$(ls -1 "$(uname -m)"-*-linux-gnu | head -n 1)" native \
    && test -f native \
    && zypper clean -a
ENV CONFIG_SITE=/usr/share/site/native

# No aarch64 cross toolchain: this target is x86_64 only for now (the
# cross sysroot setup in lustre_build.py and image_build.py is written
# for Leap 15's gcc7 and update repos).

ENV PATH="/usr/lib64/ccache:/usr/local/bin:${PATH}"
ENV CCACHE_DIR="/ccache"

WORKDIR /build
ENTRYPOINT ["/bin/bash"]
