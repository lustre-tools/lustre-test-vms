"""The hosts an `ltvm bisect` runs on: this one, and others over ssh.

Each round, a host gets some of the commits to test.  On the host the
bisect puts each commit in a git worktree of its own (reused from round
to round, so a build is incremental: later rounds test commits close
together), builds it with `ltvm build lustre`, and runs the round's
runs as one `ltvm suite queue` there.  The queue is what makes, admits
and destroys the VMs: host memory and disk admission, the memory
watcher, fair share with the host's other queues, crash capture and the
run's inputs.json are all its.  The bisect writes the queue's
queue.json (one shape per commit, carrying the commit's tree) and starts
it with `ltvm suite queue --resume`, detached, so a stopped bisect
leaves the round going and `ltvm bisect resume` follows it.

A host given as ``[USER@]HOST[:PORT],dir=DIR,...``, or with a name of
its own as ``NAME:ssh=USER@HOST,port=N,dir=DIR,...``, is reached by ssh.
Its git repository (``repo=``, default DIR/lustre.git, created bare)
gets the commits it needs from a bundle made here, which holds only what
it lacks; ``seed=URL`` fetches the bulk from a public URL first. Its
ltvm (``ltvm=``) must know per-shape trees: an older one deploys the
queue's own tree, which a bisect queue points at a path that does not
exist, so the deploy fails rather than test the wrong commit.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Any

from . import remote_host

LOCAL = "local"
_KEYS = {
    "ssh",
    "port",
    "dir",
    "ltvm",
    "vms",
    "clusters",
    "builds",
    "prefix",
    "repo",
    "seed",
}
_ONLY_BISECTS = {"builds", "repo", "seed"}
# Not remote_host.SSH_HOST_OPTS, which a user waits for: a bisect or a
# queue runs for hours unattended, and its hosts are loaded by their VMs,
# so a slow login or two minutes without network must not end a step.
_PATIENT = [
    "-o",
    "ConnectTimeout=120",
    "-o",
    "ServerAliveInterval=30",
    "-o",
    "ServerAliveCountMax=6",
]


class HostError(RuntimeError):
    pass


@dataclass
class Host:
    name: str
    vms: int = 2
    clusters: int = 1
    builds: int = 2
    prefix: str = "ltvmb"
    ssh: str | None = None
    port: int | None = None
    dir: str | None = None
    ltvm: str | None = None
    repo: str | None = None
    seed: str | None = None

    @property
    def remote(self) -> bool:
        return self.ssh is not None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Host:
        return cls(**{k: d[k] for k in asdict(cls("x")) if k in d})

    # -- commands

    def ssh_argv(self) -> list[str]:
        assert self.ssh is not None
        return remote_host.ssh_to(self.ssh, self.port, _PATIENT)

    def argv(self, cmd: list[str]) -> list[str]:
        """*cmd* as run on this host."""
        if not self.remote:
            return cmd
        return [*self.ssh_argv(), shlex.join(cmd)]

    def run(
        self,
        cmd: list[str],
        timeout: float = 600,
        out: IO[str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run *cmd* on the host.  Its output goes to *out* when given
        (and is then not returned)."""
        try:
            p = subprocess.run(
                self.argv(cmd),
                stdin=subprocess.DEVNULL,
                stdout=out if out is not None else subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise HostError(
                f"{self.name}: {shlex.join(cmd)} timed out after {timeout:.0f}s"
            ) from e
        except OSError as e:
            raise HostError(f"{self.name}: {shlex.join(cmd)}: {e}") from e
        if check and p.returncode != 0:
            raise HostError(
                f"{self.name}: {shlex.join(cmd)} failed (rc={p.returncode}): "
                f"{(p.stdout or '').strip()[-800:]}"
            )
        return p

    def sh(self, script: str, timeout: float = 600, check: bool = True) -> str:
        return self.run(["sh", "-c", script], timeout, check=check).stdout or ""

    def ltvm_argv(self) -> list[str]:
        if not self.remote:
            from .vm_cluster import _ltvm

            return _ltvm()
        if not self.ltvm:
            raise HostError(f"host {self.name}: give ltvm=PATH")
        return shlex.split(self.ltvm)

    def rsync_to(
        self, src: Path, dest: str, options: list[str] | None = None
    ) -> None:
        """Copy *src* (a directory's contents, or a file) to *dest* here
        or on the host."""
        self._rsync(
            str(src) + ("/" if src.is_dir() else ""),
            dest,
            push=True,
            options=options,
        )

    def rsync_from(self, src: str, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        self._rsync(src.rstrip("/") + "/", str(dest), push=False)

    def _rsync(
        self,
        src: str,
        dest: str,
        push: bool,
        options: list[str] | None = None,
    ) -> None:
        if not self.remote:
            if os.path.abspath(src.rstrip("/")) == os.path.abspath(dest):
                return
            cmd = ["rsync", "-a", *(options or []), src, dest]
        else:
            e = shlex.join(self.ssh_argv()[:-1])
            where = f"{self.ssh}:"
            cmd = ["rsync", "-a", "-e", e, *(options or [])]
            cmd += [src, where + dest] if push else [where + src, dest]
        try:
            p = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3600,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            raise HostError(f"{self.name}: rsync {src} -> {dest}: {e}") from e
        if p.returncode != 0:
            raise HostError(
                f"{self.name}: rsync {src} -> {dest} failed: "
                f"{(p.stderr or p.stdout).strip()[-800:]}"
            )

    # -- where things go

    def work_dir(self, bisect_id: str, local_dir: Path) -> str:
        """The bisect's directory on the host: the bisect's own directory
        here, DIR/<id> on a remote host."""
        if not self.remote:
            return str(local_dir)
        if not self.dir:
            raise HostError(f"host {self.name}: give dir=DIR")
        return f"{self.dir.rstrip('/')}/{bisect_id}"

    def repo_dir(self, local_repo: Path) -> str:
        if not self.remote:
            return str(local_repo)
        assert self.dir
        return self.repo or f"{self.dir.rstrip('/')}/lustre.git"


def parse_host(
    text: str, default_vms: int, default_prefix: str, queue: bool = False
) -> Host:
    """The ``--host`` of a bisect, or of a *queue*: ``local``,
    ``[USER@]HOST[:PORT]`` (what `ltvm create --host` takes) or
    ``NAME:ssh=USER@HOST``, each with KEY=VALUE options after it.

    A queue needs no ``dir=``, and leaves None or 0 what its host's own
    ltvm gives (queue_hosts.fill_in).
    """

    def bad(why: object) -> ValueError:
        return ValueError(f"--host {text!r}: {why}")

    head, *options = text.split(",")
    name, colon, first = head.partition(":")
    h = Host(name, vms=default_vms, prefix=default_prefix)
    if queue:
        h.clusters = 0
    if name == LOCAL or "=" in first or (colon and not first):
        options.insert(0, first)
        if not name.replace("-", "").replace("_", "").isalnum():
            raise bad("start with a name (letters, digits)")
    else:
        try:
            remote_host.check_host(head)
        except ValueError as e:
            raise bad(e) from None
        h.ssh, h.port = name, int(first) if first else None
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", name.rpartition("@")[2])
        h.name = name.strip("-")
    for item in filter(None, options):
        k, sep, v = item.partition("=")
        if not sep or k not in _KEYS:
            raise bad(
                f"{item!r} is not one of {', '.join(sorted(_KEYS))} "
                "(as KEY=VALUE)"
            )
        if queue and k in _ONLY_BISECTS:
            raise bad(f"{k}= is for bisects")
        if k in ("port", "vms", "clusters", "builds"):
            if not v.isdigit() or (k != "port" and int(v) < 1):
                raise bad(f"{k} wants a number")
            setattr(h, k, int(v))
        else:
            setattr(h, k, v)
    if h.name == LOCAL:
        if h.ssh:
            raise bad("local is this host; give another name for ssh")
        return h
    if not h.ssh:
        raise bad("give ssh=USER@HOST (or name it local)")
    h.ltvm = h.ltvm or "ltvm"
    h.dir = h.dir or None
    if not (h.dir or queue):
        raise bad("a bisect needs a directory there, dir=DIR")
    if h.dir and not h.dir.startswith("/"):
        raise bad("dir= must be absolute")
    return h


def parse_hosts(
    texts: list[str], default_vms: int, default_prefix: str, queue: bool = False
) -> list[Host]:
    """Every ``--host`` given, each with a name of its own."""
    hosts = [parse_host(t, default_vms, default_prefix, queue) for t in texts]
    names = [h.name for h in hosts]
    for name in names:
        if names.count(name) > 1:
            raise ValueError(
                f"--host: two hosts are named {name}; name them with "
                "NAME:ssh=USER@HOST"
            )
    return hosts


# -- git ----------------------------------------------------------------


def git(repo: Path | str, *args: str, timeout: float = 600) -> str:
    try:
        p = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HostError(f"git {' '.join(args)} in {repo}: {e}") from e
    if p.returncode != 0:
        raise HostError(
            f"git {' '.join(args)} in {repo}: {(p.stderr or p.stdout).strip()}"
        )
    return p.stdout


def common_dir(repo: Path) -> Path:
    d = Path(git(repo, "rev-parse", "--git-common-dir").strip())
    return d if d.is_absolute() else (repo / d).resolve()


# The scratch transfer repository is shared by every host's Git.
_TRANSFER_LOCK = threading.Lock()


class Git:
    """The commits and worktrees of one host.  Locally the user's own
    repository, which only gains worktrees (never a checkout, ref or
    object); remotely a repository of the bisect's."""

    def __init__(self, host: Host, local_repo: Path, scratch: Path) -> None:
        self.host = host
        self.local_repo = local_repo
        self.scratch = scratch
        self.repo = host.repo_dir(local_repo)
        self.lock = threading.Lock()

    def ensure(self, shas: list[str]) -> None:
        """Make the host's repository hold every commit of *shas*."""
        if not self.host.remote:
            return
        with self.lock:
            self._ensure_remote(shas)

    def _ensure_remote(self, shas: list[str]) -> None:
        h = self.host
        r = shlex.quote(self.repo)
        h.sh(f"test -d {r} || git init -q --bare {r}", timeout=120)
        missing = self._missing(shas)
        if missing and h.seed:
            h.run(
                [
                    "git",
                    "-C",
                    self.repo,
                    "fetch",
                    "-q",
                    "--no-tags",
                    h.seed,
                    "+refs/heads/*:refs/remotes/seed/*",
                ],
                timeout=7200,
                check=True,
            )
            missing = self._missing(shas)
        tags = self._missing_tags(shas)
        if not missing and not tags:
            return
        have = [
            s
            for s in h.sh(
                f"git -C {r} for-each-ref --format='%(objectname)'",
                timeout=120,
            ).split()
            if self._local_has(s)
        ]
        bundle = self._bundle(missing, tags, have)
        dest = f"{self.repo}/ltvm-bisect-{bundle.stem}.bundle"
        try:
            h.rsync_to(bundle, dest)
            h.run(
                [
                    "git",
                    "-C",
                    self.repo,
                    "fetch",
                    "-q",
                    dest,
                    "+refs/ltvm-bisect/*:refs/ltvm-bisect/*",
                    "+refs/tags/*:refs/tags/*",
                ],
                timeout=3600,
                check=True,
            )
        finally:
            bundle.unlink(missing_ok=True)
            with contextlib.suppress(HostError):
                h.run(["rm", "-f", dest], timeout=60)
        still = self._missing(shas)
        if still:
            raise HostError(f"{h.name}: commits did not arrive: {still[:3]}")
        lost = self._missing_tags(shas)
        if lost:
            raise HostError(f"{h.name}: tags did not arrive: {lost[:3]}")

    def _version_tags(self, shas: list[str]) -> list[str]:
        """The tags Lustre's version comes from (LUSTRE-VERSION-GEN's
        `git describe --match "[0-9]*"`) for *shas*, here."""
        out: list[str] = []
        for s in shas:
            p = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.local_repo),
                    "describe",
                    "--match",
                    "[0-9]*",
                    "--abbrev=0",
                    s,
                ],
                capture_output=True,
                text=True,
            )
            tag = p.stdout.strip()
            if p.returncode == 0 and tag and tag not in out:
                out.append(tag)
        return out

    def _missing_tags(self, shas: list[str]) -> list[str]:
        """Version tags the host's repository lacks, so that a build
        there describes itself as one here does."""
        tags = self._version_tags(shas)
        if not tags:
            return []
        r = shlex.quote(self.repo)
        script = "".join(
            f"git -C {r} rev-parse -q --verify "
            f"{shlex.quote('refs/tags/' + t)} >/dev/null || "
            f"echo {shlex.quote(t)}\n"
            for t in tags
        )
        return self.host.sh(script, timeout=300).split()

    def _missing(self, shas: list[str]) -> list[str]:
        script = "".join(
            f"git -C {shlex.quote(self.repo)} cat-file -e {s}^{{commit}} "
            f"2>/dev/null || echo {s}\n"
            for s in shas
        )
        return self.host.sh(script, timeout=300).split()

    def _local_has(self, sha: str) -> bool:
        return (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.local_repo),
                    "cat-file",
                    "-e",
                    f"{sha}^{{commit}}",
                ],
                capture_output=True,
            ).returncode
            == 0
        )

    def _bundle(
        self, shas: list[str], tags: list[str], have: list[str]
    ) -> Path:
        """A bundle of *shas* and *tags* less what the host has.  git
        bundles only refs, so it is made in a scratch repository that
        borrows the user's objects (alternates): the user's refs are
        left alone."""
        with _TRANSFER_LOCK:
            tmp = self.scratch / "transfer.git"
            if not (tmp / "HEAD").exists():
                git(self.scratch, "init", "-q", "--bare", str(tmp))
            alt = tmp / "objects" / "info" / "alternates"
            want = str(common_dir(self.local_repo) / "objects") + "\n"
            if not alt.exists() or alt.read_text() != want:
                alt.write_text(want)
            for s in shas:
                git(tmp, "update-ref", f"refs/ltvm-bisect/{s}", s)
            sent: set[str] = set()
            for t in tags:
                obj = git(
                    self.local_repo, "rev-parse", f"refs/tags/{t}"
                ).strip()
                git(tmp, "update-ref", f"refs/tags/{t}", obj)
                sent.add(obj)
            # A tag object the host has under another name must still be
            # sent, or the bundle would hold nothing for its name.
            have = [o for o in have if o not in sent]
            fd, name = tempfile.mkstemp(
                prefix=f"{self.host.name}-", suffix=".bundle", dir=self.scratch
            )
            os.close(fd)
            out = Path(name)
            out.unlink()
            args = [
                "bundle",
                "create",
                "-q",
                str(out),
                *(f"refs/ltvm-bisect/{s}" for s in shas),
                *(f"refs/tags/{t}" for t in tags),
            ]
            if have:
                args += ["--not", *have]
            git(tmp, *args, timeout=3600)
            return out

    # -- worktrees

    def is_ours(self, path: str) -> bool:
        """Whether *path* is a worktree of this host's repository."""
        p = shlex.quote(path)
        r = shlex.quote(self.repo)
        out = self.host.sh(
            f'test -e {p}/.git && test "$(cd {p} && '
            'realpath "$(git rev-parse --git-common-dir)")" = '
            f'"$(cd {r} && realpath "$(git rev-parse --git-common-dir)")" '
            "&& echo yes || echo no",
            timeout=120,
        ).split()
        return bool(out) and out[-1] == "yes"

    def exists(self, path: str) -> bool:
        p = shlex.quote(path)
        out = self.host.sh(f"test -e {p} && echo yes || echo no", timeout=60)
        return out.split()[-1:] == ["yes"]

    def worktree(self, path: str, sha: str) -> None:
        """Check *sha* out in the worktree at *path*, adding it first.  A
        path that exists and is not a worktree of the repository is
        refused, not overwritten."""
        h = self.host
        p = shlex.quote(path)
        r = shlex.quote(self.repo)
        if self.exists(path):
            if not self.is_ours(path):
                raise HostError(
                    f"{h.name}: {path} exists and is not a worktree of "
                    f"{self.repo}; not touching it"
                )
            h.sh(f"git -C {p} checkout -q --detach -f {sha}", timeout=900)
            return
        h.sh(f"git -C {r} worktree add -q --detach {p} {sha}", timeout=900)

    def holds(self, path: str, sha: str) -> bool:
        """Whether the worktree at *path* has *sha* checked out with no
        change to a tracked file."""
        p = shlex.quote(path)
        out = self.host.sh(
            f'cd {p} 2>/dev/null && test "$(git rev-parse HEAD)" = {sha} '
            "&& git diff --quiet HEAD -- && echo yes || echo no",
            timeout=300,
        )
        return out.split()[-1:] == ["yes"]

    def remove_worktree(self, path: str) -> None:
        """Remove a worktree of ours.  Anything git will not remove is
        left where it is."""
        h = self.host
        if not self.exists(path):
            h.run(["git", "-C", self.repo, "worktree", "prune"], timeout=120)
            return
        if not self.is_ours(path):
            raise HostError(
                f"{h.name}: {path} is not a worktree of {self.repo}; left"
            )
        h.run(
            ["git", "-C", self.repo, "worktree", "remove", "--force", path],
            timeout=600,
            check=True,
        )
        h.run(["git", "-C", self.repo, "worktree", "prune"], timeout=120)


