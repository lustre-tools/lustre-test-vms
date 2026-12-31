# Crashes and hangs

```bash
ltvm vm console-log co1-single                # the serial console's tail
ltvm vm exec co1-single lctl dl               # run a command; exit = its rc
ltvm vm nmi co1-single                        # NMI -> panic + dump
ltvm vm crash-collect co1-single --mod-dir <build>
ltvm vm crash-collect co1-single --trigger --mod-dir <build>
```

When a guest panics, QEMU dumps its memory from the host: the guest
reserves no crashkernel memory and runs no kdump. A watcher that starts
with each VM sees the panic (a pvpanic event on x86, else the console),
writes a vmcore to `/opt/qemu-vms/crash/<vm>/<date>/` with the console's
panic in `vmcore-dmesg.txt` beside it, and reboots the guest, in a few
seconds. `ltvm vm nmi` triggers one from the host; `echo c >
/proc/sysrq-trigger` from inside the VM does the same. The dumps go with
the VM when it is destroyed; `crash-collect` copies one out first.

`--kdump` on `create` or `cluster create` (or `ltvm vm set <vm> --kdump
on` on a stopped VM, or `[crash] kdump = on` in /etc/ltvm.conf for every
VM) boots the old way instead: `crashkernel=512M` reserved (256M for a
VM under 2 GB), kdump in the guest writing to `/var/crash/<ip>-<date>/`.
Use it only when the dump must come from the guest.

A command whose ssh drops mid-run (`vm exec` exits 255) may mean the
guest panicked: `vm exec` says so and names `console-log` and
`crash-collect` for it.

## Collecting the dump

`crash-collect` copies to `~/ltvm-crashes` (`--outdir DIR`); `--trigger`
panics the VM first. It takes the newest dump (from the host, or from the
guest's `/var/crash` under `--kdump`), resolves the matching vmlinux
itself and verifies its ELF build-id against the running kernel, exiting
non-zero when it finds no vmlinux at all. When the only vmlinux is from
another build, or either build-id cannot be read (a stopped VM has no
running kernel to ask), it uses that vmlinux and prints a warning naming
it: do not trust symbols from it until you have checked. A host dump is
collected from a stopped VM too. Pass the `.ko` directory of the build
that **crashed**: a `git checkout` does not rebuild, so the modules on
disk are whatever was built last. For reading the dump afterwards, see
the crash triage skill, if you have one.
