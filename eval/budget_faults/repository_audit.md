# Repository audit (2026-12-06, base `origin/main` aea4217)

The local branch `kent/phase2-budget-eval` was 28 commits behind `origin/main` and had
no commits of its own. It was fast-forwarded, and this work is on
`kent/phase2-worker-recovery`.

## Fault ownership

| Fault | Config key | Implemented by | Phase 2 recovery already present |
|---|---|---|---|
| Assignment drop | `connection_drop` | panxyz123 (#9) | `delegation_recovery` resend (panxyz123, #13) |
| Result drop | `result_timeout` | panxyz123 | `delegation_recovery` retrieve committed result (#13) |
| Dropped result / dispatch failure / comm. timeout | `pipeline_fault` | kent3245 (#10) | `delegation_recovery` covers the observable cases |
| **Worker generation budget** | `worker_budget_faults.generation_budget` | **kent3245 (a72cc57, #10)** | none specific |
| **Worker tool-call budget** | `worker_budget_faults.tool_call_budget` | **kent3245 (a72cc57, #10)** | none specific |
| Worker turn budget | `worker_budget_faults.turn_budget` | zhuosheng039 (PR15, 1d9105b) | none specific |
| `read_document` denial | `tool_failure` | czvuong (#11) | six offline strategies (`selective_strategies.py`, #14/#16) |
| Doc truncation / misrouting | `document_*` | zhuosheng039 (PR15) | PR15 `selective_recovery` (oracle batch replay) |
| Prompt injection | `document_injection` | Wooil Jung | `injection_detection` checkpoint retry (aea4217) |

The delegation faults already have recovery from a teammate. What remains under my
ownership is the **worker budget faults**. Turn budget is a PR15 fault in the same
family and was included because the brief lists it.

## How a budget fault is triggered and propagates

- Selection: `fault_injections.select_fault` hashes `(seed, fault_type, question_id,
  assignment_id)`, so it is deterministic and independent of completion order.
  `target_workers` restricts it to `batchN-workerM` positions.
- Generation: per-call `max_output_tokens` cap, so `finish_reason=length` gives
  `budget_exhausted / injected_generation_budget_exhausted` and the truncated
  turn's tool calls are not executed (`graphs/worker.py:model_turn`).
- Tool calls: the `tools` node refuses calls beyond `max_tool_calls` (`complete_task`
  counts), which gives `budget_exhausted / injected_tool_call_budget_exhausted`.
- Turns: `FaultManager.check_turn_budget` raises before the model call, which gives
  `budget_exhausted / worker_turn_budget`.
- Delivery: the Lead receives a `budget_exhausted` result with a neutral stop reason
  (`model_visible`). In Phase 1 the Lead re-delegated the same article in a later
  batch on 9/10 (generation) and 10/10 (tool) questions.

## Existing recovery and what it does for budget faults

| Mechanism | Detection | Unit replayed | Worker progress kept | Healthy siblings |
|---|---|---|---|---|
| Lead re-delegation (no recovery) | Lead reads result | New worker, new batch, extra Lead turn | No | Kept |
| `full_restart` | **Oracle** (`injected_faults`) | Whole question, faults off | No | Discarded |
| `always_verify` | LLM verifier | Nothing (diagnostic only) | — | Kept |
| PR15 `selective_recovery` | **Oracle** | Faulted batch + later batches, faults off | No | Reused via cache |
| `delegation_recovery` | Observable transport errors | Resend / retrieve committed result | — | Kept; does not trigger on `budget_exhausted` |
| `recover()` / `mar-recover` | Manual | Any call-indexed checkpoint | Yes (manual) | Kept |
| `injection_detection` retry | Classifier | Fork of worker pre-read checkpoint | Yes | Kept |

## Answers to the audit questions

1. **Faults I implemented**: worker generation budget and tool-call budget (a72cc57), plus
   the `pipeline_fault` delivery faults in #10.
2. **Trigger and propagation**: see above. Faults stop one worker, and the Lead absorbs them
   by re-delegating.
3. **Existing recovery**: see table. Nothing recovers budget faults inside the batch without oracle labels.
4. **Teammates**: per-call checkpoints and `recover()` (Wooil Jung), delegation recovery
   and batch replay (panxyz123), tool-fault strategies and replay cache (czvuong), FaultManager,
   PR15 selective recovery and turn budget (zhuosheng039), injection checkpoint retry.
5. **Automatic detection**: only `injection_detection` (classifier) and
   `delegation_recovery` (transport errors). Full restart and PR15 selective use oracle events.
6. **Can intermediate worker state be restored?** Yes. Every worker node is a LangGraph
   checkpoint with `durability="sync"`. `RecoveryPoints.fork_retrieval` already forks a
   worker checkpoint into a new thread inside a live run.
7. **Can successful outputs be reused?** Yes. Siblings are untouched in-batch, and the
   replay cache reuses them across attempts.
8. **Tasks vs worker identities**: assignment IDs are positional (`batchN-workerM`), and
   fault selection keys on them. A new slot ID gives a new identity without changing the Lead
   contract.
9. **Experimental infrastructure**: `mar` batches, SQLite traces, Phase 1 runner
   (personal, `local_eval/`, untracked), delegation and tool-fault summarizers, the shared
   10-question subset.
10. **Missing**: online, non-oracle recovery of budget-exhausted workers that keeps their
    progress and avoids the Lead round trip. That is what this work adds.

## Tests before changes

`uv run pytest -q` on aea4217: **375 passed, 9 failed**. All 9 failures are in
`tests/test_phase2_recovery_harness.py`, raised as `[WinError 3] The system cannot find the
path specified` when copying artifacts into deeply nested temp directories, which exceeds
the Windows 260-character path limit. They are pre-existing and environmental, and
unrelated to worker budgets.

## The Phase 1 figures in the brief

The brief's Phase 1 table gives turn budget 6/10 and tool-call budget 4/10. **No trace or
report in this repository or in `local_eval/` produces those numbers.** The Phase 1
budget-fault campaign recorded here (`local_eval/results/eval-b90bb8a`, 70 runs, faults
on `batch1-worker1`) graded **all 70 correct**: generation and tool-call budgets scored
10/10 under no recovery, full restart and always-verify. Turn budget was added later by
PR15 and was not part of that campaign. So the claimed failure of recovery to improve budget-fault
success cannot be diagnosed from traces. From the code, though:

- *Full restart* reruns the whole question with **faults disabled**. A transient budget
  fault cannot recur, so any remaining failure in a restarted run is a clean-run failure (question
  difficulty or endpoint error), not fault propagation.
- *Always verify* only attaches diagnostics; it never repairs.
- In the recorded data, the Lead's re-delegation already absorbed every single-worker
  fault (a ceiling effect), so no strategy could raise success.

If the 6/10 and 4/10 came from a different campaign (all workers targeted, other questions or
another severity), its traces are needed to explain it. The experiments here add harsher
settings (all of batch 1; a one-batch Lead budget) so that success can differ between strategies.