# -- builds -------------------------------------------------------------


def build_argv(
    host: Host,
    tree: str,
    target: str | None,
    kernel: str | None,
    zfs: bool,
    configure: str | None,
) -> list[str]:
    argv = [*host.ltvm_argv(), "--no-update", "build", "lustre"]
    argv += [target or "rocky9", "--lustre-tree", tree]
    if kernel:
        argv += ["--kernel", kernel]
    if zfs:
        argv.append("--zfs")
    if configure:
        argv += [f"--configure={configure}"]
    return argv


# What a build that failed on the commit's code leaves in its log: a
# configure error, a compiler error at a file and line, or an undefined
# symbol.  A build that failed without any of these (make giving up on
# its own, no kernel build-tree, podman trouble, ssh) failed on the
# host, not on the commit, and so does one that shows the host's
# trouble even beside them (a full disk or memory makes the compiler
# fail too).
_CODE_FAILURE = re.compile(
    r"configure: error:|\.[ch]:\d+(:\d+)?: (fatal )?error:"
    r"|modpost: .* undefined!|: undefined reference to ",
    re.M,
)
_HOST_FAILURE = re.compile(
    r"No space left on device|Disk quota exceeded|Cannot allocate memory"
    r"|out of memory|Killed signal terminated program|Read-only file system"
    r"|Input/output error|Too many open files|Permission denied"
    r"|command not found|no acceptable C compiler",
    re.I,
)
BUILT = "ok"
CODE = "failed"
HOST = "infra"


