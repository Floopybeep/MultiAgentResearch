"""Campaign completion follows final question records, not intermediate attempts."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(
        f"budget_{name}", ROOT / f"eval/budget_faults/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner, summary = load("run"), load("summarize")


def batch(condition, name, *, complete=False, attempt=1, status="completed"):
    root = condition / name
    question = root / "questions/27"
    for n in range(1, attempt + 1):
        folder = question / f"attempt-{n}"
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({
            "run_id": f"run-{n}", "status": status if n == attempt else "interrupted",
            "usage": {"total_tokens": 30, "by_role": {
                "lead": {"total_tokens": 10}, "worker": {"total_tokens": 20}}},
        }))
    results = [{"question_id": "27", "selected_attempt": attempt, "status": status}] \
        if complete else []
    (root / "batch.json").write_text(json.dumps({"results": results}))
    return question


@pytest.mark.parametrize("second_attempt_created", [False, True])
def test_interrupted_source_is_retried(tmp_path, monkeypatch, second_attempt_created):
    condition = tmp_path / "tool1-restart"
    question = batch(condition, "batch-1", status="interrupted")
    if second_attempt_created:
        (question / "attempt-2").mkdir()
    assert runner.finished(condition) == set()
    assert summary.latest_batch(condition) == {}
    calls = []

    def invoke(command, **kwargs):
        calls.append(command)
        return 0

    monkeypatch.setattr(runner.subprocess, "call", invoke)
    assert runner.run("tool1-restart", ["27"], tmp_path) == ("tool1-restart", "exit 0", 1)
    assert calls[0][calls[0].index("--question-ids") + 1] == "27"


@pytest.mark.parametrize("status", ["completed", "failed", "budget_exhausted"])
def test_final_results_are_kept_even_without_a_successful_answer(tmp_path, status):
    condition = tmp_path / "condition"
    question = batch(condition, "batch-1", complete=True, status=status)
    assert runner.finished(condition) == {"27"}
    assert summary.latest_batch(condition) == {"27": question}


def test_latest_completed_result_and_selected_attempt_win(tmp_path, monkeypatch):
    condition = tmp_path / "condition"
    old = batch(condition, "batch-1", complete=True)
    new = batch(condition, "batch-2", status="interrupted")
    (new / "attempt-2").mkdir()
    assert summary.latest_batch(condition) == {"27": old}

    final = json.loads((old / "attempt-1/run.json").read_text())
    final["run_id"] = "new-final"
    (new / "attempt-2/run.json").write_text(json.dumps(final))
    (new.parent.parent / "batch.json").write_text(json.dumps({"results": [
        {"question_id": "27", "selected_attempt": 2, "status": "completed"},
    ]}))
    (new / "attempt-3").mkdir()  # An unfinished directory is not a final result.
    assert summary.latest_batch(condition) == {"27": new}
    monkeypatch.setattr(summary, "events", lambda *args: [])
    row = summary.question_row("condition", new)
    assert row["status"] == "completed"
    assert row["attempts"] == 2


def test_summary_rejects_campaign_with_no_final_results(tmp_path):
    batch(tmp_path / "runs/condition", "batch-1", status="interrupted")
    out = tmp_path / "report"
    process = subprocess.run(
        [sys.executable, str(ROOT / "eval/budget_faults/summarize.py"),
         str(tmp_path / "runs"), "--out", str(out)], capture_output=True, text=True,
    )
    assert process.returncode == 2
    assert "No completed question results" in process.stderr
    assert not out.exists()
