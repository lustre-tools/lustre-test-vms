"""Another e2fsprogs build on a VM, for ``--e2fsprogs``.

Autotest's e2fsprogs-reviews sessions run conf-sanity, sanity and mmp
with a fixed Lustre and the e2fsprogs packages of one Jenkins build on
every node.  This installs such a build over the image's own, as part
of a deploy and before anything is formatted.  A build is

* a directory of RPMs;
* a Whamcloud release, ``1.47.4-wc2`` (or ``v1.47.4-wc2``,
  ``1.47.4.wc2``), from downloads.whamcloud.com;
* a Jenkins build, ``e2fsprogs-reviews/1612`` or ``e2fsprogs/77``;
* the URL of a page that links the RPMs.

The node says which distro, architecture and packages it needs.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .vm_state import VMInfo

RELEASES = "https://downloads.whamcloud.com/public/e2fsprogs"
JENKINS = "https://build.whamcloud.com/job"
GUEST_DIR = "var/lib/ltvm/e2fsprogs"
# Families whose Whamcloud e2fsprogs is packaged.
OS_FAMILIES = ("rhel", "suse")

_RELEASE = re.compile(r"^v?(\d+(?:\.\d+)+)[-.](wc\d+)$")
_JENKINS = re.compile(r"^(e2fsprogs[\w.-]*)/(\d+)$")
_RPM = re.compile(r"^(?P<name>.+)-[^-]+-[^-]+\.(?P<arch>[^.]+)\.rpm$")

# The packages e2fsprogs is on each family, and those an image may have
# that pin the same version.
_ALWAYS = {
    "rhel": ("e2fsprogs", "e2fsprogs-libs", "libcom_err", "libss"),
    "suse": ("e2fsprogs", "libext2fs2", "libcom_err2"),
}
_IF_PRESENT = (
    "e2fsprogs-devel",
    "e2fsprogs-static",
    "libcom_err-devel",
    "libss-devel",
    "libext2fs-devel",
)


class E2fsprogsError(RuntimeError):
    """The build was not found or did not install."""


@dataclass(frozen=True)
class Node:
    """What decides a node's packages."""

    family: str  # rhel or suse
    distro: str  # el9, sles15sp7: Whamcloud's name for it
    arch: str
    present: frozenset[str]  # of _IF_PRESENT

    @property
    def wanted(self) -> list[str]:
        return [
            *_ALWAYS[self.family],
            *(p for p in _IF_PRESENT if p in self.present),
        ]


def check(source: str) -> str:
    """*source* as the deploys take it (a directory made absolute), or
    E2fsprogsError when it is none of the forms."""
    if source.startswith(("http://", "https://")):
        return source
    if _RELEASE.match(source):
        return source
    path = Path(source).expanduser()
    if path.is_dir():
        if not any(path.glob("*.rpm")):
            raise E2fsprogsError(f"--e2fsprogs: no RPMs in {path}")
        return str(path.resolve())
    if _JENKINS.match(source):
        return source
    raise E2fsprogsError(
        f"--e2fsprogs: {source!r} is not a directory of RPMs, a release "
        f"(1.47.4-wc2), a Jenkins build (e2fsprogs-reviews/1612) or a URL"
    )


PROBE = (
    ". /etc/os-release; "
    'case "$ID" in '
    'sles|opensuse*) v=${VERSION_ID%%.*}; m=${VERSION_ID#"$v"}; '
    'echo "suse sles$v${m:+sp${m#.}}";; '
    '*) echo "rhel el$(rpm --eval %rhel)";; esac; '
    "uname -m; rpm -qa --qf '%{NAME}\\n' " + " ".join(_IF_PRESENT)
)


def parse_probe(text: str) -> Node:
    lines = text.split("\n")
    try:
        family, distro = lines[0].split()
        arch = lines[1].strip()
    except (ValueError, IndexError):
        raise E2fsprogsError(
            f"cannot tell the node's distro from {text!r}"
        ) from None
    if distro.startswith("sles16"):
        distro = "sles16"
    return Node(family, distro, arch, frozenset(ln for ln in lines[2:] if ln))


