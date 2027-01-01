"""The files under targets/: each is read by something, and none is a copy."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import yaml

from ltvm_pkg.target_config import (
    TARGETS_DIR,
    TARGETS_YAML,
    _dockerfile_referenced_files,
)

DOCKERFILES = sorted(TARGETS_DIR.rglob("*.Dockerfile"))


def _name(path: Path) -> str:
    return str(path.relative_to(TARGETS_DIR))


def test_a_target_like_another_links_to_its_dockerfiles() -> None:
    """A copy is corrected by hand at each change, until one is missed."""
    same = defaultdict(list)
    for path in DOCKERFILES:
        if not path.is_symlink():
            same[path.read_bytes()].append(_name(path))
    assert [names for names in same.values() if len(names) > 1] == []


def test_every_file_of_a_target_is_read() -> None:
    """Editing one that nothing reads changes nothing, without a word."""
    targets = yaml.safe_load(TARGETS_YAML.read_text())["targets"]
    read = {
        TARGETS_DIR / name / f"{what}.Dockerfile"
        for name in targets
        for what in ("container", "image")
    }
    read |= {
        TARGETS_DIR / name / "variants" / f"{variant}.{what}.Dockerfile"
        for name, target in targets.items()
        for variant in target.get("variants", {})
        for what in ("container", "image")
    }
    for path in DOCKERFILES:
        read.update(_dockerfile_referenced_files(path))
    unread = [
        _name(path)
        for path in sorted(TARGETS_DIR.glob("*/**/*"))
        if path.is_file()
        and path not in read
        # Python and the kernel builds' shell read these by name.
        and path.parent != TARGETS_DIR / "common"
    ]
    assert unread == []
