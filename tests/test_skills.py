"""Tests for ltvm_pkg/skills.py -- linking agent skills into a home."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from ltvm_pkg import skills
from tests.ltvm_script import load_ltvm

REPO_ROOT = Path(__file__).resolve().parent.parent
LTVM_SKILL = REPO_ROOT / "skills" / "ltvm"


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """A checkout with two skills, one of them not a skill at all."""
    source = tmp_path / "repo" / "skills"
    for name in ("ltvm", "other"):
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: x\n---\n"
        )
    (source / "notaskill").mkdir()
    return tmp_path / "repo"


class TestInstall:
    def test_every_skill_is_linked(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        skills.install_skills(fake_repo, home=home)
        for name in ("ltvm", "other"):
            link = home / ".claude" / "skills" / name
            assert link.is_symlink()
            assert (link / "SKILL.md").is_file()

    def test_a_skills_reference_files_come_with_it(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / ".codex").mkdir(parents=True)
        skills.install_skills(REPO_ROOT, home=home)
        want = sorted(p.name for p in (LTVM_SKILL / "references").iterdir())
        for agent in (".claude", ".codex"):
            refs = home / agent / "skills" / "ltvm" / "references"
            assert sorted(p.name for p in refs.iterdir()) == want

    def test_a_directory_without_a_skill_file_is_not_linked(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        skills.install_skills(fake_repo, home=home)
        assert not (home / ".claude" / "skills" / "notaskill").exists()

    def test_installing_twice_is_a_no_op(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        skills.install_skills(fake_repo, home=home)
        result = skills.install_skills(fake_repo, home=home)
        linked = result["linked"][str(home / ".claude" / "skills")]
        assert sorted(linked) == ["ltvm", "other"]

    def test_a_real_directory_is_never_replaced(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        # Someone's own skill of the same name is their work, not ours.
        home = tmp_path / "home"
        mine = home / ".claude" / "skills" / "ltvm"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("mine\n")

        result = skills.install_skills(fake_repo, home=home)

        assert (mine / "SKILL.md").read_text() == "mine\n"
        assert not mine.is_symlink()
        where = str(home / ".claude" / "skills")
        assert result["skipped"][where] == ["ltvm"]

    def test_codex_is_written_only_when_codex_exists(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        skills.install_skills(fake_repo, home=home)
        assert not (home / ".codex").exists()

        (home / ".codex").mkdir(parents=True)
        skills.install_skills(fake_repo, home=home)
        assert (home / ".codex" / "skills" / "ltvm").is_symlink()

    def test_a_checkout_without_skills_is_not_an_error(
        self, tmp_path: Path
    ) -> None:
        result = skills.install_skills(tmp_path / "empty", home=tmp_path)
        assert result["linked"] == {}


class TestUninstall:
    def test_only_this_checkouts_links_are_removed(
        self, fake_repo: Path, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        skills.install_skills(fake_repo, home=home)
        dest = home / ".claude" / "skills"
        elsewhere = dest / "someone-elses"
        elsewhere.symlink_to(tmp_path)
        real = dest / "handwritten"
        real.mkdir()

        skills.uninstall_skills(fake_repo, home=home)

        assert not (dest / "ltvm").exists()
        assert elsewhere.is_symlink()
        assert real.is_dir()


class TestThisCheckout:
    """The skills this repo actually ships must be loadable."""

    def test_every_skill_declares_the_name_of_its_directory(self) -> None:
        source = skills.repo_skills(REPO_ROOT)
        found = [p for p in source.iterdir() if (p / "SKILL.md").is_file()]
        assert found, "this checkout ships no skills"
        for skill in found:
            front = (skill / "SKILL.md").read_text().split("---")[1]
            fields = dict(
                line.split(":", 1)
                for line in front.strip().splitlines()
                if ":" in line and not line.startswith(" ")
            )
            assert fields["name"].strip() == skill.name
            assert fields["description"].strip()


def test_unprivileged_without_sudo_uses_path_home(monkeypatch):
    """A per-run $HOME must win over the passwd home."""
    monkeypatch.setattr(skills.os, "geteuid", lambda: 1234)
    monkeypatch.delenv("SUDO_USER", raising=False)

    assert skills._target_user() is None


def test_the_skill_names_the_target_devices_and_mount_type():
    """fb-d78afe59f126: a run hand-remounting an OST lost several retries
    because the skill did not say targets sit on dm-flakey devices and
    mount as lustre_tgt."""
    text = (
        Path(__file__).resolve().parent.parent / "skills" / "ltvm" / "SKILL.md"
    ).read_text()
    assert "/dev/mapper/<facet>_flakey" in text
    assert "mount -t lustre_tgt" in text


class TestTheLtvmSkill:
    """SKILL.md is loaded on every use; references/ only when needed."""

    # Usage text for one task goes in that task's reference file.
    MAX_BYTES = 15 * 1024

    def test_skill_md_stays_short(self) -> None:
        size = (LTVM_SKILL / "SKILL.md").stat().st_size
        assert size <= self.MAX_BYTES, (
            "move detail into the skills/ltvm/references/ file for its task"
        )

    def test_the_index_names_every_reference_file(self) -> None:
        text = (LTVM_SKILL / "SKILL.md").read_text()
        named = set(re.findall(r"`references/([a-z-]+\.md)`", text))
        files = {p.name for p in (LTVM_SKILL / "references").iterdir()}
        assert named == files

    def test_files_named_in_a_reference_exist(self) -> None:
        refs = LTVM_SKILL / "references"
        for page in refs.iterdir():
            text = page.read_text()
            for name in re.findall(r"(?<![\w/-])([a-z-]+\.md)\b", text):
                assert (refs / name).is_file(), f"{page.name}: {name}"
            for name in re.findall(r"\bdocs/[\w/-]+\.md\b", text):
                assert (REPO_ROOT / name).is_file(), f"{page.name}: {name}"

    def test_files_named_in_skill_md_exist(self) -> None:
        dirs = [LTVM_SKILL, LTVM_SKILL / "references", REPO_ROOT]
        dirs += [REPO_ROOT / "docs", REPO_ROOT / "docs" / "internals"]
        text = (LTVM_SKILL / "SKILL.md").read_text()
        for name in re.findall(r"(?<![\w/-])[\w/-]+\.md\b", text):
            assert any((d / name).is_file() for d in dirs), name

    @pytest.mark.parametrize(
        "page",
        sorted(LTVM_SKILL.rglob("*.md")),
        ids=lambda p: p.stem,
    )
    def test_the_commands_shown_exist(self, page: Path) -> None:
        parser = load_ltvm().build_parser()
        for command in _shown_commands(page.read_text()):
            _check_options(parser, command)


def _shown_commands(text: str) -> list[str]:
    """The ltvm command lines in *text*'s bash blocks, comments cut."""
    out = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
        for line in block.replace("\\\n", " ").splitlines():
            line = re.split(r"\s#|^#", line)[0]
            for part in re.split(r"&&|;", line):
                m = re.search(r"(?:^|\s|/|\()ltvm\s+(.+)", part)
                if m:
                    out.append(m[1].replace("[", " ").replace("]", " "))
    return out


def _check_options(parser: argparse.ArgumentParser, command: str) -> None:
    """Fail if *command* names a subcommand or an option ltvm lacks.

    Placeholders stand where values go, so nothing is parsed whole.
    """
    words = command.split()
    while words:
        subs = [
            a
            for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)
        ]
        if not subs or words[0].startswith("-"):
            break
        assert words[0] in subs[0].choices, f"ltvm {command}"
        parser = subs[0].choices[words.pop(0)]
    for word in words:
        if word == "--":
            break
        if word.startswith("--"):
            option = re.split(r"[=)]", word)[0]
            known = parser._option_string_actions
            assert option in known, f"ltvm {command}: {option}"
