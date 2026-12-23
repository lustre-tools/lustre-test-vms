# Lustre file subtest headers

Use `suite needs` to see where the queue would put a subtest and which
checks its header makes. It reads the source and local artifact metadata
without starting guests.

```bash
ltvm suite needs sanity 27I 230i..230j --lustre-tree ~/lustre-release
ltvm suite needs --lustre-tree ~/lustre-release --zfs --json
```

Omit the suite to inspect every discovered suite. Add `--parallel` to
check Lustre's `PARALLEL=yes` rule, or name an OS with `--target` and
its kernel with `--kernel`. The report includes the values from the
header, the effective filesystem states, the assigned shape, the
checks, and the legacy values overridden, redundant, or still used.
It exits nonzero for an invalid header or a requirement it cannot
place. A planned exception reports `skip`. A missing guest fact or a
pending feature reports `conditional` with the field and reason.
The configured OS target and kernel stay fixed. Use `--target` or
`--kernel` to ask about a different one.
A script-only subtest reports `no header` and its normal queue placement.

The tables show whether ltvm reads each documented field, what it uses
the field for now, and what behavior belongs in the planner.

## Top-level fields

| Field | Read | Current use | Intended use |
|---|---|---|---|
| `summary` | Yes | Validates the required text and reports it. | Lustre uses it for the subtest banner. |
| `jira` | Yes | Reports the text. | Lustre adds it to the banner. |
| `commit` | Yes | Reports the entries. | Preserve the subtest history. Lustre can infer the banner ticket. |
| `description` | Yes | Reports the text. | Reader context. |
| `keywords` | Yes | Merges and validates the lists. | Test discovery and search. |
| `duration` | Yes | Estimates run time when local measurements and enabled CI timings lack the subtest. | Use a positive integer estimate in seconds. |
| `requires` | Yes | Merges per key and fits or checks the machine as described below. | Place only on a matching machine and report unmet constraints before the run. |
| `fills` | Yes | Groups filling subtests into jobs that reformat before and after the group. The same VM can run later groups with a new filesystem. | Provide the declared target kinds to the scheduler. The subtest's own list replaces the default. |
| `start` | Yes | Reports the effective initial state. A free-capacity check requires `mounted`. State changes constrain random and parallel order. | Lustre prepares the filesystem before the body. |
| `end` | Yes | Reports the effective final state and accounts for mount or format changes. | Lustre uses this state to prepare the next subtest. |
| `expect` | Yes | Reports the result mode. Random order preserves the framework's runner choice. | Lustre runs with its pass, must-fail or should-fail runner. |
| `slow` | Yes | Plans ordinary slow tests at zero cost with `SLOW=no`. A slow filling subtest receives a pre-run skip when slow tests are disabled. | Pass the queue's slow setting through to Lustre. |
| `always_except` | Yes | Reports the ticket. The subtest is still queued, and Lustre records its skip. A bare ID also covers its lettered group. | Lustre applies the exception in every configuration. |
| `fsck` | Yes | Reports the requested check and keeps it in framework order. | Lustre checks ldiskfs targets after a passing subtest according to `each` or `last`. This can leave the filesystem stopped. |
| `modifies` | Yes | Merges lists. Missing means unknown. Mount and format operations declared in the header also affect ordering. | Require explicit absence of shared-state changes before sharing a filesystem in parallel. |
| `observes` | Yes | Merges lists. Missing means unknown. | Require explicit absence of shared-state reads before sharing a filesystem in parallel. |
| `subtests` | Yes | Associates IDs with per-subtest fields. A scalar is the summary. | Apply file defaults to every subtest and the matching override to its ID. |

For a single subtest the header can be at the top level. Additional
headers attach only when the next code line is their `test_NNN()`
function. The file defaults may precede those headers, or the file
can contain keyed `subtests` entries. Lustre rejects a second header
for the same subtest, a header without its function and functions with
missing headers. Comments and blank lines may precede the function.
Within the header itself a blank line ends the comment block. Write
`#` for a blank line within multiline text.

