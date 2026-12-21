#!/usr/bin/env bash
# Configure SSH for passwordless root access and inter-VM connectivity.
#
# - Enables sshd
# - Allows root login with empty password
# - Generates persistent SSH host keys
# - Creates a shared ed25519 key so VMs can SSH to each other without prompts
set -euo pipefail

# Enable sshd (service name differs: sshd on RHEL, ssh on Debian).
# Ask for ssh first: Debian 13's ssh.service lists sshd.service as an
# alias, which `systemctl enable` refuses.  Match the listing rather
# than the exit status, which EL8's systemd leaves 0 for no match.
if systemctl list-unit-files ssh.service | grep '^ssh\.service' >/dev/null; then
	systemctl enable ssh
else
	systemctl enable sshd
fi

# Allow root login with empty password, and raise the connection
# concurrency limits for the Lustre test framework.
#
# MaxStartups: the framework fans out over pdsh and opens a burst of
# short-lived connections on nearly every helper -- do_nodes,
# load_modules_remote, per-facet stop/start, the client-load drivers.
# sshd's default (10:30:100) starts randomly refusing unauthenticated
# connections past 10 in flight, which surfaces mid-run as
# "ssh_exchange_identification: Connection closed by remote host"
# rather than as a clean test failure.  100:30:200 keeps the same
# shape (drop probability ramps from 30% at the low mark to 100% at
# the high mark) with headroom for a fan-out across every node.
#
# MaxSessions: pdsh opens one connection per node, but the framework
# also multiplexes several exec channels over a single connection
# when ControlMaster is in play.  The default of 10 is low enough to
# stall a wide do_nodes; 100 costs nothing on an idle VM.
SSHD_LIMITS='MaxStartups 100:30:200
MaxSessions 100'

# Use sshd_config.d if available (Ubuntu 24.04+), else append to main config
if [[ -d /etc/ssh/sshd_config.d ]]; then
	cat > /etc/ssh/sshd_config.d/99-ltvm.conf <<SSHEOF
PermitRootLogin yes
PermitEmptyPasswords yes
${SSHD_LIMITS}
SSHEOF
else
	echo "PermitRootLogin yes"      >> /etc/ssh/sshd_config
	echo "PermitEmptyPasswords yes" >> /etc/ssh/sshd_config
	echo "${SSHD_LIMITS}"           >> /etc/ssh/sshd_config
fi

# Clear root password
passwd -d root

# Generate host keys so they persist across boots
ssh-keygen -A

# Shared inter-VM key: all VMs share the same ed25519 keypair so any
# VM can SSH to any other without needing to exchange keys at runtime.
mkdir -p /root/.ssh
chmod 700 /root/.ssh
ssh-keygen -t ed25519 -f /root/.ssh/id_ed25519 -N "" -q
cp /root/.ssh/id_ed25519.pub /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys

cat > /root/.ssh/config <<'SSHCFG'
Host *
    StrictHostKeyChecking no
    UserKnownHostsFile /dev/null
    LogLevel ERROR
SSHCFG
chmod 600 /root/.ssh/config

# Connection sharing for guest-to-guest ssh.  On a cluster the test
# framework sends each remote command as a new pdsh ssh, and a new
# connection and login cost the receiving node over ten times what a
# session on a shared connection does.  The options live in a wrapper
# ahead of /usr/bin/ssh on PATH rather than in /root/.ssh/config,
# because the master ssh keeps the working directory it started in: one
# started under a Lustre mount makes its umount fail with EBUSY, so the
# wrapper starts ssh from /.  Interactive use (a tty on stdin) and a
# caller that sets Control* options itself (Lustre change 69318) get
# plain ssh, as does scp, which runs /usr/bin/ssh by path.
# ltvm-power closes a node's master before powering it off; the
# keepalive closes one to a node that went away some other way.
cat > /usr/local/bin/ssh <<'SSHWRAP'
#!/bin/bash
# Written by ltvm's setup-ssh.sh: share one connection per node.
shopt -s nocasematch
if [[ -t 0 || " $* " == *control* ]] || ! cd /; then
	exec /usr/bin/ssh "$@"
fi
exec /usr/bin/ssh -o ControlMaster=auto -o ControlPath=/tmp/.ltvm-ssh-%i-%C \
	-o ControlPersist=120 -o ServerAliveInterval=15 \
	-o ServerAliveCountMax=4 "$@"
SSHWRAP
chmod 755 /usr/local/bin/ssh

