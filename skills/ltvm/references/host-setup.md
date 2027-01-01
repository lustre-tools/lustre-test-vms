# Setting up a host, and keeping ltvm current

Run these from the ltvm checkout the first time; `install` puts `ltvm` on
PATH.

```bash
ltvm doctor                     # is the host set up?
sudo ./ltvm install             # QEMU, bridge, dnsmasq, SSH, ltvm on PATH
ltvm target fetch rocky9        # pre-built artifacts: much faster than building
ltvm build status               # what is stale
```

Doctor exits 1 when something does not work, or a VM that is gone still
has a name or TAP here.  Its `note:` lines are advice: a host with only
those runs VMs.  `ltvm doctor --fix` also does what they say where it can,
such as removing the files of VMs that are gone.

## macOS and Windows

On macOS it is `./ltvm install` with no `sudo`: it refuses to run as
root there and prompts for sudo itself where it must (README.md,
"Running on macOS").  On Windows, ltvm runs in WSL2 on Windows 11 with
the Linux commands; README.md "Running on Windows (WSL2)" lists the
settings it needs (systemd, nested virtualization, memory).

A VM on a Mac has no `/dev/kvm` unless it was made with `ltvm create
--nesting` (or `cluster create --nesting`), or `ltvm vm set <vm>
--nesting on` while stopped. Ask for it only to run VMs inside the VM:
it makes the guest much slower. It needs an M3 or later, macOS 15+ and
QEMU 11.1+; without them the VM starts with a warning and no nesting.
A kernel build on a Mac needs a podman machine with 8192 MiB of memory.
`ltvm doctor` reports a smaller one with the commands that enlarge it, and
`./ltvm install` does it when nothing is using the machine.

On a Mac, `ltvm doctor` has a note about an older QEMU. Run
`ltvm doctor --fix` to install the current bundle from GitHub. It leaves
a QEMU that the user built; `ltvm install --qemu` replaces that one.
Use `ltvm vm exec <vm> -- ls -l /dev/kvm` to check the guest.

**macOS** has the shared layout too, once `./ltvm install` has set it
up (`ltvm doctor` says whether it has): QEMU runs as the user and reaches
the network through socket_vmnet, and VM names go to `hosts.d/`, which
ltvm's dnsmasq is reloaded from by launchd. Without it, the lifecycle
commands elevate individual steps through sudo: `create` and `start`
launch QEMU as root, `stop` and `destroy` signal it as root, and each
`create` updates `/etc/hosts`. A VM started as root before the host was
set up still needs sudo to stop; once restarted it is the user's. You
cannot answer a sudo password prompt, so when one of these fails for want
of a password, ask the human to run that same command in their own
terminal -- where sudo can prompt and then remember the password for a
few minutes -- rather than working around it. Never edit sudoers.

## Tab completion

`install` also sets up tab completion for the human's shell (bash, zsh,
fish), which needs a new shell before it works -- worth saying when you
walk someone through setup, since nothing else announces it. `ltvm
doctor --fix` installs it on a host that predates it.

## Root

- **None, on a host set up for it.** Members of the `ltvm` group run
  `create`, `start`, `stop`, `destroy`, `doctor` and `cluster
  create/destroy` as themselves: QEMU runs as the user and joins the
  bridge through QEMU's bridge helper. `ltvm doctor` says whether the
  host is ready and, if not, what is missing. There, `sudo ltvm create`
  runs as the user who typed it, and `sudo ltvm start` as the VM's
  owner.
- **Otherwise** the single-VM lifecycle runs as the invoking user and
  prompts once for sudo, and `cluster create/destroy` need root. Sudo is
  also asked for by the commands that stop, start or signal a VM or
  change its record: `cluster start/stop`, `cluster failover/failback`,
  `vm set`, `vm reimage`, and `vm snapshot` and `vm restore` of a running
  VM; and by a `cluster deploy` that changes a setting the cluster's
  record keeps (the backend, the OST count). Memory snapshots are refused
  there.
- **Always root:** `install` and `update`, and a VM with a `passthrough`
  NIC whose device `ltvm install --allow-nic passthrough:BDF` has not
  given to the group.
- **Never:** `list`, `build *`, `target *` except `target export` (it
  asks for sudo to mount the image), `deploy-lustre`, `llmount`,
  `cluster deploy` (but see above), `cluster exec/status/ssh`, `suite
  run/status/collect`, and the `vm` commands that only read or signal
  (`exec`, `console-log`, `crash-collect`, `nmi`). `suite queue`, `suite flake` and `bisect` make
  and destroy VMs, so they need what those commands need.

If `doctor` reports that this user is not in the `ltvm` group, that is
for the human to fix (`sudo usermod -aG ltvm <user>`, then a new login);
do not try to work around it.

## Update notices

ltvm checks weekly for a newer version and, when one is available,
prints one line to stderr on any command:

```
ltvm: update available (0.5.1.abc1234 -> def5678).  Run: sudo /usr/local/bin/ltvm update
```

Surface it to the user and offer to run the command it gives. Do not run
it mid-task on your own initiative: the update replaces `targets.yaml`,
the host-config templates and the kernel build scripts under a process
that has already imported the old code, so the rest of the task then
reads new files with old logic. Finish what you are doing, update
between tasks, and re-run.

A second notice, `ltvm: host setup is older than this ltvm (N < M). Run:
sudo /usr/local/bin/ltvm install`, means an update added an install step
this host has not run. Treat it the same way.

The notice repeats at most once a day while an update is pending, so
seeing it once in a session is expected, not a signal that an earlier
update failed.

In auto-update mode an interactive run pulls and reinstalls first, then
exits without running the command.  `--no-update` (before or after the
subcommand) or `LTVM_NO_UPDATE=1` skips the check for that run, so the
command runs now on the ltvm already installed.  When the checkout has
local changes it does not update: it says so once for each new version
and runs the command.

## Telemetry notice

On its first run ltvm prints a short notice to stderr saying it sends
an anonymous weekly check-in. That is expected output, not an error and
not something that failed -- do not try to fix it, and do not run
`ltvm telemetry off` on the user's behalf unless they ask. It prints
once per install, and never on a host whose admin set a shared
`[telemetry] install_id` in `/etc/ltvm.conf` (`ltvm telemetry status`
shows it).

If they ask what is collected, `ltvm telemetry show` prints the literal
payload: a random install ID, the ltvm version, a description of the
host (OS and version, arch, WSL, Python and QEMU versions, bucketed
RAM), counts of the commands, targets and options used and of how many
succeeded or failed, and how many runs came from a person, an agent, a
script or CI (and which CI system). No paths, names or error text.
