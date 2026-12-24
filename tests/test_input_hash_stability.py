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
    ("rocky8", "image", None, None, "5e0c216234fc8d7f"),
    ("rocky9", "container", None, None, "cfe920273a757480"),
    ("rocky9", "kernel", None, None, "a3c3b00b4d1a881f"),
    ("rocky9", "image", None, None, "9d622b5547394e68"),
    ("rocky9-64k", "container", None, None, "3f77b553f13af02e"),
    ("rocky9-64k", "kernel", None, None, "86eb045b262c1de9"),
    ("rocky9-64k", "image", None, None, "aa85c782d761343f"),
    ("rocky10", "container", None, None, "2f29f43e435a0ce3"),
    ("rocky10", "kernel", None, None, "7ec3795591624700"),
    ("rocky10", "image", None, None, "648edd698a9d5abd"),
    ("rocky10-kasan", "container", None, None, "f760157a5903ed34"),
    ("rocky10-kasan", "kernel", None, None, "70c3e9cded010b82"),
    ("rocky10-kasan", "image", None, None, "c19d3d6d5b73b5aa"),
    ("rocky10-16k", "container", None, None, "f4a37bda25aa22fe"),
    ("rocky10-16k", "kernel", None, None, "d29f35463f3e7546"),
    ("rocky10-16k", "image", None, None, "7101b2f64fc6a849"),
    ("rocky10-64k", "container", None, None, "52a5553156d0e8a7"),
    ("rocky10-64k", "kernel", None, None, "0cf4c854f411d3c3"),
    ("rocky10-64k", "image", None, None, "35d32628b6ca6b77"),
    ("mainline", "container", None, None, "f54bca5b4d147d50"),
    ("mainline", "kernel", None, None, "40acebeb08adba40"),
    ("mainline", "image", None, None, "9b587d71ee380fd7"),
    ("ubuntu2204", "container", None, None, "bcf920f6b1f9171e"),
    ("ubuntu2204", "kernel", None, None, "1fa66fb01226677d"),
    ("ubuntu2204", "image", None, None, "3f1b719543918f62"),
    ("ubuntu2404", "container", None, None, "d379e3034e4aa411"),
    ("ubuntu2404", "kernel", None, None, "6d7cd459c1dcd132"),
    ("ubuntu2404", "image", None, None, "98f6e9a6c56967fd"),
    ("ubuntu2604", "container", None, None, "0ae0916cc77fc4bd"),
    ("ubuntu2604", "kernel", None, None, "44aa2ae831d71470"),
    ("ubuntu2604", "image", None, None, "77c2a5cef949096d"),
    ("ubuntu2604-server", "container", None, None, "3f93d00f28098f4f"),
    ("ubuntu2604-server", "kernel", None, None, "39208e03e2be9cbf"),
    ("ubuntu2604-server", "image", None, None, "8a725b67733922d9"),
    ("debian13", "container", None, None, "f83f37725812a50b"),
    ("debian13", "kernel", None, None, "870592bbf14f16f1"),
    ("debian13", "image", None, None, "7de7b4e66b253672"),
    ("opensuse156", "container", None, None, "139c2d5c7c1ab41d"),
    ("opensuse156", "kernel", None, None, "0eae0abe8aeec999"),
    ("opensuse156", "image", None, None, "b76ed5caa7f06774"),
    ("opensuse160", "container", None, None, "daa532a99c56ce01"),
    ("opensuse160", "kernel", None, None, "05a048bc748c8c6f"),
    ("opensuse160", "image", None, None, "40e827fe9476a684"),
    # A variant must not perturb the base hashes above, and must differ
    # from them.
    ("rocky9", "container", None, "mofed-24", "043403c837b1857e"),
    ("rocky9", "image", None, "mofed-24", "f9093be4936e7ae9"),
    # An explicitly named kernel.
    ("rocky9", "kernel", "5.14-rhel9.5", None, "09e5f6c3e6629020"),
    ("rocky9", "image", "5.14-rhel9.5", None, "37f04f8825372d65"),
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
