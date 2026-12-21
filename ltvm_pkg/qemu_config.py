"""QEMU releases and installation layout."""

from __future__ import annotations

import os
from pathlib import Path

QEMU_SOURCE_VERSION = "11.2.0"
QEMU_VERSION = f"{QEMU_SOURCE_VERSION}-1"
QEMU_PACKAGE = f"ltvm-{QEMU_VERSION}"
QEMU_MACOS_VERSION = "11.1.3-2"
QEMU_SOURCE_SHA256 = (
    "baae6eac4a6dbeffaff194e23f0fe7f72514480071bb2d0f0e9b70c3b4aaded5"
)
DEFAULT_QEMU_PREFIX = Path("/opt/qemu")
QEMU_PREFIX = Path(os.environ.get("LTVM_QEMU_PREFIX", DEFAULT_QEMU_PREFIX))
LINUX_CURRENT = "linux-current"

LINUX_BUILD_IMAGES = {
    "el8": "quay.io/rockylinux/rockylinux:8.10",
    "el9": "quay.io/rockylinux/rockylinux:9",
    "el10": "quay.io/rockylinux/rockylinux:10",
    "ubuntu2204": "docker.io/library/ubuntu:22.04",
    "ubuntu2404": "docker.io/library/ubuntu:24.04",
    "ubuntu2604": "docker.io/library/ubuntu:26.04",
    "debian12": "docker.io/library/debian:12",
    "debian13": "docker.io/library/debian:13",
}


def qemu_bin_dir(prefix: Path) -> Path:
    current = prefix / LINUX_CURRENT
    return (current.resolve() if current.is_symlink() else prefix) / "bin"


def linux_asset(distro: str, arch: str) -> str:
    return f"qemu-{QEMU_VERSION}-{distro}-{arch}.tar.gz"
