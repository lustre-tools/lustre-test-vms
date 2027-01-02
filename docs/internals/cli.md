# The command line: parsers, completion, version, updates, telemetry

Read this before adding or changing a command or option (`ltvm`,
`ltvm_pkg/cli/`, `vm_options.py`), tab completion (`completion.py`,
`shell_completion.py`), the version (`version_info.py`, `.githooks/`),
the self-update check (`update_check.py`) or `telemetry.py`.

## Where a command lives

`ltvm_pkg/cli/` holds per-area dispatch, one module per command group: its
`cmd_*` handlers, and beside them the `add_*parser*` functions that
declare their options, plus shared `util.py` and `shared_args.py` (parent
parsers and arguments several groups take).  The rest of `ltvm_pkg/` is
implementation.  The `ltvm` script at the repo root is the CLI; its
`build_parser` only calls those functions, in the order `--help` lists the
commands, so a new option goes in its group's module.  A new command also
goes in the script's `_REGISTER` table.

Commands that exist for a VM and for a cluster are the exception: both
take their options from one table, so an option added for one is there
for the other.  One that only one of them takes is listed beside the
table in a whiteout, with the reason.

- `create` and `cluster create`: `OPTIONS` in `vm_options.py`, whose
  `VMOptions` carries the values on to each node's create and to the
  VM's `.info`.  The dry runs of both, `vm set` (`set_help`) and the
  warning of a `create` that finds the VM there are made from the table
  as well, and `tests/test_option_uses.py` tries each option in all of
  them: a new one needs a line in its `WORDS`.
- `deploy-lustre` and `cluster deploy`: `DEPLOY_OPTIONS` in
  `deploy_options.py`.
- `llmount` and `cluster llmount`: `MOUNT_OPTIONS` there, whose values
  `lustre_mount.MountOptions` carries, a deploy's `--mount` included.

All build commands accept `--arch <arch>` to override
the target's configured architecture (e.g. `aarch64`).
Commands that do not read it refuse it (`_ARCH_COMMANDS` in `ltvm`):
a VM keeps the arch it was created with.

The VM commands answer under `vm` too: `ltvm vm create` is `ltvm
create`, and likewise for `destroy`, `start`, `stop`, `list`,
`claim`, `release`, `deploy-lustre`, `llmount`, `llumount` and `doctor`.  One parser
registered under both groups, so there is nothing to keep in sync.

## What a command loads

Most commands take less time to run than all of ltvm takes to load, so each
loads what it needs:

- `parse_argv` in the `ltvm` script builds the parser of the named command
  only.  Help, errors, completion and a `--configure` value come from the
  whole parser.
- `ltvm_pkg.cli` finds a name in its module when it is used.
- `vm exec`, which runs most often, is in `vm_exec.py` by itself, with
  `processes.py` for what it needs of `qemu_run.py`.  Import anything more
  where it is used; `tests/test_partial_parser.py` has the list of what it
  must not load.
- ltvm writes its bytecode even where `PYTHONDONTWRITEBYTECODE` is set.
  Some programs set it for everything they start, and compiling took 0.2 s
  of every command.

`python -X importtime ltvm ...` shows what a command loads.  `prompt_wait.py`
is there for the same reason: `subprocess` with a timeout notices the end of
a process up to 50 ms late.

## How a command reports an error

`main()` runs every handler through `run_handler` in `cli/util.py`, the
one place that turns a failure into an exit code and a message on
stderr, JSON under `--json`.  A handler calls `die(msg, code)`, or lets
through what the code under it raised: `VMNotFound`, `ClusterNotFound`,
`RecordError` (a record that does not load), `FileNotFoundError` and
other `RuntimeError`s.  An exception class may set `exit_code`.  So a
handler needs no `try` of its own to report these, and must not print
JSON errors itself.

A handler that looks at the exit code of another one in the same process
(`suite run` and its deploy, `bisect`) calls it through `run_handler`
too.  One that reads what an ltvm on another host wrote to stderr uses
`split_json_error`.

Four commands print some of their JSON errors on one line, as they did
before there was one reporter: `vm exec`, `vm nmi` and `vm power` on
stdout, where scripts read them, and `vm crash-collect` on stderr, where
an older ltvm on another host looks for them after the progress.  They
raise `CommandError` with `json_line`; a new command does not.

To add to an error that code below dies on, run that code in
`died_as_error()`, which raises it as a `CommandError` and prints
nothing.

