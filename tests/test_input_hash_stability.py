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
    ("rocky8", "kernel", None, None, "10ba08f5e6f02bef"),
    ("rocky8", "image", None, None, "ce954ea6857f0ba3"),
    ("rocky9", "container", None, None, "cfe920273a757480"),
    ("rocky9", "kernel", None, None, "a3c3b00b4d1a881f"),
    ("rocky9", "image", None, None, "71ae1c50583ff981"),
    ("rocky9-64k", "container", None, None, "3f77b553f13af02e"),
    ("rocky9-64k", "kernel", None, None, "86eb045b262c1de9"),
    ("rocky9-64k", "image", None, None, "60cf2189c047b173"),
    ("rocky10", "container", None, None, "2f29f43e435a0ce3"),
    ("rocky10", "kernel", None, None, "7ec3795591624700"),
    ("rocky10", "image", None, None, "256644130dfed643"),
    ("rocky10-kasan", "container", None, None, "f760157a5903ed34"),
    ("rocky10-kasan", "kernel", None, None, "70c3e9cded010b82"),
    ("rocky10-kasan", "image", None, None, "c2675a49a6aa9c07"),
    ("rocky10-16k", "container", None, None, "f4a37bda25aa22fe"),
    ("rocky10-16k", "kernel", None, None, "d29f35463f3e7546"),
    ("rocky10-16k", "image", None, None, "80d34579312076ef"),
    ("mainline", "container", None, None, "ee2b86e050178019"),
    ("mainline", "kernel", None, None, "86d9d9e7607fe221"),
    ("mainline", "image", None, None, "512477aa92ea7d42"),
    ("ubuntu2404", "container", None, None, "9bfc6a0f162c9e27"),
    ("ubuntu2404", "kernel", None, None, "f2b11d8ac92921bd"),
    ("ubuntu2404", "image", None, None, "0021db2c2369b592"),
    ("ubuntu2604", "container", None, None, "0d839710510a28b2"),
    ("ubuntu2604", "kernel", None, None, "5a94b3d1016738bc"),
    ("ubuntu2604", "image", None, None, "d397c6d411a629fa"),
    ("ubuntu2604-server", "container", None, None, "d6c71fe309a8242c"),
    ("ubuntu2604-server", "kernel", None, None, "acd87dfc7964a6a5"),
    ("ubuntu2604-server", "image", None, None, "d8ec6f46919c3325"),
    ("debian13", "container", None, None, "f83f37725812a50b"),
    ("debian13", "kernel", None, None, "870592bbf14f16f1"),
    ("debian13", "image", None, None, "98011ef025168d21"),
    ("opensuse156", "container", None, None, "139c2d5c7c1ab41d"),
    ("opensuse156", "kernel", None, None, "0eae0abe8aeec999"),
    ("opensuse156", "image", None, None, "a0ba01fef89c161b"),
    ("opensuse160", "container", None, None, "daa532a99c56ce01"),
    ("opensuse160", "kernel", None, None, "05a048bc748c8c6f"),
    ("opensuse160", "image", None, None, "019f93ffbfef6bca"),
    # A variant must not perturb the base hashes above, and must differ
    # from them.
    ("rocky9", "container", None, "mofed-24", "043403c837b1857e"),
    ("rocky9", "image", None, "mofed-24", "6b8134395f33b2a5"),
    # An explicitly named kernel.
    ("rocky9", "kernel", "5.14-rhel9.5", None, "09e5f6c3e6629020"),
    ("rocky9", "image", "5.14-rhel9.5", None, "cca06cf8ff636e47"),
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
    assert tc.input_hash("kernel", extra=b"patchbytes") == "44a3d353b06f3fdb"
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