def build_failure(log_text: str) -> str:
    """Whether a failed build failed on the code (CODE) or the host."""
    if _HOST_FAILURE.search(log_text):
        return HOST
    return CODE if _CODE_FAILURE.search(log_text) else HOST


def build(
    host: Host,
    tree: str,
    log: Path,
    target: str | None,
    kernel: str | None,
    zfs: bool,
    configure: str | None,
    timeout: float = 7200,
) -> tuple[bool, float]:
    """Build *tree* on *host*; whether it built, and how long it took.
    The output goes to *log* here, appended (build_failure reads this
    build's part, from the offset log_offset gave before it)."""
    argv = build_argv(host, tree, target, kernel, zfs, configure)
    log.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    with open(log, "a") as f:
        f.write(f"$ {shlex.join(argv)}\n")
        f.flush()
        try:
            p = host.run(argv, timeout=timeout, out=f)
            rc = p.returncode
        except HostError as e:
            f.write(f"{e}\n")
            rc = -1
        f.write(f"(rc={rc})\n")
    return rc == 0, time.time() - t0


# -- the queue on a host -------------------------------------------------


def start_queue(host: Host, qdir: str) -> None:
    """Start `ltvm suite queue --resume QDIR` on the host, detached: it
    goes on if the bisect stops."""
    cmd = [*host.ltvm_argv(), "--no-update", "suite", "queue", "--resume", qdir]
    if not host.remote:
        out = open(Path(qdir) / "runner.out", "a")
        with out:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=dict(os.environ, LTVM_NO_UPDATE="1"),
            )
        return
    q = shlex.quote(qdir)
    # Not `cd / && ...&`: that is a subshell, which would hold ssh's
    # output open, and ssh with it, for as long as the queue runs.
    host.sh(
        f"cd / || exit 1; LTVM_NO_UPDATE=1 setsid nohup {shlex.join(cmd)} "
        f">> {q}/runner.out 2>&1 < /dev/null &",
        timeout=120,
    )


