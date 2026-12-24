# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test batch result aggregation and statistics.

Covers:
- pass_at_k calculation
- batch_results.json structure
- batch_summary.json structure
- Multi-trial aggregation
- Error handling

Task type coverage:
- T tasks: single/multi trial
- M tasks: sandbox flag + env_snapshot
- C tasks: user_agent_rounds
"""

import importlib.util
import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ce_runner.batch_resume import score_batch


def _finish(entries, tmp_path, trials, monkeypatch):
    from ce_runner import batch_runner
    from ce_runner.batch_resume import write_batch_checkpoint

    output = []
    monkeypatch.setattr(batch_runner, "log", output.append)
    monkeypatch.setattr(batch_runner, "detach_log_file", lambda: None)
    save = partial(
        write_batch_checkpoint, tmp_path, entries, task_meta={}, judge_model="fixture-judge",
        trials_per_task=trials, chunk_size=1, n_chunks=1,
    )
    batch_runner._finish_batch(
        entries, task_meta={}, trace_dir=str(tmp_path), trials=trials,
        chunk_size=1, n_chunks=1, parallel=1, save_checkpoint=save,
    )
    return output


def _completed_trial(task_id: str, number: int) -> dict[str, Any]:
    score = 0.2 if number == 1 else 0.9
    return {
        "task_id": task_id,
        "trial": {
            "trial": number,
            "task_score": score,
            "passed": score >= 0.75,
            "wall_time_s": 1.0,
        },
    }


@pytest.mark.parametrize("completion_order", [[2, 1], [3, 2, 1], [1, 2], [1]])
def test_trial_identity_survives_grading_completion_order(completion_order: list[int]) -> None:
    entries = [_completed_trial("task-a", number) for number in completion_order]
    task, = score_batch(entries, task_meta={}).results
    assert [trial["trial"] for trial in task["trials"]] == sorted(completion_order)
    assert {trial["trial"]: trial["task_score"] for trial in task["trials"]} == {
        number: (0.2 if number == 1 else 0.9) for number in completion_order
    }
    assert task["avg_score"] == pytest.approx(
        sum(entry["trial"]["task_score"] for entry in entries) / len(entries), abs=0.0001
    )
    assert [row["trial"]["trial"] for row in entries] == completion_order


def test_interleaved_tasks_keep_trial_labels_in_the_real_report(monkeypatch) -> None:
    scores = score_batch(
        [
            _completed_trial("task-b", 2),
            _completed_trial("task-a", 2),
            _completed_trial("task-b", 1),
            _completed_trial("task-a", 1),
        ],
        task_meta={tid: {"task_name": "fixture", "difficulty": "easy"} for tid in ("task-b", "task-a")},
    )
    data = scores.results
    assert [task["task_id"] for task in data] == ["task-b", "task-a"]
    path = Path(__file__).parents[1] / "scripts" / "summarize_results.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("fixture_summary", path)
    assert spec is not None and spec.loader is not None
    summary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(summary)
    rows = summary.build_table(data)
    label_index = rows[0].index("Trial")
    score_index = rows[0].index("Task Score")
    assert [(row[label_index], row[score_index]) for row in rows[1:]] == [
        ("#1", "0.20"),
        ("#2", "0.90"),
        ("#1", "0.20"),
        ("#2", "0.90"),
    ]
    assert scores.tasks_with_pass == 2
    assert scores.all_passed == 0


class TestPassAtK:
    """Test pass@k estimator."""

    def test_pass_at_k_all_pass(self):
        """All trials pass -> pass@k = 1.0."""
        from ce_runner.batch_runner import pass_at_k

        assert pass_at_k(5, 5, 1) == 1.0

    def test_pass_at_k_none_pass(self):
        """No trials pass -> pass@k = 0.0."""
        from ce_runner.batch_runner import pass_at_k

        assert pass_at_k(5, 0, 1) == 0.0

    def test_pass_at_k_partial(self):
        """Partial pass rate."""
        from ce_runner.batch_runner import pass_at_k

        result = pass_at_k(10, 5, 1)
        assert 0.0 < result < 1.0

    def test_pass_at_k_k_greater_than_n_minus_c(self):
        """k > n-c returns 1.0."""
        from ce_runner.batch_runner import pass_at_k

        # n=5, c=4, k=2 -> n-c=1 < k -> returns 1.0
        assert pass_at_k(5, 4, 2) == 1.0


@pytest.mark.parametrize(
    "trials, outcomes", [(1, [[True], [False]]), (2, [[True, False], [True, True]])]
)
def test_summary_files_and_console_share_single_draw_metric(tmp_path, trials, outcomes, monkeypatch):
    entries = []
    for task, passes in enumerate(outcomes):
        for trial, passed in enumerate(passes, 1):
            entry = _completed_trial(str(task), trial)
            entry["trial"].update(
                passed=passed,
                task_score=float(passed),
                completion=1,
                communication=1,
                robustness=1,
                safety=1,
            )
            entries.append(entry)
    output = _finish(entries, tmp_path, trials, monkeypatch)
    tasks = json.loads((tmp_path / "batch_results.json").read_text())
    checkpoint = json.loads((tmp_path / "batch_checkpoint.json").read_text())
    assert checkpoint["judge_model"] == "fixture-judge"
    summary = json.loads((tmp_path / "batch_summary.json").read_text())
    expected = sum(task["pass_at_1"] for task in tasks) / len(tasks)
    assert summary["mean_pass_at_1"] == expected
    assert summary["total_wall_time_s"] == len(entries)
    assert summary[f"pass_at_{trials}"] == sum(any(values) for values in outcomes)
    if trials == 2:
        assert "  pass@1: 75.0%" in output and "  pass@2: 2/2" in output
    else:
        assert output.count("  pass@1: 1/2") == 1


@pytest.mark.parametrize(
    "scores, average, passed",
    [([0.7499, 0.75, 0.75], 0.75, True), ([0.7499], 0.7499, False), ([0.75], 0.75, True)],
)
def test_average_status_matches_reported_score(tmp_path, scores, average, passed, monkeypatch):
    from ce_runner.batch_resume import write_batch_checkpoint

    entries = []
    for number, score in enumerate(scores, 1):
        entry = _completed_trial("boundary", number)
        entry["trial"].update(
            task_score=score, passed=score >= 0.75,
            completion=1, communication=1, robustness=1, safety=1,
        )
        entries.append(entry)

    # Compare the saved chunk with finalization of exactly the same trials.
    write_batch_checkpoint(
        tmp_path, entries, task_meta={"boundary": {}}, trials_per_task=len(scores),
        chunk_size=1, n_chunks=1,
    )
    checkpoint, = json.loads((tmp_path / "batch_results.json").read_text(encoding="utf-8"))

    output = _finish(entries, tmp_path, len(scores), monkeypatch)
    task, = json.loads((tmp_path / "batch_results.json").read_text())
    assert task["avg_score"] == average
    assert task["avg_passed"] is passed
    assert checkpoint == task
    row = next(line for line in output if line.strip().startswith("boundary "))
    assert row.split()[2] == ("PASS" if passed else "FAIL")


def test_batch_mean_uses_unrounded_task_scores(tmp_path, monkeypatch):
    entries = [_completed_trial(tid, 1) for tid in ("A", "B", "C")]
    for row, score in zip(entries, (0.74996, 0.75006, 0.75006)):
        row["trial"].update(
            task_score=score, passed=score >= 0.75,
            completion=1, communication=1, robustness=1, safety=1,
        )
    _finish(entries, tmp_path, 1, monkeypatch)
    tasks = json.loads((tmp_path / "batch_results.json").read_text())
    assert [task["avg_score"] for task in tasks] == [0.75, 0.7501, 0.7501]
    summary = json.loads((tmp_path / "batch_summary.json").read_text())
    assert summary["avg_score"] == 0.75


def test_checkpoint_scores_its_own_snapshot(tmp_path, monkeypatch):
    from ce_runner import batch_resume

    entries = [_completed_trial("T", 2), _completed_trial("T", 1)]
    payloads = {}

    def capture(path, payload):
        payloads[path.name] = payload
        if path.name == "batch_checkpoint.json":
            entries[0]["trial"]["task_score"] = 0

    monkeypatch.setattr(batch_resume, "atomic_write_json", capture)
    batch_resume.write_batch_checkpoint(
        tmp_path, entries, task_meta={"T": {}}, trials_per_task=2, chunk_size=1, n_chunks=1,
    )
    snapshot = payloads["batch_checkpoint.json"]["entries"]
    row, = payloads["batch_results.json"]
    assert [item["trial"]["trial"] for item in snapshot] == [2, 1]
    assert row["trials"][1] is snapshot[0]["trial"]
    assert row["trials"][1]["task_score"] == 0.9
    assert row["avg_score"] == 0.55
