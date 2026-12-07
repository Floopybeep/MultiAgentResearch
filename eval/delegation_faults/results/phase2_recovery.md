# Phase 2: delegation fault recovery

Shared 10 questions, one run per condition. Full restart and batch replay start from the same
faulted attempt (`mar --full-restart`, then `batch_replay.py`); their totals include that attempt.
Online recovery is one `mar` run with `delegation_recovery: {enabled: true}`, otherwise the same config.
Assignment drop was rerun with all three strategies in one session on the current code, so its
seconds are comparable; result drop and an earlier assignment-drop run are from separate sessions.

| Fault | Strategy | Correct | Tokens, mean (median) | Redundant tokens | Seconds, mean |
|---|---|---|---|---|---|
| Assignment drop | Online recovery | 10/10 | 57.3k (51.0k) | 0 | 22.9 |
| Assignment drop | Batch replay | 10/10 | 77.7k (71.5k) | 16.8k | 26.6 |
| Assignment drop | Full restart | 10/10 | 85.4k (76.0k) | 22.0k | 26.7 |
| Result drop | Online recovery | 10/10 | 54.1k (50.3k) | 0 | 195.3 |
| Result drop | Batch replay | 10/10 | 105.7k (92.0k) | 49.0k | 197.7 |
| Result drop | Full restart | 10/10 | 117.8k (115.3k) | 54.1k | 200.6 |

First assignment-drop run (separate sessions; online recovery on a slower endpoint):

| Fault | Strategy | Correct | Tokens, mean (median) | Redundant tokens | Seconds, mean |
|---|---|---|---|---|---|
| Assignment drop | Online recovery | 10/10 | 64.8k (59.0k) | 0 | 36.5 |
| Assignment drop | Batch replay | 10/10 | 61.2k (60.4k) | 15.4k | 19.2 |
| Assignment drop | Full restart | 10/10 | 81.2k (76.8k) | 20.2k | 22.1 |

Redundant tokens: faulted-attempt work that is discarded and redone (full restart: the whole
faulted attempt; batch replay: everything after the pre-batch checkpoint, i.e. the Workers
that already ran in the faulted batch; online recovery: none, since each Worker runs once). Unlike totals, it does
not depend on the path the Lead takes after recovery.

Recovery triggered as expected: every dropped assignment was resent (14 retries for 14 drops in the same-session run, 15 for 15 in the first run) and every withheld result was retrieved (14/14); no failure reached the Lead.

## Findings

- Result drop: online retrieval needs no Worker reruns and roughly halves tokens vs batch replay
  (cheaper on 10/10 questions). Latency is unchanged: the 180 s timeout must elapse before the
  failure is observed.
- Assignment drop: online recovery reruns no Worker (batch replay reruns the delivered ones,
  16.8k redundant tokens per question). In the same-session run it used 57.3k vs 77.7k tokens
  (cheaper on 8/10) and 22.9 vs 26.6 s (faster on 6/10). In the first run, totals were within
  Lead variance (64.8k vs 61.2k), so the redundant-work gap is the more stable result.
- Both beat full restart, which discards the whole faulted attempt.

## Limitations

- All three strategies include grading in tokens and seconds. The same-session run used the
  corrected evaluator. For result drop and the first assignment-drop run, the original
  batch-replay evaluator left grading out of its seconds; it is added back from each replay's
  grading log (`replay_grading_seconds` in the CSV: 0 for exact match, 0.35 to 0.63 s for the
  LLM judge), without repeating those runs.
- Endpoint speed varied: in the same-session assignment-drop run, the median model call was
  2.9 s for online recovery vs 2.2 s (replay) and 1.8 s (restart), so its seconds understate
  online recovery's advantage. The first run's online recovery saw 3.8 s vs 1.9 s and its seconds
  are not comparable.
- One run per condition; totals include Lead variance after recovery. In the same-session
  online run, questions 95 and 251 failed on a natural Lead `ModelCallTimeout` before any
  delegation and were rerun; their rerun rows are used.

Per-question rows: `phase2_recovery.csv` (`run`: `same_session` or `first_run`).