The parser follows the framework's restricted YAML syntax. It keeps
scalars as strings, supports flow and block lists and folded and literal
text, and merges `keywords`, `modifies` and `observes` with the
subtest's values first. Every other key, including a list under
`requires`, replaces its matching default. The effective start is
`mounted` when omitted. The effective end defaults to the start, or
to `stopped` after `start: formatted`.

Named IDs use the suite's literal `LTSH_ORDER` array for ordering and
ranges. A file subtest missing from that array fails if the suite has
an explicit order or the subtest is named.

Seeded random order uses the full shuffle within a suite or between
its explicit `ltsh_run_before` calls. A test with fsck or a non-mounted
start or end keeps its position within the stretch. Shared-state lists
affect Lustre's `PARALLEL=yes` check, which requires both lists to be
given and empty after implicit start and end effects are added.

No header leaves a subtest out of the queue. One that is expected to
skip, has a broken header, or needs a machine that cannot be made here
runs where it would run without a header, so Lustre records the skip or
the failure. The queue counts these when it plans, and `-v` names them.
Only a slow subtest that also fills targets is left out without
`--slow`. It gets a SKIP row in the plan, `pre-run-results.json` and
the collected summary.

At the first subtest entry point on the mounted guest, the runner asks
the deployed Lustre framework to check the planned file headers. The
probe uses the suite's PATH and runs the NIC and capacity checks when
the starting state allows it. It reports disagreements and unknown
fields in `ltsh-preflight.tsv` and the collected queue summary. The
diagnostic has a three-second window per job and leaves the selection
in place. A tree without the header checker proceeds directly. A local
stubbed run of the real framework with 1,170 headers added about 0.10 s
at the median. Live guest and network costs remain unmeasured.

## Requirement keys