`tests/test_error_reports.py` walks the parser and runs every command
that takes a VM or cluster name against a missing VM, a record that does
not load, and a VM that another session claimed.  A command whose name
argument has a new `dest`, or that needs more words, goes in its tables.

## The cluster subparsers, and a REMAINDER command

Each `ltvm cluster` action is a real subparser, so `ltvm cluster
<action> --help` works and every action's flags validate and
tab-complete.  Three consequences worth knowing:

- **`cluster exec` takes its command as a REMAINDER**, so everything
  after the role is passed through untouched (`lctl dl -t` keeps its
  `-t`).  The price is that ltvm's own flags must come *before* the
  role: `cluster exec co2 --timeout 30 oss uptime`, not after it.
- **A pass-through positional's dest is `exec_command`, never
  `command`**, which the top-level subparsers own.  Named `command`,
  argparse wrote the user's argv over the subcommand name, and `vm
  exec`, `cluster exec` and `cluster ssh <node> <cmd>` all died in
  `_writes_artifacts` with "cannot use 'list' as a dict key" while
  `cluster ssh <node>` printed the top-level usage.  A test walks the
  parser tree so nothing else can claim it
  (tests/test_ltvm_cli.py::TestSubcommandDestIsNotShadowed).
- **`create`'s specs are one `nargs="+"` positional** -- they have to
  be, or argparse would assign a bare positional TARGET the first spec.
  argparse matches positionals in contiguous runs, so an option between
  two specs ends the run and leaves the rest unrecognized; `parse_cli()`
  in `ltvm` appends those leftovers to `specs` for any subcommand that
  sets `_EXTRA_POSITIONALS_DEST`, so options go anywhere.  An unknown
  option among them is still an error.

A malformed cluster command line now exits 2 with a usage message rather
than ltvm's own error (a JSON envelope under `--json`), which is what
every other subcommand already did.

## Tab completion

Two modules, split along the line between *what* to offer and
*how a shell gets asked*:

- `ltvm_pkg/completion.py` -- the argcomplete completers.  Every one is
  wrapped in `_safe`, because an exception here lands as a traceback in
  the user's prompt.  They read live state (targets.yaml, VM and
  cluster files, snapshot tags via `qemu-img info -U`), so they
  stay right without a word list to maintain.
- `ltvm_pkg/shell_completion.py` -- generating and installing the
  per-shell registration, via `argcomplete.shellcode()` in-process (not
  the `register-python-argcomplete` script, which lives in the venv's
  `bin/` that `sudo ltvm install` has no PATH for).

`ltvm install` installs for every shell on the host; `ltvm completion`
prints or installs it by hand, and `ltvm doctor` reports missing or
stale files and writes them with `--fix`.  Writes go through
`priv.atomic_write`, so only the write elevates -- the command itself
does not need root.

`ltvm install --verify` reports it too, and neither command's exit code
changes for it (`host_checks`, where it is advice): a file gone stale
across a version bump is normal and self-heals on the next install.

Wiring lives in `ltvm`: `_COMPLETERS_BY_OPTION` is attached across the
whole subparser tree by `_attach_completers(p)` at the end of
`build_parser`, so an option that means the same thing everywhere
(`--arch`, `--lustre-tree`) is covered once and a new subcommand is
covered for free.  It only fills arguments with no completer, so a
per-command assignment, made where the option is declared in
`ltvm_pkg/cli/`, always wins.

Three traps worth knowing:

- **`create --kernel` is a version name**, despite reading like a
  path: `_resolve_os_and_kernel` hands it to `resolve_os_artifacts`,
  which matches it against artifact *directory* names, so a real path
  gets "No kernel matching".  It is in the by-option table with every
  other `--kernel` for that reason.  `create --image` genuinely is a
  path and stays out, where argcomplete's default `FilesCompleter` is
  the right answer -- as it is for `--ssh-key`, `--tarball`, `--output`.
- **zsh needs the `#compdef` wrapper.**  An autoloaded `_ltvm`'s body
  *is* the completion function, so the bare shellcode would define
  `_python_argcomplete` and return -- first TAB empty, second one works.
  `shellcode("zsh")` adds the header and a trailing call.
- **`completion` is excluded from telemetry and the update check** in
  `main()`.  The documented usage is `eval "$(ltvm completion)"` from a
  shell rc file, so it runs once per terminal opened.

