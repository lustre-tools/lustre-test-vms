"""The exact inputs of one suite run, kept beside its results.

A rerun, a bisect step or a crash analysis can only trust a run's
result when it knows what the run used, and the queue destroys the VM
right after.  So once a run ends, before its machine goes, ltvm writes
inputs.json into the collected results: the subtests that actually ran,
in order and with repeats; the Lustre and kernel build and the GNU build
ID of every Lustre module on each node, and whether that Lustre is the
one the node's image was built with or a deploy installed it (lustre_from,
per node and for the run); hashes of the test scripts; the
topology and devices from cfg/local.sh; the backend; the environment the
run was given; and how the known random choices fell.

Some tests choose an input themselves.  conf-sanity 32a..32d rotate
through the upgrade images (t32_check, LU-20869), so 32d alone upgrades
from another image than 32d after 32a..32c; the record names the image
each test used, which T32IMAGE= pins on a rerun.  A source of randomness
the record cannot resolve is listed with state "unknown" rather than
left out.

Collecting a field never fails the run: what cannot be read is recorded
under "errors".  It costs one ssh per node, at the end of the run.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import random_order

RECORD = "inputs.json"
SCHEMA = 1
PROBE_TIMEOUT = 30

# Settings worth keeping from the guest's cfg/local.sh, besides the
# per-target hosts and devices (DEVICE_VARS).
ENV_ALLOWLIST = (
    "FSTYPE",
    "mds1_FSTYPE",
    "ost1_FSTYPE",
    "MDSCOUNT",
    "OSTCOUNT",
    "MDSSIZE",
    "OSTSIZE",
    "MGSSIZE",
    "SLOW",
    "ONLY_REPEAT",
    "T32IMAGE",
    "T32INDEX",
    "TIMEOUT",
    "RECOVERY_TIMEOUT",
    "ENABLE_QUOTA",
    "SHARED_KEY",
    "SK_FLAVOR",
    "NETTYPE",
    "CLIENTS",
    "RCLIENTS",
    "mgs_HOST",
    "mds_HOST",
    "ost_HOST",
    "MGSDEV",
    "PTLDEBUG",
    "SUBSYSTEM",
    "DEBUG_SIZE",
    "CLEANUP_DM_DEV",
    "LOAD_MODULES_REMOTE",
    "FAIL_ON_ERROR",
)
DEVICE_VARS = (
    r"^(mds|ost|mgs)[0-9]*_HOST$|^(MDS|OST)DEV[0-9]+$|^(MDS|OST)_MOUNT_OPTS$"
)

# Sources of randomness the record cannot resolve, kept so a reader
# knows they were not pinned.
UNKNOWN_RANDOM = {
    "RANDOM": (
        "bash $RANDOM is unseeded: test-framework draws directory stripe "
        "counts and hash types from it, and tests their file sizes and "
        "offsets"
    ),
}

# What runs in each guest: python3 reading /sys, /proc and the module
# files.  Output is one JSON object.  argv: libdir, detail (0 or 1).
GUEST_PROBE = r"""
import gzip, hashlib, json, lzma, os, re, subprocess, sys
libdir, detail = sys.argv[1], sys.argv[2] == "1"
out = {"errors": {}}
def note_id(raw):
    pos = 0
    while pos + 12 <= len(raw):
        n, d, t = (int.from_bytes(raw[pos + i:pos + i + 4], "little")
                   for i in (0, 4, 8))
        name = pos + 12
        desc = name + (n + 3) // 4 * 4
        if t == 3 and raw[name:name + n] == b"GNU\0":
            return raw[desc:desc + d].hex()
        pos = desc + (d + 3) // 4 * 4
    return ""
BUILD_ID = re.compile(rb"\x04\x00\x00\x00\x14\x00\x00\x00\x03\x00\x00\x00"
                      rb"GNU\x00(.{20})", re.S)
def file_id(path):
    if path.endswith(".zst"):
        return "unknown (zstd)"
    with open(path, "rb") as f:
        try:
            if path.endswith(".xz"):
                data = lzma.open(f).read()
            elif path.endswith(".gz"):
                data = gzip.open(f).read()
            else:
                # The note is section 1, at offset 0x40, in a module.
                data = f.read(65536)
                if not BUILD_ID.search(data):
                    data += f.read()
            m = BUILD_ID.search(data)
            return m.group(1).hex() if m else ""
        finally:
            # Nothing reads a loaded module's file again.
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
try:
    out["kernel"] = os.uname().release
