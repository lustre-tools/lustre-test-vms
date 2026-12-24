"""QEMU releases and installation layout."""

from __future__ import annotations

import os
from pathlib import Path

QEMU_SOURCE_VERSION = "11.2.0"
QEMU_VERSION = f"{QEMU_SOURCE_VERSION}-2"
QEMU_PACKAGE = f"ltvm-{QEMU_VERSION}"
# Built from the same source; only the package revision is its own.
QEMU_MACOS_VERSION = f"{QEMU_SOURCE_VERSION}-2"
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
    "11.2.0-1": {
        "qemu-11.2.0-1-debian12-aarch64.tar.gz": (
            "a631e4c46e05c943454982d311cae401f4378abfd81afe60c427a71087e5f571"
        ),
        "qemu-11.2.0-1-debian12-x86_64.tar.gz": (
            "6be62bf1379d6ad107ba035442a3bd3e4740c8aeed7c2767291db4aa12053f35"
        ),
        "qemu-11.2.0-1-debian13-aarch64.tar.gz": (
            "003544b3339e82625903d95e05bc566bf9741a6c3de2c064e2f820549d3f50fa"
        ),
        "qemu-11.2.0-1-debian13-x86_64.tar.gz": (
            "58d836e25fc51e6e557edcf9c032cd1a3bd92af788eddb553134246abfd1bb60"
        ),
        "qemu-11.2.0-1-el10-aarch64.tar.gz": (
            "0ed23bff7fb9d172e19f08f23e5be877bbbca45fd69ab1bc38ed735a861001e5"
        ),
        "qemu-11.2.0-1-el10-x86_64.tar.gz": (
            "a99f862afa6c3c26cf84dc037871bf4e99949bde25da81448d81f2664c281a00"
        ),
        "qemu-11.2.0-1-el8-aarch64.tar.gz": (
            "44ee9ab6bf3f9233ed9695406f6c881fc4bcfa621f7179d7f4dc7b649edc3096"
        ),
        "qemu-11.2.0-1-el8-x86_64.tar.gz": (
            "66e65b56f153393dbae64fb88fe4bc05d8585b41be17becb0290bcabfb85ae04"
        ),
        "qemu-11.2.0-1-el9-aarch64.tar.gz": (
            "79e08335e3931e31e756f99b10d2829cab787818714ffecea4f43d70ecdc3269"
        ),
        "qemu-11.2.0-1-el9-x86_64.tar.gz": (
            "7cea89c640a35d5d810c7ac4b57a6d2c0a7fb9dea10d58ac4bd5fff80e31fe9b"
        ),
        "qemu-11.2.0-1-ubuntu2204-aarch64.tar.gz": (
            "07366c59e9d6a47da3eb4ea81fc9415a8d319052c89e0fd10aa0fc63438e417d"
        ),
        "qemu-11.2.0-1-ubuntu2204-x86_64.tar.gz": (
            "32fb4574321122e5878090f58bbf5547dcb8cc479eb4f13220991a3bdedad028"
        ),
        "qemu-11.2.0-1-ubuntu2404-aarch64.tar.gz": (
            "f5ec44961f3757e2ed0dc7a51c7cec06876b0abef21ecd04d243035c2be0ffce"
        ),
        "qemu-11.2.0-1-ubuntu2404-x86_64.tar.gz": (
            "e4e18a25450617ca60f0a879c3c69b12445fe317761cf78b7e9feb2249be6349"
        ),
        "qemu-11.2.0-1-ubuntu2604-aarch64.tar.gz": (
            "dd0b1876e57c72256046d44cab83df4684d7b2c84bfb365176a89d9fed0c131f"
        ),
        "qemu-11.2.0-1-ubuntu2604-x86_64.tar.gz": (
            "23a790360579e687050205764d6689ee210e341ede394457c633082bd49523a6"
        ),
    },
    "11.2.0-2": {
        "qemu-11.2.0-2-debian12-aarch64.tar.gz": (
            "4a3ce210beff2edf7a3e11602d0b4f54dc086f72cc7a97ada0256fed17fc90e4"
        ),
        "qemu-11.2.0-2-debian12-x86_64.tar.gz": (
            "71f4221b6a0178e55c7504c27cf384c2d460195a3bba73b172010f83af165e27"
        ),
        "qemu-11.2.0-2-debian13-aarch64.tar.gz": (
            "ad69eb3f84d8c1dc1aa92aeb051dbc022193117d922ab1b7eeddaebdc2c35493"
        ),
        "qemu-11.2.0-2-debian13-x86_64.tar.gz": (
            "c3ff8e1094a442db2781765f8d5291e320a18ac537a30d5cc6a586810627fa70"
        ),
        "qemu-11.2.0-2-el10-aarch64.tar.gz": (
            "9e44cbbbd1d720a53f220ffeeb88bfd23119fb03198be8c30ffb932d97257010"
        ),
        "qemu-11.2.0-2-el10-x86_64.tar.gz": (
            "fa5cf7368f99d954051b21850d0e11dac64f305abf7c9109c369f68dd6529175"
        ),
        "qemu-11.2.0-2-el8-aarch64.tar.gz": (
            "afb446f717db7e140b63820b74701a567d1fd8229266331e72c2ea424b32b410"
        ),
        "qemu-11.2.0-2-el8-x86_64.tar.gz": (
            "91171b6d1f6830535da22c0a9081738e3c87012a4945c5b24023b46c45ff52bb"
        ),
        "qemu-11.2.0-2-el9-aarch64.tar.gz": (
            "99784ccd65fc318235fb4d79d1b61915d7a9cafeb81fcfff8b3df0dc08121641"
        ),
        "qemu-11.2.0-2-el9-x86_64.tar.gz": (
            "b316f6b250ba60a0a2281fd2a062ba2102f25cd06474420f1bb2ce1e3a61025f"
        ),
        "qemu-11.2.0-2-ubuntu2204-aarch64.tar.gz": (
            "b3bcccb982e39f411f6d39f243ede7ae8c8dcf4b6cf076d8f0ca1884adf3e3fb"
        ),
        "qemu-11.2.0-2-ubuntu2204-x86_64.tar.gz": (
            "f88f9cebc2767622c15fdcc24ea1e7ed118b64db07dd0b63ffb58a597f0b0559"
        ),
        "qemu-11.2.0-2-ubuntu2404-aarch64.tar.gz": (
            "b380271bec2508f5c318574f71f619c429fa25352c7bc0db74275a00d295641a"
        ),
        "qemu-11.2.0-2-ubuntu2404-x86_64.tar.gz": (
            "0b6ab6f5a526a0e3b992787084f9d818d48626208387144b4bc79a6fa45b55bf"
        ),
        "qemu-11.2.0-2-ubuntu2604-aarch64.tar.gz": (
            "da6d2345092f8be3ff92b4c31ded7b333842234f0d185ddfad9d9d37fa02e848"
        ),
        "qemu-11.2.0-2-ubuntu2604-x86_64.tar.gz": (
            "3e2b3f4306ebe4f2d48269168d73a1b8a74d7e68ff410377c1a60f203dabaa1d"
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
