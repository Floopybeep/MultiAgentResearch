# Detection check for `read_document` tool faults (WP8)

Phase 2 recovery is triggered by the oracle: `graphs/research.py` (`finish_node`) interrupts when
`runtime.injected_faults` holds a `tool.failure_injected`. This check asks whether the same faults can be
found from observable execution traces alone.

The detector (`src/multi_agent_research/tool_fault_detection.py`) reads only `tool.request`, `tool.result`, `tool.error` and
`tool.cancelled`. Every other event type, including `tool.failure_injected`, is dropped before any field is
read. The detector works one event at a time, so its verdict on event E uses only E and earlier events. It
has two signal classes, reported separately:

- **error** (flagged): a `read_document` `tool.error` that is `ToolUnavailableError`, or a `TimeoutError`
  whose `duration_seconds` reached the run's configured `call_timeout_seconds`.
- **cancelled** (recorded, not flagged): a `read_document` `tool.cancelled`. See Cancellation.

No other `read_document` error is flagged (`PermissionError`, `ValueError`, `ValidationError`, `OSError`,
`DocumentQuarantined`, a `TimeoutError` before the deadline).

Ground truth is a fault that fired (`tool.failure_injected`), not one that was configured. The
evaluator (`detection_eval.py`) uses it only for scoring. It matches each injection to the open
`read_document` request with the same (agent, `document_id`, offset), and then follows that request's
`tool_call_id` to its outcome. All 1721 matches agree with the injection's last parent event. The script reads existing logs and
makes no API calls.

## Result

The unit is the **worker assignment** (one `batchN-workerM` in one run). An assignment is positive if at
least one injection fired in it. It is a true positive if the detector flagged it, a miss if not, and a
false positive if it was flagged with no injection. All 645 event databases under `runs/` are included. Each
database is scored on its own `run_id` only: recovery branches carry a copy of their source log, and that
copy is scored once, in the source database.

| Fault | Assignments | Positive | Detected | Missed | False positives | Recall | Precision | Injection to detection (median / max) |
|---|---|---|---|---|---|---|---|---|
| immediate | 436 | 297 | 297 | 0 | 0 | 297/297 | 297/297 | 0.00 s / 0.04 s |
| timeout | 177 | 116 | 116 | 0 | 0 | 116/116 | 116/116 | 60.00 s / 60.02 s |
| none (fault off) | 1048 | 0 | — | — | 0 | — | — | — |

Per injection, in the columns of `eval/delegation_faults/results/detection.csv`:

| Run | Fault | Injections | Detected | Recall | False positives | Injection to detection (median / max) |
|---|---|---|---|---|---|---|
| all | immediate | 1367 | 1367 | 1367/1367 | 0 | 0.00 s / 0.04 s |
| all | timeout | 354 | 238 | 238/354 | 0 | 60.00 s / 60.02 s |

The other 116 timeout injections are not missed assignments. They ended in `tool.cancelled`, which the
detector leaves unresolved. Every one of them is in an assignment already flagged by an earlier
error-class signal. `results/detection.csv` breaks both tables down by run tree.

**Unit.** Yuxin's `detection_eval.py` counts injection events (`inj += 1` per injection, and one false
positive per unmatched recovery event). It does not count assignments. The per-injection table above is the
one that stacks with hers. Her exp3–exp5 traces are not in this checkout, so I could not check whether her
assignments each had at most one injection. If they did, her numbers are the same in both units. Ours are
not: there are 1367 immediate injections over 297 assignments.

## Timing

Detection latency is the headline, and it is the analogue of the delegation contrast (0 s assignment drop
vs ~170 s result drop).

- **Immediate:** `ToolUnavailableError` is raised in the same call as the injection. The `tool.error` follows
  within 0.04 s.
