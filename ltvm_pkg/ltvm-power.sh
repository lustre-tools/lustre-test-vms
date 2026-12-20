#!/bin/bash
# POWER_DOWN and POWER_UP for the test framework on an ltvm cluster,
# installed on every node by `ltvm cluster deploy`.
# Usage: ltvm-power off|on NODE
#
# A guest cannot cut its own power, and the framework runs these from a
# client, not from the host.  "off" crashes NODE with kdump unloaded, so
# it stops at once with no flush, as a power cut does.  The kernel then
# reboots it after LTVM_POWER_OFF_SECS: a fence that reboots the node.
# The line it logs to the console first tells the host's crash dump
# watcher (host_dump.POWER_OFF) to leave this panic alone.
# The time must be longer than the 10 s in which shutdown_node_hard
# expects the node to stop answering ping.  "on" waits for ssh.
#
# "off" logs NODE on the node that runs it, which drives the suite, so
# `ltvm suite status` can tell this reboot from a crash.
set -u

action=${1:-}
node=${2:-}
off_secs=${LTVM_POWER_OFF_SECS:-30}
power_log=/root/ltvm-suite/power
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no)
journald_dir=/run/systemd/journald.conf.d

case $action in
off)
	mkdir -p "$(dirname "$power_log")"
	echo "$(date +%s) $node" >> "$power_log"
	# The crash runs in the background, so ssh returns before the
	# node stops.
	ssh "${ssh_opts[@]}" "$node" "kexec -p -u 2>/dev/null
		sysctl -qw kernel.sysrq=1 kernel.panic=$off_secs
		echo '<2>ltvm-power: off' > /dev/kmsg
		nohup sh -c 'sleep 1; echo c > /proc/sysrq-trigger' \
			> /dev/null 2>&1 < /dev/null &"
	rc=$?
	# The image's ssh shares one connection per node; close it now
	# rather than leave commands to wait on it for the keepalive.
	ssh -O exit "$node" > /dev/null 2>&1
	exit $rc
	;;
on)
	for ((i = 0; i < 180; i++)); do
		if ssh "${ssh_opts[@]}" "$node" true 2> /dev/null; then
			# What `ltvm start` does after a boot: journald's info
			# messages, every ssh login's among them, off the console.
			ssh "${ssh_opts[@]}" "$node" "mkdir -p $journald_dir &&
				printf '[Journal]\nMaxLevelConsole=notice\n' \
				> $journald_dir/90-ltvm-console.conf &&
				systemctl --no-block restart systemd-journald" \
				> /dev/null 2>&1
			exit 0
		fi
		sleep 5
	done
	echo "ltvm-power: $node did not come back in 900 s" >&2
	exit 1
	;;
*)
	echo "usage: ltvm-power off|on NODE" >&2
	exit 2
	;;
esac