# Each remote command runs in `bash -c`, which reads root's .bashrc, and
# on EL /etc/bashrc then sources every /etc/profile.d script.  These
# took 74 ms of guest CPU per command (modules.sh alone starts tclsh)
# and nothing in the tests needs them; lustre-tests-path.sh stays.  EL8
# and EL9's openmpi requires environment-modules, so there only its
# scripts go.
for pkg in environment-modules scl-utils; do
	if command -v rpm >/dev/null && rpm -q --quiet "$pkg"; then
		rpm -e "$pkg" 2>/dev/null || true
	fi
done
for script in modules scl-init debuginfod which2 colorgrep colorzgrep \
	colorxzgrep; do
	rm -f "/etc/profile.d/$script.sh" "/etc/profile.d/$script.csh"
done

# No logind session per ssh login: pam_systemd registers each one, with
# a session scope and its journal lines, and nothing in the tests uses
# them.  sshd gets a copy of the session stack it includes, without
# pam_systemd; the other services keep theirs.
pamdir=/etc/pam.d
sed -i '/pam_systemd\.so/d' "$pamdir/sshd"
while read -r inc; do
	grep -q pam_systemd "$pamdir/$inc" 2>/dev/null || continue
	grep -v pam_systemd "$pamdir/$inc" > "$pamdir/$inc-ltvm-sshd"
	sed -i -E "s/^((session[[:space:]]+(include|substack)|@include)[[:space:]]+)$inc[[:space:]]*\$/\1$inc-ltvm-sshd/" \
		"$pamdir/sshd"
done < <(sed -n -E 's/^(session[[:space:]]+(include|substack)|@include)[[:space:]]+([^[:space:]]+)[[:space:]]*$/\3/p' \
	"$pamdir/sshd")

# Users required by the Lustre test framework.  sanityusr is uid 500,
# the default RUNAS_ID, and sanityusr1 is 501, as in Lustre's own test
# systems: sanity-sec sets files up as $USER0 and then uses them as
# $RUNAS, so the two must be one user.
groupadd -g 500 sanityusr  2>/dev/null || true
useradd -u 500 -g 500 -m -s /bin/bash sanityusr  2>/dev/null || true
groupadd -g 501 sanityusr1 2>/dev/null || true
useradd -u 501 -g 501 -m -s /bin/bash sanityusr1 2>/dev/null || true
groupadd -g 60000 quota_usr  2>/dev/null || true
useradd -u 60000 -g 60000 -m -s /bin/bash quota_usr  2>/dev/null || true
groupadd -g 60001 quota_2usr 2>/dev/null || true
useradd -u 60001 -g 60001 -m -s /bin/bash quota_2usr 2>/dev/null || true
useradd -m -s /bin/bash mpiuser    2>/dev/null || true

# mpirun runs as mpiuser and reaches the other clients over ssh
install -d -m 700 -o mpiuser -g mpiuser /home/mpiuser/.ssh
install -m 600 -o mpiuser -g mpiuser /root/.ssh/id_ed25519 \
	/root/.ssh/authorized_keys /root/.ssh/config /home/mpiuser/.ssh/

# sudo replaces PATH with secure_path, which on EL lacks /usr/local/bin
# (mdtest, IOR, this ssh wrapper) and openmpi's bin, so under `sudo -E
# auster` cfg/local.sh's `which mdtest` and `which mpirun` come out
# empty and large-scale skips "mdtest not found".  Extend the distro's
# value with what is missing; the last Defaults wins.
sudo_path() {
	local root=${1:-} cur d add=
	cur=$(sed -n -E 's/^Defaults[[:space:]]+secure_path[[:space:]]*=[[:space:]]*"?([^"[:space:]]+)"?.*/\1/p' \
		"$root/etc/sudoers" 2>/dev/null | tail -n 1)
	[[ -n "$cur" && -d "$root/etc/sudoers.d" ]] || return 0
	for d in /usr/local/sbin /usr/local/bin /usr/lib64/openmpi/bin \
		/usr/lib64/mpi/gcc/openmpi4/bin; do
		if [[ -d "$root$d" && ":$cur:" != *":$d:"* ]]; then
			cur+=":$d"
			add=1
		fi
	done
	[[ -n "$add" ]] || return 0
	printf 'Defaults secure_path="%s"\n' "$cur" > "$root/etc/sudoers.d/ltvm-path"
	chmod 440 "$root/etc/sudoers.d/ltvm-path"
}
sudo_path
