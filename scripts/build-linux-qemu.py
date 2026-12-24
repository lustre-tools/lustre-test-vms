#!/usr/bin/env python3
"""Build one ltvm Linux QEMU release asset with Podman."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ltvm_pkg.qemu_config import (  # noqa: E402
    LINUX_BUILD_IMAGES,
    QEMU_PACKAGE,
    QEMU_SOURCE_SHA256,
    QEMU_SOURCE_VERSION,
    linux_asset,
)


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distro", choices=LINUX_BUILD_IMAGES)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--arch",
        choices=("x86_64", "aarch64"),
        default={"amd64": "x86_64", "arm64": "aarch64"}.get(
            platform.machine(), platform.machine()
        ),
    )
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument(
        "--source", type=Path, help="Use an existing source tarball"
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    platforms = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}
    if args.arch not in platforms or args.jobs < 1:
        parser.error("choose a supported --arch and a positive --jobs count")
    name = linux_asset(args.distro, args.arch)
    image_id = subprocess.check_output(
        [
            "podman",
            "pull",
            "--quiet",
            "--platform",
            platforms[args.arch],
            LINUX_BUILD_IMAGES[args.distro],
        ],
        text=True,
    ).strip()

    with tempfile.TemporaryDirectory(prefix=".qemu-build-", dir=output) as temp:
        work = Path(temp)
        src = work / f"qemu-{QEMU_SOURCE_VERSION}.tar.xz"
        if args.source:
            shutil.copyfile(args.source, src)
        else:
            subprocess.run(
                [
                    "curl",
                    "-fLSs",
                    "--retry",
                    "2",
                    f"https://download.qemu.org/{src.name}",
                    "-o",
                    str(src),
                ],
                check=True,
            )
        if digest(src) != QEMU_SOURCE_SHA256:
            raise SystemExit(f"Source SHA-256 mismatch: {src.name}")

        inner = ROOT / "scripts" / "build-linux-qemu-inner.sh"
        subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--platform",
                platforms[args.arch],
                "--cpus",
                str(args.jobs),
                "--entrypoint",
                "bash",
                "-v",
                f"{src}:/input/{src.name}:ro,z",
                "-v",
                f"{inner}:/input/build.sh:ro,z",
                "-v",
                f"{inner.with_name('qemu-private-reporting.patch')}:/input/private-reporting.patch:ro,z",
                "-v",
                f"{work}:/output:Z",
                image_id,
                "/input/build.sh",
                QEMU_SOURCE_VERSION,
                str(args.jobs),
                args.arch,
                QEMU_PACKAGE,
            ],
            check=True,
        )
        package = work / "asset.tar.gz"
        checksum = work / f"{name}.sha256"
        checksum.write_text(f"{digest(package)}  {name}\n")
        package.replace(output / name)
        checksum.replace(output / checksum.name)
    print(output / name)


if __name__ == "__main__":
    main()
