"""Offline evaluator regressions; these fixtures are not experiment measurements."""

import csv
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "eval/delegation_faults/detection_eval.py"


def attempt(root, events, *, question="27"):
    directory = root / "batch" / "questions" / question / "attempt-1"
    artifacts = directory / "artifacts"
    artifacts.mkdir(parents=True)
    with sqlite3.connect(directory / "events.sqlite") as db:
        db.execute("CREATE TABLE events (sequence INTEGER PRIMARY KEY, body TEXT)")
        for index, (kind, assignment, seconds) in enumerate(events):
            event = {
                "event_type": kind, "event_id": f"event{index}", "run_id": question,
                "agent_id": assignment if kind == "worker.started" else "lead",
                "assignment_id": assignment, "payload_ref": f"payload{index}",
                "timestamp": f"2026-12-07T00:00:{seconds:06.3f}+00:00",
            }
            db.execute("INSERT INTO events VALUES (?, ?)", (index, json.dumps(event)))
            (artifacts / f"payload{index}.json").write_text(
                json.dumps({"assignment_id": assignment}), encoding="utf-8")
    return directory


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, check=False)


@pytest.mark.parametrize("events,expected", [
    ([("connection.dropped", "a", 1), ("delegation.retried", "a", 2)], (1, 1, 0)),
    ([("connection.dropped", "a", 1), ("delegation.retried", "b", 2)], (1, 0, 1)),
    ([("delegation.retried", "a", 1), ("connection.dropped", "a", 2)], (1, 0, 1)),
    ([("connection.dropped", "a", 1), ("delegation.retried", "a", 2),
      ("delegation.retried", "a", 3)], (1, 1, 1)),
    ([("connection.dropped", "a", 1)], (1, 0, 0)),
    ([("delegation.retried", "a", 1)], (0, 0, 1)),
])
def test_assignment_matching(tmp_path, events, expected):
    attempt(tmp_path, events)
    result = run(f"condition={tmp_path}")
    assert result.returncode == 0, result.stderr
    [row] = csv.DictReader(io.StringIO(result.stdout))
    assert tuple(int(row[key]) for key in ("injections", "detected", "false_positives")) == expected
    assert row["recall"] == f"{expected[1]}/{expected[0]}"


def test_both_faults_and_timing_preserve_csv_format(tmp_path):
    attempt(tmp_path, [
        ("connection.dropped", "a", 1), ("delegation.retried", "a", 2),
        ("worker.started", "b", 0), ("result.timed_out", "b", 3),
        ("result.retrieved", "b", 8),
    ])
    original = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = run(f"condition={tmp_path}")
    assert result.returncode == 0, result.stderr
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == original
    assert result.stdout == (
        "run,fault,injections,detected,recall,false_positives,median_gap_s,max_gap_s,"
        "median_dispatch_to_recovery_s\n"
        "condition,connection.dropped,1,1,1/1,0,1.00,1.00,\n"
        "condition,result.timed_out,1,1,1/1,0,5.00,5.00,8.00\n"
    )


@pytest.mark.parametrize("kind,recovery", [
    ("connection.dropped", "delegation.retried"),
    ("result.timed_out", "result.retrieved"),
])
@pytest.mark.parametrize("missing", [(0,), (1,), (0, 1)])
def test_missing_artifacts_cannot_match_unrelated_assignments(tmp_path, kind, recovery, missing):
    directory = attempt(tmp_path, [(kind, "a", 1), (recovery, "b", 2)])
    for index in missing:
        (directory / "artifacts" / f"payload{index}.json").unlink()
    result = run(f"condition={tmp_path}")
    assert result.returncode != 0
    assert result.stdout == ""
    assert f"payload{missing[0]}.json" in result.stderr


@pytest.mark.parametrize("payload", [{}, {"assignment_id": None}, {"assignment_id": ""},
                                     {"assignment_id": "  "}, {"assignment_id": 7}, []])
@pytest.mark.parametrize("index", [0, 1])
def test_invalid_assignment_ids_fail_on_either_event(tmp_path, payload, index):
    directory = attempt(tmp_path, [
        ("connection.dropped", "a", 1), ("delegation.retried", "a", 2),
    ])
    (directory / "artifacts" / f"payload{index}.json").write_text(json.dumps(payload))
    result = run(f"condition={tmp_path}")
    assert result.returncode != 0
    assert result.stdout == ""
    assert "invalid assignment_id" in result.stderr


@pytest.mark.parametrize("exists", [False, True])
def test_missing_or_empty_root_fails(tmp_path, exists):
    root = tmp_path / "input"
    if exists:
        root.mkdir()
    result = run(f"condition={root}")
    assert result.returncode != 0
    assert result.stdout == ""
    assert "no attempt databases" in result.stderr


def test_clean_run_reports_inspected_attempts(tmp_path):
    attempt(tmp_path, [("worker.started", "a", 0)])
    attempt(tmp_path, [("worker.started", "b", 0)], question="32")
    result = run(f"clean={tmp_path}")
    assert result.returncode == 0, result.stderr
    assert list(csv.DictReader(io.StringIO(result.stdout))) == []
    assert "clean: inspected 2 attempt database(s)" in result.stderr


def test_invalid_second_input_does_not_emit_partial_report(tmp_path):
    attempt(tmp_path, [("connection.dropped", "a", 1), ("delegation.retried", "a", 2)])
    result = run(f"valid={tmp_path}", f"missing={tmp_path / 'missing'}")
    assert result.returncode != 0
    assert result.stdout == ""
    assert "missing: no attempt databases" in result.stderr


def test_no_arguments_fails_with_usage():
    result = run()
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Usage:" in result.stderr


@pytest.mark.parametrize("argument", ["condition=", "=directory", "condition"])
def test_malformed_input_fails(argument):
    result = run(argument)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Detection evaluation failed:" in result.stderr