- **Timeout:** the injected read sleeps `call_timeout_seconds × timeout_margin` (90 s). `call_tool` cuts it
  off at `call_timeout_seconds` (60 s in every run here), and the `TimeoutError` is the first observable sign
  of the fault. Until then a stalled read and a slow one look the same, so detection comes 60.00 s after
  injection (max 60.02 s). The 60 is read from each run's recorded config, not hardcoded.

The 60 s does not delay the current recovery trigger. The oracle check in `finish_node` runs only after the
batch's `asyncio.gather` joins, which is after each worker's `worker.finished`. In every flagged assignment
that has a `worker.finished` (286/286 immediate, 87/87 timeout), the flag comes before it. The other 40
flagged assignments have no `worker.finished`: 21 are recovery-replay branches (`recover()` emits
`recovery.finished` instead) and 19 were cut off by the 900 s run deadline. So on these traces, a trigger based on this detector would interrupt at the same node as the
oracle. The oracle knows 60 s earlier, but the current action point cannot use that time.

## Cancellation

All 116 `read_document` cancellations in the traces are on injected timeout reads. That correlation does not
make cancellation a fault signal:

| What tore the read down (evaluator, read from later events) | Cancelled injected reads |
|---|---|
| worker deadline (`worker_timeout_seconds`, 180 s) | 87 |
| run deadline (`run_timeout_seconds`, 900 s) | 19 |
| worker deadline inside a recovery replay (`worker_timeout_seconds`) | 10 |

Every cancellation is asyncio teardown from an enclosing deadline. In each case the read was simply the call
in flight when that deadline hit. `tool.cancelled` carries no error and no duration. Clean runs have none
because a healthy read takes milliseconds (median 0.001 s, max 0.008 s over 1761 clean reads), so one is
almost never in flight at a deadline. That is a base rate, not evidence. The constructed
`healthy_read_cancelled` case produces the identical event from a healthy read.

The time a cancelled read had been in flight (1.93 s min, 57.74 s median, 58.93 s max) does separate the two
in this corpus. But any cutoff between 0.012 s and 1.93 s is a choice that cannot be derived from config, and
counting cancellation would add nothing here: 0 assignments have a cancellation as their only signal. If
cancellation were counted as a hit, per-injection timeout recall would go from 238/354 to 354/354,
per-assignment numbers would not change, and the constructed healthy cancellation would become a false
positive. **Cancellation is reported as unresolved, not as detection.**

## Misses and false positives

**Missed assignments: 0.** Per injection there are 116 non-detections, all of them unresolved
cancellations (87 worker deadline, 19 run deadline, 10 recovery-replay worker deadline).

**False positives: 0** on real traces, per signal and per assignment. The negative denominators:

| Negatives | Source | Assignments | Flagged |
|---|---|---|---|
| Baseline runs with no tool fault configured (`base1–3`, `v2-base1–3`, `pilot`, `pilot2`, two early runs) | real | 771 | 0 |
| Fault off in a fault-study tree (restart attempts, recovery branches, smoke checks) | real | 277 | 0 |
| Non-faulted siblings in runs where a fault fired | real | 200 (139 immediate, 61 timeout) | 0 |

None of these contains a single non-injected `read_document` error or cancellation: every such event in the
corpus is an injected read. Zero false positives on real traces therefore shows that nothing natural
resembled the fault. It does not test the rule. The constructed negatives below do that.

| Constructed negative (`tests/test_tool_fault_detection.py`) | Event produced | Flagged |
|---|---|---|
| clean run | `tool.result` | no |
| `PermissionError` (worker reads an unassigned document) | `tool.error PermissionError` | no |
| offset past the end of the document | `tool.error ValueError` | no |
| invalid arguments (negative offset) | `tool.error ValidationError` | no |
| I/O failure in the document store | `tool.error OSError` | no |
| inner timeout raised before the tool deadline | `tool.error TimeoutError`, duration < deadline | no |
| healthy read finishing at 80% of the deadline | `tool.result` | no |
| healthy read cancelled by the worker deadline | `tool.cancelled` | no (unresolved) |
| **healthy read slower than the deadline** | `tool.error TimeoutError` at the deadline | **yes: false positive** |

