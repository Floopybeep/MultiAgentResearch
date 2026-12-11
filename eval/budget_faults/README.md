# Worker budget faults: online recovery (Phase 2)

This directory holds the Phase 2 recovery study for the worker budget faults (generation,
tool-call and turn budgets). The mechanism is `worker_recovery` in
`src/multi_agent_research/graphs/worker.py` (see `configs/README.md#online-worker-recovery`).

| File | Content |
|---|---|
| `repository_audit.md` | What existed, who owns what, pre-existing test failures, the Phase 1 discrepancy |
| `related_work.md` | Verified literature, comparison table, BibTeX |
| `recovery_design.md` | Candidates A–E, the selected mechanism, hypotheses |
| `experimental_plan.md` | Questions, conditions, metrics and controls, fixed before the results |
| `experiment_log.md` | Chronological decisions, pilots and spend |
| `results.md` | Measured tables, figures and analysis |
| `final_report_section.tex` | Report section |
| `make_configs.py` → `configs/` | One config per condition, derived from `configs/baseline.yaml` |
| `run.py` | Sequential, resumable campaign runner around `mar` |
| `summarize.py` → `results/` | Per-question CSV, `summary.json`, `summary.md` from SQLite traces |
| `plot.py` → `results/figures/` | Figures from `summary.json` |

## Reproduce

From the repository root, with `OPENAI_API_KEY` and `OPENAI_BASE_URL` exported:

```bash
uv sync --locked
uv run pytest -q tests/integration/test_worker_recovery.py   # scripted, no credentials
uv run python eval/budget_faults/make_configs.py              # regenerate configs/
uv run python eval/budget_faults/run.py --set pilot           # questions 6, 25 (development)
uv run python eval/budget_faults/run.py --set main            # shared 10 × 26 conditions
uv run python eval/budget_faults/summarize.py runs/budget --out eval/budget_faults/results
uv run --with matplotlib python eval/budget_faults/plot.py eval/budget_faults/results
```

Run conditions sequentially (the default). The endpoint allows 7 parallel requests per key,
and SDK retries are off, so parallel conditions produce 429 failures that look like faults.
`run.py` skips questions whose final result is recorded in `batch.json`. An interrupted
source attempt alone does not complete a question: a rerun starts unfinished questions
in a new batch, preserving their old traces. The summarizer likewise uses only completed
question results. Traces stay under `runs/budget/` (gitignored).
