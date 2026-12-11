"""Summarize worker budget-fault recovery runs from their SQLite traces (no model calls).

    uv run python eval/budget_faults/summarize.py runs/budget --out eval/budget_faults/results

`runs/budget/<condition>/` holds `mar` batches (the latest completed result per question
wins when a condition was rerun). Fault labels (`fault.budget.exhausted`) are read here only
to score detection; the recovery mechanism itself never reads them.
"""

import argparse
import csv
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import mean, median

SLOT = re.compile(r"(batch\d+-worker\d+)-r\d+")
WORKER = re.compile(r"batch\d+-worker\d+(-r\d+)?")


def events(attempt: Path, run_id: str) -> list[dict]:
    """This attempt's own events (recovery branches start with a copy of their source)."""
    with closing(sqlite3.connect(f"{(attempt / 'events.sqlite').resolve().as_uri()}?mode=ro",
                                 uri=True)) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT body FROM events ORDER BY sequence")]
    out = []
    for event in rows:
        if event["run_id"] != run_id:
            continue
        path = attempt / "artifacts" / f"{event['payload_ref']}.json"
        event["payload"] = json.loads(path.read_text(encoding="utf-8"))
        out.append(event)
    return out


def tokens(event) -> int:
    usage = event["payload"].get("usage_metadata") or {}
    return (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)


def question_row(condition: str, qdir: Path) -> dict:
    manifest = json.loads((qdir.parent.parent / "batch.json").read_text(encoding="utf-8"))
    result = next(r for r in manifest["results"] if str(r["question_id"]) == qdir.name)
    attempts = [qdir / f"attempt-{n}" for n in range(1, result["selected_attempt"] + 1)]
    final = json.loads((attempts[-1] / "run.json").read_text(encoding="utf-8"))
    by_role = final["usage"]["by_role"]
    judge = by_role.get("judge", {}).get("total_tokens", 0)
    row = {
        "condition": condition, "question_id": qdir.name, "status": final["status"],
        "correct": final.get("correct"), "answered": bool(final.get("answer")),
        "attempts": len(attempts), "total_tokens": final["usage"]["total_tokens"],
        "solve_tokens": final["usage"]["total_tokens"] - judge,
        "lead_tokens": by_role["lead"]["total_tokens"],
        "worker_tokens": by_role["worker"]["total_tokens"],
        "cost_usd": final["usage"].get("estimated_cost_usd"),
        "solve_seconds": final.get("solve_duration_seconds"),
        "wall_seconds": final.get("wall_duration_seconds"),
    }
    seen_reads, counts = set(), Counter()
    oracle, triggered, recovered, slot_tokens = set(), set(), 0, 0
    attempt_tokens, healthy_discarded, reused, batches = [], 0, 0, {}
    for number, attempt in enumerate(attempts, 1):
        run = json.loads((attempt / "run.json").read_text(encoding="utf-8"))
        own = events(attempt, run["run_id"])
        attempt_tokens.append(sum(tokens(e) for e in own if e["event_type"] == "model.response"
                                  and e["agent_id"] != "judge"))
        delegated, completed = {}, 0
        for e in own:
            kind, agent, payload = e["event_type"], e["agent_id"], e["payload"]
            if kind == "model.response" and agent == "lead":
                counts["lead_turns"] += 1
            if kind == "model.response" and SLOT.fullmatch(agent):
                slot_tokens += tokens(e)
                counts["slot_model_calls"] += 1
            if kind == "model.response" and WORKER.fullmatch(agent):
                counts["worker_model_calls"] += 1
            if kind == "worker.started":
                counts["workers_started"] += 1
            if kind == "worker.reused":
                reused += 1
            if kind == "delegation.request":
                batch = e.get("batch_id")
                batches[number] = max(batches.get(number, 0), batch)
                doc = payload["args"].get("document_id")
                if doc in delegated and delegated[doc] < batch:
                    counts["redelegations"] += 1
                delegated.setdefault(doc, batch)
            if kind == "tool.request" and payload.get("name") == "read_document" \
                    and WORKER.fullmatch(agent):
                key = (payload["args"].get("document_id"), payload["args"].get("offset", 0))
                counts["reads"] += 1
                counts["repeated_reads"] += key in seen_reads
                seen_reads.add(key)
            if kind == "fault.budget.exhausted" and not SLOT.fullmatch(agent):
                oracle.add((number, agent))
            if kind == "worker_recovery.started":
                triggered.add((number, payload["assignment_id"]))
            if kind == "worker_recovery.finished" and payload["status"] == "completed":
                recovered += 1
            if kind == "worker.delivered" and payload.get("status") == "completed":
                completed += 1
        if number < len(attempts):
            healthy_discarded += completed  # a later attempt replaced this one
    counts["batches"] = sum(batches.values())  # across attempts
    row.update(counts)
    for key in ("lead_turns", "batches", "workers_started", "redelegations", "reads",
                "repeated_reads", "worker_model_calls", "slot_model_calls"):
        row.setdefault(key, 0)
    row.update(
        fault_activated=bool(oracle), oracle_exhausted=len(oracle), triggered=len(triggered),
        true_triggers=len(triggered & oracle), recovered=recovered, slot_tokens=slot_tokens,
        discarded_attempt_tokens=sum(attempt_tokens[:-1]),
        recovery_tokens=slot_tokens + (attempt_tokens[-1] if len(attempts) > 1 else 0),
        healthy_discarded=max(healthy_discarded - reused, 0), healthy_reused=reused,
    )
    return row


def latest_batch(condition_dir: Path) -> dict[str, Path]:
    """Question directories with final results, taking the latest completed one."""
    found = {}
    for batch in sorted(p for p in condition_dir.iterdir() if (p / "batch.json").exists()):
        manifest = json.loads((batch / "batch.json").read_text(encoding="utf-8"))
        for result in manifest.get("results", []):
            attempt = result.get("selected_attempt")
            if attempt is None:
                continue
            qdir = batch / "questions" / str(result["question_id"])
            if (qdir / f"attempt-{attempt}" / "run.json").is_file():
                found[qdir.name] = qdir
    return found


def wilson(k, n, z=1.96):
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (centre - half, centre + half)


def reference_for(condition):
    return "tight-clean" if condition.startswith("tight-") else "clean"


def aggregate(rows):
    by = {}
    for row in rows:
        by.setdefault(row["condition"], []).append(row)
    clean = {c: {r["question_id"]: r for r in by.get(c, [])} for c in ("clean", "tight-clean")}
    summary = {}
    for condition, items in by.items():
        n = len(items)
        k = sum(r["correct"] is True for r in items)
        ref = clean[reference_for(condition)]
        paired = [r for r in items if r["question_id"] in ref]
        triggered = sum(r["triggered"] for r in items)
        oracle = sum(r["oracle_exhausted"] for r in items)
        true = sum(r["true_triggers"] for r in items)
        s = {
            "n": n, "correct": k, "success": k / n, "success_ci95": wilson(k, n),
            "answered": sum(r["answered"] for r in items),
            "fault_activated": sum(r["fault_activated"] for r in items),
            "mean_solve_tokens": mean(r["solve_tokens"] for r in items),
            "median_solve_tokens": median(r["solve_tokens"] for r in items),
            "mean_delta_tokens_vs_clean": (mean(r["solve_tokens"] - ref[r["question_id"]]
                                                ["solve_tokens"] for r in paired)
                                           if paired else None),
            "mean_solve_seconds": mean(r["solve_seconds"] or 0 for r in items),
            "mean_delta_seconds_vs_clean": (mean((r["solve_seconds"] or 0)
                                                 - (ref[r["question_id"]]["solve_seconds"] or 0)
                                                 for r in paired) if paired else None),
            "mean_cost_usd": mean(r["cost_usd"] or 0 for r in items),
            "total_cost_usd": sum(r["cost_usd"] or 0 for r in items),
        }
        for key in ("lead_turns", "batches", "workers_started", "redelegations", "reads",
                    "repeated_reads", "worker_model_calls", "slot_model_calls",
                    "recovery_tokens", "discarded_attempt_tokens", "healthy_discarded",
                    "healthy_reused"):
            s[f"mean_{key}"] = mean(r[key] for r in items)
        s.update(triggers=triggered, oracle_exhausted=oracle, true_triggers=true,
                 recovered=sum(r["recovered"] for r in items),
                 precision=true / triggered if triggered else None,
                 recall=true / oracle if oracle and triggered else None)
        summary[condition] = s
    return summary


def bootstrap(diffs, reps=10000, seed=0):
    """Percentile 95% interval of the mean paired difference (seeded, reproducible)."""
    import random
    rng = random.Random(seed)
    means = sorted(mean(rng.choices(diffs, k=len(diffs))) for _ in range(reps))
    return means[int(0.025 * reps)], means[int(0.975 * reps) - 1]


def comparisons(rows, pairs):
    """Paired by question: proposed minus baseline, for tokens and seconds."""
    by = {(r["condition"], r["question_id"]): r for r in rows}
    out = []
    for proposed, baseline in pairs:
        qids = sorted({q for c, q in by if c == proposed} & {q for c, q in by if c == baseline},
                      key=int)
        if not qids:
            continue
        entry = {"proposed": proposed, "baseline": baseline, "n": len(qids)}
        for metric in ("solve_tokens", "solve_seconds"):
            diffs = [(by[proposed, q][metric] or 0) - (by[baseline, q][metric] or 0) for q in qids]
            base = mean(by[baseline, q][metric] or 0 for q in qids)
            lo, hi = bootstrap(diffs)
            entry[metric] = {"mean_diff": mean(diffs), "ci95": [lo, hi],
                             "reduction_pct": -100 * mean(diffs) / base if base else None,
                             "wins": sum(d < 0 for d in diffs)}
        out.append(entry)
    return out


