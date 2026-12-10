"""WP8 detection check for read_document tool faults, from existing event logs (no API calls).

Detection = tool_fault_detection.detect(), which sees only tool.request/result/error/cancelled.
Ground truth = tool.failure_injected events, i.e. faults that fired, used only here.
Each injection is matched to the open read_document tool.request with its (agent,
document_id, offset), and through that request's tool_call_id to its outcome event.

Each events.sqlite is scored on its own run_id only. Recovery branches carry a copy of
their source log, which is scored once, in the source database.

Usage: python eval/tool_faults/detection_eval.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]
CSV on stdout; database counts and the miss / false-positive / cancellation cause
breakdowns on stderr.
"""
import csv
import json
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from multi_agent_research.tool_fault_detection import detect, seconds, verdicts

INJECTED = "tool.failure_injected"
OUTCOMES = ("tool.result", "tool.error", "tool.cancelled")
RESOLVE = {"tool.request", "tool.error", INJECTED, "worker.finished"}
WORKER = re.compile(r"batch\d+-worker\d+")


def _connect(path: Path):
    sealed = not path.with_name(path.name + "-wal").exists()
    return closing(sqlite3.connect(
        f"{path.resolve().as_uri()}?{'immutable=1' if sealed else 'mode=ro'}", uri=True))


def load_run(db) -> tuple[list[dict], dict] | None:
    """(own-run events with payloads where needed, config); None for a db with no events table."""
    db = Path(db)
    with _connect(db) as connection:
        if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            return None
        rows = [{**json.loads(b), "sequence": s} for s, b in connection.execute(
            "SELECT sequence, body FROM events ORDER BY sequence")]
        config = connection.execute("SELECT body FROM records WHERE key='config'").fetchone()
    if not rows:
        return None
    if config is None:
        raise ValueError(f"No config record in {db}")
    own = rows[-1]["run_id"]
    events = []
    for e in rows:
        if e["run_id"] != own:
            continue
        if e["event_type"] in RESOLVE:
            path = db.parent / "artifacts" / f"{e['payload_ref']}.json"
            e["payload"] = json.loads(path.read_text(encoding="utf-8"))
        else:
            e["payload"] = None
        events.append(e)
    return events, json.loads(config[0])


def ground_truth(events) -> list[dict]:
    """Every injection resolved to its exact read_document request and that request's outcome."""
    rows = []
    for i, inj in enumerate(events):
        if inj["event_type"] != INJECTED:
            continue
        p = inj["payload"]
        if p["agent"] != inj["agent_id"]:
            raise ValueError(f"Injection {inj['event_id']} payload agent differs from agent_id")
        # Model-supplied call IDs can repeat across workers and later turns. Runtime
        # outcomes point to the unique request event, so close that occurrence only.
        closed = {parent for e in events[:i] if e["event_type"] in OUTCOMES
                  for parent in e["parent_event_ids"]}
        open_requests = [
            e for e in events[:i]
            if e["event_type"] == "tool.request" and e["agent_id"] == p["agent"]
            and e["payload"]["name"] == "read_document"
            and e["payload"]["args"].get("document_id") == p["document_id"]
            and int(e["payload"]["args"].get("offset", 0)) == p["offset"]
            and e["event_id"] not in closed
        ]
        if len(open_requests) != 1:
            raise ValueError(f"Injection {inj['event_id']}: {len(open_requests)} open matching requests")
        request = open_requests[0]
        outcome = next((e for e in events[i:] if e["event_type"] in OUTCOMES
                        and e["agent_id"] == p["agent"]
                        and e["tool_call_id"] == request["tool_call_id"]
                        and request["event_id"] in e["parent_event_ids"]), None)
        rows.append({"injection": inj, "mode": p["mode"], "request": request, "outcome": outcome,
                     "parent_agrees": inj["parent_event_ids"][-1:] == [request["event_id"]]})
    return rows


