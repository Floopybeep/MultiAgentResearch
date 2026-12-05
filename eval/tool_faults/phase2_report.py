"""Phase 2 tool-fault recovery report: rows.jsonl to results/phase2_recovery.{csv,md}.

A pure transformation of what phase2_recovery.py recorded: no model call, no network,
no trace read. Laid out like eval/delegation_faults/results/phase2_recovery.md so the
two fault families read side by side; never pool their rows.

Usage, from the repository root:
    uv run python eval/tool_faults/phase2_report.py [--rows runs/phase2-tool-recovery/rows.jsonl]
"""

import argparse
import csv
import io
import json
import statistics
import sys
from pathlib import Path

DEFAULT_ROWS = Path("runs/phase2-tool-recovery/rows.jsonl")
DEFAULT_RESULTS = Path("eval/tool_faults/results")
STRATEGIES = ("no_recovery", "full_restart", "batch_replay", "batch_replay_cached",
              "worker_recovery", "worker_retry", "selective_recovery")
LABELS = {"no_recovery": "No recovery", "full_restart": "Full restart",
          "batch_replay": "Batch replay", "batch_replay_cached": "Cached batch replay",
          "worker_recovery": "Worker recovery", "worker_retry": "Worker retry",
          "selective_recovery": "PR15 selective replay"}
FAULTS = {"immediate": "Immediate denial", "timeout": "Timeout denial"}
# The scripted-fixture ordering the real sweep tests, cheapest first.
ORDER = ("worker_recovery", "batch_replay_cached", "batch_replay", "full_restart")
ANSWERING = (*ORDER, "selective_recovery")
BUCKETS = ("correct", "incorrect", "execution_failed", "ungradeable")
CSV_FIELDS = (
    "question_id", "mode", "strategy", "document_id", "source_id", "status", "stop_reason",
    "grade_bucket", "correct", "grade_method", "tokens_recovery", "redundant_tokens",
    "tokens_total", "judge_tokens", "workers_executed", "workers_reused", "workers_resumed",
    "worker_model_calls", "recover_calls", "cost_usd", "cost_estimated", "seconds",
    "source_tokens", "source_seconds", "skip_reason", "error",
)


def read_rows(path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _question_key(question_id: str):
    return (len(question_id), question_id)


def current(rows):
    """Each cell's latest source and the strategy rows recorded against that source.

    A --force rerun appends a new source; strategies from the older one are dropped,
    never mixed in, because the six must share one history.
    """
    sources = {}
    for row in rows:
        if row["kind"] == "source":
            sources[(row["question_id"], row["mode"])] = row
    by_source = {}
    for row in rows:
        if row["kind"] == "strategy":
            by_source[(row["source_id"], row["strategy"])] = row
    cells = sorted(sources.values(), key=lambda r: (list(FAULTS).index(r["mode"]),
                                                    _question_key(r["question_id"])))
    strategy_rows = [by_source[(s["source_id"], name)] for s in cells for name in STRATEGIES
                     if (s["source_id"], name) in by_source]
    return cells, strategy_rows


def csv_text(sources, rows) -> str:
    source_by_id = {s["source_id"]: s for s in sources}
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore",
                            lineterminator="\n")
    writer.writeheader()
    for row in rows:
        source = source_by_id[row["source_id"]]
        writer.writerow({**{key: row.get(key) for key in CSV_FIELDS},
                         "source_tokens": source.get("tokens"),
                         "source_seconds": round(source.get("seconds") or 0, 1),
                         "cost_usd": round(row.get("cost_usd") or 0, 6),
                         "seconds": round(row.get("seconds") or 0, 1)})
    return stream.getvalue()


def _k(value: float) -> str:
    return f"{value / 1000:.1f}k" if abs(value) >= 1000 else f"{value:.0f}"


def _mean(values):
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


# Endpoint exceptions recover() folds into a branch's "failed" status; anything else in
# a strategy row's `error` (a Worker timing out on the denied read, say) is its result.
API_ERRORS = ("APIError", "APIStatusError", "APIConnectionError", "APITimeoutError",
              "RateLimitError", "InternalServerError", "AuthenticationError",
              "BadRequestError", "PermissionDeniedError", "NotFoundError")


