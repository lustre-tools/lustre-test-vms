#!/usr/bin/env python3
"""Fetch the sources of the LGPL libraries in the macOS QEMU package.

    lgpl-sources.py OUTDIR

A release of the package has to carry them.  For each library: its
upstream source, Homebrew's formula, and the patches that the formula
applies, for the version installed, which package-qemu.py copied.  Run it
on the machine that built the package, and before the next `brew upgrade`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

LIBRARIES = ("glib", "gettext")
CORE = "https://raw.githubusercontent.com/Homebrew/homebrew-core"


def run(*cmd: str) -> bytes:
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE).stdout


def fetch(url: str, sha256: str | None = None) -> bytes:
    data = run("curl", "-fsSL", "--retry", "3", url)
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        sys.exit(f"{url}: not the file Homebrew names, by its sha256")
    return data


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    info = json.loads(run("brew", "info", "--json=v2", *LIBRARIES))
    for f in info["formulae"]:
        name, version = f["name"], f["versions"]["stable"]
        keg = Path(run("brew", "--prefix", name).decode().strip()).resolve()
        # Homebrew's _N is its own rebuild of the same source.
        if keg.name.split("_")[0] != version:
            sys.exit(
                f"{name} {keg.name} is installed, but Homebrew's formula "
                f"is for {version}: run `brew upgrade {name}` and build again"
            )
        stable = f["urls"]["stable"]
        source = out / stable["url"].rsplit("/", 1)[1]
        source.write_bytes(fetch(stable["url"], stable["checksum"]))
        core = f"{CORE}/{f['tap_git_head']}"
        formula = fetch(
            f"{core}/{f['ruby_source_path']}",
            f["ruby_source_checksum"]["sha256"],
        )
        (out / f"homebrew-{name}.rb").write_bytes(formula)
        text = formula.decode()
        patches = re.findall(r'^\s*file "(Patches/[^"]+)"', text, re.M)
        if len(patches) != len(re.findall(r"^\s*patch\b", text, re.M)):
            sys.exit(f"{name}: its formula has a patch of another kind")
        for patch in patches:
            dest = out / f"{name}-{version}-homebrew-{Path(patch).name}"
            dest.write_bytes(fetch(f"{core}/{patch}"))
        print(f"{name} {version}, homebrew-core {f['tap_git_head']}")


if __name__ == "__main__":
    main()
