"""WP9: worker_recovery after the oracle trigger vs after the detector trigger, per question.

Reads two Phase 2 sweeps (rows.jsonl): the oracle sweep (interrupt_on_fault="batch") and
the WP9 sweep (interrupt_on_fault="detected"), and compares each cell's worker_recovery
row against the pre-registered tolerances below. No API calls.

PRE-REGISTERED (fixed in this file before the detected sweep was run; see
results/detection_triggered_recovery.md for the justification of each number):

- Exact, per cell: the source attempt ended interrupted/fault_injected; on the detected
  source's own log the oracle and detector stop points coincide; grade bucket;
  workers_executed, workers_reused, workers_resumed, recover_calls.
- tokens_recovery, per cell: |detected - oracle| / mean(detected, oracle) <= 0.75.
- tokens_recovery, per mode: |mean detected - mean oracle| / mean oracle <= 0.25.
- tokens_recovery, direction: across all cells, detected > oracle in 6..14 of 20
  (two-sided sign test at alpha ~0.04 rejects at <=5 or >=15; ties dropped, bounds
  scaled to the untied count).
- Seconds: reported, no tolerance.

Usage: uv run python eval/tool_faults/detected_recovery_compare.py \
    [--oracle runs/phase2-tool-recovery/rows.jsonl] \
    [--detected runs/phase2-tool-recovery-detected/rows.jsonl] [--csv OUT.csv]
Markdown on stdout.
"""

import argparse
import csv
import importlib.util
import json
import math
import statistics
import sys
from pathlib import Path

TOKEN_CELL_TOLERANCE = 0.75
TOKEN_MEAN_TOLERANCE = 0.25
SIGN_ALPHA = 0.05
EXACT = ("grade_bucket", "workers_executed", "workers_reused", "workers_resumed",
         "recover_calls")
STRATEGY = "worker_recovery"

_spec = importlib.util.spec_from_file_location(
    "detected_trigger_check", Path(__file__).with_name("detected_trigger_check.py"))
trigger_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trigger_check)


def cells(path) -> dict[tuple[str, str], dict]:
    """(question_id, mode) -> the latest source and its worker_recovery row."""
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]
    out = {}
    for source in (r for r in rows if r["kind"] == "source"):
        strategy = next((r for r in rows if r["kind"] == "strategy"
                         and r["source_id"] == source["source_id"]
                         and r["strategy"] == STRATEGY), None)
        out[(source["question_id"], source["mode"])] = {"source": source, "strategy": strategy}
    return out


def deviation(a, b) -> float:
    return 0.0 if a == b else abs(a - b) / ((a + b) / 2)


def sign_bounds(n: int, alpha: float = SIGN_ALPHA) -> tuple[int, int]:
    """Largest k with two-sided P(X <= k) <= alpha under Binomial(n, 1/2): reject <= k or >= n-k."""
    k, tail = -1, 0.0
    for i in range(n + 1):
        tail += math.comb(n, i) / 2 ** n
        if 2 * tail > alpha:
            break
        k = i
    return k + 1, n - k - 1  # accepted range, inclusive


def compare(oracle_path, detected_path):
    oracle, detected = cells(oracle_path), cells(detected_path)
    missing = sorted(set(oracle) - set(detected))
    rows = []
    for key in sorted(oracle, key=lambda k: (k[1], int(k[0]))):
        if key in missing:
            continue
        o, d = oracle[key], detected[key]
        os_, ds_ = o["strategy"], d["strategy"]
        check = (trigger_check.check(d["source"]["attempt_dir"])
                 if d["source"].get("attempt_dir") else None)
        row = {"question_id": key[0], "mode": key[1],
               "source_interrupted": (d["source"]["outcome"] == "interrupted"
                                      and d["source"]["stop_reason"] == "fault_injected"),
               "stop_points_agree": bool(check and check["agree"])}
        for name, s in (("oracle", os_), ("detected", ds_)):
            s = s or {}
            for field in (*EXACT, "correct", "worker_model_calls", "tokens_recovery",
                          "seconds", "status"):
                row[f"{field}_{name}"] = s.get(field)
        row["source_seconds_oracle"] = o["source"].get("seconds")
        row["source_seconds_detected"] = d["source"].get("seconds")
        row["exact_ok"] = (row["source_interrupted"] and row["stop_points_agree"]
                           and ds_ is not None
                           and all(row[f"{f}_oracle"] == row[f"{f}_detected"] for f in EXACT))
        if ds_ is not None and ds_.get("tokens_recovery") is not None:
            row["token_dev"] = deviation(os_["tokens_recovery"], ds_["tokens_recovery"])
            row["token_ok"] = row["token_dev"] <= TOKEN_CELL_TOLERANCE
        else:
            row["token_dev"], row["token_ok"] = None, False
        rows.append(row)
    return rows, missing


def _mean(rows, field):
    values = [r[field] for r in rows if r[field] is not None]
    return statistics.fmean(values) if values else float("nan")


def report(rows, missing, out=sys.stdout):
    p = lambda *a: print(*a, file=out)  # noqa: E731
    p("| Q | Mode | Stop point = oracle | Correct o/d | Executed o/d | Reused o/d "
      "| Resumed o/d | Recover calls o/d | Worker calls o/d | tokens_recovery o/d | Dev "
      "| Seconds o/d | Source s o/d | Exact | Tokens |")
    p("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        pair = lambda f: f"{r[f + '_oracle']}/{r[f + '_detected']}"  # noqa: E731
        sec = lambda f: f"{r[f + '_oracle'] or 0:.1f}/{r[f + '_detected'] or 0:.1f}"  # noqa: E731
        dev = "—" if r["token_dev"] is None else f"{r['token_dev']:.0%}"
        p(f"| {r['question_id']} | {r['mode']} | {'yes' if r['stop_points_agree'] else 'NO'} "
          f"| {pair('correct')} | {pair('workers_executed')} | {pair('workers_reused')} "
          f"| {pair('workers_resumed')} | {pair('recover_calls')} | {pair('worker_model_calls')} "
          f"| {pair('tokens_recovery')} | {dev} | {sec('seconds')} | {sec('source_seconds')} "
          f"| {'pass' if r['exact_ok'] else 'FAIL'} | {'pass' if r['token_ok'] else 'FAIL'} |")
    p("")
    p("| Mode | Cells | Correct o/d | Exact pass | Token cell pass | Mean tokens_recovery o/d "
      "| Mean dev | Mean seconds o/d | Mean source s o/d |")
    p("|---|---|---|---|---|---|---|---|---|")
    verdicts = {}
    for mode in ("immediate", "timeout"):
        m = [r for r in rows if r["mode"] == mode]
        if not m:
            continue
        mo, md = _mean(m, "tokens_recovery_oracle"), _mean(m, "tokens_recovery_detected")
        mean_dev = abs(md - mo) / mo
        verdicts[mode] = mean_dev <= TOKEN_MEAN_TOLERANCE
        p(f"| {mode} | {len(m)} | {sum(bool(r['correct_oracle']) for r in m)}/"
          f"{sum(bool(r['correct_detected']) for r in m)} | {sum(r['exact_ok'] for r in m)}/{len(m)} "
          f"| {sum(r['token_ok'] for r in m)}/{len(m)} | {mo:,.0f}/{md:,.0f} | {mean_dev:.1%} "
          f"({'pass' if verdicts[mode] else 'FAIL'}) "
          f"| {_mean(m, 'seconds_oracle'):.1f}/{_mean(m, 'seconds_detected'):.1f} "
          f"| {_mean(m, 'source_seconds_oracle'):.1f}/{_mean(m, 'source_seconds_detected'):.1f} |")
    paired = [r for r in rows if r["tokens_recovery_detected"] is not None]
    higher = sum(r["tokens_recovery_detected"] > r["tokens_recovery_oracle"] for r in paired)
    lower = sum(r["tokens_recovery_detected"] < r["tokens_recovery_oracle"] for r in paired)
    low, high = sign_bounds(higher + lower)
    sign_ok = low <= higher <= high
    p("")
    p(f"Direction: detected > oracle in {higher} cells, < in {lower}, ties "
      f"{len(paired) - higher - lower}; accepted range {low}..{high} "
      f"({'pass' if sign_ok else 'FAIL'}).")
    if missing:
        p(f"Missing from the detected sweep: {', '.join(f'Q{q} {m}' for q, m in missing)}.")
    exact = sum(r["exact_ok"] for r in rows)
    token = sum(r["token_ok"] for r in rows)
    print(f"exact {exact}/{len(rows)}, token cells {token}/{len(rows)}, means "
          f"{verdicts}, sign {'pass' if sign_ok else 'FAIL'}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--oracle", type=Path, default=Path("runs/phase2-tool-recovery/rows.jsonl"))
    parser.add_argument("--detected", type=Path,
                        default=Path("runs/phase2-tool-recovery-detected/rows.jsonl"))
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args(argv)
    rows, missing = compare(args.oracle, args.detected)
    report(rows, missing)
    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
