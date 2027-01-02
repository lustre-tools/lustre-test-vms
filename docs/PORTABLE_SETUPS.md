# Portable setups

Use a thin export when the recipient can fetch or build what is missing.
Use a thick archive when they need to start the same setup offline.
A customer can paste the JSON into a ticket alongside the steps
that trigger the problem. Import creates the environment on fresh disks.
It does not run any workload.

## Copy and paste

Run the first command on the sender and the second on the recipient.
Paste the JSON and press Enter after the closing brace. Accept the
suggested name or type another. Omit `--compact` for indented JSON.

```bash
ltvm export co2 --compact
ltvm import
```

Only import descriptions and source you trust. A build runs code supplied
by the source tree. A large cluster can use substantial host resources.
Check the plan before creating it. Dry runs show the commands, required
artifacts and unresolved source. They still read the input, including
a download for an HTTPS URL. They do not fetch dependencies, unpack
archives, build, reserve resources or start VMs.

```bash
ltvm export co2 --thin -o setup.json
ltvm import setup.json --dry-run --name co4
ltvm import --name co4 < setup.json
ltvm import https://example.org/setup.json --dry-run --json
```

The default input is stdin. The default output is JSON on stdout. The
file option refuses to overwrite a file. Import chooses an unused name
when run noninteractively. A cluster named `co4` gets names such as
`co4-srv` and `co4-c1`. MAC addresses, IPs, ownership and paths are local.
If deployment or mount fails after creation, the new guests remain for
inspection. The ordinary destroy commands remove them.

## Optional instructions and files

A customer can include just a paragraph describing the failure, just
a file, or both. Add `--reproducer` to answer prompts for host files,
files inside a member VM, and freeform instructions. Enter a blank
line to end the file list and a dot on its own line to end the text.
Without this option there are no extra prompts.

```bash
ltvm export co2 --reproducer -o case.json
ltvm export co2 --instructions "Read the file on both clients." -o notes.json
ltvm export co2 --include input.bin --include co2-c1:/tmp/repro.c \
    --instructions-file steps.txt -o example.json
```

Use `--include` once per file. The host reads local paths. Use the
VM name and an absolute path for a guest. Only the basename is stored.
Use distinct names beginning with an ASCII letter, digit or underscore.
Spaces, dots, plus signs, tildes and hyphens are also allowed after
the first character. Reserve `README` for the instructions.
Check the files for private data before sharing. Keep them small.
Export warns above 128 KiB and allows up to 1 MiB total, including the
instructions. Use a file for a long description.

The optional `reproducer` object contains plain `instructions` and a
list of `files`, each with a `name` and `base64` contents. A single
JSON file carries everything. Import shows the notes and lists the
files. It never runs instructions or installs files into guests.
To inspect the files without creating anything in ltvm, use a new
local directory.

```bash
ltvm import case.json --extract-reproducer case
ltvm import case.json --name co4
```

The first command writes the instructions to `case/README` and saves
the files without execute permission. Read them before deciding what
to run. The second command creates the cluster independently.

## Lustre source

The `builds` entries say how each node got Lustre. An image includes its
own Lustre. A bundled deployment needs the matching fetched snapshot.
For a build, ltvm records source identity at build and checks it at
deploy. A clean commit on a known upstream tracking branch is pinned by
full commit ID. The recipient fetches it into a new checkout under
`~/.cache/ltvm/sources/`. A moving branch cannot select a newer commit.

Other builds ask for an attachment. The JSON alone still describes the
setup and identifies what is missing. Use these commands to include
verified local changes and new source files beside the JSON.

```bash
mkdir repro
ltvm export co2 --source-dir repro -o repro/setup.json
tar tf repro/b1-source.tar.gz
ltvm import repro/setup.json --name co4
```

Review the archive before sharing it. It can contain private changes and
untracked files. It includes tracked and nonignored new files in the
working tree, plus the Lustre version file when present. It excludes Git
history and ltvm's staging directories. Review kernel and configure
arguments in the JSON too. Nothing is uploaded.

For a pasted description or HTTPS URL, give the archive explicitly. A
local JSON file can find a matching attachment beside it by filename.
The tree digest covers relative paths, file contents, executable bits
and symlink targets. Verification happens before guest creation.

```bash
ltvm import --source b1=repro/b1-source.tar.gz --name co4
ltvm import setup.json --lustre-tree b2="$HOME/lustre-release" --name co5
```

Use `--lustre-tree` to deliberately substitute your own checkout. Repeat
bindings for different builds. A single build accepts just a path.
For deployments that predate source recording, non-Git trees, or
independent userspace edits, ltvm may have no verifiable source identity.
It asks for an explicit archive or tree. It cannot automatically package
a changed or unverifiable tree. Archives have `configure.ac` at the root.
An explicit replacement cannot prove it matches the original.

