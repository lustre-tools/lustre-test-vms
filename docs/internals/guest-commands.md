# Commands in a guest

`guest_commands.py` runs commands in a VM on this host without an ssh
login. An ssh login takes 110 to 150 ms, most of it key exchange and PAM.
The agent starts bash in 1.5 ms (Debian 13) to 40 ms (Rocky 8 and 10, whose
profile scripts take that long under sshd too).

The file has both halves:

- The guest runs it as `ltvm-commands.service`, which listens on port 10022
  (`serve()`). It runs on the guest's own python3, which is 3.6 on Rocky 8,
  and uses only the standard library.
- ltvm imports it (`connect()`, `run()`).
- As a program it takes the place of ssh for rsync and for what ltvm starts
  with `Popen` (`main()`, `vm_net.command_argv()`).

## Which commands use it

`vm_net.run_ssh()` and `vm_net.command_argv()` ask for the agent first, and
use ssh if none answers. Nothing has been started by then, so nothing runs
twice. Use them for a new command. Only these log in over ssh:

- `run_ssh(login=True)`, for finding out whether ssh works
  (`wait_for_ssh`), and for installing the agent.
- A node on another host. Its agent answers to that host only, and the
  command crosses the network between the hosts.
- scp, and an interactive `cluster ssh`.
- A VM that has had no start since an ltvm without the agent made it.

## What a command gets

It gets what sshd would give it. `install()` is run over ssh, and writes down
the environment and the limits of that login
(`/var/lib/ltvm/commands.json`). The agent adds `SSH_CLIENT` and
`SSH_CONNECTION`, because bash reads `.bashrc` by them. Each command has a
session of its own, a session keyring, pipes for its three files, umask 022
and an OOM score of 0, though the agent is out of the OOM killer's reach.

Two things differ. The command is in the agent's cgroup, and there is no
logind session, so Rocky 10 and Ubuntu have no `XDG_RUNTIME_DIR`. And its
audit login uid is not set.

As with sshd, a command runs on when ltvm goes away, and it is over when it
has ended and nothing has its output open.

## How it gets there

`provision_vm_ssh()` installs it at every start, unless one that speaks this
`VERSION` answers. It is on the VM's disk, so the next boot has it before
sshd. `install()` enables the service only once it has started, and an
install that fails leaves the VM to ssh. Raise `VERSION` when the guest's half changes: otherwise a VM that has
the old one keeps it.

A fork's user network has a second port forward for it (`COMMAND_PORT` in
the `.info`). The port may belong to another fork by the time it is used, so
the agent says which ssh host key its guest has, and each connection,
`main()`'s too, compares that with the fork's. The template's agent runs on in each fork.

## Who can use it

The agent closes a connection that does not come from the VM's gateway,
which is the host. Any user of the host can run commands as root in a VM
this way. That was so before, since every VM has the same known root
password.