def _local_queue_state(host: Host, qdir: Path) -> str:
    """queue_state on this host, without flock(1), which macOS lacks."""
    from .queue_base import LOCK, runner_alive

    summary, lock = qdir / "summary.json", qdir / LOCK
    if summary.exists() and summary.stat().st_size:
        return "done"
    if lock.exists() and not os.access(lock, os.R_OK):
        raise HostError(f"{host.name}: cannot test the lock of {qdir}")
    return "running" if runner_alive(qdir) else "dead"


def queue_state(host: Host, qdir: str) -> str:
    """``done`` once the queue wrote its summary, ``running`` while its
    runner holds the lock, else ``dead``."""
    if not host.remote:
        return _local_queue_state(host, Path(qdir))
    q = shlex.quote(qdir)
    # flock -n exits 1 when the lock is held; anything else (no flock,
    # no permission) is the host's trouble, not a live runner.
    out = host.sh(
        f"if test -s {q}/summary.json; then echo done; "
        f"elif ! test -e {q}/.runner.lock; then echo dead; "
        f"else flock -n {q}/.runner.lock true 2>/dev/null; rc=$?; "
        "if test $rc = 0; then echo dead; "
        "elif test $rc = 1; then echo running; "
        "else echo error $rc; fi; fi",
        timeout=120,
    ).strip()
    last = out.splitlines()[-1] if out else ""
    if last not in ("done", "running", "dead"):
        raise HostError(f"{host.name}: cannot test the lock of {qdir} ({last})")
    return last


def stop_queue(host: Host, qdir: str) -> None:
    host.run(
        [*host.ltvm_argv(), "--no-update", "suite", "queue", "--stop", qdir],
        timeout=180,
        check=True,
    )


def check_tools(host: Host) -> None:
    """That *host* has what a bisect needs there: git and rsync, and on
    another host flock, for queue_state."""
    if not host.remote:
        if shutil.which("rsync") is None:
            raise HostError("rsync is needed on this host")
        return
    out = host.sh(
        "for t in git rsync flock; do command -v $t >/dev/null || "
        "echo missing $t; done; echo ok",
        timeout=120,
    )
    lacks = [
        line.split()[1]
        for line in out.splitlines()
        if line.startswith("missing ") and len(line.split()) > 1
    ]
    if lacks:
        raise HostError(f"{host.name} lacks {', '.join(lacks)}")


def check_controller(hosts: list[Host]) -> None:
    """That this host, which runs the bisect, has git, and rsync and ssh
    when any of *hosts* is remote."""
    need = ["git"]
    if any(h.remote for h in hosts):
        need += ["rsync", "ssh"]
    lacks = [t for t in need if shutil.which(t) is None]
    if lacks:
        raise HostError(f"this host lacks {', '.join(lacks)}")