except Exception as e:
    out["errors"]["kernel"] = str(e)
try:
    v = open("/sys/fs/lustre/version").read().strip()
    out["lustre_version"] = v.split()[-1]
except OSError:
    try:
        out["lustre_version"] = subprocess.run(
            ["modinfo", "-F", "version", "lustre"], capture_output=True,
            text=True, timeout=10).stdout.strip()
    except Exception as e:
        out["errors"]["lustre_version"] = str(e)
out["deployed"] = os.path.exists(sys.argv[5])
try:
    mods = {}
    top = "/lib/modules/" + os.uname().release
    for d, _, files in os.walk(top):
        if not re.search(r"/(lustre|ldiskfs|zfs|spl)(/|$)", d):
            continue
        for f in files:
            m = re.match(r"(.+)\.ko(\.xz|\.gz|\.zst)?$", f)
            if not m:
                continue
            name = m.group(1).replace("-", "_")
            path = os.path.join(d, f)
            row = {"path": path[len(top) + 1:]}
            try:
                row["installed"] = file_id(path)
            except Exception as e:
                row["installed"] = "unknown (%s)" % e
            try:
                raw = open("/sys/module/%s/notes/.note.gnu.build-id" % name,
                           "rb").read()
                row["loaded"] = note_id(raw)
                row["match"] = row["loaded"] == row["installed"]
            except OSError:
                pass
            mods[name] = row
    out["modules"] = mods
except Exception as e:
    out["errors"]["modules"] = str(e)
tests = os.path.join(libdir, "tests")
try:
    files = {}
    for d, _, names in os.walk(tests):
        for f in names:
            if f.endswith((".sh", ".ltsh", ".py")) or f == "auster":
                p = os.path.join(d, f)
                files[p[len(tests) + 1:]] = hashlib.sha256(
                    open(p, "rb").read()).hexdigest()
    tree = hashlib.sha256()
    for k in sorted(files):
        tree.update(("%s %s\n" % (files[k], k)).encode())
    out["scripts"] = {"tree_sha256": tree.hexdigest(), "count": len(files)}
    if detail:
        out["scripts"]["files"] = files
except Exception as e:
    out["errors"]["scripts"] = str(e)
try:
    out["mounts"] = [l.split()[:3] for l in open("/proc/mounts")
                     if l.split()[2:3] == ["lustre"]]
except Exception as e:
    out["errors"]["mounts"] = str(e)
if detail:
    try:
        r = subprocess.run(
            ["bash", "-c", "cd %s && export LUSTRE=%s && . cfg/local.sh "
             ">/dev/null 2>&1; set -o posix; set" % (tests, libdir)],
            capture_output=True, text=True, timeout=20)
        allow = set(sys.argv[3].split())
        dev = re.compile(sys.argv[4])
        cfg = {}
        for line in r.stdout.splitlines():
            k, eq, v = line.partition("=")
            if eq and (k in allow or dev.match(k)):
                cfg[k] = v.strip("'")
        out["config"] = cfg
    except Exception as e:
        out["errors"]["config"] = str(e)
print(json.dumps(out))
"""


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


_HEADER = re.compile(r"^== (\S+) test (\S+?):")
_UPGRADE = re.compile(r"^Upgrading from (\S+), created with:")
_T32PATH = re.compile(r"^== \S+ testing (/\S+\.tar\.\w+) upgrade")
_T32INDEX = re.compile(r"T32INDEX=(\d+): image (\d+)/(\d+)")
_SEED = re.compile(r"\bseed\b\D{0,12}(\d+)", re.I)
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


def read_out(text: str, libdir: str | None = None) -> dict[str, Any]:
    """The subtests the run's output shows starting, in order and with
    repeats, the seeds it reports, and conf-sanity 32's upgrade images."""
    tests: list[list[str]] = []
    seeds: list[dict[str, str]] = []
    t32: dict[str, dict[str, Any]] = {}
    cur: list[str] | None = None
    for line in text.splitlines():
        m = _HEADER.match(line)
        if m:
            cur = [m.group(1), m.group(2)]
            tests.append(cur)
            continue
        where = " ".join(cur) if cur else ""
        m = _UPGRADE.match(line)
        if m and cur:
            row = t32.setdefault(where, {"images": []})
            row["images"].append(m.group(1))
            continue
        m = _T32PATH.match(line)
        if m and cur:
            row = t32.setdefault(where, {"images": []})
            row.setdefault("paths", []).append(m.group(1))
            continue
        m = _T32INDEX.search(line)
        if m and cur:
            row = t32.setdefault(where, {"images": []})
            row["index"] = int(m.group(1))
            row["of"] = int(m.group(3))
            continue
        if _SEED.search(line) and len(seeds) < 50:
            seeds.append({"test": where, "line": line.strip()[:200]})
    for row in t32.values():
        if len(row.get("paths") or []) == 1:
            row["pin"] = f"T32IMAGE={row['paths'][0]}"
        elif libdir and len(row["images"]) == 1:
            row["pin"] = f"T32IMAGE={libdir}/tests/{row['images'][0]}"
    return {"tests": tests, "seeds": seeds, "t32": t32}


