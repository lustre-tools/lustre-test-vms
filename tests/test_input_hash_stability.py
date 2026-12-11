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
should be a conscious one.

They depend on targets.yaml and on the files the hash reads
(Dockerfiles, kernel config fragments, package lists, the inner build
scripts), so an intentional edit to any of those also moves them.
"""

from __future__ import annotations

import pytest

from ltvm_pkg.target_config import TargetConfig

# (target, artifact, kernel, variant, expected)
GOLDEN = [
    ("rocky8", "container", None, None, "dfa0fc93d2774ebf"),
    ("rocky8", "kernel", None, None, "e62e0946be2d3db1"),
    ("rocky8", "image", None, None, "a8e3015b0529d2ab"),
    ("rocky9", "container", None, None, "74078a347fa114db"),
    ("rocky9", "kernel", None, None, "e3b0c2b2722bbc13"),
    ("rocky9", "image", None, None, "ca5391f9a18842d4"),
    ("rocky9-64k", "container", None, None, "feadf4dfdb439205"),
    ("rocky9-64k", "kernel", None, None, "786e9391c88aceba"),
    ("rocky9-64k", "image", None, None, "e594bb61b5fef402"),
    ("rocky10", "container", None, None, "5772bc2ecab8edab"),
    ("rocky10", "kernel", None, None, "5b2896dd9a4139a0"),
    ("rocky10", "image", None, None, "95023c8e93bccf5a"),
    ("rocky10-kasan", "container", None, None, "50983d9938573d4c"),
    ("rocky10-kasan", "kernel", None, None, "4848f25cde52c2d9"),
    ("rocky10-kasan", "image", None, None, "15281866c780a699"),
    ("rocky10-16k", "container", None, None, "b7cd3d5327b9ffbf"),
    ("rocky10-16k", "kernel", None, None, "3a6a533a067d32fa"),
    ("rocky10-16k", "image", None, None, "e189510cad7db383"),
    ("mainline", "container", None, None, "e6fd7dab0d44cf0f"),
    ("mainline", "kernel", None, None, "8ea1842834b0185a"),
    ("mainline", "image", None, None, "40c71d0c91409051"),
    ("ubuntu2404", "container", None, None, "2c7f220aea11959f"),
    ("ubuntu2404", "kernel", None, None, "5933c5ef6b054fd9"),
    ("ubuntu2404", "image", None, None, "ff3006d7f9517ca5"),
    ("ubuntu2604", "container", None, None, "533fa0e4688c385a"),
    ("ubuntu2604", "kernel", None, None, "48ef4e87db44825d"),
    ("ubuntu2604", "image", None, None, "8a65c017932bd38f"),
    ("ubuntu2604-server", "container", None, None, "476391a9d1630693"),
    ("ubuntu2604-server", "kernel", None, None, "94a49afd65d80d93"),
    ("ubuntu2604-server", "image", None, None, "d91108fbd9ea7044"),
    ("debian13", "container", None, None, "8bc7587fe4a5bc3f"),
    ("debian13", "kernel", None, None, "4b83d73a29d20d07"),
    ("debian13", "image", None, None, "b45313de31e90ee2"),
    ("opensuse156", "container", None, None, "d9f755295c83a19c"),
    ("opensuse156", "kernel", None, None, "930ab71dd34683ef"),
    ("opensuse156", "image", None, None, "07bbb14ff6114b02"),
    # A variant must not perturb the base hashes above, and must differ
    # from them.
    ("rocky9", "container", None, "mofed-24", "897e73ef429e7a75"),
    ("rocky9", "image", None, "mofed-24", "ea9b6141ea007023"),
    # An explicitly named kernel.
    ("rocky9", "kernel", "5.14-rhel9.5", None, "4b8cb32cd59e3ec8"),
    ("rocky9", "image", "5.14-rhel9.5", None, "d0871cebcad0cbfc"),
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
    assert tc.input_hash("kernel", extra=b"patchbytes") == "46805f93902a4dd5"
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
