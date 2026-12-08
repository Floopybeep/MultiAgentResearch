# Detection-triggered recovery for `read_document` tool faults (WP9)

Phase 2 recovery was triggered by the oracle. With `tool_failure.interrupt_on_fault: batch`,
`finish_node` (`graphs/research.py`) stops the run once `runtime.injected_faults` holds a
`tool.failure_injected`. WP8 (`detection.md`) showed that the fault can be identified from
observable events alone. WP9 adds `interrupt_on_fault: detected` and asks whether recovery
triggered by the detector reaches the same answers at the same cost.

## What `detected` does

`detected` produces the same stop as `batch`: same node, same `attempt_number == 1` guard,
same `status: interrupted` and `stop_reason: fault_injected`. Only the condition differs.
`finish_node` calls `tool_fault_detection.fault_detected()`. That function reads this run's
own events from the live log (filtered by `run_id`) and passes them to the same `detect()`
that WP8 scored offline. One rule serves two call sites. The deadline comes from
`call_timeout_seconds` in the run's config. The trigger never reads `injected_faults`, and the
detector's `OBSERVED` whitelist drops `tool.failure_injected` before reading any field. `batch`
is unchanged and remains the control. Its guard went from `!= "never"` to `== "batch"`, so the
two triggers stay separate. No shared gate (`selective_recovery`, `full_restart`,
`always_verify`, `injection_detection`, `integrity_detection`) is involved.

## Offline equivalence (mechanical, no model variance)

**Claim:** on the same faulted attempt, the detected trigger and the oracle trigger stop the
Lead graph at the same node and step, with the same status and `stop_reason`. The recovery that
follows does identical work. This holds in both modes.

The tests are in `tests/integration/test_detected_interrupt.py` and use a deterministic
`ScriptedModel`. Every Lead-graph node execution is recorded by wrapping `RecoveryPoints.node`.

| Test | immediate | timeout |
|---|---|---|
| Same node trace, ending at `tools` (joined batch) with `interrupted / fault_injected`; same work done (event counts per agent), same worker statuses, same injections | pass | pass |
| `worker_recovery` from either source: identical status, answer, workers executed / reused / resumed, worker model calls, recover calls, `tokens_recovery`, `tokens_total` | pass | pass |
| Fault off: `detected` does not interrupt | pass | pass |
| `never` never interrupts (the fault fires) | pass | pass |
| Strip test: with `tool.failure_injected` never logged and never added to `injected_faults`, `detected` still stops at the same node trace; `batch` under the same strip runs to an answer | pass | pass |

The tests can fail. Three deliberate breaks were each caught. When the detected path never
fires, 7 of 13 tests fail. When it reads the oracle instead, 4 fail (strip, cancellation,
slow read). When the guard is left at `!= "never"`, so `detected` also inherits the oracle,
the cancellation test fails.

**Recorded attempts.** `detected_trigger_check.py` replays both conditions over the 20
recorded Phase 2 source attempts, at every point where `finish_node` runs. It uses the
runtime's own `run_events()` and `detect()`. The detector condition first holds at the same
point as the oracle condition in **20/20** attempts. The oracle replay also reproduces each
attempt's recorded stop in 20/20, which validates the replay. On the same 20 attempts, the
detector's first flagged read per agent names the same faulted agents and the same resume
checkpoints that `worker_recovery` takes from `tool.failure_injected` (20/20). That check was
a one-off and is not in the repo.

### Where the triggers legitimately disagree (both pinned by tests)

| Case | Oracle (`batch`) | Detector (`detected`) |
|---|---|---|
| A worker whose only injected read is cancelled by an enclosing deadline before the tool deadline | interrupts | does not interrupt; run continues to an answer with that worker failed |
| A healthy read slower than `call_timeout_seconds` (no injection) | does not interrupt | interrupts: WP8's constructed false positive, now acted on |

Neither case occurs in the Phase 2 traces. All 20 sources have an error-class flag before
the batch joins.

## Pre-registered tolerance for the live rerun

This was fixed before the detected sweep ran, as constants in
`detected_recovery_compare.py`. The rerun creates fresh source attempts, so the Lead path
differs from the oracle sweep's. Any difference in the live comparison is therefore
source-attempt variance or a real trigger effect. The offline result above says the trigger
itself does not change the stop point.

What the variance looks like, from data already on disk:

- Tier 3 (`reports/tier-3.md`, two identical reps of 10 cells, whole runs) found token
  deviation with a median of 9.7%, a mean of 17.3% and a max of 51.6%. Verdicts and grade
  buckets matched 10/10. Injection counts matched exactly 0/10 and worker counts 3/10.
- The oracle sweep's own `worker_recovery` gives a closer analogue: immediate and timeout
  are two independent source attempts per question, and recovery runs with faults off in
  both. `tokens_recovery` deviation has a median of 3.2%, a mean of 21.8% and a max of 74.2%.
  The distribution is bimodal: within 10% on 7 of 10 questions, and 60–74% on 3 (Q32, Q95,
  Q104), where the Lead took one reassessment call instead of two. Worker counts matched
  exactly on 9 of 10 questions (Q224: 3 vs 1 reused). The 10-question means differ by 7.2%.

Criteria (deviation = |detected − oracle| / mean of the two):

| Quantity | Tolerance | Why this number |
|---|---|---|
| Source stopped `interrupted / fault_injected`; oracle and detector stop points coincide on the detected source's own log | exact, per cell | mechanical; the offline result predicts 20/20 |
| Grade bucket (correctness) | exact, per cell | verdicts reproduced 10/10 in Tier 3 and 20/20 in the oracle sweep |
| Workers executed / reused / resumed, recover calls | exact, per cell | as specified. Stated in advance: the oracle sweep's own between-run agreement is 9/10, so even with identical triggers about 2 of 20 cells may differ on executed/reused through the Lead's batch size. A mismatch is reported as a mismatch. |
| `tokens_recovery`, per cell | deviation ≤ 75% | the largest between-run deviation the oracle itself shows (74.2%). A tighter bound would fail on Lead-path variance alone. |
| `tokens_recovery`, per mode | mean deviation ≤ 25% | between-run deviation of means is 7.2% (oracle sweep) and 8.3% (Tier 3 totals). 25% allows about four one-call Lead swings in the same direction (~13k each on a ~22k mean) but not a systematic shift |
| `tokens_recovery`, direction | detected > oracle in 6..14 of 20 untied cells | two-sided sign test, α ≈ 0.04 |
| Seconds | none, reported | wall-clock deviation between identical reps: median 39.8%, max 83.0% (Tier 3) |

## Live rerun

20 cells, `worker_recovery` only, config hash `bef156426d514479` (the oracle sweep is
`172f1893352cb222`). 40 units, no harness or API errors, $0.1927 against a $0.3110 estimate.
Per-cell numbers are in `detection_triggered_recovery.csv`.

| Criterion | Tolerance | Result |
|---|---|---|
| Source stopped `interrupted / fault_injected`; stop points coincide | exact, per cell | **20/20** |
| Grade bucket | exact, per cell | **20/20** — every cell correct under both triggers |
| Workers executed / reused / resumed, recover calls | exact, per cell | **19/20** |
| `tokens_recovery`, per cell | dev ≤ 75% | **17/20** |
| `tokens_recovery`, per mode | mean dev ≤ 25% | **pass** — immediate 7.4%, timeout 12.1% |
| `tokens_recovery`, direction | 6..14 of 20 untied | **pass** — detected higher in 7, lower in 13, no ties |

| Mode | Cells | Correct o/d | Exact | Token cells | Mean `tokens_recovery` o/d | Mean dev |
|---|---|---|---|---|---|---|
| immediate | 10 | 10/10 | 10/10 | 8/10 | 21,421 / 23,014 | 7.4% |
| timeout | 10 | 10/10 | 9/10 | 9/10 | 23,038 / 20,244 | 12.1% |

