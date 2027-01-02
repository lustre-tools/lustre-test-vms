# Running tests by hand, inside the VM

`ltvm suite run` (suite-run.md) does all of this for you. By hand it is
for a quick look at one subtest, or for options ltvm does not pass on:

```bash
ssh co1-single 'sudo -E ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
ssh co1-single 'cd /usr/lib64/lustre/tests && sudo -E ./auster sanity --only 42a'
```

auster's `-s` is `SLOW=yes`, not "suite": CI runs `SLOW=no`, so leave it
off unless the slow tests are the point.  Through ltvm it is `--slow`, on
`suite run` and `suite queue`; a queue without it names the subtests it
leaves out.

## Mounted or not

For one subtest, mount first. Only llmount.sh formats the targets, so on
a VM that has never been mounted a bare `sanity.sh` fails setup with "has
not been formatted with mkfs.lustre". `deploy-lustre --mount` or `ltvm
llmount <vm>` does it (`ltvm cluster llmount <cluster>` for a cluster),
and `deploy-lustre` without `--mount` says so when the targets are blank.
`REFORMAT=yes` on the suite, or `auster -r`, formats as well. Both
`llmount`s take down a Lustre that is already mounted and reformat, as
`deploy-lustre --mount` does.

For a whole suite, start unmounted, as CI does, and let auster format
and mount:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && bash llmountcleanup.sh &&
    auster -k -r -H sanity'
```

A suite that finds Lustre already mounted (by `deploy-lustre --mount`,
`llmount`, or an earlier suite in another shell) takes the raw disks
(`/dev/vdb`...) as each target's device instead of the dm-flakey mapper
it is mounted through, so tests that read the device behind Lustre's back
see stale data: sanity 39r fails every time.  `-H` makes `--only` honour
the suite's `ALWAYS_EXCEPT` list; without it, a test named in `--only`
runs even when CI skips it as known-broken.

After llmount or a suite, each server target sits on a dm-flakey device,
`/dev/mapper/<facet>_flakey` (`mds1_flakey`, `ost1_flakey`), and is
mounted as type `lustre_tgt`. To remount one by hand use that device and
type: `mount -t lustre_tgt /dev/mapper/ost1_flakey /mnt/lustre-ost1`.

## Left running

A suite left running after the ssh that started it has gone needs a
session keyring of its own:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests &&
    setsid nohup keyctl session - ./auster -k -r -H sanity-sec \
    > /tmp/sec.out 2>&1 < /dev/null &'
```

Without `keyctl session`, the job inherits the ssh login's keyring,
which is revoked at logout, and every encryption test then runs
without encryption: mount reports "could not insert dummy encryption
key into session keyring" and sanity-sec fails a dozen tests.

Auster logs land in `/tmp/test_logs/YYYY-MM-DD/HHMMSS/` inside the VM.
Redirect long runs to a file and grep the file afterwards rather than
piping a slow command through `grep`.

## Fewer targets, another backend: cfg/local.sh

The VM's shape is in `cfg/local.sh`: deploy appends blocks setting
`MDSCOUNT`, `OSTCOUNT`, `MDSDEV*`/`OSTDEV*`, the sizes and `FSTYPE` (and
on a cluster which node holds what) after the stock `${VAR:-default}`
lines. The two counts and `FSTYPE` still take the environment's value,
as on a stock tree, so `MDSCOUNT=1` or `OSTCOUNT=1` runs fewer targets
than the VM has (a larger one puts the extra OSTs in files under /tmp),
and `FSTYPE=ldiskfs` runs ldiskfs on a VM deployed with `--zfs`. Reformat
with the same count:

```bash
ssh co1-single 'cd /usr/lib64/lustre/tests && MDSCOUNT=1 bash llmount.sh'
ssh co1-single 'MDSCOUNT=1 ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh'
```

To change them for good, use `--ost-count` and `--fstype` of the deploy.
An edit of the count or the backends in ltvm's block also works: the next
mount or deploy uses it, says so in one line, and puts it on record, unless
you give the option. On a cluster, mount before the next deploy, which
otherwise writes the block anew, and change the count only with the option.

The rest (devices and sizes) are plain assignments and win over the
environment. A VM deployed by an older ltvm takes the counts and
`FSTYPE` from the environment only after its next deploy.

On a cluster the servers run parts of a suite (`rpc.sh`) from their own
`local.sh`, without the client's environment. There, point `CONFIG` at a
file that sources local.sh and then sets the count, on every node
(`cluster exec`):

```bash
printf '. /usr/lib64/lustre/tests/cfg/local.sh\nMDSCOUNT=1\n' > /root/one-mdt.sh
CONFIG=/root/one-mdt.sh ONLY=42a bash /usr/lib64/lustre/tests/sanity.sh
```
