# Phase 2: tool-fault recovery

10 shared questions, one run per condition. Each (question, mode) cell runs one source attempt with the question's section-6 target document denied (`persistent: true`, `max_failures: null`) and `interrupt_on_fault: batch`, `always_verify: false`; all six strategies then recover from that same stopped attempt.

Models: lead `api-glm-5.3-flash` at $0.15 / $0.5 per M input / output ($0.03 cached); worker `api-glm-5.3-flash` at $0.15 / $0.5 per M input / output ($0.03 cached); judge `api-glm-5.3-flash` at $0.15 / $0.5 per M input / output ($0.03 cached). Endpoint reported: api-glm-5.3-flash.
Config hash `172f1893352cb222`; questions 27 32 89 94 95 104 114 224 251 271; sweep started 2026-12-03T02:18:24+00:00 (UTC). Recorded spend $0.6144 over 4,157,562 tokens ($0.1478/M).

Strategy runs that ended without an answer: 20 (worker retry, immediate: 10 budget_exhausted/worker_turn_limit; worker retry, timeout: 10 failed/TimeoutError). All are worker retry, which ends at the Workers and never reaches a Lead answer. These are results, measured in the table; no recovery, unanswered by construction, is not counted.

**Harness/API errors: 0.**

| Fault | Strategy | Correct | Buckets c/i/x/u | Recovery tokens, mean (median) | Redundant tokens | Workers run / reused / resumed | Seconds, mean | Harness errors |
|---|---|---|---|---|---|---|---|---|
| Immediate denial | No recovery | 0/10 | 0/0/10/0 | 0 (0) | 0 | 0.0 / 0.0 / 0.0 | 0.0 | 0 |
| Immediate denial | Full restart | 10/10 | 10/0/0/0 | 48.6k (46.8k) | 39.9k | 2.5 / 0.0 / 0.0 | 12.7 | 0 |
| Immediate denial | Batch replay | 10/10 | 10/0/0/0 | 52.5k (46.8k) | 34.6k | 2.5 / 0.0 / 0.0 | 11.2 | 0 |
| Immediate denial | Cached batch replay | 10/10 | 10/0/0/0 | 24.8k (23.2k) | 10.3k | 1.1 / 1.4 / 0.0 | 7.6 | 0 |
| Immediate denial | Worker recovery | 10/10 | 10/0/0/0 | 21.4k (15.7k) | 8.4k | 0.1 / 2.4 / 1.0 | 7.3 | 0 |
| Immediate denial | Worker retry | n/a | n/a | 8.4k (8.3k) | 8.4k | 0.0 / 0.0 / 1.0 | 2.4 | 0 |
| Timeout denial | No recovery | 0/10 | 0/0/10/0 | 0 (0) | 0 | 0.0 / 0.0 / 0.0 | 0.0 | 0 |
| Timeout denial | Full restart | 10/10 | 10/0/0/0 | 65.0k (61.1k) | 47.4k | 2.6 / 0.0 / 0.0 | 20.6 | 0 |
| Timeout denial | Batch replay | 10/10 | 10/0/0/0 | 52.9k (46.5k) | 32.0k | 2.3 / 0.0 / 0.0 | 14.8 | 0 |
| Timeout denial | Cached batch replay | 10/10 | 10/0/0/0 | 26.9k (24.5k) | 5.9k | 1.1 / 1.2 / 0.0 | 12.1 | 0 |
| Timeout denial | Worker recovery | 10/10 | 10/0/0/0 | 23.0k (21.8k) | 4.0k | 0.1 / 2.2 / 1.0 | 8.6 | 0 |
| Timeout denial | Worker retry | n/a | n/a | 4.0k (4.0k) | 4.0k | 0.0 / 0.0 / 1.0 | 180.1 | 0 |

Buckets: correct / incorrect / execution-failed / ungradeable, never collapsed. No recovery is the interrupted attempt itself, so it is execution-failed by construction.

Recovery tokens: what the strategy alone spent (`tokens_recovery`), each recovery branch's recorded total minus the source usage `recover()` restored into it; grading is excluded (judge tokens are in the CSV).

Redundant tokens: source-attempt work that is discarded and redone (full restart: the whole source attempt; batch replay: everything after the pre-batch checkpoint, i.e. every Worker in the faulted batch; cached batch replay: that, less the siblings served from the cache; worker recovery and worker retry: each faulted Worker's calls after its denied read, where they resume; no recovery: none). Unlike totals, it does not depend on the path the Lead takes after recovery.

Recovery tokens = re-execution of the redundant work + forward work the source attempt never reached (at least the Lead's reassessment, which `interrupt_on_fault: batch` always cuts off). Redundant tokens isolate the first term; the difference is the path-dependent part.

Ordering on recovery tokens, as measured on scripted fixtures: worker recovery < cached batch replay < batch replay < full restart.
- Immediate denial: did not hold on means (worker recovery 21.4k, cached batch replay 24.8k, batch replay 52.5k, full restart 48.6k); strict on 6/10 questions. Pairwise per question: worker recovery < cached batch replay 10/10; cached batch replay < batch replay 9/10 (not Q104); batch replay < full restart 7/10 (not Q94, Q224, Q271).
- Timeout denial: held on means (worker recovery 23.0k, cached batch replay 26.9k, batch replay 52.9k, full restart 65.0k); strict on 6/10 questions. Pairwise per question: worker recovery < cached batch replay 10/10; cached batch replay < batch replay 8/10 (not Q104, Q224); batch replay < full restart 8/10 (not Q32, Q94).
- On means the chain breaks only between batch replay and full restart (immediate denial). Both rerun every Worker in the faulted batch, so that swap is Lead variance after recovery, not a strategy difference.
- In every per-question reversal, the strategy expected to be cheaper redid no more source work (redundant tokens) than the other, so the reversal is in the path-dependent part of recovery tokens.

## Findings

- Immediate denial: worker recovery spends the fewest recovery tokens (21.4k mean, 56% below full restart).
- Immediate denial: every answering strategy graded 10/10 correct; correctness is the guardrail here, not the dependent variable.
- Immediate denial: worker retry completed 0/10 (ended budget_exhausted/worker_turn_limit).
- Timeout denial: worker recovery spends the fewest recovery tokens (23.0k mean, 65% below full restart).
- Timeout denial: every answering strategy graded 10/10 correct; correctness is the guardrail here, not the dependent variable.
- Timeout denial: worker retry completed 0/10 (ended failed/TimeoutError).
- Timeout denial: worker retry spends 180.1s per question on average, the full `worker_timeout_seconds: 180` wait, and answers 0/10, against worker recovery's 8.6s and 10/10 correct.

## Limitations

- One run per condition; totals include Lead variance after recovery.
- `recover()` restores the source attempt's final usage (`recovery.py:223`) and `_call_model` enforces `max_run_tokens` against that restored total (`runtime.py:125`). Full restart is therefore not a true from-scratch baseline: it inherits the faulted attempt's spend and has less headroom than a fresh run. This handicaps the ceiling baseline, so it understates rather than inflates the selective strategies' advantage.
- Raw branch totals (`tokens_total` in the CSV) are not comparable across strategies for the same reason; only recovery tokens are.
- Worker retry completing under `max_failures: 1` is not evidence the fault became transient: the worker's next read merely hits the cap. It is not retry succeeding. Under this sweep's `max_failures: null` the resumed read is denied again.
- Phase 1's headline null result stands: single-document denial did not move accuracy across 28 cells. All strategies grading identically correct is expected and is not evidence they are equivalent; cost is the dependent variable, correctness the guardrail.
- Redundant tokens are priced from the source attempt. The replay re-samples that work, so its re-execution need not cost the same; recovery tokens minus redundant tokens approximates, not measures, the forward work.
- Worker retry ends at the workers and has no Lead answer, so it is not graded.

Per-question rows: `phase2_recovery.csv`.