def harness_error(row) -> bool:
    """The harness or the endpoint broke the run, as opposed to the strategy's own result."""
    if row.get("status") == "error" or (row["kind"] == "source" and row.get("error")):
        return True
    return (row.get("error") or "").split(":")[0] in API_ERRORS


def _measured(rows):
    """Rows that measured the strategy, whatever it ended as: not skipped, no harness error."""
    return [r for r in rows if r["status"] != "skipped" and not harness_error(r)]


def no_answer(rows):
    """Measured strategy rows with no Lead answer; no recovery is unanswered by construction."""
    return [r for r in _measured(rows) if r["strategy"] != "no_recovery"
            and (r["strategy"] == "worker_retry" or r.get("grade_bucket") == "execution_failed")]


def _ending(row) -> str:
    return f"{row['status']}/{row['stop_reason'] or (row.get('error') or '-').split(':')[0]}"


def table(rows) -> list[str]:
    lines = ["| Fault | Strategy | Correct | Buckets c/i/x/u | Recovery tokens, mean (median) "
             "| Redundant tokens | Workers run / reused / resumed | Seconds, mean "
             "| Harness errors |",
             "|---|---|---|---|---|---|---|---|---|"]
    for mode, fault in FAULTS.items():
        for name in STRATEGIES:
            group = [r for r in rows if r["mode"] == mode and r["strategy"] == name
                     and r["status"] != "skipped"]
            if not group:
                continue
            measured = _measured(group)
            errors = len(group) - len(measured)
            if name == "worker_retry":
                correct = buckets = "n/a"
            else:
                tally = {b: sum(r.get("grade_bucket") == b for r in measured) for b in BUCKETS}
                correct = f"{tally['correct']}/{len(group)}"
                buckets = "/".join(str(tally[b]) for b in BUCKETS)
            recovery = [r["tokens_recovery"] for r in measured]
            workers = " / ".join(
                f"{_mean(r[key] for r in measured) or 0:.1f}"
                for key in ("workers_executed", "workers_reused", "workers_resumed"))
            lines.append(
                f"| {fault} | {LABELS[name]} | {correct} | {buckets} | "
                + (f"{_k(statistics.fmean(recovery))} ({_k(statistics.median(recovery))})"
                   if recovery else "-")
                + f" | {_k(_mean(r['redundant_tokens'] for r in measured) or 0)}"
                + f" | {workers} | {_mean(r['seconds'] for r in measured) or 0:.1f}"
                + f" | {errors} |"
            )
    return lines


def ordering(rows) -> dict[str, dict]:
    """Does worker_recovery < batch_replay_cached < batch_replay < full_restart hold?

    Checked on mean recovery tokens per mode, and strictly per question over the
    questions where all four strategies measured.
    """
    result = {}
    for mode in FAULTS:
        by_question = {}
        for r in _measured(rows):
            if r["mode"] == mode and r["strategy"] in ORDER:
                by_question.setdefault(r["question_id"], {})[r["strategy"]] = (
                    r["tokens_recovery"], r["redundant_tokens"])
        complete = {q: v for q, v in sorted(by_question.items(), key=lambda i: _question_key(i[0]))
                    if set(v) == set(ORDER)}
        if not complete:
            continue
        means = [statistics.fmean(v[name][0] for v in complete.values()) for name in ORDER]
        pairs = list(zip(ORDER, ORDER[1:]))
        strict = sum(all(v[a][0] < v[b][0] for a, b in pairs) for v in complete.values())
        reversals = {(a, b): [q for q, v in complete.items() if not v[a][0] < v[b][0]]
                     for a, b in pairs}
        result[mode] = {
            "means": dict(zip(ORDER, means)),
            "held_on_means": all(a < b for a, b in zip(means, means[1:])),
            "mean_breaks": [(a, b) for (a, b), ma, mb in zip(pairs, means, means[1:])
                            if not ma < mb],
            "strict": strict, "questions": len(complete), "reversals": reversals,
            # A reversal the cheaper-in-principle strategy redid no more source work in
            # comes from the path-dependent part: what the Lead did after recovery.
            "reversals_path_dependent": all(complete[q][a][1] <= complete[q][b][1]
                                            for (a, b), qs in reversals.items() for q in qs),
        }
    return result


