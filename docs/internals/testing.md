# The test suite

Read this before adding or changing a test, a fixture in
`tests/conftest.py`, a golden, or anything a golden or the suite's
isolation pins.

## Two machines it must pass on

`uv run pytest` passes with no failures on two quite different
machines, and keeping both green is the standard:

- a **provisioned host** (`sudo ltvm install` has run): everything runs;
- a **bare checkout** with no `zstd`, `rsync`, `fakeroot`, `mke2fs` and
  no `ltvm` on PATH: the tests that genuinely drive those tools skip,
  naming what is missing, and nothing fails.

Run it as an ordinary user.  As root, tests of what ltvm does for a user
without root fail on any tree (about half are in tests/test_rootless.py),
because root may write everywhere and `os.geteuid()` says 0.  In a
container that only has root, clone the checkout and run the suite there
under another uid before believing a failure (some tests read the git
history).  A new test that needs one or the other patches `os.geteuid`;
one that needs the kernel to refuse a write carries
`@pytest.mark.skipif(os.geteuid() == 0, ...)`.

## Rules for tests

Two rules keep that true, and both came from tests that quietly wanted a
configured host:

- A **unit** test must not depend on a host tool.  When the code under
  test sits behind a presence preflight (`image_build._check_mke2fs`,
  `release_package._check_zstd`), neutralize the preflight -- otherwise
  the test fails on the preflight having never reached its subject, and
  what it reports is "fakeroot missing" rather than anything about the
  behaviour it covers.
- An **integration** test that really builds and unpacks assets needs
  the real binaries, since mocking tar and zstd would leave it asserting
  nothing about the tarballs it exists to check.  Those carry
  `@needs_host_tools` (tests/test_package.py) and skip with a reason
  naming the tool and the remedy.

Never let a test shell out to `ltvm` itself for real.  One did, and
passed only because the child failed; on a host where it would have
succeeded the suite was one check away from starting an actual Lustre
build (tests/test_deploy.py::test_legacy_staging_triggers_clear_error).

### Asserting absence

To assert that something is **absent** -- a hostname, a username, a path
-- substitute a sentinel and look for that, rather than searching for the
machine's real value.  The telemetry leak test did the latter and was
wrong in both directions: it failed on a host named `vm` because "vm" is
inside the key `ltvm_version`, and it would have failed on one named
`ubuntu` or `x86_64` by colliding with a legitimate value, while
narrowing the match enough to dodge that left it blind to a real leak on
the short-named host.  A sentinel collides with nothing, so the whole
payload can be searched and the answer is the same on every machine.
Better still where it fits: assert the output does not *change* when the
identity does (`test_payload_does_not_depend_on_the_machine_name`).

### macOS

The suite also runs on macOS on Apple Silicon, so a test that assumes a
Linux x86_64 host says so with
[tests/host_marks.py](../../tests/host_marks.py): the `x86_host` fixture for
the x86_64 default targets, `needs_gnu_sed`, `needs_bash4` and
`needs_bash5` for guest-side shell run on the host (macOS has bash 3.2),
`needs_proc` for /proc.  No test may reach the real `sudo`,
which prompts in a terminal and fails without one: stub
`_vm_privileges`, `sudo_prime` or `sudo_run` where the code under test
elevates.

## Isolation

`tests/conftest.py` holds the autouse isolation that keeps the suite out
of the developer's real state: XDG config and state, `LTVM_TELEMETRY=0`,
and `LTVM_COMPLETION_ROOT`.  Add to it rather than patching per test
whenever a new code path writes outside the repo.

That isolation runs for every one of more than 7000 tests, so keep it cheap.
It replaces functions with plain stubs (`_returns`) rather than
MagicMocks, which cost more to make than most tests take to run, and
takes its scratch directories with `_scratch`, not
`tmp_path_factory.mktemp`: mktemp scans every directory it has made
before to pick a number, and five calls per test made setup quadratic:
most of the suite's time.

## Goldens

`tests/goldens/` pins what a launch, a memory snapshot, a fork and a
failover do to the host: QEMU's argv in order, the QMP commands, signals
and host commands.  [tests/golden_host.py](../../tests/golden_host.py)
is the simulated Linux or macOS host they run on.  The order of QEMU's
devices decides the guest's PCI addresses, so a changed golden is a
behaviour change. When it is meant, regenerate and review the diff in
the same commit:

```bash
LTVM_UPDATE_GOLDENS=1 uv run pytest --no-cov \
	tests/test_launch_goldens.py tests/test_qmp_goldens.py
```

## In parallel

`make test` and `make test-fast` run the suite in parallel
(pytest-xdist, up to eight workers: about 20 s, against a minute
serially), and so does CI.  Each worker collects the whole suite itself,
so a collection hook runs once per worker on every item, the e2e skip
hook included: keep such hooks cheap.  A plain `uv run pytest` stays
serial.  Tests running side by side share the checkout, so a test must
not write into it, not even to restore it afterwards: one that briefly
edited a real file under `targets/` made other tests see another input
hash.  Copy what it needs into `tmp_path` and patch the path
(`TARGETS_DIR`, `ARTIFACTS_DIR`) instead.  Nor may a test hold a
host-wide lock or name, such as a podman image name, without making it
unique to its process. A test that waits on a real clock (a stall limit,
a poll interval) gets the limit patched down or a fake clock, never a
sleep of seconds.