## Format and limits

`ltvm export --schema` prints the JSON Schema for `ltvm-setup/1`.
Import also checks references and relationships between fields.
The same description is the manifest inside a thick archive.

* `kind` is `vm` or `cluster`. `exporter` records ltvm and QEMU versions
  for comparison. `defaults` holds the common VM settings and build ID.
  Memory and disk sizes are in MiB. A node can select another build.
* `builds` pins target, architecture, variant, kernel directory and file
  digests. A release marker allows fetching missing artifacts by tag.
  Local builds without a release require matching files on the recipient.
  A changed digest or a different default native machine type stops import.
* `nodes` is ordered. Each node gives its logical ID, roles, target
  counts, extra NICs and NVMe sizes as applicable. A partner references
  its primary by ID. A client with `"id": "c", "count": 3` expands to
  `c1`, `c2` and `c3`.
* `filesystem` records fresh disks, configuration and mount state,
  backend, target placement and cluster IP family. Export once setup
  has settled. Stopped guests count as unmounted. Use `--mount` or
  `--no-mount` on export to choose the desired result explicitly.
  A cluster with its OSTs in RAM (`--ram-osts`) cannot be exported. A VM
  whose record lacks the settings of its last deploy has to run for the
  export to have them; otherwise it warns, and has that deploy's options.
  A setup that is mounted with real NIDs (`--real-nids`) says so, and
  the import mounts with them. An ltvm without that option refuses such
  a description.

This first format covers local setups with common VM settings. Remote
placement, host devices, external sockets, forked VMs and some build
and storage options are rejected. The description uses ltvm's records.
It cannot recover manual guest changes, live module parameters, custom
mount or format commands, file contents or running processes. Rebuilding
source also depends on the recipient's build tools and target definitions.

## Thick archives

A thick export is a single ZIP64 file. Import it on a compatible ltvm
host without fetching artifacts or compiling Lustre. Both ends use the
same commands as a thin export. Use `--thick` with a new output file.

```bash
ltvm export co2 --thick -o co2.ltvm
ltvm import co2.ltvm --dry-run
ltvm import co2.ltvm --name co4
```

To include instructions and selected files, add `--reproducer` or use
the same flags as for JSON. To read those separately, use
`ltvm import co2.ltvm --extract-reproducer notes`. To get just the thin
description, use `unzip -p co2.ltvm setup.json`.

A local archive imports offline. An HTTPS URL downloads the archive to
a temporary file first. Choose a `TMPDIR` with room for that download
or, on export, the largest source or staging tar file.
Dry runs read and verify the manifest, index
and payload checksums without extracting trees or creating guests.
Import also checks the extracted files before creating the guests.
Do not combine a thick import with source overrides. To try a new
build, use the thin description or redeploy after import.

### Contents

* `setup.json` is the same description that can be shared on its own.
  It also contains any optional instructions and small files.
* `index.json` identifies the exact manifest by SHA-256. Its
  `ltvm-archive/1` entries map each build ID to its kernel version,
  boot features and payloads. Each payload has a role, size and SHA-256.
* `blobs/sha256/<digest>` contains one copy of each distinct payload.
  The kernel, any initramfs and the base image are ordinary files.
  Nodes with the same image share it. Lustre already installed in an
  image travels with that image.
* For a separate source build, the archive also carries a snapshot of
  the matching source without Git history, the ready-to-install modules
  and userspace, and the matching ZFS staging when applicable. A bundled
  deployment carries the staged snapshot. These directory payloads are
  tar files. Image and bundled installations need no source checkout.

The exporter checks the recorded deployment against the staging still
on disk. For older deployments, or if the source or staging changed,
rebuild and redeploy the intended tree before exporting. It cannot
reconstruct a missing source tree from a running VM. Review the source
and image before sharing them. An archive can include private changes.
Checksums detect corruption and do not authenticate the sender.

### Host requirements and storage

Install ltvm and a compatible QEMU on the recipient first. The target
and variant definitions must be available. Host services, the build
container, live RAM, overlays and existing filesystem data are excluded.
Only the fresh filesystem mode is supported.

Import creates a private directory below `$XDG_CACHE_HOME/ltvm/imports`
(default `~/.cache/ltvm/imports`) and prints its path. Choose a filesystem
with room for the uncompressed images and temporary tar files. The new
VM overlays use these files directly. Keep this directory while any
of the imported VMs exist. Destroy the guests before removing it.
Other artifact installations are left alone.