Each case runs the real `run_qa` pipeline with a scripted model. `Runtime.call_tool` writes the events and no
injection fires. The last row is a false positive the detector cannot avoid. A genuinely slow read and an
injected timeout produce the same event at the same time. Constructed cases are counterexamples, not a
sample, so they are not pooled into the precision figures above.

## Limits

- **Immediate-mode detection is near-tautological.** `ToolUnavailableError` is raised at exactly one
  site, inside the injector (`runtime.py:359`). A detector keyed on that exception name has 100% precision and
  recall by construction, not on merit. The immediate row is a consistency check, not a finding. The
  substance is timeout mode, detection latency and the cancellation class.
- Timeout precision of 116/116 holds because these traces contain no naturally slow reads (max 0.012 s
  against a 60 s deadline). A real tool that sometimes exceeds its deadline would be flagged every time (see
  the constructed false positive). The detector finds "this read missed its deadline", not "this was
  injected".
- The error rule is fitted to the two ways this runtime reports a failed read. A real deployment would have
  to decide whether `OSError` and similar errors count as tool faults. Here they are left unflagged to keep
  the detector specific to the injected fault.
- A worker whose *only* injected read is cancelled would be missed (unresolved), while the oracle would
  still interrupt. This needs an injected read whose first attempt is already in flight at a deadline. It
  never occurs in these traces, but it is structurally possible with offset-targeted or probabilistic faults.
- `call_timeout_seconds` is 60 in every run, so the latency result has one value of the deadline behind it.
- Phase 2 recovery branches are included as separate assignments (their own `run_id`). Their injections
  are real firings, but those cells are not independent of their source attempts.
- `DocumentQuarantined` / `RetrievalRetry` (raised inside `read_document` by the injection and integrity
  gates on main) are excluded by the rule, but no run here enables those gates and no fixture exercises them.

## Reproduce

```bash
cd runs
uv run python ../eval/tool_faults/detection_eval.py \
    tier1=tier1 tier2-s0=tier2-s0 tier2-s1=tier2-s1 tier2-s2=tier2-s2 tier3=tier3 tier4=tier4 \
    sweep5=sweep5 phase2=phase2-tool-recovery phase2-smoke=phase2-smoke faults-sanity=faults-sanity \
    faults-smoke=faults-smoke pilot=pilot pilot2=pilot2 \
    early-a=261102_230902_7a6cd118f0544656a06fc4722917a30c early-b=261103_172403_20e942ecf4d04758903e73ad53dbbb94 \
    base1=base1 base2=base2 base3=base3 v2-base1=v2-base1 v2-base2=v2-base2 v2-base3=v2-base3 \
    > ../eval/tool_faults/results/detection.csv
```

`results/detection.csv` is the script output. Its first eight columns are Yuxin's, minus
`median_dispatch_to_recovery_s`. The per-assignment columns follow, then
`flagged_before_worker_finished`. The evaluator prints database counts and the miss, false-positive and
cancellation cause breakdowns on stderr. It exits nonzero with no CSV if an injection cannot be matched to
exactly one request, has no outcome, or disagrees with its parent pointer or the configured mode. The
constructed negatives run with `uv run pytest tests/test_tool_fault_detection.py`.

## Detection-triggered recovery

WP9 puts this detector in the run loop. `tool_failure.interrupt_on_fault: detected` stops a run
when `detect()` flags a read in the run's own log, instead of when `tool.failure_injected` appears.
The method, the offline equivalence result, the pre-registered tolerance and the live comparison
against the oracle-triggered Phase 2 numbers are in `detection_triggered_recovery.md`. They are kept
separate because this file makes no API calls and that one includes a paid rerun. In short: the
detected trigger fired in 20/20 live sources at the same point as the oracle, and recovery reached a
correct answer in 20/20, at the same cost within the registered tolerance.
