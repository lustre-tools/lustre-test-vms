#!/bin/bash
# Kerberos client configuration for one Lustre node, run as root by
# `ltvm cluster krb5`, on EL and on Debian/Ubuntu.  Usage: krb5-node.sh
# REALM KDC_HOST
set -euo pipefail

REALM=$1
KDC=$2

# In images built since they joined packages-test.txt (and the debian
# package maps); installed here for older ones.
if command -v dnf > /dev/null; then
	pkgs="krb5-workstation sssd-kcm keyutils"
	rpm -q $pkgs > /dev/null || dnf install -y -q $pkgs
elif command -v apt-get > /dev/null; then
	pkgs="krb5-user sssd-kcm keyutils"
	if ! dpkg -s $pkgs > /dev/null 2>&1; then
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq
		apt-get install -y -qq --no-install-recommends $pkgs
	fi
else
	echo "no dnf or apt-get: cannot install the Kerberos client"
	exit 1
fi

# sssd-kcm's drop-in (EL's kcm_default_ccache) makes KCM: the default
# ccache ahead of anything krb5.conf says; keep the keyring default
# (sanity-krb5 test_11 asks for KCM itself).  krb5.conf below includes
# the directory, which Debian does not create.
mkdir -p /etc/krb5.conf.d
for f in /etc/krb5.conf.d/*; do
	if [[ -f $f ]]; then
		sed -i 's/^[[:space:]]*default_ccache_name/#&/' "$f"
	fi
done
systemctl enable -q --now sssd-kcm.socket

# The request-key rule for lgss_keyring is Lustre's own
# (/etc/request-key.d/lgssc.conf, installed with the tools); its key
# type changed with LU-21092, so it must come from the Lustre deployed.
if [[ ! -f /etc/request-key.d/lgssc.conf ]] ||
	! command -v lgss_keyring > /dev/null; then
	echo "no lgss_keyring or /etc/request-key.d/lgssc.conf:" \
		"deploy a Lustre built with GSS first"
	exit 1
fi

# Lustre names a node's principals after the reverse lookup of its NID.
ip=$(ip -4 -o route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')
name=$(getent hosts "$ip" | awk '{print $2}')
[[ "$name" == "$(hostname -s)" ]] ||
	{ echo "reverse lookup of $ip is '$name', not $(hostname -s)"; exit 1; }

# One default_realm line, and ticket_lifetime indented: sanity-krb5
# greps the former, and test_200/201 rewrite the latter with
# 's+[^#]ticket_lifetime.*+...+'.
cat > /etc/krb5.conf <<EOF
includedir /etc/krb5.conf.d/

[logging]
 default = FILE:/var/log/krb5libs.log
 kdc = FILE:/var/log/krb5kdc.log
 admin_server = FILE:/var/log/kadmind.log

[libdefaults]
 default_realm = $REALM
 dns_lookup_realm = false
 dns_lookup_kdc = false
 ticket_lifetime = 24h
 renew_lifetime = 7d
 forwardable = true
 rdns = false
 dns_canonicalize_hostname = false
 qualify_shortname = ""
 default_ccache_name = KEYRING:persistent:%{uid}

[realms]
 $REALM = {
  kdc = $KDC
  admin_server = $KDC
 }
EOF
