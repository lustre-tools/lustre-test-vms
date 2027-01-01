"""The guest's half of a deploy's copy, sent over ssh by fast_copy.py.

Runs in the guest as ``python3 -I -S -c ...`` with the source below read
from stdin, so nothing of it is installed there.  It has to run on the
oldest python3 an image has (3.6, on Rocky 8) and use only the standard
library.

Messages both ways are a 4 byte length and that much JSON.  File contents
follow a "put" message raw, in the order of the plan's reply.

What a deploy may skip is decided from the guest's own state.  RECORD
holds, for every file the last deploy left, its content hash and the
inode, size, mtime and ctime it had then.  A file that still has those
has not been written since; any other is hashed again.  The record is on
the guest's disk, so a restored snapshot brings its own back with it.
"""

import fcntl
import hashlib
import json
import os
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any

STATE_DIR = "/var/lib/ltvm"
RECORD = STATE_DIR + "/deploy-record.json"
DEPLOYED_FILES = STATE_DIR + "/deployed-files"
# The temporary files of a copy in progress, one per line.
INCOMING = STATE_DIR + "/deploy-incoming"
# There from before a library changes until ldconfig has run.
LDCONFIG_DUE = STATE_DIR + "/ldconfig-due"
# There from a deploy's first change to what is installed until its last.
# A guest left between two builds must not load either: every way to mount
# Lustre goes through modprobe, and every Lustre module needs libcfs.
UNFINISHED = "/etc/modprobe.d/ltvm-deploy-unfinished.conf"
REFUSE = "".join(
    f"install {m} {{ echo 'the last ltvm deploy to this VM stopped part way: "
    f"deploy again ({UNFINISHED})' >&2; exit 1; }}\n"
    for m in ("libcfs", "ldiskfs")
)
# Held by the agent of a deploy from its plan to its end.
LOCK = STATE_DIR + "/deploy-lock"
SUFFIX = ".ltvm-new"
# What the host looks for first, past anything root's .bashrc prints.
READY = b"\0ltvm-copy-agent\0"
FORMAT = 1
CHUNK = 1 << 20
LOCK_WAIT = 60

inp = sys.stdin.buffer
out = os.fdopen(os.dup(1), "wb")
os.dup2(2, 1)


class Gone(Exception):
    """The host closed the connection."""


def read_exact(n: int) -> bytes:
    data = inp.read(n)
    if len(data) != n:
        raise Gone()
    return data


def receive() -> Any:
    return json.loads(
        read_exact(struct.unpack(">I", read_exact(4))[0]).decode()
    )


def send(msg: Any) -> None:
    data = json.dumps(msg).encode()
    out.write(struct.pack(">I", len(data)) + data)
    out.flush()


def ident(st: os.stat_result) -> list:
    return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def file_sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                return h.hexdigest()
            h.update(chunk)


def write_file(path: str, text: str) -> None:
    tmp = path + ".new"
    with open(tmp, "w") as f:
        f.write(text)
    os.rename(tmp, path)


def tree_digest(kver: str) -> str:
    """Every name, size and time under the kernel's module directory,
    which is all depmod's result can depend on."""
    h = hashlib.sha256()
    top = "/lib/modules/" + kver
    todo = [top]
    while todo:
        d = todo.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if e.name in ("build", "source") and d == top:
                continue
            if e.is_dir(follow_symlinks=False):
                todo.append(e.path)
            else:
                st = e.stat(follow_symlinks=False)
                h.update(repr((e.path, ident(st))).encode())
    return h.hexdigest()


