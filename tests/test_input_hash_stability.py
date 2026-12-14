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
    ("rocky8", "container", None, None, "f4c47eb9eaee15b0"),
    ("rocky8", "kernel", None, None, "e62e0946be2d3db1"),
    ("rocky8", "image", None, None, "e71fbf8f6d477e19"),
    ("rocky9", "container", None, None, "0945951ffb14ddab"),
    ("rocky9", "kernel", None, None, "e3b0c2b2722bbc13"),
    ("rocky9", "image", None, None, "809ca760b7078e33"),
    ("rocky9-64k", "container", None, None, "3f77b553f13af02e"),
    ("rocky9-64k", "kernel", None, None, "786e9391c88aceba"),
    ("rocky9-64k", "image", None, None, "641de4d6ef1e0f48"),
    ("rocky10", "container", None, None, "54e8bdccbcf0ac2b"),
    ("rocky10", "kernel", None, None, "5b2896dd9a4139a0"),
    ("rocky10", "image", None, None, "6725d2e1db7b3246"),
    ("rocky10-kasan", "container", None, None, "f760157a5903ed34"),
    ("rocky10-kasan", "kernel", None, None, "4848f25cde52c2d9"),
    ("rocky10-kasan", "image", None, None, "ca5df6cdae6654d6"),
    ("rocky10-16k", "container", None, None, "f4a37bda25aa22fe"),
    ("rocky10-16k", "kernel", None, None, "3a6a533a067d32fa"),
    ("rocky10-16k", "image", None, None, "2ff7b0217318de87"),
    ("mainline", "container", None, None, "ee2b86e050178019"),
    ("mainline", "kernel", None, None, "b2761f096a61d976"),
    ("mainline", "image", None, None, "716a85d19eae7750"),
    ("ubuntu2404", "container", None, None, "0946dee742abb21d"),
    ("ubuntu2404", "kernel", None, None, "5933c5ef6b054fd9"),
    ("ubuntu2404", "image", None, None, "e003f8b641b37969"),
    ("ubuntu2604", "container", None, None, "b370f76a02489c46"),
    ("ubuntu2604", "kernel", None, None, "48ef4e87db44825d"),
    ("ubuntu2604", "image", None, None, "7583489628e1e9a6"),
    ("ubuntu2604-server", "container", None, None, "81fadcb284b57e0e"),
    ("ubuntu2604-server", "kernel", None, None, "94a49afd65d80d93"),
    ("ubuntu2604-server", "image", None, None, "0cfae35109cdb086"),
    ("debian13", "container", None, None, "af39106781d0f0b9"),
    ("debian13", "kernel", None, None, "4b83d73a29d20d07"),
    ("debian13", "image", None, None, "fa9cdca31ff4afdb"),
    ("opensuse156", "container", None, None, "139c2d5c7c1ab41d"),
    ("opensuse156", "kernel", None, None, "930ab71dd34683ef"),
    ("opensuse156", "image", None, None, "36e5bb350cbf48aa"),
    # A variant must not perturb the base hashes above, and must differ
    # from them.
    ("rocky9", "container", None, "mofed-24", "7628a186d8d1b89b"),
    ("rocky9", "image", None, "mofed-24", "794201c209277765"),
    # An explicitly named kernel.
    ("rocky9", "kernel", "5.14-rhel9.5", None, "4b8cb32cd59e3ec8"),
    ("rocky9", "image", "5.14-rhel9.5", None, "1df9d0c8f35bf225"),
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
