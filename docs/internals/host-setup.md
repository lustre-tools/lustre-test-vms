# Host setup, root, and the host network

Read this before changing what `ltvm install`, `uninstall` or `doctor
--fix` do to a host, anything that elevates, or the VM directories'
ownership: `host_setup.py`, `host_setup_version.py`,
`host_uninstall.py`, `rootless.py`, `priv.py`, `host_nics.py`,
`vfio.py`, `vhost_net.py`, `host_subids.py`, `host_firewall.py`,
`host_cpufreq.py`, `host_ksm.py`, `host_map_count.py`,
`kernel_setting.py`, `host_checks.py`, `findings.py`, `skills.py`, and
the bridge, DNS and `hosts.d/` parts of `vm_net.py`.

## Install steps and HOST_SETUP_VERSION

**Adding or changing an install step means bumping
`HOST_SETUP_VERSION`** in
[ltvm_pkg/host_setup_version.py](../../ltvm_pkg/host_setup_version.py),
with a line in its history.  A full `ltvm install` (no step flags)
records the value in `/var/lib/ltvm/host-setup.json` (macOS: `/Library/
Application Support/ltvm/`; `LTVM_HOST_SETUP_RECORD` moves it, and
`tests/conftest.py` points it at a current record).  No record counts as
0, so every host installed before the record existed is behind version 1
(vhost-net for the ltvm group, #63).  Every command the update check
runs for (same exclusions and `--no-update`), less `update` and
`doctor`, then prints "ltvm: host setup is older than this ltvm (N < M).
Run: sudo /usr/local/bin/ltvm install" (the full path, since sudo's own
may lack that directory until install has run) on stderr, with or
without a TTY, at most once a day per user (`last_host_setup_notice_iso`
in the update check's state file).  This is what reaches a host updated
by a plain `git pull`.  `ltvm doctor` reports both versions and advises
install on a stale host; `--fix` runs it.  What such a host lacks that
its VMs cannot run without is an issue of its own.

**A new install step also gets an entry in `host_checks.CHECKS`**, or a
reason for having none in `tests/test_host_checks.py`, which fails until
it has one or the other.

Install steps must stay safe to rerun, since update and doctor now run
them unasked.  ltvm-dnsmasq, for one, is restarted only when its config
or unit changed or it is not running, so a rerun leaves the guests'
DNS alone.

`./ltvm uninstall` is the inverse, on both platforms run *without* sudo
(`ltvm_pkg/host_uninstall.py`).  It keeps artifacts, crash dumps and the
podman machine and images unless told otherwise (`--delete-*`), and
`--dry-run` shows the plan without sudo.  A new install step needs its
inverse there.  Each path outside `/opt/qemu-vms` and `/opt/qemu` that a
step writes is a constant of the step's module, which uninstall imports;
`tests/test_uninstall.py` makes every one of them and looks for what
uninstall leaves.  `host_setup_version.read_launcher` is the one reader
of `/usr/local/bin/ltvm`.

## Root: the two layouts

A host has one of two layouts, and
[ltvm_pkg/rootless.py](../../ltvm_pkg/rootless.py) says which applies to the
current user.

### Shared

*Shared* (what `ltvm install` sets up now): `/opt/qemu-vms`, its
`overlays/`, `sockets/` and `hosts.d/` are `root:ltvm` 3775, QEMU's
bridge helper is setuid root (a `dpkg-statoverride` on apt hosts, so
package upgrades keep it) and its ACL allows `fcbr0`: the path compiled
into the helper (`rootless.bridge_acl`), `/etc/qemu/bridge.conf` for
QEMU's own build and `/etc/qemu-kvm/bridge.conf` for AlmaLinux 9's
qemu-kvm. Members of the `ltvm` group then run the whole VM lifecycle,
clusters included, with no root: QEMU runs as the user with `-netdev
bridge`, disks and state files are created directly, and VM names go to
`hosts.d/`, which dnsmasq watches (`hostsdir=`), instead of
`/etc/hosts`.  `/etc/hosts` is still updated when that needs no
password.

Root must not create files in a directory every group member can plant
symlinks in, so under `sudo` a `create` continues as `$SUDO_USER` and a
`start` as the VM's owner, whose QEMU it is; `stop` and `destroy` only
signal and unlink, and stay root.  Root code that does write there opens
files `O_NOFOLLOW` (`priv.chmod_regular`, `priv.ensure_lock_file`,
`host_setup._write_root_file`).

A NIC on a host device (`tcp:lan=IFACE`, `passthrough:BDF`) needs root
to set up, and `ltvm install --allow-nic` does that once
([ltvm_pkg/host_nics.py](../../ltvm_pkg/host_nics.py)): macvtap ports
whose `/dev/tapN` the group may open, a line in the bridge helper's ACL,
or the device bound to vfio-pci with its `/dev/vfio/GROUP` given to the
group. A systemd unit runs a root-owned script that repeats it at boot.
A `lan=` NIC the host was not told of is refused with the command to
run; a `passthrough` one takes the classic path below, with a root QEMU.

**No VM command may need sudo, on this host or a remote one: a new step
that needs root goes into install.**

### Shared, on macOS

*Shared* on macOS: `ltvm install` makes the same directories and the
`ltvm` group (`dseditgroup`), but there is no helper -- QEMU connects
to socket_vmnet's socket, which launchd creates `root:staff` 0770.
Homebrew's dnsmasq has no inotify for `hostsdir=`, so it reads
`hosts.d/` as `addn-hosts=`, and the `io.github.ltvm.dnsmasq-reload`
LaunchDaemon, with `WatchPaths` on the directory, runs `launchctl kill
SIGHUP` on the dnsmasq job when a file comes or goes.  It runs a fixed
command and reads nothing a user wrote.  The command is a root-owned
script, `/Library/Application Support/ltvm/ltvm-dnsmasq-reload`, so that
Login Items names the job `ltvm-dnsmasq-reload` and not `launchctl`.
macOS caps `setgroups()` at 16 groups, so dropping from root there goes
through `initgroups()`.

### Classic

*Classic* (no bridge helper, or the user is not in the group): only
`update`, `cluster create` and `cluster destroy` need the whole command
under root -- and not `cluster create --dry-run`, which only reads.
Single-VM lifecycle -- `create`, `start`, `stop`, `destroy`, `doctor` --
runs as the invoking user and elevates the individual operations that
need it.  QEMU itself is launched under sudo, because it writes its
pidfile and QMP socket into the root-owned `/opt/qemu-vms/sockets`
(0755); the log is created there as root once and handed to the user,
and the pidfile and QMP socket are handed over after launch.
Everything the user then touches is theirs: `.info` and `.log` 0644,
`.pid` and `.qmp` 0600.

`doctor` reports which layout applies and why the shared one is
unavailable.  Once sudo has refused, later elevations in the same
process use `sudo -n`.

`build *`, `target *` except `export`, `deploy-lustre`, `llmount`,
`list`, and the `vm` and `cluster` actions that do not start, stop or
signal a QEMU need nothing, with two exceptions.  `vm set` writes the
VM's `.info` through sudo, and `cluster deploy` writes the `.cluster`
file through sudo when the deploy settings recorded there change.
`target export` needs sudo for losetup and mount on
any host.  `cluster start` and `cluster stop` elevate as `start` and
`stop` do, and so do `cluster failover`, `cluster failback` and `vm
snapshot` of a running VM.  Memory snapshots
are refused on a classic host.

Verified 2026-09-11 by running the whole lifecycle as a non-root user.

## Host network (Linux)

`install --network` makes `fcbr0` (`qemu-bridge.service`, which also adds
the iptables NAT and FORWARD rules) and runs ltvm's **own** dnsmasq,
`ltvm-dnsmasq.service`, on it: `/etc/ltvm/dnsmasq.conf`,
`/run/ltvm-dnsmasq.pid`, `leasefile-ro`.  It reads nothing of the host's
`/etc/dnsmasq.conf` or `/etc/dnsmasq.d`, as on macOS.  apt hosts get
only `dnsmasq-base` (the binary), not Debian's `dnsmasq`, which would
enable a host-wide service.

The host's own dnsmasq is left as it is, apart from one drop-in,
`/etc/dnsmasq.d/ltvm-fcbr0.conf` (`except-interface=fcbr0`), written
when that directory exists.  Without it a host instance running
`bind-interfaces` takes the bridge address when it starts after the
bridge, and one running `bind-dynamic` takes it the moment it appears;
libvirt's Debian drop-in does the same for `virbr0`.  The host service
is restarted only when it holds the bridge's sockets.

### Migrating the old dnsmasq layout

An older ltvm instead wrote `/etc/dnsmasq.d/qemu-vms.conf` into the
host's dnsmasq, with process-wide options (`interface=`, `no-resolv`,
`except-interface=lo`) that took over everything else it served.
Re-running `install --network` migrates it
(`_hand_over_from_host_dnsmasq`): the file goes, and a host
`dnsmasq.service` that was serving the bridge is stopped if it was not
enabled (EL: ltvm started it, and it never came back after a reboot) or
restarted otherwise.  On Ubuntu that restart fails -- systemd-resolved
holds port 53, so the service only ever ran with ltvm's settings -- and
install says so and names `systemctl disable dnsmasq` rather than
disabling a host service itself.  Until then `reload_dns` and `install
--verify` still recognise that layout; otherwise `reload_dns` signals
only ltvm-dnsmasq, never whatever `pgrep dnsmasq` finds.

### SELinux

Under SELinux, dnsmasq_t may not set an inotify watch on `usr_t`
(anything under `/opt`), and the denial is dontaudit: no AVC, just
"failed to create inotify ... Permission denied" in dnsmasq's log, and
no `hosts.d/` name ever resolves.  Install labels `hosts.d`
`dnsmasq_etc_t` with `semanage fcontext`.

### ufw and firewalld

With **ufw or firewalld** running, the plain iptables rules are not
enough: ufw's INPUT policy drops the guests' DNS and DHCP to the host,
and firewalld filters from its own nftables table, which an iptables
ACCEPT cannot overrule.  `ltvm_pkg/host_firewall.py` has the active one
trust fcbr0 in its own persistent configuration (ufw `allow in on` and
`route allow in/out on`; firewalld's `trusted` zone), and `install
--verify` reports it.  ufw is detected from `ENABLED=` in
`/etc/ufw/ufw.conf`, not `systemctl is-active ufw`, which is "active"
whenever the oneshot unit has run.

Verified 2026-10-09 on stock Rocky 9.8 (SELinux enforcing) and Ubuntu
24.04 cloud images: fresh install, migration from the old layout, a
host dnsmasq in real use (and libvirt's), firewalld and ufw, each
across a reboot.

## What doctor finds, and the list of host checks

A check of `ltvm doctor` yields `Finding`s
([ltvm_pkg/findings.py](../../ltvm_pkg/findings.py)) and prints nothing.
`findings.settle` is the one loop that prints them, runs their repairs
and counts.  A repair returns what it did or raises, and looks again
where what it calls does not report a failure.  There are three levels:

| Level | Means | Doctor |
|---|---|---|
| issue | a VM or a build does not work, or the name or TAP of a VM that is gone is still there: its address may be another VM's now | exits 1 |
| advice | VMs run, but something is missing, older than this ltvm or filling up, or a VM or cluster that is gone left files | prints `note: ...`, exits 0 |
| fact | nothing is wrong, or ltvm cannot tell as this user | prints it |

Scripts stop on doctor's exit code (`lreview validate` runs nothing
unless it is 0), so a host that an older ltvm set up, and whose VMs run,
must have no issue.  With `--fix` the exit code is 1 when an issue has
no repair or any repair failed, advice included.

A check that raises (no `ip`, a file that only root can read) is one
finding, "could not check X: why", and the checks after it still run:
each goes through `findings.guard`.  In `install --verify --json` the
data of such a check is `{"error": why}`.  It is an issue, and
`--verify` fails, unless the check is one that `--verify` does not
require; then it is advice.

What `ltvm install` sets up is in one list, `CHECKS` in
[ltvm_pkg/host_checks.py](../../ltvm_pkg/host_checks.py).  Doctor goes
through it and then through the VMs' files, names and TAPs
(`vm_commands._run_checks`), and `install --verify` is the list alone.
Each check has a `look`, which returns plain data, and a `say`, which
turns that into findings.  The data is the check's part of `install
--verify --json`, so a key that is there stays.  `required` marks the
checks that `--verify` fails for, where advice fails too: it answers
"is all of the install there" and doctor "do VMs run".

`tests/conftest.py` gives every test a host whose checks are all well.
The `real_host_checks` fixture has the ones a test names look for
themselves.

**Kernel values.** The cpufreq governor, KSM and `vm.max_map_count` are
each set now and at boot.  Their modules say what value, whether the host
has it and what keeps ltvm from changing it;
[ltvm_pkg/kernel_setting.py](../../ltvm_pkg/kernel_setting.py) does the
rest for install and doctor, and only it writes to `/proc` and `/sys`
through sudo.  A fourth goes into `host_checks.KERNEL_SETTINGS`.

## Host cpufreq governor

`ltvm doctor` reports a load-following governor (schedutil, ondemand,
conservative, powersave) and `--fix` sets performance, now and at boot
(`/etc/tmpfiles.d/ltvm-cpufreq.conf`;
[ltvm_pkg/host_cpufreq.py](../../ltvm_pkg/host_cpufreq.py)).  A vCPU runs in
bursts on whichever CPU it lands, so schedutil never clocks one up: on
Sookie performance took the sanity subset from 185 s to 152 s.  `ltvm
install` sets it too, also at boot on a host already at performance, and
`[host] cpufreq = leave` in /etc/ltvm.conf opts out of both.
intel_pstate and amd-pstate-epp (active mode) are not touched.
`tests/conftest.py` points the module at an empty sysfs.

## Host KSM

KSM merges only what it has scanned, so ltvm sets it up to keep up with
dense guests, not just on
([ltvm_pkg/host_ksm.py](../../ltvm_pkg/host_ksm.py)).  `ltvm install`
and `ltvm doctor --fix` write, now and at boot
(`/etc/tmpfiles.d/ltvm-ksm.conf`), `advisor_mode=scan-time` where the
kernel has it (6.9+, Ubuntu's 6.8) or else a `pages_to_scan` that scans
the host's memory in 200 s at the current `sleep_millisecs`, then
`use_zero_pages=1`, then `run=1` last, if the others could be written.
The advisor refuses writes to
`pages_to_scan`, so ltvm writes one or the other.

The boot file holds only what no other tmpfiles.d file already sets the
same way (two lines for one path make systemd-tmpfiles log an error; a
file sorting first that sets a different value is named in the fix
message) and is not rewritten when it already says the same,
hand-written or not.

`ltvm doctor` reports KSM off; on, whoever started it (Ubuntu's qemu-kvm
turns it on at 100 pages every 200 ms, which on Sookie on 2026-12-14
merged nothing for 16 2 GiB guests), it reports a full scan of the QEMU
processes' resident memory (the host's MemTotal when none runs) taking
over 300 s, `use_zero_pages=0`, and settings not kept at boot.  It offers
no repair where every setting is there already and the scan is slow all
the same.  `[host] ksm = leave` says that they are left as they are.

A host where ksmtuned is active is left to it (it writes `run` and
`pages_to_scan` itself) with a note of what ltvm would set.  Where it is
missing, doctor and install suggest it beside one of these reports, and
not when KSM keeps up.  ksmtuned finds guests
with `pgrep -f '^qemu-system.*-enable-kvm'`, so under KVM ltvm execs
QEMU with its bare name as argv[0] and passes `-enable-kvm`
(`qemu_run.ksmtuned_visible`); before that ksmtuned saw no ltvm guests
and kept KSM off (Sookie, 2026-12-14).

With 30+ 3 GB rocky9 guests on Sookie, KSM left about 40 GB free.  The
reserved count counts each guest at its `-m`, so under `[memory] packing
= reserved` with `overcommit` unset, a refusal says whether KSM is on
and suggests 1.2-1.25 to the admin. `tests/conftest.py` points the
module at a directory with no KSM, and its tmpfiles.d and /proc at empty
ones.

**Host mapping limit:** a fork's QEMU maps fresh memory over each range its
guest reports free, which splits the private mapping of the template's RAM:
up to 32 mappings per MiB (32 KiB ranges, guest reclaim's reporting order).
At `vm.max_map_count` the next mmap fails and QEMU aborts, and the kernel's
default is 65530. `ltvm install` and `ltvm doctor --fix` raise it to
1048576, now and at boot (`/etc/sysctl.d/00-ltvm-map-count.conf`;
[ltvm_pkg/host_map_count.py](../../ltvm_pkg/host_map_count.py)), enough for
a guest of 31.5 GiB. A higher value is never lowered: ltvm's file sorts
ahead of the others and systemd-sysctl lets the last setting win, and it is
not written where another sysctl.d file sets the limit; one that sets less
is named, since ltvm's could not win. There is no opt-out, as a limit costs
nothing until it is used. Where /proc/sys is read-only (most containers)
doctor prints a note and install goes on. `vm_fork._restore` warns once per
guest size (`warn_fork`) when a fork could pass the host's limit.
`tests/conftest.py` points the module at a directory with no max_map_count,
which reads as macOS.

## The skill's links

`skills/ltvm/` is the skill that teaches an agent to use this
tool: VM and cluster lifecycle, deploying a Lustre tree, the root rules,
crash collection. `ltvm install` links it into `~/.claude/skills` (and
`~/.codex/skills` when Codex is installed) for the invoking user -- under
sudo that is `$SUDO_USER`, not root. `ltvm skills` does only the linking
and `ltvm skills --uninstall` removes it. `ltvm doctor` reports links
that are missing and makes them with `--fix`, which is what catches a
host installed before the skills existed. A skill directory that is not
a symlink is someone else's: doctor names it and `--fix` leaves it
alone.

Links, not copies: `git pull` or `ltvm update` updates the skill with the
ltvm it describes. It covers *using* ltvm; target configuration, artifact
internals and release mechanics stay in the developer docs.

`SKILL.md` is loaded on every use, so it holds only the ordinary session
and an index by task; the detail is in `skills/ltvm/references/`, one
file per task. Usage text for a new command or option goes in the
reference file for its task, not in `SKILL.md`. `tests/test_skills.py`
holds `SKILL.md` to 15 KB, checks that its index names every reference
file, and checks each subcommand and option the skill's examples show
against the parser.
