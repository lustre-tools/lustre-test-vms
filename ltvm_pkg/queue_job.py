"""A suite queue's job, and queue.json's text to and from it."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(kw_only=True)
class Job:
    """An entry of queue.json's "jobs".

    vars(job) is that entry, in its order: a key that is not there reads
    as the default below, `del` takes one out, and one this ltvm does not
    know stays.  An older and a newer ltvm may take turns on one queue,
    so each must leave what the other wrote."""

    id: str
    # The SuiteSpec it was cut from, as the reports name it.
    tag: str = ""
    kind: str = ""
    shape: str = ""
    suite: str
    env: list[str] | None = None
    # Its subtests and those --only names; None when the suite runs whole.
    tests: list[str] | None = None
    only: list[str] | None = None
    except_: list[str] | None = None
    # Each subtest's estimate, in seconds.
    weights: dict[str, float] | None = None
    setup: float | None = None
    est: float = 0
    sources: dict[str, int] = field(default_factory=dict)
    placed: bool = False
    # A job of a suite that a subtest runs: {"suite", "subtest"} of that
    # subtest.  nested is "whole" when the subtest runs in one job.
    outer: dict[str, str] | None = None
    nested: str | None = None
    # pending, assigned (to vm), running, done or failed.
    state: str = "pending"
    attempts: list[dict[str, Any]] = field(default_factory=list)
    max_attempts: int | None = None
    # It needs a VM that has run no other job.
    fresh: bool | None = None
    # What `ltvm bisect` knows its run by.
    bisect: dict[str, Any] | None = None
    # `suite flake`'s: end the suite when one of these fails.
    stop_on_error: str | None = None

    # The rest are set on a job the plan has made: first the plan's own,
    # then the runner's.
    wall_factor: float | None = field(default=None, init=False)
    spread: float = field(default=0, init=False)
    left_out: list[str] | None = field(default=None, init=False)
    # It fills its targets, which are formatted after it.  An older ltvm
    # wrote fills.
    reformat: bool = field(default=False, init=False)
    fills: dict[str, list[str]] | None = field(default=None, init=False)
    order: list[str] | None = field(default=None, init=False)
    header_checks: dict[str, dict[str, str]] | None = field(
        default=None, init=False
    )
    fork_group: str = field(default="", init=False)
    fork_base: bool = field(default=False, init=False)
    fork_reason: str = field(default="", init=False)
    fork_fallback: bool = field(default=False, init=False)
    vm: str | None = field(default=None, init=False)
    evictions: int = field(default=0, init=False)
    disk_evictions: int = field(default=0, init=False)
    no_evict: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        # One not given is not in the entry; a null is, where it means
        # the whole suite.
        for key in [k for k, v in vars(self).items() if v is None]:
            if key not in ("tests", "only"):
                delattr(self, key)

    def use_ordinary_vm(self) -> None:
        """Do not fork it any more."""
        vars(self).pop("fork_group", None)
        self.fork_fallback = True

    @classmethod
    def from_dict(cls, entry: dict[str, Any]) -> Job:
        job = cls.__new__(cls)
        vars(job).update(
            {"except_" if k == "except" else k: v for k, v in entry.items()}
        )
        return job

    def as_dict(self) -> dict[str, Any]:
        return {
            "except" if k == "except_" else k: v for k, v in vars(self).items()
        }


def to_json(o: object) -> dict[str, Any]:
    """json.dumps()'s *default*, for what has jobs in it."""
    if isinstance(o, Job):
        return o.as_dict()
    raise TypeError(f"{type(o).__name__} is not JSON")


def dumps(state: dict[str, Any]) -> str:
    """queue.json's text for *state*."""
    return json.dumps(state, indent=1, default=to_json)


def read_state(path: Path) -> dict[str, Any]:
    """The state in a queue.json, its jobs as Job.  Raises OSError or
    ValueError."""
    state: dict[str, Any] = json.loads(path.read_text())
    if "jobs" in state:
        state["jobs"] = [Job.from_dict(j) for j in state["jobs"]]
    return state
