# The release manifest's schema

Read this before changing what a release holds or how it is packed or
unpacked: `release_package.py`, `release_tags.py`, `release_build.py`,
`cli/release.py`, `cli/fetch.py`.  Tags and keys, drafts, promote,
pruning and how to rebuild every release are in
[docs/RELEASING.md](../RELEASING.md).

Each published release carries `"schema": "ltvm-release/<N>"`
in its `manifest-*.json`.  Fetch refuses any version it
doesn't explicitly recognize -- no forward/backward-compat
muddling.

Source of truth: `SCHEMA_VERSION` in
[ltvm_pkg/release_package.py](../../ltvm_pkg/release_package.py).
Writer and fetch-side check both read it, so they can't
drift.

**Bump when** an older ltvm couldn't consume the new
release: asset renames, content/compression changes,
manifest shape changes, per-variant scoping changes,
extraction-path changes, module-injection changes.

**Don't bump for** additive changes an old fetcher can
safely ignore (optional manifest fields, new target OSes,
new variants under existing scheme).

**Procedure:** edit `SCHEMA_VERSION`, add a one-line entry
to the bump-history comment above it, republish every
release that should stay fetchable.  Old clients get a
clear "upgrade ltvm" error and (interactive) an update
prompt via [ltvm_pkg/update_check.py](../../ltvm_pkg/update_check.py).

The kernel asset carries the names that `_kernel_members`
(release_package.py) lists, and nothing else from the
kernel's directory, where Lustre snapshots, ZFS, MOFED,
kfabric and shmrdma.ko are built too.  A listed name that is
a link is packed as what it leads to.  A new file that a
fetched kernel needs is added there.  Kernel assets
published before the list may carry shmrdma.ko and its
lock as well, and fetch the same.

The manifest's top-level `ltvm_version` and `ltvm_commit`
are real fields; `producer` stays debugging only.  A
release's notes carry `ltvm-<field>:` lines (target, arch,
declared kernel, variant, schema, version, commit) that
fetch, promote, pruning and `build release` decide by.
Release tags carry a key of the publishing checkout's
inputs, the schema version and `BUILD_GENERATION`
(`rel-...-<key>`); a schema bump moves every key.  Replace
`BUILD_GENERATION` (release_package.py) with a new
`"YYYY-MM-DD-<reason>"` value with any change to ltvm's build
Python that changes what kernels or images contain without
moving an input hash: they record it, and another value reads
as stale.  Never increment it: independent bumps must conflict.  A branch publishes
drafts; `ltvm target promote` on the default branch makes
them public.  The tag scheme, the notes, the choice between
releases and pruning live in
[ltvm_pkg/release_tags.py](../../ltvm_pkg/release_tags.py), and
docs/RELEASING.md describes them.