def ordering_lines(claims) -> list[str]:
    chain = " < ".join(LABELS[name].lower() for name in ORDER)
    lines = [f"Ordering on recovery tokens, as measured on scripted fixtures: {chain}."]
    for mode, claim in claims.items():
        means = ", ".join(f"{LABELS[n].lower()} {_k(v)}" for n, v in claim["means"].items())
        pairwise = "; ".join(
            f"{LABELS[a].lower()} < {LABELS[b].lower()} {claim['questions'] - len(qs)}/"
            f"{claim['questions']}" + (f" (not {', '.join(f'Q{q}' for q in qs)})" if qs else "")
            for (a, b), qs in claim["reversals"].items())
        lines.append(
            f"- {FAULTS[mode]}: {'held' if claim['held_on_means'] else 'did not hold'} on means "
            f"({means}); strict on {claim['strict']}/{claim['questions']} questions. "
            f"Pairwise per question: {pairwise}."
        )
    broken = {pair for claim in claims.values() for pair in claim["mean_breaks"]}
    if broken == {("batch_replay", "full_restart")}:
        modes = ", ".join(FAULTS[m].lower() for m, c in claims.items() if c["mean_breaks"])
        lines.append(f"- On means the chain breaks only between batch replay and full restart "
                     f"({modes}). Both rerun every Worker in the faulted batch, so that swap is "
                     "Lead variance after recovery, not a strategy difference.")
    if claims and any(qs for c in claims.values() for qs in c["reversals"].values()) and all(
            c["reversals_path_dependent"] for c in claims.values()):
        lines.append("- In every per-question reversal, the strategy expected to be cheaper "
                     "redid no more source work (redundant tokens) than the other, so the "
                     "reversal is in the path-dependent part of recovery tokens.")
    return lines


def findings(rows, claims, worker_timeout=None) -> list[str]:
    """Statements read straight off the rows; interpretation is left to the author."""
    out = []
    for mode, fault in FAULTS.items():
        measured = [r for r in _measured(rows) if r["mode"] == mode]
        if not measured:
            continue
        restart = [r["tokens_recovery"] for r in measured if r["strategy"] == "full_restart"]
        means = {name: statistics.fmean(v) for name in ANSWERING
                 if (v := [r["tokens_recovery"] for r in measured if r["strategy"] == name])}
        if means and restart:
            cheapest = min(means, key=means.get)
            saving = 1 - means[cheapest] / statistics.fmean(restart) if any(restart) else 0
            out.append(f"{fault}: {LABELS[cheapest].lower()} spends the fewest recovery tokens "
                       f"({_k(means[cheapest])} mean, {saving:.0%} below full restart).")
        answered = {name: [r.get("grade_bucket") for r in measured if r["strategy"] == name]
                    for name in ANSWERING}
        tallies = {name: sum(b == "correct" for b in v) for name, v in answered.items() if v}
        answered = {name: buckets for name, buckets in answered.items() if buckets}
        if tallies and len({(tallies[n], len(v)) for n, v in answered.items()}) == 1:
            out.append(f"{fault}: every answering strategy graded {next(iter(tallies.values()))}"
                       f"/{len(next(iter(answered.values())))} correct; correctness is the "
                       "guardrail here, not the dependent variable.")
        elif tallies:
            out.append(f"{fault}: correct counts differ across strategies: "
                       + ", ".join(f"{LABELS[n].lower()} {c}" for n, c in tallies.items()) + ".")
        retry = [r for r in measured if r["strategy"] == "worker_retry"]
        if retry:
            stops = sorted({_ending(r) for r in retry})
            completed = sum(r["status"] == "completed" for r in retry)
            out.append(f"{fault}: worker retry completed {completed}/{len(retry)} "
                       f"(ended {', '.join(stops)}).")
        recovery = [r for r in measured if r["strategy"] == "worker_recovery"]
        waited = _mean(r["seconds"] for r in retry)
        if recovery and worker_timeout and waited is not None and waited >= worker_timeout:
            answered = sum(bool(r.get("answer")) for r in retry)
            correct = sum(r.get("grade_bucket") == "correct" for r in recovery)
            out.append(
                f"{fault}: worker retry spends {waited:.1f}s per question on average, the full "
                f"`worker_timeout_seconds: {worker_timeout:g}` wait, and answers "
                f"{answered}/{len(retry)}, against worker recovery's "
                f"{_mean(r['seconds'] for r in recovery):.1f}s and {correct}/{len(recovery)} "
                "correct.")
    return out