class Deploy:
    def __init__(self) -> None:
        self.files: list = []
        self.need: list = []
        self.temps: list = []
        self.old: dict = {}
        self.sums: dict = {}
        self.idents: dict = {}
        self.unsure: list = []
        self.lock: Any = None
        self.depmod_why = ""

    def take_lock(self) -> None:
        """Wait for the agent of a deploy that was cut off to end: what it
        is part way through would undo some of this one."""
        os.makedirs(STATE_DIR, exist_ok=True)
        self.lock = open(LOCK, "w")  # noqa: SIM115
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() > end:
                    raise RuntimeError(
                        "an earlier deploy to this VM is still running there"
                    ) from None
            time.sleep(0.1)

    def load_record(self) -> Any:
        try:
            with open(RECORD) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return {}
        return rec if rec.get("format") == FORMAT else {}

    def plan(self, msg: Any) -> Any:
        """Which of the host's files this guest does not have."""
        self.take_lock()
        self.sums = {}
        for path in read_lines(INCOMING):
            if path.endswith(SUFFIX):
                remove(path)
        rec = self.load_record()
        self.old = rec.get("files", {})
        self.files = msg["files"]
        self.links = msg["links"]
        self.dirs = msg["dirs"]
        self.kver = msg.get("kver") or ""
        doubtful = []
        need = []
        for i, (path, mode, size, sha, _mtime, _sig) in enumerate(self.files):
            try:
                st = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                need.append(i)
                continue
            if stat.S_ISDIR(st.st_mode):
                raise RuntimeError(f"{path} is a directory in the VM")
            if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                need.append(i)
                continue
            had = self.old.get(path)
            if had and had[1] == ident(st):
                (
                    self.sums.__setitem__(path, sha)
                    if had[0] == sha
                    else need.append(i)
                )
                continue
            doubtful.append(i)
        self.unsure = [self.files[i][0] for i in doubtful]
        lock = threading.Lock()
        queue = list(doubtful)

        def check() -> None:
            while True:
                with lock:
                    if not queue:
                        return
                    i = queue.pop()
                path, sha = self.files[i][0], self.files[i][3]
                try:
                    same = file_sha(path) == sha
                except OSError:  # unreadable, so to be replaced
                    same = False
                with lock:
                    if same:
                        self.sums[path] = sha
                    else:
                        need.append(i)

        threads = [
            threading.Thread(target=check)
            for _ in range(min(len(queue), os.cpu_count() or 1))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.need = sorted(need)

        # Whether depmod's last result can still stand.
        sigs = {f[0]: f[5] for f in self.files if f[5]}
        if self.kver:
            if self.kver != os.uname().release:
                self.depmod_why = "modules of another kernel"
            elif not rec.get("modules"):
                self.depmod_why = "no record of the last depmod"
            elif rec["modules"] != tree_digest(self.kver):
                self.depmod_why = "module directory changed since"
            elif rec.get("sigs") != sigs:
                self.depmod_why = "a module's symbols or aliases changed"
            elif any(
                f[0].startswith("/lib/modules/") and not f[5]
                for f in (self.files[i] for i in self.need)
            ):
                self.depmod_why = "a module this cannot read changed"
        self.sigs = sigs
        gone = (
            sorted(set(read_lines(DEPLOYED_FILES)) - set(msg["installs"]))
            if msg["installs"]
            else []
        )
        return {
            "need": self.need,
            "hashed": len(doubtful),
            "gone": gone,
            "depmod": self.depmod_why,
        }

    def put(self) -> Any:
        """Receive the needed files beside where they go.  Nothing that is
        in use changes yet."""
        need = [self.files[i] for i in self.need]
        os.makedirs(STATE_DIR, exist_ok=True)
        if need:
            write_file(INCOMING, "".join(f[0] + SUFFIX + "\n" for f in need))
        for path, mode in self.dirs:
            if not os.path.isdir(path):
                os.makedirs(path)
                os.chmod(path, mode)
        for path, mode, size, sha, mtime, _sig in need:
            tmp = path + SUFFIX
            h = hashlib.sha256()
            left = size
            with open(tmp, "wb") as f:
                self.temps.append(tmp)
                while left:
                    chunk = inp.read(min(left, CHUNK))
                    if not chunk:
                        raise Gone()
                    h.update(chunk)
                    f.write(chunk)
                    left -= len(chunk)
                os.fchmod(f.fileno(), mode)
            if h.hexdigest() != sha:
                raise RuntimeError(f"{path} arrived damaged")
            os.utime(tmp, ns=(mtime, mtime))
        return {}

    def commit(self, installs: list) -> Any:
        """Put everything in place at once."""
        os.makedirs(STATE_DIR, exist_ok=True)
        if installs:
            # So that a deploy that fails from here on leaves nothing
            # behind that no record names.
            both = set(read_lines(DEPLOYED_FILES)) | set(installs)
            write_file(DEPLOYED_FILES, "".join(p + "\n" for p in sorted(both)))
        links = [(p, t) for p, t in self.links if not links_to(p, t)]
        changing = [self.files[i][0] for i in self.need] + [p for p, _ in links]
        # Put there by something else, which may not have run ldconfig.
        changing += self.unsure
        if any(".so" in p or "/ld.so.conf" in p for p in changing):
            write_file(LDCONFIG_DUE, "")
        # Last, so that a full disk before this leaves the old build usable.
        if self.kver:
            write_file(UNFINISHED, REFUSE)
        for i in self.need:
            path, _mode, _size, sha = self.files[i][:4]
            os.rename(path + SUFFIX, path)
            self.sums[path] = sha
        self.temps = []
        remove(INCOMING)
        for path, mode, _size, _sha, _mtime, _sig in self.files:
            st = os.lstat(path)
            owned = not st.st_uid and not st.st_gid
            if not owned:
                os.chown(path, 0, 0)  # clears setuid
            if not owned or stat.S_IMODE(st.st_mode) != mode:
                os.chmod(path, mode)
            # Now, before the deploy's later steps edit any (cfg/local.sh).
            self.idents[path] = ident(os.lstat(path))
        for path, target in links:
            tmp = path + SUFFIX
            remove(tmp)
            os.symlink(target, tmp)
            os.rename(tmp, path)
        return {}

    def finish(self, msg: Any) -> Any:
        """depmod and ldconfig where needed, and what modprobe resolves."""
        reply: dict = {"wrong": []}
        why = self.depmod_why or msg["removed_modules"]
        if self.kver and why:
            run_checked(["depmod", "-a", self.kver])
        reply["depmod"] = why
        if msg["ldconfig"] or os.path.exists(LDCONFIG_DUE):
            run_checked(["ldconfig"])
            remove(LDCONFIG_DUE)
        if self.kver:
            top = f"/lib/modules/{self.kver}/"
            where = {}
            for line in read_lines(top + "modules.dep"):
                p = line.partition(":")[0]
                where[mod_name(p)] = p
            for path in self.sigs:
                got = where.get(mod_name(path))
                if got is None or not same_file(top + got, path):
                    reply["wrong"].append([os.path.basename(path), got or ""])
        return reply

    def done(self, installs: list) -> Any:
        """The last step: the record, then the mark that it is whole."""
        files = {
            path: [sha, self.idents[path]] for path, sha in self.sums.items()
        }
        # A userspace deploy leaves the modules and their record alone.
        old = self.load_record()
        rec = {"format": FORMAT, "files": files}
        if self.kver:
            rec["sigs"] = self.sigs
            rec["modules"] = tree_digest(self.kver)
        else:
            rec["sigs"] = old.get("sigs")
            rec["modules"] = old.get("modules")
            for path, was in old.get("files", {}).items():
                if "/lib/modules/" in path:
                    files.setdefault(path, was)
        write_file(RECORD, json.dumps(rec))
        if installs:
            write_file(DEPLOYED_FILES, "".join(p + "\n" for p in installs))
        if self.kver:  # only a full deploy repairs the modules
            remove(UNFINISHED)
        return {}

    def abandon(self) -> None:
        for tmp in self.temps:
            remove(tmp)
        remove(INCOMING)


def remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def links_to(path: str, target: str) -> bool:
    try:
        return os.readlink(path) == target
    except OSError:
        return False


def read_lines(path: str) -> list:
    try:
        with open(path) as f:
            return f.read().splitlines()
    except OSError:
        return []


def mod_name(path: str) -> str:
    return os.path.basename(path).split(".ko")[0].replace("-", "_")


def same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def run_checked(argv: list) -> None:
    p = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    text = p.communicate()[0].decode(errors="replace").strip()
    if p.returncode:
        raise RuntimeError(
            f"{' '.join(argv)} failed (rc={p.returncode}): {text}"
        )


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass  # gone already


def run_script(msg: Any) -> Any:
    text = msg.get("stdin")
    p = subprocess.Popen(
        ["bash", "-c", msg["script"]],
        stdin=subprocess.DEVNULL if text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    wake, woken = os.pipe()

    def watch() -> None:
        # The host sends nothing until it has the reply, so this is the
        # connection closing.  Left alone, the script would run on under
        # the next deploy.
        if 0 in select.select([0, wake], [], [])[0]:
            kill_group(p.pid)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        o, e = p.communicate(
            None if text is None else text.encode(), timeout=msg["timeout"]
        )
    except subprocess.TimeoutExpired:
        kill_group(p.pid)
        try:
            p.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            pass  # stuck in the kernel, as an umount can be
        return {"timeout": True}
    finally:
        os.close(woken)
        watcher.join()
        os.close(wake)
    return {
        "rc": p.returncode,
        "out": o.decode(errors="replace"),
        "err": e.decode(errors="replace"),
    }


def main() -> None:
    d = Deploy()
    out.write(READY)
    out.flush()
    try:
        while True:
            msg = receive()
            op = msg["op"]
            try:
                if op == "run":
                    reply = run_script(msg)
                elif op == "plan":
                    reply = d.plan(msg)
                elif op == "put":
                    reply = d.put()
                elif op == "commit":
                    reply = d.commit(msg["installs"])
                elif op == "finish":
                    reply = d.finish(msg)
                elif op == "done":
                    reply = d.done(msg["installs"])
                    d = Deploy()
                else:
                    raise RuntimeError(f"unknown request {op!r}")
            except (RuntimeError, OSError) as e:
                d.abandon()
                send({"error": str(e)})
                if op == "put":
                    # What is left of the stream is not a message.
                    return
                continue
            send(reply)
    except (Gone, BrokenPipeError):
        d.abandon()


if __name__ == "__main__":
    main()