def cancel_cause(events, cancelled, config) -> str:
    """Which enclosing deadline tore the read down. Evaluation only: reads later events."""
    agent = cancelled["agent_id"]
    finished = next((e for e in events if e["event_type"] == "worker.finished"
                     and e["agent_id"] == agent), None)
    if finished and str(finished["payload"].get("stop_reason", "")).startswith("TimeoutError"):
        return "worker deadline (worker_timeout_seconds)"
    since_start = seconds(cancelled["timestamp"]) - seconds(events[0]["timestamp"])
    if any(e["event_type"] == "recovery.finished" for e in events):
        if abs(since_start - config["worker_timeout_seconds"]) < 5:
            return "worker deadline in recovery replay (worker_timeout_seconds)"
    if abs(since_start - config["run_timeout_seconds"]) < 5:
        return "run deadline (run_timeout_seconds)"
    return "other"


def _fmt(values):
    return (f"{statistics.median(values):.2f}", f"{max(values):.2f}") if values else ("", "")


def _ratio(n, d):
    return f"{n}/{d}" if d else ""


def main(args):
    if not args:
        raise ValueError("Usage: detection_eval.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]")
    rows = defaultdict(lambda: defaultdict(list))
    causes = {"missed_injection": Counter(), "missed_assignment": Counter(),
              "fp_signal": Counter(), "fp_assignment": Counter(), "cancelled": Counter()}
    in_flight = defaultdict(list)
    parent_disagree = 0
    for a in args:
        label, root = a.split("=", 1)
        if not label or not root:
            raise ValueError("Each input requires a nonempty LABEL=RUN_DIR")
        databases = sorted(Path(root).rglob("events.sqlite"))
        if not databases:
            raise ValueError(f"{label}: no events.sqlite under {root}")
        used = skipped = 0
        for db in databases:
            loaded = load_run(db)
            if loaded is None:
                skipped += 1
                continue
            used += 1
            events, config = loaded
            signals = detect(events, config["call_timeout_seconds"])
            verdict = verdicts(signals)
            truth = ground_truth(events)
            tool_failure = config.get("tool_failure", {})  # absent in runs that predate it
            fault = tool_failure["mode"] if tool_failure.get("enabled") else "none"
            for t in truth:
                if t["mode"] != fault:
                    raise ValueError(f"{db}: injection mode {t['mode']} under config {fault}")
            r = rows[(label, fault)]
            r["databases"].append(1)
            by_outcome = {s.event_id: s for s in signals}
            injected_outcomes = set()
            positives = defaultdict(list)
            for t in truth:
                parent_disagree += not t["parent_agrees"]
                key = (t["injection"]["run_id"], t["injection"]["agent_id"])
                positives[key].append(t)
                outcome = t["outcome"]
                if outcome is None:
                    raise ValueError(f"{db}: injection {t['injection']['event_id']} has no outcome")
                injected_outcomes.add(outcome["event_id"])
                signal = by_outcome.get(outcome["event_id"])
                r["injections"].append(1)
                if signal and signal.flagged:
                    r["detected"].append(1)
                    r["gaps"].append(seconds(signal.timestamp) - seconds(t["injection"]["timestamp"]))
                    r[f"kind:{signal.kind}"].append(1)
                elif signal and signal.signal_class == "cancelled":
                    cause = cancel_cause(events, outcome, config)
                    r["cancelled"].append(1)
                    causes["cancelled"][(fault, cause)] += 1
                    causes["missed_injection"][(fault, f"outcome tool.cancelled, unresolved: {cause}")] += 1
                    in_flight[fault].append(signal.in_flight_s)
                else:
                    error = (outcome["payload"] or {}).get("error") if outcome["event_type"] == "tool.error" else ""
                    causes["missed_injection"][(fault, f"outcome {outcome['event_type']} {error}".strip())] += 1
            for s in signals:
                if s.flagged and s.event_id not in injected_outcomes:
                    r["fp_signals"].append(1)
                    causes["fp_signal"][(fault, s.kind)] += 1
            assignments = {(e["run_id"], e["agent_id"]) for e in events if WORKER.fullmatch(e["agent_id"])}
            seq = {e["event_id"]: e["sequence"] for e in events}
            finish_seq = {(e["run_id"], e["agent_id"]): e["sequence"] for e in events
                          if e["event_type"] == "worker.finished"}
            for key in assignments:
                r["assignments"].append(1)
                v = verdict.get(key)
                flagged = v is not None and v["status"] == "flagged"
                if key in positives:
                    r["positive"].append(1)
                    if flagged:
                        r["tp"].append(1)
                        first_injection = min(seconds(t["injection"]["timestamp"]) for t in positives[key])
                        r["assignment_gaps"].append(seconds(v["first"].timestamp) - first_injection)
                        # The oracle interrupt acts only after the batch joins, i.e. after
                        # worker.finished. A flag at or before that point arrives in time.
                        finished = finish_seq.get(key)
                        if finished is not None:
                            r["with_finish"].append(1)
                            if seq[v["first"].event_id] < finished:
                                r["flag_before_finish"].append(1)
                    else:
                        outcomes = sorted({t["outcome"]["event_type"] for t in positives[key]})
                        causes["missed_assignment"][(fault, "all injected reads ended " + "/".join(outcomes))] += 1
                elif flagged:
                    r["fp"].append(1)
                    causes["fp_assignment"][(fault, v["first"].kind)] += 1
                if v is not None and v["status"] == "unresolved":
                    r["cancel_only"].append(1)
        print(f"{label}: inspected {used} database(s), skipped {skipped} with no events",
              file=sys.stderr)
    if parent_disagree:
        raise ValueError(f"{parent_disagree} injections whose last parent is not the matched request")

    header = ("run", "fault", "injections", "detected", "recall", "false_positives",
              "median_gap_s", "max_gap_s", "detected_unavailable", "detected_deadline",
              "cancelled_unresolved", "assignments", "positive_assignments", "flagged_positive",
              "missed_assignments", "fp_assignments", "assignment_recall", "precision",
              "cancel_only_assignments", "median_assignment_gap_s", "max_assignment_gap_s",
              "flagged_before_worker_finished", "databases")
    totals = defaultdict(lambda: defaultdict(list))
    for (label, fault), r in rows.items():
        for k, v in r.items():
            totals[("all", fault)][k].extend(v)
    out = []
    for (label, fault), r in [*sorted(rows.items()), *sorted(totals.items())]:
        n = {k: len(v) for k, v in r.items() if k not in ("gaps", "assignment_gaps")}
        inj, det, tp, fp, pos = (n.get(k, 0) for k in ("injections", "detected", "tp", "fp", "positive"))
        out.append((label, fault, inj, det, _ratio(det, inj), n.get("fp_signals", 0), *_fmt(r["gaps"]),
                    n.get("kind:unavailable", 0), n.get("kind:deadline", 0), n.get("cancelled", 0),
                    n.get("assignments", 0), pos, tp, pos - tp, fp, _ratio(tp, pos),
                    _ratio(tp, tp + fp), n.get("cancel_only", 0), *_fmt(r["assignment_gaps"]),
                    _ratio(n.get("flag_before_finish", 0), n.get("with_finish", 0)),
                    n.get("databases", 0)))
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(out)
    for name, counter in causes.items():
        print(f"\n[{name}]", file=sys.stderr)
        for (fault, cause), count in sorted(counter.items()):
            print(f"  {fault}\t{count}\t{cause}", file=sys.stderr)
    for fault, values in sorted(in_flight.items()):
        values.sort()
        print(f"\n[cancelled in-flight seconds, {fault}] n={len(values)} min={values[0]:.2f} "
              f"median={statistics.median(values):.2f} max={values[-1]:.2f}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"Detection evaluation failed: {exc}", file=sys.stderr)
        sys.exit(1)