LIMITATIONS = (
    "One run per condition; totals include Lead variance after recovery.",
    "`recover()` restores the source attempt's final usage (`recovery.py:223`) and "
    "`_call_model` enforces `max_run_tokens` against that restored total (`runtime.py:125`). "
    "Full restart is therefore not a true from-scratch baseline: it inherits the faulted "
    "attempt's spend and has less headroom than a fresh run. This handicaps the ceiling "
    "baseline, so it understates rather than inflates the selective strategies' advantage.",
    "PR15 selective replay has a fresh token allowance; legacy replays retain the source "
    "usage. Compare recovery tokens and interpret token-limit outcomes with that difference.",
    "Raw branch totals (`tokens_total` in the CSV) are not comparable across strategies for "
    "the same reason; only recovery tokens are.",
    "Worker retry completing under `max_failures: 1` is not evidence the fault became "
    "transient: the worker's next read merely hits the cap. It is not retry succeeding. "
    "Under this sweep's `max_failures: null` the resumed read is denied again.",
    "Phase 1's headline null result stands: single-document denial did not move accuracy "
    "across 28 cells. All strategies grading identically correct is expected and is not "
    "evidence they are equivalent; cost is the dependent variable, correctness the guardrail.",
    "Redundant tokens are priced from the source attempt. The replay re-samples that work, "
    "so its re-execution need not cost the same; recovery tokens minus redundant tokens "
    "approximates, not measures, the forward work.",
    "Worker retry ends at the workers and has no Lead answer, so it is not graded.",
)


def _no_answer_line(rows) -> str:
    unanswered = no_answer(rows)
    groups = {}
    for r in unanswered:
        groups.setdefault((r["strategy"], r["mode"]), []).append(_ending(r))
    detail = "; ".join(
        f"{LABELS[s].lower()}, {mode}: "
        + ", ".join(f"{endings.count(e)} {e}" for e in sorted(set(endings)))
        for (s, mode), endings in groups.items())
    note = (" All are worker retry, which ends at the Workers and never reaches a Lead answer."
            if unanswered and {r["strategy"] for r in unanswered} == {"worker_retry"} else "")
    return (f"Strategy runs that ended without an answer: {len(unanswered)}"
            + (f" ({detail})." if detail else ".") + note
            + " These are results, measured in the table; no recovery, unanswered by "
            "construction, is not counted.")


