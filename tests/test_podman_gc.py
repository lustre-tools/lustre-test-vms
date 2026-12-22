"""Tests for podman_gc: the podman images ltvm builds and leaves behind."""

from __future__ import annotations

import json
from collections.abc import Callable
from unittest.mock import patch

import pytest

from ltvm_pkg import podman_gc, podman_store

OLD, NEW, V0, V1 = (c * 64 for c in "abcd")


class _Store:
    """A fake podman: tags -> image ids, recording every rmi."""

    def __init__(self, tags: dict[str, str]) -> None:
        self.tags = dict(tags)
        self.images = set(tags.values())
        self.removed: list[str] = []
        self.refuse: set[str] = set()

    def move(self, tag: str, image: str) -> None:
        self.tags[tag] = image
        self.images.add(image)

    def __call__(self, *args: str) -> str | None:
        if args[:2] == ("image", "inspect"):
            ref = args[-1]
            if "--format" in args:
                return self.tags.get(ref)
            if ref not in self.images:
                return None
            names = [
                f"localhost/{t}:latest"
                for t in self.tags
                if self.tags[t] == ref
            ]
            return json.dumps(
                [
                    {
                        "RepoTags": names,
                        "Size": 7,
                        "Created": "2026-12-22T06:19:08.123456789Z",
                    }
                ]
            )
        if args[:2] == ("images", "--all"):
            return "\n".join(f"sha256:{i}" for i in self.images)
        if args == ("images", "--format", "{{.Repository}}"):
            return "\n".join(f"localhost/{t}" for t in self.tags)
        if args[:2] == ("images", "--format"):
            return "[]"
        if args[0] == "rmi":
            if args[1] in self.refuse:
                return None
            if self.tags.pop(args[1], None) is None:
                if args[1] not in self.images:
                    return None
                self.images.discard(args[1])
            self.removed.append(args[1])
            return ""
        raise AssertionError(f"unexpected podman {args}")


def _with(store: Callable[..., str | None]):
    return patch.object(podman_gc, "_podman", side_effect=store)


class TestSuperseded:
    def test_drops_the_image_a_rebuild_moved_the_tag_off(self) -> None:
        store = _Store({"ltvm-build-rocky9": OLD})
        with _with(store):
            s = podman_gc.Superseded()
            s.note("ltvm-build-rocky9")
            store.move("ltvm-build-rocky9", NEW)
            s.drop()
        assert store.removed == [OLD]
        assert podman_store.update_pending() == []

    def test_unchanged_tag_keeps_its_image(self) -> None:
        store = _Store({"ltvm-build-rocky9": OLD})
        with _with(store):
            s = podman_gc.Superseded()
            s.note("ltvm-build-rocky9")
            s.drop()
        assert store.removed == []

    def test_first_build_has_nothing_to_drop(self) -> None:
        store = _Store({})
        with _with(store):
            s = podman_gc.Superseded()
            s.note("ltvm-build-rocky9")
            store.move("ltvm-build-rocky9", NEW)
            s.drop()
        assert store.removed == []

    def test_variant_goes_before_the_base_it_was_built_from(self) -> None:
        store = _Store({"base": OLD, "base-mofed": V0})
        with _with(store):
            s = podman_gc.Superseded()
            s.note("base")
            store.move("base", NEW)
            s.note("base-mofed")
            store.move("base-mofed", V1)
            s.drop()
        assert store.removed == [V0, OLD]

    def test_refused_rmi_is_quiet_and_tried_again(self) -> None:
        store = _Store({"t": OLD})
        store.refuse.add(OLD)
        with _with(store):
            s = podman_gc.Superseded()
            s.note("t")
            store.move("t", NEW)
            s.drop()
            assert store.removed == []
            store.refuse.clear()
            podman_gc.Superseded().drop()
        assert store.removed == [OLD]

    def test_an_image_another_tag_names_stays(self) -> None:
        """`podman rmi ID` takes an image's only tag with it."""
        store = _Store({"ubuntu2604": OLD, "ubuntu2604-server": OLD})
        with _with(store):
            s = podman_gc.Superseded()
            s.note("ubuntu2604-server")
            store.move("ubuntu2604-server", NEW)
            s.drop()
        assert store.removed == []
        assert podman_store.update_pending() == []


