"""queue.json's jobs as Job and back: ltvm_pkg/queue_job.py."""

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg.queue_job import Job, dumps, read_state

# As another version may have written it: keys this one does not know, in
# its own order, and without some that this one writes.
_ENTRY: dict[str, Any] = {
    "id": "sanity.1of2",
    "newer": {"b": 1, "a": [None]},
    "suite": "sanity",
    "tests": ["1", "2"],
    "only": None,
    "except": ["2a"],
    "outer": None,
    "est": 60,
    "state": "running",
    "attempts": [{"vm": "q1", "ended": None}],
    "vm": "q1",
}


def _saved(tmp_path: Path, *jobs: dict[str, Any]) -> tuple[Path, str]:
    text = json.dumps({"version": 1, "jobs": jobs, "vms": []}, indent=1)
    path = tmp_path / "queue.json"
    path.write_text(text)
    return path, text


def test_a_state_is_written_as_it_was_read(tmp_path: Path) -> None:
    path, text = _saved(tmp_path, _ENTRY, {"id": "b", "suite": "b"})
    state = read_state(path)
    assert dumps(state) == text
    assert dumps({"jobs": [Job.from_dict(_ENTRY)]}) == json.dumps(
        {"jobs": [_ENTRY]}, indent=1
    )


def test_a_change_leaves_the_other_keys_where_they_are(tmp_path: Path) -> None:
    state = read_state(_saved(tmp_path, _ENTRY)[0])
    (job,) = state["jobs"]
    job.state = "done"
    job.except_ = []
    job.evictions += 1
    del job.vm
    (entry,) = json.loads(dumps(state))["jobs"]
    want = {**_ENTRY, "state": "done", "except": [], "evictions": 1}
    del want["vm"]
    assert list(entry.items()) == list(want.items())


def test_a_key_that_is_not_there_reads_as_its_default(tmp_path: Path) -> None:
    (job,) = read_state(_saved(tmp_path, {"id": "b", "suite": "b"})[0])["jobs"]
    assert job.shape == "" and job.setup is None and job.except_ is None
    assert job.evictions == 0 and not job.fork_group
    assert list(vars(job)) == ["id", "suite"]


def test_a_state_without_jobs(tmp_path: Path) -> None:
    path = tmp_path / "queue.json"
    path.write_text('{"config": {}}')
    assert read_state(path) == {"config": {}}


def test_a_new_job_writes_what_it_was_given() -> None:
    job = Job(id="a", suite="a", tests=None, except_=[], est=5, fresh=True)
    assert job.as_dict() == {
        **{"id": "a", "tag": "", "kind": "", "shape": "", "suite": "a"},
        **{"tests": None, "only": None, "except": [], "est": 5, "sources": {}},
        **{"placed": False, "state": "pending", "attempts": [], "fresh": True},
    }
    # What only the runner sets is not there until it does.
    assert "evictions" not in vars(job) and job.evictions == 0


def test_going_back_to_an_ordinary_vm_takes_the_group_out() -> None:
    job = Job(id="a", suite="a")
    job.fork_group = "g"
    job.use_ordinary_vm()
    job.use_ordinary_vm()
    entry = job.as_dict()
    assert "fork_group" not in entry and entry["fork_fallback"] is True


def test_only_jobs_are_added_to_json() -> None:
    with pytest.raises(TypeError, match="set is not JSON"):
        dumps({"jobs": [], "vms": {1}})