| Field | Read | Current use | Intended use |
|---|---|---|---|
| `mdtcount` | Yes | Fits and checks the total MDT count. | Check `MDSCOUNT`. Larger MDT device shapes are handled elsewhere, pending. |
| `ostcount` | Yes | Fits and checks the total OST count. | Check `OSTCOUNT`. Small OST device shapes are handled elsewhere, pending. |
| `clientcount` | Yes | Fits and checks the client count. | Check `CLIENTCOUNT`. |
| `mdsnodes` | Yes | Fits and checks distinct active MDS hosts. | Count active hosts, including hosts that share roles. |
| `ossnodes` | Yes | Fits and checks distinct active OSS hosts. | Count active hosts, including hosts that share roles. |
| `mds1_version` | Yes | Compares the planned server Lustre version. | Use the version of the MDS build actually deployed. |
| `ost1_version` | Yes | Compares the planned server Lustre version. | Use the version of the OST build actually deployed. |
| `mgs_version` | Yes | Compares the planned server Lustre version. | Use the version of the MGS build actually deployed. |
| `client_version` | Yes | Compares the client tree version. | Use the version of the client build actually deployed. |
| `linux_version` | Yes | Checks the client kernel on the chosen target. | Compare the guest's kernel release with Lustre's four-byte encoding. |
| `fstype` | Yes | Checks both facets and can select a ZFS shape. | Meet the set on mds1 and ost1. |
| `mds1_fstype` | Yes | Checks mds1. | Meet the set on mds1. A single-backend shape needs a common backend. |
| `ost1_fstype` | Yes | Checks ost1. | Meet the set on ost1. A single-backend shape needs a common backend. |
| `nettype` | Yes | An o2ib-only subtest can use the queue's shmrdma shape. Other network placement is pending. | Fit the base LNet network type. |
| `security` | Yes | Handled elsewhere, pending. | Fit GSS, Kerberos or shared-key requirements. |
| `pagesize` | Yes | Checks the client kernel's page size. | Use the guest architecture and kernel configuration. |
| `mds1_pagesize` | Yes | Checks the server kernel used by mds1. | Check mds1 when it is available. |
| `ost1_pagesize` | Yes | Checks the server kernel used by ost1. | Check ost1 when it is available. |
| `mgs` | Yes | Handled elsewhere, pending. | Fit the MGS placement. |
| `remote_client` | Yes | Makes a cluster when a separate client is needed. | Keep the client apart from active and passive server hosts. |
| `remote_mds`, `remote_ost` | Yes | Makes a cluster, whose servers are all apart from the client. | Keep an MDS or OSS apart from the client running the test. |
| `remote_nodes` | Yes | Makes a cluster and fits its client count. | Count active servers and clients other than the one running the test. |
| `failover` | Yes | Gives every MDS or OSS a failover partner. | Give mds1 or ost1 a failover node. |
| `ipv6` | Yes | Gives the VM a second tcp NIC, since those have an IPv6 address. | Give the client's interface an IPv6 address, whatever `NETTYPE` is. |
| `memory` | Yes | Adds guest and kdump reserves to the minimum. | Size all active guests for the minimum `MemTotal`. |
| `nics` | Yes | Fits the number of configured LNet interfaces. | Check distinct interfaces excluding loopback after LNet setup. |
| `devices` | Yes | Fits T10-PI or second-filesystem devices and checks their compatibility. | Verify every OST's PI or the availability of the second filesystem. |
| `target_size` | Yes | Fits the existing uniform disk size. | Check backing bytes on every MDT and OST. Per-role machine shapes are handled elsewhere, pending. |
| `mdt_size` | Yes | Fits the existing uniform disk size. | Check backing bytes on every MDT. Larger MDT device shapes are handled elsewhere, pending. |
| `ost_size` | Yes | Fits the existing uniform disk size. | Check backing bytes on every OST. Small OST device shapes are handled elsewhere, pending. |
| `tools` | Yes | Checks executable names in a readable local ext4 image, including the MPI directories on the guest's PATH. A missing tool is conditional and stays in the run. | Lustre's guest `command -v` controls `skip_env`. |
| `free_space` | Yes | Estimates disk sizing for an ordinary job. | Check available KiB for the whole mounted filesystem. |
| `free_inodes` | Yes | Estimates disk sizing for an ordinary job. | Check available inodes for the whole mounted filesystem. |
| `mdt_free_space` | Yes | Estimates disk sizing for an ordinary job. | Check available KiB on the MDT with the least space. |
| `mdt_free_inodes` | Yes | Estimates disk sizing for an ordinary job. | Check available inodes on the MDT with the fewest. |
| `ost_free_space` | Yes | Estimates disk sizing for an ordinary job. | Check available KiB on the OST with the least space. |
| `ost_free_inodes` | Yes | Estimates disk sizing for an ordinary job. | Check available inodes on the OST with the fewest. |
| `reason` | Yes | Includes the reason when reporting a requirement skip. | Explain why the requirement is needed. |

Counts, versions, page sizes and NIC counts accept `<`, `<=`, `==`,
`!=`, `>=` and `>`. A bare value means `>=`. The page-size unit is
bytes and can have a case-insensitive `K` suffix. Bare memory,
disk and free-space values are in KiB. Bare inode counts are numbers of
inodes. Memory and backing sizes accept the
case-insensitive binary prefixes K, M, G and T, with optional B or iB.
The free-space and free-inode checks also accept a trailing i without B,
and B, i or iB without a prefix. Free space and
inodes accept `<`, `<=`, `>=` and `>`: an upper limit on free space gives
the job small disks. Versions accept dots, underscore tags
and git-describe forms. Lustre packs the components into four bytes and
caps each at 255.

Free space and inodes depend on formatting and actual filesystem use.
ltvm can rule out a request larger than the backing capacity and can
size the job's disks with room for overhead. It reports the guest check
until Lustre can read `lfs df`. Tool availability may also depend on
the deployed Lustre build or the guest's PATH. The inspection command
names any guest fact it cannot establish from the local artifacts.

NUMA shape choices are handled elsewhere, pending. There is currently
no dedicated README header key for NUMA.

## Large-suite check

A generated suite with 1,170 files, no `run_test` lines, and two MDT
shapes planned all 1,170 subtests in a median 1.27 s wall time across three
runs on the development host. Offline inspection took a median 0.77 s
including JSON output. The queue measurement used
`--dry-run --no-ci --no-fork`.
