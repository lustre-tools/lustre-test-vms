# Building Lustre and deploying it

`deploy-lustre` is idempotent: it unmounts and unloads first, builds the
tree if the staging is stale, pushes it over ssh, and mounts with
`--mount`. The unload takes down every Lustre mount on the VM, however it
was made -- llmount.sh or a hand `mount -t lustre` -- and if Lustre will
not unload, the deploy stops before copying anything rather than leave
the old modules running; `cluster deploy` does the same on every node.
`--userspace-only` leaves a running Lustre alone and never rebuilds, but
edited test scripts, cfg files and other uncompiled sources are copied
into the staging before every deploy, so a script edit needs no rebuild;
it warns when compiled sources changed. Test files the tests Makefile
installs by wildcard (`sanity.d/*.ltsh`, `except/*.ex`) follow the tree
too: a new or renamed one is added, and one deleted or renamed away is
removed from the staging and from the VM. `cluster deploy --userspace-only`
does the same on every node, from the staging an earlier `cluster deploy`
built. **The tree flag is never positional**: `--lustre-tree <path>` or
`--build <path>`, on `deploy-lustre` and `cluster deploy` alike.
Without it both build and deploy the current directory if it is a Lustre
tree, and the Lustre from `ltvm target fetch` anywhere else; the output's
`Build:` line says which.

A deploy sends a VM only the files it does not have already, so after an
edit to one module the copy takes about a second. It compares what is on
the VM's disk, so a file changed or removed by hand in the VM is put
back. The modules in the VM have no debug info: give `lustre-crash`,
`gdb` or `crash` the ones in the build tree, or deploy with
`LTVM_DEPLOY_STRIP_MODULES=0` to have it in the VM. If `modprobe` says
"the last ltvm deploy to this VM stopped part way", deploy again. If you
suspect the copy itself, `LTVM_DEPLOY_COPY=tar` sends everything the old
way.

On a loaded host the deploy's limits are about progress, not totals: the
copy stops only after 10 minutes without moving a byte, and each guest
step (depmod, ldconfig, writing cfg/local.sh) may take 10 minutes;
`LTVM_DEPLOY_TIMEOUT=<seconds>` changes both. A mount, with the cleanup
of an earlier one, gets 3 minutes plus 1 per target, 3 per target on ZFS.
`--mount-timeout <seconds>`
overrides it on a deploy, and `--timeout <seconds>` on `ltvm llmount` and
`ltvm cluster llmount`, which also retry a mount that ran out.

A mount, by a deploy or by `llmount`, fails when a target or the client
is missing afterwards, and stops at once when a node panics; the message
names the command that collects the vmcore. `llmount --no-format` mounts
what the disks already hold, and `--server-only` mounts no client; both
work for a VM and a cluster. For a cluster use `ltvm cluster llmount
<cluster>`: `llmount` of one of its nodes mounts it too, with a warning,
but checks less, and from a server it also mounts a client there. While a
deploy, a mount or a snapshot of a VM runs, another one is refused.

Do not use host `make` or `fullbuild` to produce something for a VM. The
host kernel is not the VM kernel; `ltvm build lustre <target>
--lustre-tree <tree>` builds inside the target's build container, which is
what `deploy-lustre` invokes.

Because a deploy rebuilds a stale staging, it ships the tree as it is
when you deploy, not as it was when you built. Build a variant (debug
prints, a reverted fix), restore the source, then `deploy-lustre`, and
the VM gets the restored code. Deploy the variant before restoring the
source.

