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
# The Linux archives, by QEMU_VERSION.  They are unpacked as root, so their
# sums are pinned here rather than read from the release they come with.
QEMU_LINUX_SHA256 = {
    "11.2.0": {
        "qemu-11.2.0-debian12-aarch64.tar.gz": (
            "372aa10e94aa168846b6546b3a1fa8ab41b7140b65bf4b3a28ed77504c5f4e65"
        ),
        "qemu-11.2.0-debian12-x86_64.tar.gz": (
            "f43801f2acb79e05cc7cb1e44615b48a51510c0a227b29d3b4551500227c9f80"
        ),
        "qemu-11.2.0-debian13-aarch64.tar.gz": (
            "8a4e59b013bd29777ba6d47cedd179c6182d8a519dcfc83edb84d21b5612869c"
        ),
        "qemu-11.2.0-debian13-x86_64.tar.gz": (
            "372ab5c6ce1d39a708748cadc627cb423dac32a7eef1ea5e23c6e7e50fb53e1a"
        ),
        "qemu-11.2.0-el10-aarch64.tar.gz": (
            "204f23cf60ec0db59a72e665762a4d9bd693717001939a22950ba914a62c385e"
        ),
        "qemu-11.2.0-el10-x86_64.tar.gz": (
            "55767763a83d52c84c1b442190ce139f5bc3fb7304df45a1d6c5d7ed84775531"
        ),
        "qemu-11.2.0-el8-aarch64.tar.gz": (
            "7b1b21a50e17f3a6ba3e77482f351e781ad027c64521c269450549ad72feadf3"
        ),
        "qemu-11.2.0-el8-x86_64.tar.gz": (
            "b16dd9da12b40465638d96f3f1151e5ced5f65e7c77fe7dd2ae0dd7fb5142f32"
        ),
        "qemu-11.2.0-el9-aarch64.tar.gz": (
            "32318bb7ea39040f25d7c6005acf981adbb7e7b1d14784b87006a7a679f43f18"
        ),
        "qemu-11.2.0-el9-x86_64.tar.gz": (
            "86f15ac002ea9b000adb7625a22ab8ff0e897868a191b0c2d0b5346f8535da5f"
        ),
        "qemu-11.2.0-ubuntu2204-aarch64.tar.gz": (
            "33d54340e166d95520a7c7399056614424c38419a335b4676d91efc629040ec1"
        ),
        "qemu-11.2.0-ubuntu2204-x86_64.tar.gz": (
            "c736851ceede656248558525dce81e672ea011717254c908b6c8b3a83a224ac2"
        ),
        "qemu-11.2.0-ubuntu2404-aarch64.tar.gz": (
            "b82911d4c7b582d750a7ac65e2b0c271242a0bb0a27a0d0ee904bf12b2a38278"
        ),
        "qemu-11.2.0-ubuntu2404-x86_64.tar.gz": (
            "7d2488d0b7e19a5db451d97389da40bc18e1705fadbe39be33a6703758a3579a"
        ),
        "qemu-11.2.0-ubuntu2604-aarch64.tar.gz": (
            "783e8ca29aea93ddf1d7af1700757de3ff9dee2143ef34a7f34f04c97dd8f1a4"
        ),
        "qemu-11.2.0-ubuntu2604-x86_64.tar.gz": (
            "f0a791148357bd3a2bbaa869053467a182a1afd444002fafccf9957b35c7e525"
        ),
    },
}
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