**The trigger result is the first row.** The detected trigger fired in all 20 live sources, and
in each one the oracle condition replayed over that source's own log first holds at the same
point. Recovery then reached a correct answer in 20/20, as the oracle trigger did.

**The one exact-match miss is Q224 timeout, 1 vs 3 workers reused.** The tolerance table above,
written before this run, named Q224 as the single question where the oracle sweep disagreed with
itself on that quantity, in the same direction and at the same magnitude (3 vs 1). It is Lead
batch-size variance, not a trigger effect, and it was predicted rather than explained afterwards.

**Three cells exceed the per-cell token bound:** Q94 immediate (99%), Q104 immediate (112%),
Q104 timeout (76%). Per the pre-registration these are reported as misses, and the bound is not
being moved after the fact.

They are not trigger effects. `tokens_recovery` deviation splits almost entirely on whether the
resumed worker happened to make the same number of model calls, which is not one of the exact
criteria and is ordinary model nondeterminism inside a worker that both triggers resumed from the
same checkpoint:

| Resumed worker's model calls | Cells | Median token dev | Max |
|---|---|---|---|
| same under both triggers | 12 | 3% | 25% |
| differ by one or two | 8 | 66% | 112% |

All three bound violations are in the second group, and every cell in the first group passes
comfortably. The recovery structure itself — which worker was resumed, from where, how many were
reused, how many `recover()` calls — matched exactly in 19/20. The mode means pass, and the
direction is if anything *negative* (detected cheaper in 13 of 20), so there is no systematic cost
to detecting a fault rather than being told about it.

**Seconds, reported without a tolerance, are not comparable.** Immediate-mode wall clock roughly
doubled (source mean 12.2 s → 24.7 s, recovery 7.3 s → 16.6 s). Timeout mode is flat
(189.2 s → 190.7 s) only because the 180 s worker timeout dominates. Two causes cannot be
separated from this data: the detected trigger's non-incremental rescan (see Limits) and endpoint
latency variance between the two sweep dates, which Tier 3 measured at a 39.8% median and 83.0%
max between *identical* reps. The token counts, which the rescan cannot affect, show no
corresponding increase, which is weak evidence against the rescan being the main term.

## Limits

- Immediate-mode detection is near-tautological: `ToolUnavailableError` is raised only by
  the injector (see `detection.md`). Timeout mode is the substantive case.
- `worker_recovery` still localizes the fault from `tool.failure_injected`
  (`selective.find_tool_fault_sites`, `sibling_cache`). WP9 changes the trigger, not the
  localization. On the 20 recorded sources, detector-based localization would pick the same
  agents and checkpoints, but the live rerun is detector-triggered and oracle-localized.
- In `recover()` branches, the detected path reads only the branch's own `run_id`. The
  oracle path reads `injected_faults` restored from the checkpoint, which includes source
  injections before that checkpoint. They would diverge only on a branch resumed after an
  earlier faulted batch. `_faulted_batch` refuses faults spanning batches, and branches run
  with faults off, so this does not arise in Phase 2.
- The detected trigger rescans the run's events each time `finish_node` runs. That is linear
  in log size and cheap at these sizes (hundreds of events), but it is not incremental.
- One `call_timeout_seconds` value (60 s) in all live runs.

## Reproduce

```bash
uv run pytest tests/integration/test_detected_interrupt.py tests/test_phase2_detected_trigger.py
uv run python eval/tool_faults/detected_trigger_check.py               # 20 oracle sources
uv run python eval/tool_faults/detected_recovery_compare.py \
    --csv eval/tool_faults/results/detection_triggered_recovery.csv   # recorded runs, no calls
```

The live rerun itself spends API budget. It is already recorded; rerunning the command skips
every completed unit, so it costs nothing unless `runs/phase2-tool-recovery-detected` is removed:

```bash
uv run python eval/tool_faults/phase2_recovery.py --interrupt-on-fault detected \
    --strategies worker_recovery --out runs/phase2-tool-recovery-detected \
    --execute --max-spend 1
```