def read_command(run_sh: str) -> dict[str, Any]:
    """The auster command line run.sh ran, and the environment it was
    given on it."""
    line = next(
        (x for x in run_sh.splitlines() if re.search(r"auster -k\b", x)),
        "",
    )
    line = re.sub(
        r'^exec (?:python3|"\$timewarp_python") \S+/guest\.py '
        r"(?:--budget \d+ )?\S+/run\.sh env ",
        "",
        line,
    )
    env: dict[str, str] = {}
    try:
        words = shlex.split(line)
    except ValueError:
        words = []
    while words and _ASSIGN.match(words[0]):
        m = _ASSIGN.match(words.pop(0))
        assert m
        env[m.group(1)] = m.group(2)
    suite = None
    if "-d" in words:
        rest = words[words.index("-d") + 2 :]
        suite = rest[0] if rest else None
    return {"command": line, "env": env, "suite": suite}


def _t32_test(suite: str, test: str) -> bool:
    """The conf-sanity 32 subtests that pass $SLOW to t32_check, which
    then picks one image in rotation (the others upgrade from them all)."""
    return suite == "conf-sanity" and re.fullmatch(r"32[a-d]", test) is not None


def random_inputs(
    tests: list[list[str]],
    t32: dict[str, dict[str, Any]],
    env: dict[str, str],
    config: dict[str, str],
) -> dict[str, Any]:
    """How each known random input fell, and the unknown ones."""
    out: dict[str, Any] = {}
    ran = [f"{s} {t}" for s, t in tests if _t32_test(s, t)]
    pinned = env.get("T32IMAGE") or config.get("T32IMAGE")
    if pinned:
        out["T32IMAGE"] = {"state": "pinned", "value": pinned, "tests": t32}
    elif ran:
        tests_seen = {k: dict(t32.get(k) or {"images": []}) for k in ran}
        for row in tests_seen.values():
            row["state"] = "resolved" if row["images"] else "unknown"
        states = {row["state"] for row in tests_seen.values()}
        out["T32IMAGE"] = {
            "state": states.pop() if len(states) == 1 else "partial",
            "tests": tests_seen,
        }
    else:
        out["T32IMAGE"] = {"state": "not used"}
    for name, why in UNKNOWN_RANDOM.items():
        out[name] = {"state": "unknown", "why": why}
    return out


def subtest_order(dest: Path, env: dict[str, str]) -> dict[str, Any]:
    """File order, or the --random-order seed and whether the suite took
    it: the hook writes random_order.ORDER_FILE, every subtest the
    script names in the order it called them (ONLY then filters)."""
    seed = random_order.seed_of(env)
    if seed is None:
        return {"state": "file order"}
    try:
        n: int | None = len(
            (dest / random_order.ORDER_FILE).read_text().split()
        )
    except OSError:
        n = None
    return {
        "state": "seeded" if n is not None else "seeded, not applied",
        "seed": seed,
        "ordered": n,
    }


def _vm_fields(name: str) -> dict[str, Any]:
    from .vm_state import VMInfo

    vm = VMInfo.load(name)
    return {
        "os": vm.os_id,
        "arch": vm.arch,
        "variant": vm.variant,
        "vcpus": vm.vcpus,
        "mem_mb": vm.mem,
        "mdt_disks": vm.mdt_disks,
        "ost_disks": vm.ost_disks,
        "disk_size": vm.disk_size,
        "disk_cache": vm.data_cache_mode,
        "root_cache": vm.cache_mode,
        "kver": vm.kver,
        "image_id": vm.image_id,
        "kernel_id": vm.kernel_id,
        "build_path": vm.build_path,
        "last_deploy": vm.last_deploy,
    }


