"""The ``ltvm`` script as a module, for tests of the command line."""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
from typing import Any

LTVM = Path(__file__).resolve().parent.parent / "ltvm"


def load_ltvm() -> Any:
    """Load the script, which has no .py extension.  Each call makes a new
    module, so what one test file patches in it stays there."""
    loader = importlib.machinery.SourceFileLoader("ltvm", str(LTVM))
    spec = importlib.util.spec_from_loader("ltvm", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod
