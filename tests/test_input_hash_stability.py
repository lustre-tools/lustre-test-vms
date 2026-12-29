"""Golden values for TargetConfig.input_hash.

``input_hash`` is the staleness key: it is written into every artifact's
meta.json and compared against a freshly computed one to decide whether
to rebuild.  So changing what it produces, for inputs that did not
change, silently invalidates every built artifact on every machine --
and the cost is a kernel rebuild per target, not a warning.

These goldens exist so a refactor of the hash *composition* (splitting
it into named components for `build status --why`, say) cannot do that
by accident.  They are not a specification of the algorithm: if you
deliberately change what feeds the hash, these values must be updated in
the same commit, and everyone rebuilds. That is the signal, and it
should be a conscious one.  Changing how the hash is put together need
not rebuild anything: add a scheme (target_config.HASH_SCHEME).

They depend on targets.yaml and on the files the hash reads
(Dockerfiles, kernel config fragments, package lists, the inner build
scripts), so an intentional edit to any of those also moves them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from ltvm_pkg.target_config import TargetConfig

# (target, artifact, kernel, variant, expected)
GOLDEN = [
    ("rocky8", "container", None, None, "6bc8fe17547406a3"),
    ("rocky8", "kernel", None, None, "093cb4a137652d36"),
    ("rocky8", "image", None, None, "c269f323c47bd69c"),
    ("rocky9", "container", None, None, "cdf01c7bfb762f15"),
    ("rocky9", "kernel", None, None, "d30735cc59ad159a"),
    ("rocky9", "image", None, None, "8465904f838dd36b"),
    ("rocky9-64k", "container", None, None, "10047eac09e7cad5"),
    ("rocky9-64k", "kernel", None, None, "ddeed7e49f95d8ac"),
    ("rocky9-64k", "image", None, None, "98fca47ddfae94d3"),
    ("rocky10", "container", None, None, "74dffcb344c400da"),
    ("rocky10", "kernel", None, None, "6808138742b48f26"),
    ("rocky10", "image", None, None, "979274eda3734ade"),
    ("rocky10-kasan", "container", None, None, "16011f6698acab6e"),
    ("rocky10-kasan", "kernel", None, None, "1ca0905dbb86020c"),
    ("rocky10-kasan", "image", None, None, "7834a3efb1d08f0a"),
    ("rocky10-16k", "container", None, None, "2cce70158c0b21a1"),
    ("rocky10-16k", "kernel", None, None, "5a1762d117c713c2"),
    ("rocky10-16k", "image", None, None, "f9ca6a49efb06508"),
    ("mainline", "container", None, None, "216dd2b89b72856d"),
    ("mainline", "kernel", None, None, "fc4bf9e00779a1fe"),
    ("mainline", "image", None, None, "469a3413df5cec9c"),
    ("ubuntu2204", "container", None, None, "efc9d1f980631fa5"),
    ("ubuntu2204", "kernel", None, None, "5eb798466629efde"),
    ("ubuntu2204", "image", None, None, "acaf28b460d5f5fb"),
    ("ubuntu2404", "container", None, None, "97ade8ecf89bfd17"),
    ("ubuntu2404", "kernel", None, None, "5b46bde61df7e0fd"),
    ("ubuntu2404", "image", None, None, "cba9fb649fd87282"),
    ("ubuntu2604", "container", None, None, "3469b04cc412c1bf"),
    ("ubuntu2604", "kernel", None, None, "3d682dfc3af21121"),
    ("ubuntu2604", "image", None, None, "9cfd3d85942ba6fb"),
    ("ubuntu2604-server", "container", None, None, "c89269209b3b344e"),
    ("ubuntu2604-server", "kernel", None, None, "53711c8c6ddd33bb"),
    ("ubuntu2604-server", "image", None, None, "61332e2aeab24d75"),
    ("debian13", "container", None, None, "66fbdb54bdb626e2"),
    ("debian13", "kernel", None, None, "1e9cccc6612fa8ce"),
    ("debian13", "image", None, None, "ea6447fadcfac2fa"),
    ("opensuse156", "container", None, None, "1bf433918f746b26"),
    ("opensuse156", "kernel", None, None, "d0a62c03e962d4e9"),
    ("opensuse156", "image", None, None, "c559fa2d7f711d49"),
    ("opensuse160", "container", None, None, "ab056e662ec90c7d"),
    ("opensuse160", "kernel", None, None, "1e599d56447b1b52"),
    ("opensuse160", "image", None, None, "fe69f63c76182aa1"),
    # A variant must not perturb the base hashes above, and must differ
    # from them.
    ("rocky9", "container", None, "mofed-24", "83747f1dce854fe1"),
    ("rocky9", "image", None, "mofed-24", "ba26bd0df788ea91"),
    # An explicitly named kernel.
    ("rocky9", "kernel", "5.14-rhel9.5", None, "784ef4503685bea0"),
    ("rocky9", "image", "5.14-rhel9.5", None, "0af8292654e957f8"),
]


@pytest.fixture(autouse=True)
def _no_built_kernel(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """An image's hash folds in its built kernel's input_hash when one
    exists; pin the goldens without it, or they hold only on the host
    whose artifacts/ produced them."""
    monkeypatch.setattr(
        TargetConfig, "meta_path", lambda self, *a, **k: tmp_path / "none"
    )


@pytest.mark.parametrize(
    "target,artifact,kernel,variant,expected",
    GOLDEN,
    ids=[
        f"{t}-{a}{'-' + k if k else ''}{'-' + v if v else ''}"
        for t, a, k, v, _ in GOLDEN
    ],
)
def test_input_hash_is_unchanged(
    target: str,
    artifact: str,
    kernel: str | None,
    variant: str | None,
    expected: str,
) -> None:
    tc = TargetConfig(target, variant=variant or "base")
    got = tc.input_hash(artifact, kernel=kernel, variant=variant)
    assert got == expected, (
        f"input_hash({target}, {artifact}, kernel={kernel}, "
        f"variant={variant}) changed: {expected} -> {got}.\n"
        f"Every built {artifact} for {target} just became stale. If that "
        f"is intended, update the golden in the same commit."
    )


def test_extra_bytes_still_fold_in() -> None:
    """kernel_build passes the Lustre patch series through `extra`.

    Without it, editing a patch in place would not invalidate the cached
    vmlinuz -- the exact workflow ltvm exists for.
    """
    tc = TargetConfig("rocky9")
    assert tc.input_hash("kernel", extra=b"patchbytes") == "34943dca0b2af8fb"
    assert tc.input_hash("kernel", extra=b"patchbytes") != tc.input_hash(
        "kernel"
    )


def test_shmrdma_sources_skip_mofed_images(monkeypatch) -> None:
    """A MOFED image never carries shmrdma.ko, so its sources are not an
    input of that image; they are of the base image."""
    from ltvm_pkg import shmrdma

    base = TargetConfig("rocky9")
    mofed = TargetConfig("rocky9", variant="mofed-24")
    before = (
        base.input_hash("image"),
        mofed.input_hash("image", variant="mofed-24"),
    )
    monkeypatch.setattr(shmrdma, "kmod_source_hash", lambda: b"edited")
    after = (
        base.input_hash("image"),
        mofed.input_hash("image", variant="mofed-24"),
    )
    assert before[0] != after[0]
    assert before[1] == after[1]


def _target(root: Path, monkeypatch: pytest.MonkeyPatch, **kernels: Any) -> Any:
    """A target of our own, so that only what a test writes moves its
    hashes, with ``kernels`` over a default block of two kernels."""
    import ltvm_pkg.target_config as cfg

    (root / "common").mkdir(parents=True)
    (root / "mine").mkdir()
    for name in ("container.Dockerfile", "image.Dockerfile"):
        (root / "mine" / name).write_text("FROM scratch\n")
    (root / "common" / "packages-dev.txt").write_text("gcc\n")
    block = {
        "available": ["6.1-one", "6.2-two"],
        "config": {"CONFIG_A": "y"},
        "arch_config": {"aarch64": {"CONFIG_B": "n"}},
        "default": "6.1-one",
        **kernels,
    }
    entry = {
        "arch": "x86_64",
        "container_image": "scratch:1",
        "kernels": block,
        "lustre": {"mode": "client"},
        "os_family": "rhel",
        "os_name": "mine",
        "os_version": "1",
        "status": "working",
    }
    (root / "targets.yaml").write_text(
        yaml.safe_dump({"targets": {"mine": entry}})
    )
    monkeypatch.setattr(cfg, "TARGETS_DIR", root)
    monkeypatch.setattr(cfg, "TARGETS_YAML", root / "targets.yaml")
    return TargetConfig("mine")


class TestOnlyTheKernelsUsed:
    """An artifact's hash has what its build reads of the target's
    ``kernels``: nothing for a container or an image, and for a kernel
    its own entry and the config settings."""

    def _moved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kernels: Any
    ) -> set[str]:
        """What ``kernels`` makes stale, of the two kernels' artifacts."""
        hashes = []
        for name, over in (("before", {}), ("after", kernels)):
            tc = _target(tmp_path / name, monkeypatch, **over)
            hashes.append(
                {
                    f"{artifact} {k}": tc.input_hash(artifact, kernel=k)
                    for artifact in ("container", "kernel", "image")
                    for k in ("6.1-one", "6.2-two")
                }
            )
        return {k for k in hashes[0] if hashes[0][k] != hashes[1][k]}

    def test_declaring_a_kernel_moves_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        more = ["6.1-one", "6.2-two", {"name": "6.3", "srpm_version": "6.3-1"}]
        assert self._moved(tmp_path, monkeypatch, available=more) == set()

    def test_another_default_moves_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._moved(tmp_path, monkeypatch, default="6.2-two") == set()

    def test_one_kernels_version_moves_that_kernel_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pinned = ["6.1-one", {"name": "6.2-two", "srpm_version": "6.2-9"}]
        assert self._moved(tmp_path, monkeypatch, available=pinned) == {
            "kernel 6.2-two"
        }

    def test_a_config_setting_moves_every_kernel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = {"CONFIG_A": "m"}
        assert self._moved(tmp_path, monkeypatch, config=config) == {
            "kernel 6.1-one",
            "kernel 6.2-two",
        }

    def test_an_image_follows_its_kernel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Through the hash the built kernel records, so a kernel rebuilt
        for a new version still makes its image stale."""
        tc = _target(tmp_path / "t", monkeypatch)
        meta = tmp_path / "meta.json"
        monkeypatch.setattr(TargetConfig, "meta_path", lambda *a, **k: meta)
        seen = set()
        for recorded in ("a" * 16, "b" * 16):
            meta.write_text(json.dumps({"input_hash": recorded}))
            seen.add(tc.input_hash("image"))
        assert len(seen) == 2


def test_scheme_1_still_gives_the_hashes_it_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Artifacts and releases made before scheme 2 are checked by scheme
    1.  These values are what ltvm gave before scheme 2 existed: moving
    one makes every such artifact stale."""
    tc = _target(tmp_path / "t", monkeypatch)
    assert tc.input_hash("container", scheme=1) == "855a1430a736a228"
    for artifact in ("container", "kernel", "image"):
        parts = tc.input_components(artifact, scheme=1)
        assert parts["targets.yaml"] == "77245720245b"
        assert "kernels.available entry" not in parts