def _open(url: str) -> bytes:
    """GET, again after a server error: Jenkins answers 500 at times."""
    for delay in (2, 5, None):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return bytes(r.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or delay is None:
                raise E2fsprogsError(f"{url}: HTTP {e.code}") from None
        except OSError as e:
            if delay is None:
                raise E2fsprogsError(f"{url}: {e}") from None
        time.sleep(delay)
    raise AssertionError


def _rpm_urls(source: str, node: Node) -> list[str]:
    if m := _JENKINS.match(source):
        run = f"{JENKINS}/{m[1]}/arch={node.arch},distro={node.distro}/{m[2]}"
        data = json.loads(
            _open(f"{run}/api/json?tree=artifacts%5BrelativePath%5D")
        )
        return [
            f"{run}/artifact/{a['relativePath']}"
            for a in data.get("artifacts") or []
            if a["relativePath"].endswith(".rpm")
        ]
    url = source
    if m := _RELEASE.match(source):
        url = f"{RELEASES}/{m[1]}.{m[2]}/{node.distro}/RPMS/{node.arch}/"
    page = _open(url).decode(errors="replace")
    return [
        urllib.parse.urljoin(url, h)
        for h in re.findall(r'href="([^"]+\.rpm)"', page)
    ]


def pick(names: list[str], node: Node) -> dict[str, str]:
    """{package: its RPM among *names*} for all *node* wants."""
    have: dict[str, list[str]] = {}
    for n in names:
        m = _RPM.match(urllib.parse.unquote(n.rsplit("/", 1)[-1]))
        if m and m["arch"] == node.arch:
            have.setdefault(m["name"], []).append(n)
    out = {}
    for p in node.wanted:
        found = have.get(p, [])
        if not found:
            raise E2fsprogsError(
                f"no {p} RPM for {node.distro} {node.arch} in this build"
            )
        if len(found) > 1:
            raise E2fsprogsError(f"more than one {p} RPM in this build")
        out[p] = found[0]
    return out


_fetch_lock = threading.Lock()


@contextlib.contextmanager
def _tree(source: str, node: Node) -> Iterator[Path]:
    """A tree to stream into the node's /, holding its RPMs."""
    with tempfile.TemporaryDirectory(prefix="ltvm-e2fs-") as tmp:
        root = Path(tmp)
        dest = root / GUEST_DIR
        dest.mkdir(parents=True)
        # The stream carries the modes into the guest.
        for d in (root, *root.rglob("*")):
            d.chmod(0o755)
        if Path(source).is_dir():
            rpms = [str(p) for p in Path(source).glob("*.rpm")]
            for f in pick(rpms, node).values():
                shutil.copy(f, dest)
        else:
            # One node of a cluster at a time asks the server.
            with _fetch_lock:
                for url in pick(_rpm_urls(source, node), node).values():
                    name = urllib.parse.unquote(url.rsplit("/", 1)[-1])
                    (dest / name).write_bytes(_open(url))
        yield root


# Two builds can have one version, so what is installed is compared with
# the packages by header digest.
INSTALL = (
    f"cd /{GUEST_DIR} && rpm -U --force ./*.rpm && ldconfig && "
    "q='%{NAME} %{SHA256HEADER}\\n'; "
    'want=$(rpm -qp --qf "$q" ./*.rpm 2>/dev/null | sort) && '
    'have=$(rpm -q --qf "$q" $(echo "$want" | cut -d" " -f1) | sort) && '
    '[ "$want" = "$have" ] || { echo "installed packages differ"; exit 1; }; '
    f"rm -rf /{GUEST_DIR}; mke2fs -V 2>&1 | head -n 1; "
    "rpm -q e2fsprogs"
)


def install(vm: VMInfo, source: str) -> str:
    """Install the build on *vm*; the e2fsprogs package it now has."""
    from .deploy import _stream_tree, step_timeout
    from .vm_net import run_ssh

    r = run_ssh(vm.ssh_host, PROBE, timeout=step_timeout())
    if r.returncode != 0:
        raise E2fsprogsError(
            f"{vm.name}: --e2fsprogs needs a node with RPM packages: "
            f"{(r.stderr or '').strip()}"
        )
    node = parse_probe(r.stdout or "")
    clean = f"rm -rf /{GUEST_DIR}"
    run_ssh(vm.ssh_host, clean, timeout=step_timeout())
    with _tree(source, node) as tree:
        _stream_tree(vm, tree)
    r = run_ssh(vm.ssh_host, INSTALL, timeout=step_timeout())
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        raise E2fsprogsError(
            f"{vm.name}: installing e2fsprogs from {source} failed: "
            f"{out} {(r.stderr or '').strip()}"
        )
    return out.splitlines()[-1]
