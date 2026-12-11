# Recovery design for worker budget faults

## Candidates considered

| | Candidate | Verdict | Reason |
|---|---|---|---|
| A | Worker-level restart in-batch | **Implemented** as `resume_from: start` | Simple baseline. Reruns the whole assignment with a fresh envelope. |
| B | Fine-grained per-worker checkpoint resume | **Implemented** as `resume_from: last_checkpoint` | LangGraph already persists a per-node checkpoint (one model turn or one tool call). No new storage is needed. |
| C | Dependency-aware invalidation | **Not built**; analysed | A budget-exhausted worker's *failure* is caught before the batch barrier, so nothing downstream has consumed it and there is nothing to invalidate. Invalidation matters for *accepted-but-wrong* results (corruption faults owned by others). Building it here would be framework code with no measurable effect on these faults. |
| D | Dynamic task reassignment | **Folded into A/B** as recovery slots | Workers are stateless logical agents on one endpoint, so "reassign to worker X" equals "start slot `-rK`". A scheduling policy (highest budget, critical path) has nothing to choose between. The useful part is the task/identity split: a new slot has its own fault decision, so transient faults do not recur and persistent ones (`persistent: true`) do. |
| E | Adaptive fault-specific controller | **Reduced to one rule** | All three budget faults share one observable signal (`budget_exhausted`) and one cheapest action (resume before the failing step). Per-fault branches would choose the same action. Global stops (`run_token_budget`) are excluded. Other statuses go to existing paths. |

## Mechanism (`graphs/worker.py`)

```
worker W ends  ──status == budget_exhausted && stop != run_token_budget──►  slot W-r1
                                                                             │
       last_checkpoint: fork newest checkpoint with a pending step  ─────────┤
       start:           initial assignment state                    ─────────┘
                                                                             ▼
                        slot runs (own thread, events, fault decision, timeout)
                                                                             ▼
                  result re-addressed to W  →  worker.finished(W)  →  Lead (one result)
```

- **Detection** reads only the worker's own result status. Fault events, `injected_*`
  stop reasons and `runtime.injected_faults` are never read (`should_recover`).
- **Localization** is exact: the failing worker and the failing step are both known from the
  terminal checkpoint.
- **Checkpoint choice**: walk `graph.aget_state_history(thread)` from newest to oldest and
  take the first snapshot with a pending node and no `result`. That is the state immediately
  before the step that failed:
  - generation fault: before the truncated model turn (the turn is re-issued);
  - tool-call fault: before the blocked tool call (the call executes and **no model call
    is repeated**);
  - turn fault: before the blocked model turn.
- **Fork**: the checkpoint is copied into thread `<run>:<W>-rK` (as in
  `RecoveryPoints.fork_retrieval`). The source thread is never modified, so the original trace
  stays intact and auditable.
- **Budget conservation**: counters (`turns`, `tool_calls`, `output_tokens`) are kept,
  including the turn and output charged for a discarded truncated response, so a resumed slot
  can never exceed one standard worker envelope in total. A worker that hit a natural limit stops
  again at once at zero cost. `start` grants a fresh envelope; that is extra budget and is
  reported as such.
- **Bounds**: `max_attempts` ≤ 3 slots per assignment, each with `worker_timeout_seconds`.
  Model calls still check `max_run_tokens`, and `run_timeout_seconds` still bounds the question.
- **Consistency**: workers share no state before the batch barrier, so a per-worker
  checkpoint is a consistent cut with no orphan messages (Elnozahy et al.). The Lead
  receives exactly one result per assignment (`merge_results` keyed by assignment ID), so
  no result is completed twice and no stale result is delivered.
- **Concurrency**: each slot uses its own thread ID and `observed` lane. Recoveries in
  sibling workers run concurrently inside the same `asyncio.gather` batch.

## Expected effects (hypotheses, stated before the experiments)

H1. Against no recovery, `last_checkpoint` removes the Lead's extra delegation round
(fewer batches, Lead turns and repeated reads) at equal or higher success.
H2. `last_checkpoint` uses fewer recovery tokens than `start`, because completed turns are not repeated.
H3. Both online strategies use fewer tokens than full restart and PR15 selective replay, which
discard or replay Lead work.
H4. When the Lead cannot re-delegate (one-batch budget), recovery raises success over no recovery.
H5. Under a persistent fault, recovery fails within `max_attempts` and the system falls back
to Lead re-delegation with bounded waste.

## Known limitations

- The new slot inherits a conversation that ended in a failure. For the generation fault the
  truncated response is dropped, because the checkpoint predates it.
- Only `budget_exhausted` is handled. Timeouts and crashes (`failed`) are not resumed,
  because a hung call's checkpoint may not be the right resume point.
- A natural-limit worker is triggered but cannot progress under `last_checkpoint`. This
  costs nothing, and it is reported as a non-injected trigger in detection precision.
