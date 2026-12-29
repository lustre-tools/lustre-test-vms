#!/bin/bash
# POWER_DOWN and POWER_UP for the test framework on an ltvm cluster,
# installed on every node by `ltvm cluster deploy`.
# Usage: ltvm-power off|on|status NODE
#
# The framework runs these from a client, and no guest can reach
# another's QEMU, so they ask the host power service (power_api.py):
# "off" stops NODE's CPUs and resets it at once, as a power cut does,
# and it stays off until "on", which boots it.  "on" does not wait for
# the boot, as no power switch does: the framework waits itself where it
# has to, and a failover partner takes over meanwhile.
#
# A node with no service in reach (a client on another host, a cluster
# deployed by an older ltvm) falls back to crashing NODE over ssh with
# kdump unloaded.  The kernel then reboots it after LTVM_POWER_OFF_SECS,
# whatever "on" does: a fence that reboots the node.  The line it logs to
# the console first tells the host's crash dump watcher
# (host_dump.POWER_OFF) to leave this panic alone.  The time must be
# longer than the 10 s in which shutdown_node_hard expects the node to
# stop answering ping.
#
# "off" logs NODE, and which of the two it was, on the node that runs it,
# which drives the suite, so `ltvm suite status` can tell this reboot
# from a crash.
set -u

action=${1:-}
node=${2:-}
off_secs=${LTVM_POWER_OFF_SECS:-30}
power_log=/root/ltvm-suite/power
conf=${LTVM_POWER_CONF:-/etc/ltvm-power.conf}
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no)
journald_dir=/run/systemd/journald.conf.d

# Set url and token to the service's.  A suite queue's fork finds it at a
# fixed address of its management network (power_api.FORK_HOST), and has
# its template's conf, which is not for it.
find_service() {
	local net addrs

	url='' token=''
	addrs=$(ip -4 -o addr show 2> /dev/null)
	for net in 10.78.0 10.77.0; do
		if [[ $addrs == *"inet $net."* ]]; then
			url=http://$net.4:8080
			return 0
		fi
	done
	if [[ ! -r $conf ]]; then
		why="there is no $conf"
		return 1
	fi
	url=$(sed -n 's/^url=//p' "$conf")
	token=$(sed -n 's/^token=//p' "$conf")
	why="$conf has no url"
	[[ -n $url ]]
}

# ask METHOD PATH: run one request; its body on stdout, or why it failed
# in $why.
ask() {
	local method=$1 path=$2 out code
	local curl=(curl -sS --noproxy '*' --connect-timeout 5 --max-time 90)

	find_service || return 1
	if ! out=$("${curl[@]}" -X "$method" -w '\n%{http_code}' \
			-H "Authorization: Bearer $token" \
			"$url/v1/vms/$path" 2>&1); then
		why="$url: ${out%%$'\n'*}"
		return 1
	fi
	code=${out##*$'\n'}
	out=${out%$'\n'*}
	out=${out%$'\n'}
	if [[ $code != 2* ]]; then
		why="$url: HTTP $code $out"
		return 1
	fi
	[[ -z $out ]] || echo "$out"
}

log_off() {
	mkdir -p "$(dirname "$power_log")"
	echo "$(date +%s) $node $1" >> "$power_log"
}

# The crash runs in the background, so ssh returns before the node stops.
crash_node() {
	ssh "${ssh_opts[@]}" "$node" "kexec -p -u 2>/dev/null
		sysctl -qw kernel.sysrq=1 kernel.panic=$off_secs
		echo '<2>ltvm-power: off' > /dev/kmsg
		nohup sh -c 'sleep 1; echo c > /proc/sysrq-trigger' \
			> /dev/null 2>&1 < /dev/null &"
}

# Once NODE has booted, do what `ltvm start` does after a boot: journald's
# info messages, every ssh login's among them, off the console.  With
# "again", go on asking for its power meanwhile.
quiet_console() {
	local again=${1:-} i

	for ((i = 0; i < 180; i++)); do
		if ssh "${ssh_opts[@]}" "$node" true 2> /dev/null; then
			ssh "${ssh_opts[@]}" "$node" "mkdir -p $journald_dir &&
				printf '[Journal]\nMaxLevelConsole=notice\n' \
				> $journald_dir/90-ltvm-console.conf &&
				systemctl --no-block restart systemd-journald" \
				> /dev/null 2>&1
			return 0
		fi
		[[ -z $again ]] || ask POST "$node/start"
		sleep 5
	done
	return 1
}

[[ -n $node ]] || action=
why=
rc=0
case $action in
off)
	log_off host
	if ! ask POST "$node/kill"; then
		echo "ltvm-power: $why" >&2
		echo "ltvm-power: crashing $node instead of cutting its power" >&2
		log_off crash
		crash_node
		rc=$?
	fi
	# The image's ssh shares one connection per node; close it now
	# rather than leave commands to wait on it for the keepalive.
	ssh -O exit "$node" > /dev/null 2>&1
	exit $rc
	;;
on)
	if ask POST "$node/start"; then
		quiet_console > /dev/null 2>&1 < /dev/null &
		disown
		exit 0
	fi
	# A node that was crashed comes back by itself.
	echo "ltvm-power: $why" >&2
	echo "ltvm-power: waiting for $node to come back by itself" >&2
	quiet_console again && exit 0
	echo "ltvm-power: $node did not come back in 900 s: $why" >&2
	exit 1
	;;
status)
	ask GET "$node" && exit 0
	echo "ltvm-power: $why" >&2
	exit 1
	;;
*)
	echo "usage: ltvm-power off|on|status NODE" >&2
	exit 2
	;;
esac
