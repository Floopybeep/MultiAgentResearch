"""WP9 offline check: where would interrupt_on_fault="detected" have stopped recorded attempts?

For each source attempt in a Phase 2 rows.jsonl (default: the oracle sweep), this replays
both trigger conditions over the attempt's own logged events, at every point where
finish_node runs, and reports the first point at which each one holds:

- oracle   ("batch"):    a tool.failure_injected has been logged;
- detected ("detected"): tool_fault_detection.detect() has flagged a read.

The detected condition is computed with run_events() and detect(), the exact functions the
runtime trigger calls, over the log the attempt actually wrote. No API calls.

finish_node runs at the end of the Lead node (right after the Lead's model.response) and
at the end of a joined batch (right before the Lead's next model.request, or the
attempt.interrupted that ends the run). Workers never run during a Lead node, so no
other candidate point can fall between an injection and its outcome.

Usage: uv run python eval/tool_faults/detected_trigger_check.py [ROWS_JSONL]
Markdown table on stdout; exits nonzero if any attempt disagrees or the oracle replay
does not reproduce the recorded stop.
"""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from multi_agent_research import selective
from multi_agent_research.config import RunConfig
from multi_agent_research.storage.artifacts import ArtifactStore
from multi_agent_research.tool_fault_detection import detect, run_events

DEFAULT_ROWS = Path("runs/phase2-tool-recovery/rows.jsonl")


def finish_points(events) -> list[int]:
    """Indices i such that finish_node evaluated its conditions over events[:i]."""
    points = set()
    for i, e in enumerate(events):
        if e["agent_id"] == "lead" and e["event_type"] == "model.response":
            points.add(i + 1)
        elif ((e["agent_id"] == "lead" and e["event_type"] == "model.request")
              or e["event_type"] == "attempt.interrupted"):
            points.add(i)
    return sorted(points)


def first_point(points, positions) -> int | None:
    first = min(positions, default=None)
    return None if first is None else next((p for p in points if p > first), None)


def check(attempt_dir) -> dict:
    root = Path(attempt_dir).resolve()
    run_id = selective.record(root, "run")["run_id"]
    timeout = RunConfig.model_validate(selective.record(root, "config")).call_timeout_seconds
    path = root / "events.sqlite"
    sealed = not path.with_name(path.name + "-wal").exists()
    with closing(sqlite3.connect(f"{path.as_uri()}?{'immutable=1' if sealed else 'mode=ro'}",
                                 uri=True)) as connection:
        events = run_events(connection, ArtifactStore(root / "artifacts"), run_id)
    index = {e["event_id"]: i for i, e in enumerate(events)}
    points = finish_points(events)
    injected = [i for i, e in enumerate(events) if e["event_type"] == "tool.failure_injected"]
    flagged = [index[s.event_id] for s in detect(events, timeout) if s.flagged]
    stopped = next((i for i, e in enumerate(events) if e["event_type"] == "attempt.interrupted"),
                   None)
    oracle, detected = first_point(points, injected), first_point(points, flagged)
    return {"oracle": oracle, "detected": detected, "stopped": stopped,
            "agree": oracle == detected, "reproduces": oracle == stopped,
            "injections": len(injected), "flags": len(flagged),
            "lag_events": None if None in (oracle, detected) else detected - oracle}


def main(argv) -> int:
    rows_path = Path(argv[0]) if argv else DEFAULT_ROWS
    rows = [json.loads(line) for line in rows_path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    sources = [r for r in rows if r["kind"] == "source" and r.get("attempt_dir")]
    print("| Q | Mode | Injections | Flagged reads | Oracle stop point | Detected stop point "
          "| Same point | Oracle replay = recorded stop |")
    print("|---|---|---|---|---|---|---|---|")
    bad = 0
    for row in sorted(sources, key=lambda r: (r["mode"], int(r["question_id"]))):
        c = check(row["attempt_dir"])
        bad += not (c["agree"] and c["reproduces"])
        print(f"| {row['question_id']} | {row['mode']} | {c['injections']} | {c['flags']} "
              f"| {c['oracle']} | {c['detected']} | {'yes' if c['agree'] else 'NO'} "
              f"| {'yes' if c['reproduces'] else 'NO'} |")
    print(f"\n{len(sources) - bad}/{len(sources)} attempts: detected stop point equals the "
          "oracle stop point, and the oracle replay reproduces the recorded stop.",
          file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
