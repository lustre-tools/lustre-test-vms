# Portable setups

Use a thin export to give another developer the same VM or cluster
configuration. A customer can paste the JSON into a ticket alongside
the steps that trigger the problem. Import creates the environment on
fresh disks. It does not run any workload.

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
artifacts and unresolved source. They do not download files, unpack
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
The same description can be used as the manifest of a future thick
archive. A thick reader would resolve kernel, image, initramfs and
source identities from included files first. Packaging, offline import
and saved disk contents remain future work.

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

This first format covers local setups with common VM settings. Remote
placement, host devices, external sockets, forked VMs and some build
and storage options are rejected. The description uses ltvm's records.
It cannot recover manual guest changes, live module parameters, custom
mount or format commands, file contents or running processes. Rebuilding
source also depends on the recipient's build tools and target definitions.

## Planned thick archive

The proposed archive has a plain `setup.json` first. Extracting just
that member gives a valid thin description. A separate `index.json`
maps each build ID and each node's initial disk, when present, to
payloads under `blobs/sha256/<digest>`. The index gives the role, byte
length, media type and SHA-256 of each payload. Identical files need
one copy even if multiple builds or nodes refer to them.

The index identifies the exact bytes of the manifest it accompanies.
It supplies local copies of the image, kernel, initramfs, source and
ready-to-deploy Lustre for each build. The image and kernel digests
must agree with the manifest. The source also has to match its pinned
commit or tree digest. The archive reader should validate completeness
and compatibility before creating guests, and fail if it needs the
network or a rebuild. Disk contents require an explicit future
filesystem mode. A reader implementing only `fresh` must reject that
mode. The current commands accept JSON only.