def topology(target: Any) -> dict[str, Any]:
    """Each node of the target as ltvm made it, with its cluster roles."""
    roles: dict[str, list[str]] = {}
    cluster: dict[str, Any] = {}
    if target.kind == "cluster":
        from .vm_state import ClusterInfo

        c = ClusterInfo.load(target.name)
        roles = {n.name: list(n.roles) for n in c.get_nodes()}
        cluster = {
            "fstype": c.fstype,
            "ost_count": c.ost_count,
            "mdt_placement": c.mdt_placement,
            "ip_family": c.ip_family,
        }
    nodes: dict[str, Any] = {}
    for n in target.nodes:
        try:
            nodes[n] = {**_vm_fields(n), "roles": roles.get(n, [])}
        except Exception as e:  # noqa: BLE001 - recorded, never fatal
            nodes[n] = {"error": str(e)}
    return {
        "kind": target.kind,
        "exec_node": target.exec_node,
        "nodes": nodes,
        **({"cluster": cluster} if cluster else {}),
    }


def staging_ids(build_path: str, kver: str) -> dict[str, str]:
    """GNU build IDs of the modules staged for *kver* in the tree a VM
    was deployed from: <tree>/.ltvm-staging/.../lib/modules/<kver>, or
    a bundled snapshot's own lib/modules/<kver>."""
    from .lustre_build import elf_build_id

    if not build_path or not kver:
        return {}
    root = Path(build_path)
    dirs = [root / "lib" / "modules" / kver]
    for pattern in ("*/*/*", "*/*/*/*"):
        dirs += (root / ".ltvm-staging").glob(f"{pattern}/lib/modules/{kver}")
    ids: dict[str, str] = {}
    for d in dirs:
        for ko in d.rglob("*.ko") if d.is_dir() else []:
            bid = elf_build_id(ko)
            if bid:
                ids[ko.stem.replace("-", "_")] = bid
    return ids


