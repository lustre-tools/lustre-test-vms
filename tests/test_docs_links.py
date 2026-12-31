"""What CLAUDE.md, the topic files and the docs point at is there.

CLAUDE.md is an index: an agent finds the file to read by the source
file's name.  A module that moved, or a topic file nobody links, would
fail silently.
"""

from __future__ import annotations

import re
import subprocess
from fnmatch import fnmatch
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INDEX = REPO / "CLAUDE.md"
TOPICS = sorted((REPO / "docs" / "internals").glob("*.md"))
DOCS = [INDEX, REPO / "README.md", *sorted((REPO / "docs").glob("*.md"))]

LINK = re.compile(r"\]\(([^)\s]+)\)")
CODE = re.compile(r"`([^`\n]+)`")
FENCE = re.compile(r"^```.*?^```", re.S | re.M)
# A path from the top of the checkout, or a Python file by its name.
NAMED = re.compile(
    r"(?:ltvm_pkg|cli|docs|scripts|shmrdma|skills|targets|tests|timewarp"
    r"|\.githooks|\.github)/[\w./*-]+|[\w*-]+\.py"
)
# Named, but not tracked here: one is generated, one is in the design docs.
ELSEWHERE = {"ltvm_pkg/_build_info.py", "pack_priors.py"}


def _name(path: Path) -> str:
    return str(path.relative_to(REPO))


def _text(path: Path) -> str:
    return FENCE.sub("", path.read_text())


def _tracked() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [f for f in out.splitlines() if (REPO / f).exists()]


def _exists(name: str, files: list[str]) -> bool:
    if name.startswith("cli/"):
        name = "ltvm_pkg/" + name
    if "/" not in name:
        return any(fnmatch(f.rsplit("/", 1)[-1], name) for f in files)
    if "*" in name:
        return any(fnmatch(f, name) for f in files)
    return (REPO / name).exists()


@pytest.mark.parametrize("path", DOCS + TOPICS, ids=_name)
def test_relative_links_exist(path: Path) -> None:
    targets = {t.partition("#")[0] for t in LINK.findall(_text(path))}
    missing = [
        t
        for t in sorted(targets)
        if t and "://" not in t and not (path.parent / t).exists()
    ]
    assert missing == []


def test_named_files_exist() -> None:
    files = _tracked()
    missing = [
        f"{_name(path)}: {name}"
        for path in [INDEX, *TOPICS]
        for name in sorted(set(CODE.findall(_text(path))))
        if NAMED.fullmatch(name)
        and name not in ELSEWHERE
        and not _exists(name, files)
    ]
    assert missing == []


def test_every_topic_file_is_in_the_index() -> None:
    linked = set(LINK.findall(_text(INDEX)))
    assert [_name(p) for p in TOPICS if _name(p) not in linked] == []