`LTVM_COMPLETION_ROOT` prefixes every system path -- for staging into an
image, and for the test suite, which sets it in `tests/conftest.py` so
`ltvm doctor --fix` under pytest cannot rewrite the developer's real
`/etc/bash_completion.d`.

macOS takes its directories from the Homebrew prefix instead
(`_SEARCH_MACOS`): `/usr/share` there is on the SIP-sealed system
volume, which not even root can write.  The prefix is the user's, so
nothing elevates, and it is found without running `brew`.

## Version

The version comes from git, not from a file that every commit edits:
`git describe` against the newest annotated `vMAJOR.MINOR` tag, so
`v0.5-114-g71992dd888ab` is reported as `0.5.114+71992dd888ab` --
commits since the tag, plus the hash
([ltvm_pkg/version_info.py](../../ltvm_pkg/version_info.py)). Only `v*`
tags count; the artifact and QEMU release tags share the repo. Without
the tag (a shallow clone) it is `BASE_VERSION+<hash>`, and without git
just `BASE_VERSION`.

A new minor or major version is a new tag on master, with `BASE_VERSION`
in `ltvm_pkg/version_info.py` and `version` in `pyproject.toml` moved to
match:

```bash
git tag -a v0.6 -m "ltvm 0.6" && git push origin v0.6
```

The tracked hooks in `.githooks/` are enabled per clone:

```bash
make hooks        # git config core.hooksPath .githooks
```

`pre-commit` runs ruff, mypy and the input hash goldens
(`tests/test_input_hash_stability.py`).  `post-commit` bakes the
version into `ltvm_pkg/_build_info.py` (gitignored), as `ltvm update`
does after a pull, so `ltvm --version` does not run git on every
invocation.

## Update check

The self-update check ([ltvm_pkg/update_check.py](../../ltvm_pkg/update_check.py))
runs before every command but `install`, `update`, `uninstall` and
`completion`.  In auto mode an interactive run pulls, reinstalls and
exits without running the command (it goes on when there was nothing to
pull), so `--no-update` or `LTVM_NO_UPDATE=1` skips the
check for one run (`_update_check_disabled` in `ltvm`).  A checkout
other than the installed one gets only the daily notice, since installing
from it would repoint `/usr/local/bin/ltvm`; its own HEAD, not the baked
hash, says whether it is current.  The flag is on
the top-level parser and in `common`, with `default=SUPPRESS`: a
subparser's False default would otherwise overwrite the top-level True,
so `ltvm --no-update list` and `ltvm list --no-update` both work.

**`update_check.update` is the one function that pulls**: `ltvm update`,
a yes at the prompt and auto mode all call it, and only what they print
around it differs.  It refuses a checkout where files that git tracks
were edited (`--force` overrides that; untracked files do not count,
since git pull does not overwrite one), pulls with `--ff-only`, runs
`ltvm install` through `update_check.run_install` and writes the new
version into `ltvm_pkg/_build_info.py`.  Install runs in a new process on
the current interpreter; with sudo on Linux unless already root; on macOS
as the user, dropping from `SUDO_UID` under `sudo ltvm update`.  It skips install when nothing was
pulled and the host setup is current, or when this checkout is not the
installed one, which it names; `--no-install` skips it always.  A failed
install leaves the old version there, so that the update is offered
again, and fails the update.  Once files were pulled, a failure at the
prompt or in auto mode ends ltvm with exit code 1 and says what to run:
the modules it has loaded are the old ones.

With such edits there is no prompt and no automatic update either.  One
line on stderr says why, once for each new version
(`told_local_changes` in the cached verdict), and the command goes on.

## Telemetry site ID

`[telemetry] install_id` in `/etc/ltvm.conf`, a uuid4 the admin
generates once, is the install ID for every user on the host, ahead of
the per-user one minted into `config.json`, and is never written there
(`telemetry._site_install_id`; anything but a uuid4 is ignored, since a
uuid1 carries the MAC).  With it set no notice prints, and `[telemetry]
state_dir`, if absolute, holds `telemetry.json` and `counters.json` in
place of `XDG_STATE_HOME`, written 0644 and with no chown of the
directory, so users who start from an empty home every time (Patch
Watcher's run containers) share one weekly schedule and one set of
counters.  `state_dir` is ignored without the ID.  `ltvm telemetry
status` names both.  `[telemetry] enabled = false` still overrides all
of it.