def markdown(meta, sources, rows) -> str:
    failed = [r for r in [*sources, *rows] if harness_error(r)]
    not_exercised = [s for s in sources if s.get("outcome") == "not_exercised"]
    questions = sorted({s["question_id"] for s in sources}, key=_question_key)
    spend = sum(r.get("cost_usd") or 0 for r in [*sources, *rows])
    tokens = sum(s.get("tokens") or 0 for s in sources) + sum(
        (r.get("branch_tokens") or 0) + (r.get("judge_tokens") or 0) for r in rows)
    models = "; ".join(
        f"{role} `{m['model']}` at ${m['input_cost_per_million']} / "
        f"${m['output_cost_per_million']} per M input / output "
        f"(${m['cached_input_cost_per_million']} cached)"
        for role, m in meta["models"].items())
    served = sorted({name for s in sources for name in s.get("models_served") or []})
    tool_failure = meta["config"]["tool_failure"]
    measured = {(row["source_id"], row["strategy"]) for row in _measured(rows)}
    missing = [f"{LABELS[name]} {sum((s['source_id'], name) not in measured for s in sources)}"
               for name in STRATEGIES]
    lines = [
        "# Phase 2: tool-fault recovery",
        "",
        f"{len(questions)} shared questions, one run per condition. Each (question, mode) cell "
        "runs one source attempt with the question's section-6 target document denied "
        f"(`persistent: {str(tool_failure['persistent']).lower()}`, "
        f"`max_failures: {json.dumps(tool_failure['max_failures'])}`) and "
        f"`interrupt_on_fault: {tool_failure['interrupt_on_fault']}`, "
        f"`always_verify: {str(meta['config']['always_verify']).lower()}`; strategies "
        "then recover from that same stopped attempt.",
        "PR15 selective replay uses the automatic recovery selector and executor after "
        "the shared interruption; detection latency and detect_after are not measured.",
        "Missing strategy measurements: " + ", ".join(missing) + ".",
        "",
        f"Models: {models}." + (f" Endpoint reported: {', '.join(served)}." if served else ""),
        f"Config hash `{meta['config_hash'][:16]}`; questions {' '.join(questions)}; "
        f"sweep started {meta['created_at']} (UTC). Recorded spend ${spend:.4f} over "
        f"{tokens:,} tokens" + (f" (${spend / tokens * 1e6:.4f}/M)." if tokens else "."),
        "",
        _no_answer_line(rows),
        "",
        (f"**⚠ Harness/API errors: {len(failed)}** (see `error` in the CSV)."
         if failed else "**Harness/API errors: 0.**")
        + (f" Fault not exercised in {len(not_exercised)} cell(s), excluded: "
           + ", ".join(f"Q{s['question_id']} {s['mode']}" for s in not_exercised) + "."
           if not_exercised else ""),
        "",
        *table(rows),
        "",
        "Buckets: correct / incorrect / execution-failed / ungradeable, never collapsed. "
        "No recovery is the interrupted attempt itself, so it is execution-failed by "
        "construction.",
        "",
        "Recovery tokens: what the strategy alone spent (`tokens_recovery`), each recovery "
        "branch's recorded total minus the source usage `recover()` restored into it; grading "
        "is excluded (judge tokens are in the CSV). PR15 selective replay starts with fresh "
        "usage, so its branch total is already recovery-only.",
        "",
        "Redundant tokens: source-attempt work that is discarded and redone (full restart: "
        "the whole source attempt; batch replay: everything after the pre-batch checkpoint, "
        "i.e. every Worker in the faulted batch; cached batch replay: that, less the siblings "
        "served from the cache; PR15 selective replay uses its own selected cache; worker recovery and worker retry: each faulted Worker's calls "
        "after its denied read, where they resume; no recovery: none). Unlike totals, it does "
        "not depend on the path the Lead takes after recovery.",
        "",
        "Recovery tokens = re-execution of the redundant work + forward work the source "
        "attempt never reached (at least the Lead's reassessment, which "
        "`interrupt_on_fault: batch` always cuts off). Redundant tokens isolate the first "
        "term; the difference is the path-dependent part.",
        "",
        *ordering_lines(ordering(rows)),
        "",
        "## Findings",
        "",
        *[f"- {line}" for line in findings(rows, ordering(rows),
                                           meta["config"].get("worker_timeout_seconds"))],
        "",
        "## Limitations",
        "",
        *[f"- {line}" for line in LIMITATIONS],
        "",
        "Per-question rows: `phase2_recovery.csv`.",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=Path, default=DEFAULT_ROWS)
    parser.add_argument("--meta", type=Path, help="Defaults to meta.json beside --rows")
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    args = parser.parse_args(argv)
    meta = json.loads((args.meta or args.rows.with_name("meta.json")).read_text(encoding="utf-8"))
    sources, rows = current(read_rows(args.rows))
    if not sources:
        print(f"No source attempts in {args.rows}", file=sys.stderr)
        return 1
    args.results.mkdir(parents=True, exist_ok=True)
    (args.results / "phase2_recovery.csv").write_text(csv_text(sources, rows), encoding="utf-8")
    report = markdown(meta, sources, rows)
    (args.results / "phase2_recovery.md").write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