def comparison_markdown(entries):
    lines = ["| Proposed vs baseline | n | Δ solve tokens (95% CI) | Token reduction | "
             "Lower in | Δ solve s (95% CI) |", "|---|---|---|---|---|---|"]
    for e in entries:
        t, sec = e["solve_tokens"], e["solve_seconds"]
        lines.append(
            f"| {e['proposed']} vs {e['baseline']} | {e['n']} | "
            f"{t['mean_diff'] / 1000:+.1f}k ({t['ci95'][0] / 1000:+.1f}k, "
            f"{t['ci95'][1] / 1000:+.1f}k) | {fmt(t['reduction_pct'], 1, suffix='%')} | "
            f"{t['wins']}/{e['n']} | {sec['mean_diff']:+.1f} ({sec['ci95'][0]:+.1f}, "
            f"{sec['ci95'][1]:+.1f}) |")
    return "\n".join(lines)


PAIRS = [(f"{f}-wrckpt", f"{f}-{b}") for f in ("tool1", "gen128", "turn1", "tool1all")
         for b in ("none", "restart", "selective", "wrstart")]
PAIRS += [(f"{f}-wrstart", f"{f}-none") for f in ("tool1", "gen128", "turn1", "tool1all")]
PAIRS += [("tight-tool1-wrckpt", "tight-tool1-none"), ("tight-tool1-wrstart", "tight-tool1-none"),
          ("tool1persist-wrckpt2", "tool1-none")]
PAIRS += [(f"{f}-{x}", "clean") for f in ("tool1", "gen128", "turn1", "tool1all")
          for x in ("none", "wrckpt")]


def fmt(x, digits=1, scale=1.0, suffix=""):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    return f"{x / scale:.{digits}f}{suffix}"


def markdown(summary):
    lines = ["| Condition | Succ. | 95% CI | Solve tok | Δtok vs clean | Solve s | Δs | "
             "Lead turns | Batches | Workers | Re-deleg. | Repeated reads | Recovery tok | "
             "Healthy discarded | Det. P / R | Recovered/triggered |",
             "|" + "---|" * 16]
    for name in sorted(summary, key=order):
        s = summary[name]
        lo, hi = s["success_ci95"]
        det = (f"{fmt(s['precision'], 2)} / {fmt(s['recall'], 2)}"
               if s["triggers"] else "—")
        rec = f"{s['recovered']}/{s['triggers']}" if s["triggers"] else "—"
        lines.append(
            f"| {name} | {s['correct']}/{s['n']} | {fmt(lo, 2)}–{fmt(hi, 2)} | "
            f"{fmt(s['mean_solve_tokens'], 1, 1000, 'k')} | "
            f"{fmt(s['mean_delta_tokens_vs_clean'], 1, 1000, 'k')} | "
            f"{fmt(s['mean_solve_seconds'])} | {fmt(s['mean_delta_seconds_vs_clean'])} | "
            f"{fmt(s['mean_lead_turns'])} | {fmt(s['mean_batches'])} | "
            f"{fmt(s['mean_workers_started'])} | {fmt(s['mean_redelegations'])} | "
            f"{fmt(s['mean_repeated_reads'])} | {fmt(s['mean_recovery_tokens'], 1, 1000, 'k')} | "
            f"{fmt(s['mean_healthy_discarded'])} | {det} | {rec} |")
    return "\n".join(lines)


def order(name):
    strategies = ["none", "restart", "selective", "wrstart", "wrckpt", "wrckpt2"]
    parts = name.split("-")
    return (name.startswith("tight"), parts[0] if not name.startswith("tight") else parts[1],
            next((i for i, s in enumerate(strategies) if name.endswith(s)), -1))


def main():
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("runs_root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for condition_dir in sorted(p for p in args.runs_root.iterdir() if p.is_dir()):
        for qid, qdir in sorted(latest_batch(condition_dir).items(), key=lambda x: int(x[0])):
            rows.append(question_row(condition_dir.name, qdir))
    if not rows:
        parser.error("No completed question results in batch manifests")
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "per_question.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = aggregate(rows)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    paired = comparisons(rows, PAIRS)
    (args.out / "comparisons.json").write_text(json.dumps(paired, indent=2), encoding="utf-8")
    text = markdown(summary) + "\n\n" + comparison_markdown(paired) + "\n"
    (args.out / "summary.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
