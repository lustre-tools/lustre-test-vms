#!/usr/bin/env bash
# Disable slow or unnecessary services and kernel modules.
#
# Pass additional service names to mask as arguments, e.g.:
#   setup-services.sh dnf-makecache.timer
set -euo pipefail

# Always mask these in every VM image
MASK_ALWAYS=(
    systemd-hwdb-update
    firewalld
)

# Caller can pass extra services to mask (distro-specific timers, etc.)
MASK_EXTRA=("$@")

systemctl mask "${MASK_ALWAYS[@]}" "${MASK_EXTRA[@]}" 2>/dev/null || true

# Blacklist DRM -- no display hardware in microvm
mkdir -p /etc/modprobe.d
cat > /etc/modprobe.d/no-drm.conf <<'EOF'
blacklist drm
EOF

# sanity 54c needs /dev/loop0 and a free loop device.  The module makes no
# nodes of its own accord on EL kernels.
mkdir -p /etc/modules-load.d
echo loop > /etc/modules-load.d/ltvm-loop.conf
echo "options loop max_loop=8" > /etc/modprobe.d/ltvm-loop.conf

# sssd-kcm's drop-in makes KCM: every user's default ccache, which needs
# its socket running; keep the distro's keyring default.
if [[ -f /etc/krb5.conf.d/kcm_default_ccache ]]; then
	sed -i 's/^[[:space:]]*default_ccache_name/#&/' \
		/etc/krb5.conf.d/kcm_default_ccache
fi

# parallel-scale-cifs starts Samba itself, with `service smb`.  Debian and
# Ubuntu enable the daemons on install and name the unit smbd.
# One at a time: a missing unit makes systemctl skip the others.
for unit in smbd nmbd smb nmb samba-ad-dc winbind; do
	systemctl disable "$unit" 2>/dev/null || true
done
if [[ -f /usr/lib/systemd/system/smbd.service ]]; then
	ln -sf /usr/lib/systemd/system/smbd.service \
		/etc/systemd/system/smb.service
fi
