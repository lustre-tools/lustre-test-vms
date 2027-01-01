# Deploying Lustre into a VM

Read this before changing `deploy.py`, `cli/deploy.py`, `e2fsprogs.py`
or what a deploy leaves in a guest.  Two deploys into one VM are kept
apart by a lock ([vm-lifecycle.md](vm-lifecycle.md), Claims); the
staging lock and the build turn are in
[lustre-build.md](lustre-build.md), ZFS's own steps in [zfs.md](zfs.md),
and a cluster's deploy in [clusters.md](clusters.md).

## Time limits, and the guest password

A deploy's guest steps (depmod, ldconfig, cfg/local.sh) may each take
`LTVM_DEPLOY_TIMEOUT` seconds (default 600), and the copy
stops only after that long without progress
([ltvm_pkg/deploy.py](../../ltvm_pkg/deploy.py) `step_timeout`).  A fixed 120s
on the whole copy failed every deploy of a 380 MB staging on a host at
load 60; ssh's keepalives catch a dead guest in 30s, so the limits only
bound a command that is still running.  A mount's limit is
`lustre_mount.llmount_timeout()` of the targets that the guest's
cfg/local.sh names.  ssh and scp get the
guest password through `SSHPASS` (`sshpass -e`), never argv, so no
exception or `ps` listing shows it.

## Mounting: one path

Every mount and unmount ltvm does from the host is `mount()` and
`unmount()` in [ltvm_pkg/lustre_mount.py](../../ltvm_pkg/lustre_mount.py):
`llmount`, `llumount`, `deploy-lustre --mount` and their `ltvm cluster`
forms, with one handler for the first two (`cli/mount.py`).  A single VM
is a cluster of one node there (`vm_state.load_nodes`).  Until this was
one path, each fix reached one of three copies: the page cache drop, the
time limit, the watch for a panic and the check of what is mounted each
came to the others months later, or never.

A mount goes like this:

1. Ask every node, in one ssh each, whether Lustre is loaded or mounted,
   and the node that runs llmount.sh what its cfg/local.sh will set up
   (`_look`).  The time limit and the check in step 4 both come from
   that, so no command has to pass an OST count or a backend along.  The
   same ssh first writes a single VM's disks and LNet into that file
   (`deploy.configure_vm`).  A cluster's block comes only from `cluster
   deploy`, and it has to be whole and have the counts on record.
2. Take down what is up, as an unmount does, then sweep every node
   (`_take_down`).
   If real NIDs are to go on or off, the same ssh writes that, while no
   Lustre module is loaded (`_real_nids`).  Nothing is formatted unless
   all of this ended.
3. Run llmount.sh (`_llmount` has the command).
4. Ask every node what is mounted, and if real NIDs are on whether it
   uses them (`_check`).  A node counts only if its whole answer came
   ([ltvm_pkg/mount_check.py](../../ltvm_pkg/mount_check.py)).  The page
   cache is dropped after the answer, so a slow disk costs a warning.
   llmount.sh's exit status alone proves nothing: master's prints its
   usage and exits 0 on an option it does not know.

`_NodeWatch` ends the scripts of steps 2 and 3 when a node panics or its
QEMU exits, and has the one time limit for both steps.

`working_on()` goes around every deploy, mount and unmount.  It checks the
claims and that the nodes are up, and holds their deploy locks, so a
snapshot or another deploy cannot start in the middle.  Anything that has
to begin before such work and end after it goes there.  The build is
outside: it runs on the host and needs nothing of the nodes.

`llmount` of a VM that is a node of a cluster mounts the whole cluster, as
its cfg/local.sh names every node.  It warns and names the cluster's
command (`warn_of_cluster`), which is the better one: llmount.sh run on a
server also mounts a client there, and only the named node is asked and
checked.  Its targets are on other nodes, so they are not counted.
`llumount` of a node takes the whole cluster down.  Both claim and lock
every node (`whole`), though only the named one has to be running: the
scripts do without another.  Real NIDs are one setting of all nodes, so
one node does not take the option.

A suite run mounts inside the guest, through auster, and not here.  It
shares the shell of the steps: `configure_vm`, `take_down_script`,
mount_check.py, real_nids.py.

Never start another `ltvm` inside `working_on()`: it would find the nodes
busy.  `import` deploys in its own process and mounts with a command, so
it lets go in between.

`tests/test_one_mount_path.py` keeps it one path.  It compares what each
command sends and prints for a VM and for a cluster of one node, in many
states of the guest; it fails when a file besides lustre_mount.py names
llmount.sh and the like; and it has a list of `mount()`'s steps with how a
suite run does each.  A new case of the guest's state goes in its `CASES`.

## Unmounting the clients first

`umount -f` of a Lustre client waits 10 s (LU-10824), and
llmountcleanup.sh always forces.  So everything that takes Lustre down
(a deploy, a mount, an unmount, `suite run`) first runs
`deploy.UNMOUNT_CLIENTS`, which unmounts a node's clients plainly if
every import is connected and every server answers a ping, and otherwise
leaves them to the forced unmount.  A server can answer pings and still
be stuck, and nothing could end an umount that waits for one: once it has
begun to disconnect `active=0` does nothing, and the mount is already
gone from /proc/mounts, where `umount -f` would look for it.  So the client
first gives up its locks (`lru_size=clear`), which writes its dirty data
while it is still mounted.  If that takes over 5 s, its imports are
deactivated and it is left to the forced unmount.

On a cluster `unmount_clients()` does this on every node before a server
stops, but not if a node would refuse the new modules (`fits_kernel()`).
A node's own unload always forces its clients there, because the servers
may be going down at the same time.

The targets on a node are then unmounted together.  An MDT waits about a
second for each other target that is already gone, and more on a Lustre
without LU-20076.  On one VM with 2 MDTs and 3 OSTs, one after another
took 3.3 to 7.1 s, and together 0.1 to 0.4 s; on a cluster, where the
other targets are still up, the order made no difference.  If one hangs,
the others are still unmounted, and the deploy fails after 180 s as it
did before.

## What a deploy keeps of cfg/local.sh

Every deploy streams the staging's stock `cfg/local.sh`
over the VM's, so `deploy_to_vm` reads ltvm's OST count,
FSTYPE and cluster blocks first and puts back those it did
not rewrite (`read_kept_blocks`/`restore_kept_blocks`).
That is what makes `--ost-count` and `--fstype` sticky,
and keeps a cluster member's cluster block through a
single-node deploy.  A `cluster deploy` takes its backend
from the cluster record when no flag gives one, and
`cluster llmount` refuses a first client without the
cluster block rather than format a one-node filesystem.

A VM with an LNet of its own (`--shmrdma`, `--nic`) gets its NETTYPE and
MGSNID in a block too (`lnet_script`).  A net that the environment names,
such as `suite run --env NETTYPE=tcp`, wins over the block.

## The copy: only what the VM lacks

A deploy opens one ssh connection to each VM
([ltvm_pkg/fast_copy.py](../../ltvm_pkg/fast_copy.py) `session`) and
sends the guest's half of the copy over it, `guest_copy_agent.py`, which
runs on the guest's python3 (3.6 or later, standard library only) and is
not installed there.  The host hashes the staging while the guest
unloads Lustre.  The guest compares that list with its own disk and asks
for the files it lacks.

- **What is skipped is decided from the guest's own state.**
  `/var/lib/ltvm/deploy-record.json` holds each deployed file's hash with
  the inode, size, mtime and ctime it had.  A file that still has those is
  taken as unchanged; any other is hashed again.  The record is on the
  guest's disk, so a restored snapshot or a fork brings its own.
- **Files arrive under temporary names (`.ltvm-new`) and are renamed once
  all of them are there**, so a copy that is cut short changes nothing.
  From the first rename until the deploy is whole,
  `/etc/modprobe.d/ltvm-deploy-unfinished.conf` makes `modprobe` refuse
  libcfs and ldiskfs, and so Lustre.  Only a full deploy removes it.
- **A deploy that is interrupted ends in the guest too.**  The agent
  kills the script it is running when its connection closes, and the next
  deploy's agent waits for it to go (`/var/lib/ltvm/deploy-lock`).
  Otherwise an old script would remove files under the new deploy.
- **depmod runs only when its result could change**: a module's imports,
  exports, aliases or dependencies did (`module_strip.depmod_signature`),
  or anything under the kernel's module directory was touched since.
  ldconfig runs only after a library changed; `/var/lib/ltvm/ldconfig-due`
  carries that over to the next deploy when one stops before it.
- **Modules are sent without their debug info**
  (`module_strip.without_debug_info`), which is about 300 MB of 380.
  `.BTF`, symbols and the build ID stay.  The staging and the build tree
  keep the debug info, and crash analysis reads it from there.  A signed
  module is sent whole, since its signature covers all of it.
- **While the connection is open, every `run_ssh` to that VM uses it**
  (`vm_net.SESSIONS`), which saves a login each.  If it drops, the command
  on it returns 255, as ssh does, and later ones log in again.  An open
  connection also holds the timewarp clock, so a `cluster deploy` closes
  its connections before it mounts.
  `run_ssh` is the one function that waits for a command on a guest: it
  takes the command's input too, bounds the login and a dead guest, and
  tries again when sshd was not up yet.

`LTVM_DEPLOY_COPY=tar` goes back to streaming the whole staging with
tar, which is also what a guest without python3 gets, and, with a warning,
one where the agent does not start.  `LTVM_DEPLOY_STRIP_MODULES=0` sends
modules with their debug info.  A tar copy strips them only when that is
set to `1`, as the queue does for its own machines.

## Files a later deploy removes

Copying a staging tree into a VM only adds and replaces.  Beyond the
modules and the wildcard-installed test files, each deploy records what
it installed in the guest's `/var/lib/ltvm/deployed-files`
(`deploy.DEPLOYED_FILES`), and the next removes what that record names
and the new staging lacks, never a file a package owns.  A VM with no
record yet has nothing removed by it.

## Without `--lustre-tree`: the bundled Lustre

`deploy-lustre` without `--lustre-tree` deploys the bundled Lustre from
`ltvm target fetch`
(`kernels/<kver>/lustre-artifacts[/<variant>]/`, marked by
`.ltvm-snapshot.json`) for the kernel the VM boots, straight from the
artifacts dir, with nothing written there but the lock file
([artifacts.md](artifacts.md)): on a shared host or in a Patch Watcher
run that dir is read-only, and a deploy there goes on without the lock.
It used to look under the target's default kernel whatever the VM
booted, and to mirror the snapshot into a staging dir beneath itself,
which failed with EROFS. With no bundle for the VM's kernel it falls
back to the current directory, and if that is no Lustre tree, the error
names the kernels that do have one.

## Another e2fsprogs: `--e2fsprogs`

The one the images carry is pinned by `DEFAULT_E2FS_TAG`
([targets-and-images.md](targets-and-images.md#e2fsprogs)).

`--e2fsprogs BUILD` (`deploy-lustre`, `cluster deploy`) installs another
build over the image's, after Lustre and before anything is formatted,
as Autotest's e2fsprogs-reviews sessions do on servers and clients: a
directory of RPMs, a Whamcloud release (`1.47.4-wc2`), a Jenkins build
(`e2fsprogs-reviews/1612`, whose run for the node's distro and arch is
used) or the URL of a page that links the RPMs
([ltvm_pkg/e2fsprogs.py](../../ltvm_pkg/e2fsprogs.py)).  Review builds
keep the release's version, so the install is checked by package header
digest.  It stays on the VM through later deploys.  RPM families only: a
cluster's Debian and Ubuntu nodes keep their own, and a single one is
refused.  Lustre itself still builds against the build container's
e2fsprogs.  Autotest's two groups are conf-sanity, and sanity with mmp:
`ltvm suite queue conf-sanity sanity mmp --deploy-opt=--e2fsprogs=B
--cluster-deploy-opt=--e2fsprogs=B`.