class TestLeftForLater:
    """What a build would remove while another `podman build` runs."""

    def _left(self, store: _Store) -> None:
        with _with(store), podman_store.building():
            s = podman_gc.Superseded()
            s.note("ltvm-image-rocky9")
            store.move("ltvm-image-rocky9", NEW)
            podman_gc.discard("ltvm-image-rocky9-final-0123abcd")
            s.drop()
        assert store.removed == []

    def _store(self) -> _Store:
        return _Store(
            {
                "ltvm-image-rocky9": OLD,
                "ltvm-image-rocky9-final-0123abcd": V0,
            }
        )

    def test_the_next_build_removes_it(self) -> None:
        store = self._store()
        self._left(store)
        with _with(store):
            podman_gc.Superseded().drop()
        assert store.removed == ["ltvm-image-rocky9-final-0123abcd", OLD]
        assert podman_store.update_pending() == []

    def test_clean_finds_the_untagged_one(self) -> None:
        store = self._store()
        self._left(store)
        with _with(store):
            ((image, why),) = podman_gc.dead_tags()
            assert (image.tag, image.size) == (OLD, 7)
            assert image.label == OLD[:12]
            assert image.created == 1797920348
            assert "rebuild" in why
            assert podman_gc.remove_tag(image.tag)
            assert podman_gc.dead_tags() == []
        assert store.removed == [OLD]

    def test_one_tagged_again_since_is_left_alone(self) -> None:
        store = self._store()
        self._left(store)
        store.move("ltvm-image-rocky9", OLD)
        with _with(store):
            assert podman_gc.dead_tags() == []
            podman_gc.discard()
        assert store.removed == ["ltvm-image-rocky9-final-0123abcd"]
        assert store.tags["ltvm-image-rocky9"] == OLD

    def test_podman_not_answering_forgets_nothing(self) -> None:
        store = self._store()
        self._left(store)
        with patch.object(podman_gc, "_podman", return_value=None):
            podman_gc.discard()
        assert len(podman_store.update_pending()) == 2


class TestTags:
    def test_final_tag_is_per_build(self) -> None:
        a = podman_gc.final_image_tag("ltvm-image-rocky9")
        b = podman_gc.final_image_tag("ltvm-image-rocky9")
        assert a != b
        assert a.startswith("ltvm-image-rocky9-final-")
        assert podman_gc._FINAL_RE.search(a)

    def test_ltvm_tags_parses_podman_json(self) -> None:
        rows = [
            {
                "Names": ["localhost/ltvm-image-rocky9:latest"],
                "Size": 3000,
                "Created": 1700000000,
            },
            {
                "Names": [
                    "localhost/ltvm-build-rocky9:latest",
                    "localhost/ltvm-build-rocky9:old",
                ],
                "Size": 1000,
                "Created": 1600000000,
            },
            {"Names": ["quay.io/rockylinux/rockylinux:9"], "Size": 1},
            {"Names": None, "Size": 5},
        ]
        with patch.object(podman_gc, "_podman", return_value=json.dumps(rows)):
            tags = podman_gc.ltvm_tags()
        assert [(t.tag, t.size, t.created) for t in tags] == [
            ("ltvm-image-rocky9", 3000, 1700000000.0),
            ("ltvm-build-rocky9", 1000, 1600000000.0),
        ]

    @pytest.mark.parametrize("out", [None, "", "not json"])
    def test_ltvm_tags_without_a_store(self, out: str | None) -> None:
        with patch.object(podman_gc, "_podman", return_value=out):
            assert podman_gc.ltvm_tags() == []

    def test_expected_tags_follow_targets_yaml(self) -> None:
        expected = podman_gc.expected_tags()
        assert "ltvm-build-rocky9" in expected
        assert "ltvm-build-rocky9-aarch64" in expected
        assert "ltvm-image-rocky9" in expected
        assert "ltvm-image-rocky9-aarch64" in expected
        assert "ltvm-build-rocky9-mofed-24" in expected
        assert "ltvm-image-rocky9-mofed-24" in expected
        assert "ltvm-build-rocky9-mofed" not in expected

    def test_dead_tags(self) -> None:
        def info(tag: str) -> podman_gc.TagInfo:
            return podman_gc.TagInfo(tag=tag, size=1, created=0)

        tags = [
            info("ltvm-build-rocky9"),
            info("ltvm-image-rocky9"),
            info("ltvm-image-rocky9-final"),
            info("ltvm-image-rocky9-final-0123abcd"),
            info("ltvm-image-rocky9-with-mods"),
        ]
        with (
            patch.object(podman_gc, "ltvm_tags", return_value=tags),
            patch.object(
                podman_gc,
                "expected_tags",
                return_value={"ltvm-build-rocky9", "ltvm-image-rocky9"},
            ),
        ):
            dead = {t.tag: why for t, why in podman_gc.dead_tags()}
        assert set(dead) == {
            "ltvm-image-rocky9-final",
            "ltvm-image-rocky9-final-0123abcd",
            "ltvm-image-rocky9-with-mods",
        }
        assert "export" in dead["ltvm-image-rocky9-final"]
        assert "targets.yaml" in dead["ltvm-image-rocky9-with-mods"]
