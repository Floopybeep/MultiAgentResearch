# Experiment and decision log

Times are local (PST). Costs are estimates from configured rates and reported usage, not bills.

## 2026-12-06

- Audit: fast-forwarded to `origin/main` aea4217 and branched `kent/phase2-worker-recovery`.
  Baseline tests: 375 passed, 9 failed. The failures are pre-existing Windows path-length
  errors in `test_phase2_recovery_harness.py`.
- Phase 1 check: the local traces (`local_eval/results/eval-b90bb8a`) show 70/70 correct.
  The 6/10 and 4/10 figures in the brief have no traces here (see `repository_audit.md`).
- Decision: implement online, non-oracle worker recovery with two resume points (`start`,
  `last_checkpoint`) and recovery slots for reassignment. Dependency invalidation (candidate C)
  and a scheduler (candidate D policy) are not built; reasons in `recovery_design.md`.
- Added `persistent` to worker budget fault selection so that fault persistence can be
  varied without the recovery reading fault labels.
- Tests: 13 new scripted tests in `tests/integration/test_worker_recovery.py`. Two first-draft
  test scripts were wrong: one used an untargeted fault, which also hits the slots, and one
  exceeded its own generation cap. The scripts were fixed; the code was unchanged.
- Summarizer check: `summarize.py` on the Phase 1 traces reproduces the Phase 1 report
  (Δtok +13.9k for generation and +28.9k for tool, against clean).
- Viewer: recovery slots (`batchN-workerM-rK`) are placed in their batch column in both
  viewer copies.
- Pilot started: questions 6 and 25, conditions tool1-wrckpt, tool1-wrstart,
  gen128-wrckpt, turn1-wrckpt, tool1persist-wrckpt2, tool1-selective.
- Full suite after changes: 388 passed, 9 failed. These are the same 9 pre-existing
  Windows path failures, so there are no regressions.
- Pilot v1 (`--parallel 3`): **discarded**. 11 calls failed with HTTP 429 (`max_parallel_requests`,
  limit 7 per key; SDK retries are off), so 6 workers and one Lead call failed for reasons
  unrelated to the faults. Before deletion, its traces confirmed the mechanics: gen128 resumed
  before the truncated turn (1 turn and 1 read kept), tool1 resumed before the blocked call
  (no model call repeated), and `wrstart` also fired on a natural `worker_turn_limit` and
  hit it again with a fresh envelope (a non-injected trigger). Decision: run all conditions
  sequentially (`--parallel 1`, now the default).
- Pilot v2 started, sequential.
- Pilot v2 (sequential, 12 runs, ~$0.26, no 429s): 12/12 correct. Injected exhaustion
  was recovered in 8/8 transient assignments (wrckpt and wrstart). The persistent fault failed both
  slots with zero model calls and stopped at `max_attempts`. Natural `worker_turn_limit`
  was frequent: under wrckpt it costs nothing (stops at once); wrstart rescued one natural
  case using a fresh envelope. Decision: **no mechanism change** (the pilot showed no defect).
  Natural-limit salvage (e.g. a forced wrap-up turn) is left as future work, because it
  needs extra budget and would be a different method.
- Spend plan: about $0.022 per run, so about $5.7 for 260 runs. Run in two stages
  with a spend check in between.
- Main stage A started (sequential): clean, tight-clean, {tool1,gen128,turn1} ×
  {none,wrstart,wrckpt}, tight-tool1-{none,wrstart,wrckpt}.
- Stage A finished: 140 runs, about $1.43, zero 429s. Every condition scored 10/10. Every
  injected exhaustion was detected and recovered (P = R = 1.00, 50/50 recovered). Tight
  (one-batch) no-recovery also scored 10/10 at a lower cost than clean, so H4 is not supported
  on these questions. gen128 truncates the second worker turn, after a successful read.
- Stage B started: {tool1,gen128,turn1} × {restart,selective}, tool1all × all five,
  tool1persist-wrckpt2.
- Latency check: turn1-wrckpt was slower than turn1-wrstart (+3.5 s) despite fewer tokens.
  Per-call latency in that window was the highest of all conditions (0.88 s per 100 output
  tokens vs 0.70–0.79; mean call 3.43 s vs about 2.6 s), while resume places fewer calls on
  the critical path than restart. Conclusion: latency is confounded by endpoint load over
  time (conditions run sequentially at different times). Tokens are the primary measure.
- summarize.py now writes paired comparisons (per-question differences, seeded bootstrap
  95% CI, 10k resamples).
- Stage B finished. The main campaign totals 260 runs, about $2.89, zero 429s, all 10/10.
  Total spend including both pilots is about $3.3.
- Analysis: paired bootstrap CIs; checkpoint resume is indistinguishable from clean on
  every fault; fork overhead is a median of 47 ms. Section 4 of `results.md` was first written
  with hand-aggregated counts and then corrected from `summary.json` (138 triggers, not 108).