@functools.lru_cache(maxsize=8)
def tree_head(path: str) -> dict[str, Any] | None:
    """HEAD of the git tree *path* now, and whether tracked files
    differ from it, or None when it is not a git checkout."""
    try:
        head = subprocess.run(
            ["git", "-C", path, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if head.returncode != 0:
            return None
        dirty = subprocess.run(
            ["git", "-C", path, "status", "--porcelain", "-uno"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {
        "head": head.stdout.strip(),
        "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None,
    }


def compare_staging(
    probe: dict[str, Any], node_topo: dict[str, Any]
) -> dict[str, Any] | None:
    staged = staging_ids(
        node_topo.get("build_path") or "", probe.get("kernel") or ""
    )
    if not staged:
        return None
    mods = probe.get("modules") or {}
    same = [
        m
        for m, row in mods.items()
        if staged.get(m)
        and staged[m] == (row.get("loaded") or row.get("installed"))
    ]
    differ = sorted(
        m
        for m, row in mods.items()
        if staged.get(m)
        and staged[m] != (row.get("loaded") or row.get("installed"))
    )
    return {
        "build_path": node_topo.get("build_path"),
        "same": len(same),
        "differ": differ,
        "tree": tree_head(node_topo.get("build_path") or ""),
    }


def _probe(node: str, libdir: str, detail: bool) -> dict[str, Any]:
    from .deploy import DEPLOYED_FILES
    from .suite_run import _ssh

    argv = [
        libdir,
        "1" if detail else "0",
        " ".join(ENV_ALLOWLIST),
        DEVICE_VARS,
        DEPLOYED_FILES,
    ]
    r = _ssh(
        node,
        "python3 - " + shlex.join(argv),
        stdin=GUEST_PROBE,
        timeout=PROBE_TIMEOUT,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"probe rc={r.returncode}: {(r.stderr or '').strip()[-300:]}"
        )
    data = json.loads(r.stdout.strip().splitlines()[-1])
    if not isinstance(data, dict):
        raise RuntimeError("probe printed no JSON object")
    return data


def _lustre_commit(version: str) -> str | None:
    m = re.search(r"[_-]g([0-9a-f]{7,40})\b", version or "")
    return m.group(1) if m else None


def build(
    target: Any,
    run_id: str,
    dest: Path,
    *,
    libdir: str | None = None,
    probe_nodes: bool = True,
) -> dict[str, Any]:
    """The record for the run collected in *dest*."""
    from . import __version__

    errors: dict[str, str] = {}
    rec: dict[str, Any] = {
        "schema": SCHEMA,
        "written": int(time.time()),
        "run_id": run_id,
        "target": target.name,
        "ltvm": __version__,
    }

    try:
        run_sh = (dest / "run.sh").read_text(errors="replace")
        cmd = read_command(run_sh)
        rec["command"] = cmd["command"]
        rec["env"] = cmd["env"]
        rec["run_sh_sha256"] = _sha256(dest / "run.sh")
        m = re.search(r"^cd (\S+)/tests ", run_sh, re.M)
        libdir = libdir or (m.group(1) if m else None)
        rec["suite"] = cmd["suite"]
        rec["short_timeouts"] = "# ltvm short timeouts" in run_sh
        rec["real_nids"] = "# ltvm real nids" in run_sh
    except OSError as e:
        errors["command"] = str(e)
        rec["env"] = {}
    for name in ("fstype", "reused"):
        try:
            rec["backend" if name == "fstype" else name] = (
                dest / name
            ).read_text().strip() or None
        except OSError:
            if name == "fstype":
                errors["backend"] = "no fstype file"

    try:
        rec["topology"] = topology(target)
    except Exception as e:  # noqa: BLE001
        errors["topology"] = str(e)
        rec["topology"] = {}

    out: dict[str, Any] = {"tests": [], "seeds": [], "t32": {}}
    try:
        out = read_out((dest / "out").read_text(errors="replace"), libdir)
    except OSError as e:
        errors["tests"] = str(e)
    rec["tests"] = out["tests"]
    rec["seeds"] = out["seeds"]

    nodes: dict[str, Any] = {}
    config: dict[str, str] = {}
    if not probe_nodes:
        errors["nodes"] = "not probed: the machine did not answer"
    elif not libdir:
        errors["nodes"] = "not probed: no Lustre libdir in run.sh"
    else:
        with ThreadPoolExecutor(max_workers=max(1, len(target.nodes))) as ex:
            futs = {
                n: ex.submit(_probe, n, libdir, n == target.exec_node)
                for n in target.nodes
            }
            for n, fut in futs.items():
                try:
                    nodes[n] = fut.result()
                except Exception as e:  # noqa: BLE001
                    nodes[n] = {"errors": {"probe": str(e)}}
        for n, p in nodes.items():
            if "deployed" in p:
                p["lustre_from"] = "deploy" if p.pop("deployed") else "image"
            v = p.get("lustre_version") or ""
            p["lustre_commit"] = _lustre_commit(v)
            topo = (rec["topology"].get("nodes") or {}).get(n) or {}
            try:
                st = compare_staging(p, topo)
            except Exception as e:  # noqa: BLE001
                p.setdefault("errors", {})["staging"] = str(e)
                st = None
            if st:
                p["staging"] = st
            if p["lustre_commit"]:
                p["lustre_commit_from"] = "lustre_version"
            elif st and st["tree"] and st["same"] and not st["differ"]:
                # The modules are the ones staged in that tree, so its
                # HEAD built them unless it moved since the build.
                p["lustre_commit"] = st["tree"]["head"]
                p["lustre_commit_from"] = "build tree HEAD at record time"
        config = nodes.get(target.exec_node, {}).pop("config", {}) or {}
    froms = {p.get("lustre_from") for p in nodes.values()}
    if froms and None not in froms:
        rec["lustre_from"] = froms.pop() if len(froms) == 1 else "mixed"
    rec["config"] = config
    rec["nodes"] = nodes
    rec["random_inputs"] = random_inputs(
        out["tests"], out["t32"], rec.get("env") or {}, config
    )
    rec["random_inputs"]["subtest_order"] = subtest_order(
        dest, rec.get("env") or {}
    )
    rec["errors"] = errors
    return rec


def write(
    target: Any,
    run_id: str,
    dest: Path,
    *,
    libdir: str | None = None,
    probe_nodes: bool = True,
) -> dict[str, Any] | None:
    """Build the record and write it to dest/inputs.json; None, with a
    reason in the file where it could be written, when that failed.
    Never raises."""
    try:
        rec = build(
            target, run_id, dest, libdir=libdir, probe_nodes=probe_nodes
        )
    except Exception as e:  # noqa: BLE001 - a record must not fail a run
        rec = {"schema": SCHEMA, "run_id": run_id, "errors": {"record": str(e)}}
    try:
        dest.mkdir(parents=True, exist_ok=True)
        tmp = dest / f".{RECORD}.tmp"
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
        tmp.replace(dest / RECORD)
    except OSError:
        return None
    return rec


def describe_lustre(rec: dict[str, Any]) -> str | None:
    """One line saying which Lustre the run used and where it came
    from, or None when the record does not say."""
    nodes = rec.get("nodes") or {}
    where = {"image": "the image's", "deploy": "deployed from a tree"}
    rows = {
        n: (p.get("lustre_version") or "?", p.get("lustre_from"))
        for n, p in nodes.items()
        if p.get("lustre_from")
    }
    if not rows or len(rows) < len(nodes):
        return None
    if len(set(rows.values())) == 1:
        version, src = next(iter(rows.values()))
        every = " on every node" if len(rows) > 1 else ""
        return f"Lustre {version}, {where[src]}{every}"
    return "Lustre " + "; ".join(
        f"{n} {v}, {where[src]}" for n, (v, src) in sorted(rows.items())
    )


def note(dest: Path, key: str, value: Any) -> None:
    """Add *key* to the record in *dest*, if there is one.  Never
    raises."""
    rec = load(dest)
    if rec is None:
        return
    rec[key] = value
    try:
        tmp = dest / f".{RECORD}.tmp"
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
        tmp.replace(dest / RECORD)
    except OSError:
        pass


def load(dest: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((dest / RECORD).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _inputs(rec: dict[str, Any]) -> dict[str, Any]:
    """The parts of a record two runs of the same work should share,
    flattened to dotted keys."""
    flat: dict[str, Any] = {
        "ltvm": rec.get("ltvm"),
        "backend": rec.get("backend"),
        "short_timeouts": rec.get("short_timeouts"),
        "real_nids": bool(rec.get("real_nids")),
        # How the queue brought the machine to the run's start: a
        # format, a kept mount, or a memory snapshot (--snapshots).
        "start": (rec.get("start") or {}).get("from"),
    }
    for k, v in (rec.get("env") or {}).items():
        # Paths in the run's own directory, different in every run.
        if k in (random_order.ENV_HOOK, random_order.ENV_LOG):
            continue
        flat[f"env.{k}"] = v
    for k, v in (rec.get("config") or {}).items():
        flat[f"config.{k}"] = v
    for n, p in (rec.get("nodes") or {}).items():
        flat[f"{n}.kernel"] = p.get("kernel")
        flat[f"{n}.lustre_version"] = p.get("lustre_version")
        flat[f"{n}.lustre_from"] = p.get("lustre_from")
        flat[f"{n}.scripts"] = (p.get("scripts") or {}).get("tree_sha256")
        for m, row in (p.get("modules") or {}).items():
            flat[f"{n}.module.{m}"] = row.get("loaded") or row.get("installed")
    t32 = (rec.get("random_inputs") or {}).get("T32IMAGE") or {}
    for test, row in (t32.get("tests") or {}).items():
        flat[f"T32IMAGE.{test}"] = " ".join(row.get("images") or []) or None
    return flat


def diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """What differs between two records' inputs, one line each.  A key
    only one side has counts only for the T32 images and modules of a
    test or node both ran, so a retry of fewer subtests is not a
    difference by itself."""
    a, b = _inputs(old), _inputs(new)
    lines: list[str] = []
    modules: list[str] = []
    for k in sorted(set(a) | set(b)):
        if k.startswith("T32IMAGE.") and (k not in a or k not in b):
            continue
        va, vb = a.get(k), b.get(k)
        if va == vb or va is None and vb is None:
            continue
        if ".module." in k:
            modules.append(k)
            continue
        lines.append(f"{k}: {va} -> {vb}")
    if modules:
        lines.append(
            f"module build ids differ: {len(modules)} "
            f"({', '.join(m.split('.module.')[-1] for m in modules[:6])}"
            f"{', ...' if len(modules) > 6 else ''})"
        )
    return lines
