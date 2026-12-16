#!/bin/bash
# The KDC for a Lustre cluster, run as root on one node by `ltvm cluster
# krb5`, on EL or Debian/Ubuntu.  Usage: krb5-kdc.sh REALM "USER..." NODE...
#
# Creates the realm once, then for every node the lustre_{mgs,mds,oss,
# root}/<node> and host/<node> principals, exported to
# /root/krb5-keytabs/<node>.keytab, and a password principal for each
# user (krb5_login.sh kinit's with password = username).  Reruns keep
# the realm and its keys: -norandkey exports the current ones.
set -euo pipefail

REALM=$1
USERS=$2
shift 2
NODES="$*"

# EL keeps the KDC's configuration and database in one directory; Debian
# reads kdc.conf from /etc/krb5kdc and keeps the database under /var/lib.
# The packages are in the images; installed here for older ones.
if command -v dnf > /dev/null; then
	CONF=/var/kerberos/krb5kdc
	DB=/var/kerberos/krb5kdc
	SERVICE=krb5kdc
	rpm -q krb5-server > /dev/null || dnf install -y -q krb5-server
elif command -v apt-get > /dev/null; then
	CONF=/etc/krb5kdc
	DB=/var/lib/krb5kdc
	SERVICE=krb5-kdc
	pkgs="krb5-kdc krb5-admin-server"
	if ! dpkg -s $pkgs > /dev/null 2>&1; then
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq
		apt-get install -y -qq --no-install-recommends $pkgs
	fi
else
	echo "no dnf or apt-get: cannot install the KDC"
	exit 1
fi
mkdir -p $CONF $DB

cat > $CONF/kdc.conf <<EOF
[kdcdefaults]
 kdc_ports = 88
 kdc_tcp_ports = 88

[realms]
 $REALM = {
  database_name = $DB/principal
  acl_file = $CONF/kadm5.acl
  admin_keytab = $CONF/kadm5.keytab
  max_life = 24h
  max_renewable_life = 7d
 }
EOF
echo "*/admin@$REALM *" > $CONF/kadm5.acl

[[ -f $DB/principal ]] ||
	kdb5_util create -s -r "$REALM" -P "$(head -c 32 /dev/urandom | base64)"
systemctl enable -q $SERVICE
systemctl restart $SERVICE

has() {
	kadmin.local -q "getprinc $1" 2>/dev/null | grep -q '^Principal:'
}

mkdir -p /root/krb5-keytabs
for n in $NODES; do
	ps="lustre_mgs/$n lustre_mds/$n lustre_oss/$n lustre_root/$n host/$n"
	for p in $ps; do
		has "$p@$REALM" || kadmin.local -q "addprinc -randkey $p@$REALM"
	done
	rm -f /root/krb5-keytabs/$n.keytab
	for p in $ps; do
		kadmin.local -q \
			"ktadd -norandkey -k /root/krb5-keytabs/$n.keytab $p@$REALM"
	done
done
for u in $USERS; do
	has "$u@$REALM" || kadmin.local -q "addprinc -pw $u $u@$REALM"
done