Configure flags belong to the command that builds. A deploy that rebuilds
uses the target's defaults, so a tree built with `build lustre
--configure=...` loses those flags at its next deploy: pass the same
`--configure` to `deploy-lustre` or `cluster deploy`.

## A VM that must boot

`create` and `cluster create` usually start a VM from the saved state of
one like it that has already booted, in about 4 seconds. It has its own
name, addresses, host keys and disks, and no Lustre yet. Add `--no-fork`
when you test the boot itself, since `uptime`, `dmesg` and `fc_name` in
`/proc/cmdline` are of the saved VM, or when you measure how fast something
is, since there are no huge pages behind such a VM's RAM. A VM that was
stopped and started again has booted. `docs/SAVED_BOOTS.md` has the rest.

## Two build failures that look like something else

ltvm's build path detects two staleness traps that a host build still
walks into:

- `modpost: "ldiskfs_<sym>" [osd_ldiskfs.ko] undefined!` is stale ldiskfs
  staging. The tree's `sources` stamp depends on the series file but not
  on the individual patches under `ldiskfs/kernel_patches/`, so an edited
  patch never restages the generated `ldiskfs/*.c`. Fix it with
  `rm -f <tree>/ldiskfs/sources` and rebuild -- it is not a
  kernel/target mismatch, so do not bump the target or re-fetch
  artifacts over it.
- `configure: error: newly created file is older than distributed
  files!` is the host clock stepping backwards mid-build. Retry; any
  residual `make: Clock skew detected` warnings are harmless.

## More OSTs than disks

For more OSTs than disks -- sanity-ec wants 8 -- deploy with
`deploy-lustre --ost-count 8` (or `cluster deploy --ost-count 8`): the
OSTs past the disks are files in the root filesystem, sized to fit it,
and later deploys keep the count until `--ost-count 0`. Later deploys,
`--userspace-only` included, keep the `FSTYPE` and the cluster block
too; `--fstype zfs` with `--userspace-only` pins ZFS on a VM that has it.
`ltvm suite queue` gives sanity-ec its 8 OSTs by itself: its jobs run
on a copy of their shape with 8 OST disks (`single-osts8`).

`--ram-osts N` puts N OSTs in the guests' memory instead (`--ram-ost-size GB`
each), and `--ram-mdt` the MDTs too, for a benchmark that the disks would
limit. A cluster's are dealt out over its OSS nodes. It holds until the next
deploy, which goes back to the disks. Not with failover partners.

`--mdt-fstype`, `--ost-fstype` and `--mgt-fstype` put those targets on
another backend than `--fstype`, on a VM or a cluster. For a cluster's node
give them, and `--ip-family`, to `ltvm cluster deploy`.

## ZFS

```bash
ltvm create bl1-zfs rocky9 --mdt-disks 2 --ost-disks 4 --mem 4096
ltvm deploy-lustre bl1-zfs --lustre-tree <tree> --zfs --mount
ltvm cluster deploy bl2 --build <tree> --zfs --mount
```

A build with `--zfs` has both backends. A deploy with it also puts the
targets on ZFS, and later deploys keep that; add `--fstype ldiskfs` to
install ZFS and stay on ldiskfs. Give a single VM 2048 MiB or more, the
suite queue's size for ZFS. Fetched artifacts have no ZFS, so it needs a
tree to build.

ZFS comes from the target's release (`--zfs`), another release
(`--zfs-version 2.4.3`, any OpenZFS release tag), or your own OpenZFS
tree with a fix in it (`--zfs-source ~/src/zfs`, a git checkout or an
unpacked tree), on `build zfs`, `build lustre`, `deploy-lustre` and
`cluster deploy` alike. A source build is versioned by its META version
and a digest of its files, so an edit rebuilds and an unchanged tree
does not; deploy ships the ZFS the Lustre build used. Where the shared
artifacts are not yours, ZFS builds into `~/.cache/ltvm`.

A ZFS deploy caps the ARC at a quarter of the guest's memory (at least
640 MiB, below which a large Lustre transaction can hang), since ZFS's
own default of most of memory runs a VM out of it. `--zfs-arc-max` on
`deploy-lustre` and `cluster deploy`, or `LTVM_ZFS_ARC_MAX` in the
environment (which reaches `suite queue`'s deploys), takes `auto`, `off`
(ZFS's default), a size (`768M`) or a share (`30%`).

## A target refused: the compatibility gate

Before any Lustre-involving build, ltvm checks the tree against the
target's `lustre.mode`:

```bash
ltvm target validate rocky9 --lustre-tree <tree>   # 0 ok/warn, 1 refused, 2 error
ltvm build all rocky9 --lustre-tree <tree> --force-compat
```

The gate reads `lustre/kernel_patches/which_patch` for `server_ldiskfs`
and `lustre/ChangeLog` for `server_zfs`, and refuses combinations Lustre
upstream does not declare supported. `--force-compat` silences refusals,
not hard errors, and is for known work-in-progress branches only. It is
accepted by the `build` commands, `target build`, `target validate`,
`deploy-lustre`, `cluster deploy` and `make-install`/`make-reinstall`;
`target publish` runs no gate and does not take it.

## Does it compile on several targets

To find out whether a tree compiles for several targets without
deploying anything (a CI build stage, or a change touching kernel
compat code), use `build check`:

```bash
ltvm build check --lustre-tree <tree> --targets rocky9,rocky10,ubuntu2404
ltvm build check --lustre-tree <tree> --targets rocky10:6.12-rhel10.2 --json
```

Each target builds its own copy of the tree with `build lustre
--compile-only` (configure and make, no install, no staging, no image),
in parallel, and the report gives pass or fail per target with the time,
the first compiler, linker or configure errors, and the full log's path;
the exit status is non-zero if any target did not pass. A target whose
container or kernel is not built here is reported `not-ready`, with the
command that would build it; `--prepare` builds them first (never an
image). Warnings fail the build as they do in Lustre's own CI (Lustre
configures `-Werror` by default on x86_64). `--disable-server` builds
clients only, `--configure` adds flags, and `--jobs` caps how many build
at once (memory caps it too). It leaves the source tree and its staging
alone.

## kfilnd and efalnd

kfilnd and efalnd need code outside the kernel, so a default build
skips them. `--lnds kfi,efa` (or `all`) on `build lustre`, `build all`,
`deploy-lustre` or `cluster deploy` builds them too, for compile-checking a change to
`lnet/klnds/kfilnd` or `lnet/klnds/efalnd`:

```bash
ltvm build lustre rocky9 --lustre-tree <tree> --lnds kfi,efa
```

`kfi` builds HPE's kfabric core (`kfabric.ko`, pinned shs-kfabric
commit) once per kernel and configures `--with-kfi`; `efa` fetches
Amazon's `efa_verbs.h` (pinned, sha256-checked) for `--enable-efa`. The
staging gets `kkfilnd.ko`, `kefalnd.ko` and `kfabric.ko`, so after a
deploy `modprobe kkfilnd kefalnd` works, but `lnetctl net add` fails
(-ENODATA for kfi, -ENODEV for efa) and nothing more can run them:
kfilnd needs a CXI NIC (its only provider; HPE's Cassini simulator is not
public) and efalnd an EFA device, and no software stand-in exists for
either.
