# Results: online recovery of worker budget faults

Code: base `origin/main` aea4217 plus the uncommitted `worker_recovery` changes on
`kent/phase2-worker-recovery` (recorded in each run's `config` record). Model
`api-glm-5.3-flash` for every role, temperature 0, seed 42, fault-selection seed 42.
Questions: the shared 10. Each of the 26 conditions × 10 questions was run once (260 runs,
sequential, 0 rate-limit errors), at an estimated **$2.89** (configured rates). Including
both pilots, the total is about **$3.3**. The full tables are in `results/summary.md`; per-question rows are in
`results/per_question.csv`; paired statistics are in `results/comparisons.json`.

## 1. Task success

**Every condition scored 10/10** (Wilson 95% CI 0.72–1.00). This includes the harsher
all-of-batch-1 fault, the persistent fault and the one-batch Lead budget. Success therefore
**cannot separate the strategies** on these questions. The ceiling seen in Phase 1 remains.
No accuracy improvement is claimed. The brief's Phase 1 figures (6/10 and 4/10) were not
reproduced, and no traces for them exist here (see `repository_audit.md`).

![success](results/figures/success.png)

## 2. Cost: solve tokens (Lead + workers, all attempts, judge excluded)

| Fault | No recovery | Full restart (oracle) | PR15 selective (oracle) | Worker restart | **Checkpoint resume** |
|---|---|---|---|---|---|
| Δ vs clean, tool-call (tool1) | +30.0k | +42.8k | +7.1k | +10.5k | **−9.4k** |
| Δ vs clean, generation (gen128) | +28.9k | +31.5k | +8.6k | +13.4k | **+8.2k** |
| Δ vs clean, turn (turn1) | +33.0k | +37.3k | +0.3k | +4.2k | **−4.0k** |
| Δ vs clean, tool-call on all of batch 1 | +15.1k | +26.2k | +20.9k | +18.9k | **−9.3k** |
| Δ vs one-batch clean, tool1 with 1-batch Lead | **−3.9k** | — | — | +11.3k | +14.9k |

Clean uses a mean of 56.4k solve tokens (one-batch clean: 52.1k).

![delta tokens](results/figures/delta_tokens.png)

Paired by question, checkpoint resume minus the baseline, with a seeded bootstrap 95% CI:

| Comparison | tool1 | gen128 | turn1 | tool1 on all of batch 1 |
|---|---|---|---|---|
| vs no recovery | **−39.5k (−57.6, −22.1), −45.7%** | −20.7k (−39.8, −2.2), −24.3% | **−37.0k (−54.5, −21.7), −41.4%** | −24.4k (−39.1, −11.0), −34.1% |
| vs full restart | **−52.2k (−84.4, −30.5), −52.6%** | −23.3k (−31.2, −14.0), −26.5% | −41.3k (−69.1, −18.6), −44.1% | −35.5k (−53.0, −24.0), −43.0% |
| vs PR15 selective | −16.5k (−23.2, −10.2), −26.0% | −0.4k (−7.3, +6.0), n.s. | −4.3k (−12.9, +3.6), n.s. | −30.1k (−39.1, −22.2), −39.0% |
| vs worker restart | −20.0k (−33.9, −8.6), −29.8% | −5.2k (−20.5, +8.5), n.s. | −8.2k (−24.5, +3.5), n.s. | −28.2k (−35.4, −20.2), −37.4% |
| vs clean | −9.4k (−25.7, +2.5), n.s. | +8.2k (−15.6, +24.0), n.s. | −4.0k (−27.6, +14.0), n.s. | −9.3k (−33.9, +9.3), n.s. |

"n.s." means the 95% CI contains 0. With checkpoint resume, **the cost of every injected
budget fault is statistically indistinguishable from clean execution**. Without recovery,
gen128 (+28.9k, CI +6.5k to +53.4k) and turn1 (+33.0k, CI +4.2k to +60.3k) cost
significantly more than clean.

## 3. Where the savings come from (means per question)

| Condition | Lead turns | Batches | Workers started | Re-delegations | Repeated reads | Recovery tokens | Healthy results discarded |
|---|---|---|---|---|---|---|---|
| clean | 2.7 | 1.2 | 2.7 | 0.1 | 0.1 | — | — |
| tool1 no recovery | 3.1 | 1.9 | 4.1 | 1.4 | 1.5 | — | 0 |
| tool1 full restart | 4.2 | 2.1 | 5.0 | 0.0 | 2.8 | 52.9k | **1.4** |
| tool1 PR15 selective | 2.4 | 2.1 | 3.6 | 0.0 | 1.0 | 24.4k | 0 (1.5 reused) |
| tool1 worker restart | 2.7 | 1.1 | 2.5 | 0.0 | 1.0 | 18.9k | 0 |
| **tool1 checkpoint resume** | 2.5 | 1.1 | 2.5 | **0.0** | **0.0** | **3.3k** | 0 |
| tool1 on all of batch 1, worker restart | 2.5 | 1.1 | 2.5 | 0.0 | 2.4 | 38.3k | 0 |
| **tool1 on all of batch 1, checkpoint resume** | 2.4 | 1.0 | 2.4 | **0.0** | **0.0** | **12.0k** | 0 |

- **No recovery** pays for the Lead's own recovery: an extra batch, an extra Lead turn, and a new
  worker that re-reads the article (1.3–1.6 re-delegations and 1.3–1.9 repeated reads per question).
- **Full restart** discards a mean of 1.3–1.5 healthy completed results and 36–46k tokens of
  attempt-1 work per question.
- **PR15 selective** keeps the healthy siblings (via its cache) but replays the Lead's batch decision
  and reruns the faulted worker from scratch in a second attempt.
- **Worker restart** removes the Lead round trip but repeats the faulted worker's completed reads
  (repeated reads 1.0, and 2.4 when all of batch 1 is faulted).
- **Checkpoint resume** repeats **no** read in any condition. For the tool-call fault the resumed slot
  executes the blocked call with no new model call (0.0 slot calls in tool1, 0.7 per question when all of
  batch 1 is faulted). Its cost grows with the work left in the affected workers,
  not with the size of the workflow.

## 4. Detection and recovery

| | Triggers | Injected exhaustions (oracle labels) | Precision | Recall | Recovered |
|---|---|---|---|---|---|
| All online conditions, shared 10 | 138 | 138 | 1.00 | 1.00 | 128/128 transient; 0/10 persistent |
| Pilot (questions 6, 25; development) | 19 | 10 | 0.53 | 1.00 | 8/8 transient injected; 0/2 persistent; 1 natural (worker restart) |

Detection reads only the worker's `budget_exhausted` status (unit-tested so that it never reads fault
labels). On the shared 10 no worker ran out of budget naturally, so precision is 1.00. On the
harder pilot questions, natural `worker_turn_limit` stops were also triggered (precision 0.53).
Triggers are counted per assignment, so a persistent fault's two slots count once.
Under checkpoint resume those triggers cost nothing: counters are kept, so the slot stops again
at once (median 47 ms, max 78 ms per slot with no new call). Worker restart instead
spends a fresh envelope on them, and in the pilot it rescued one.

**Persistent fault** (`tool1persist-wrckpt2`): both slots failed on all 10 questions with no
model calls, recovery stopped at `max_attempts = 2`, and the Lead fell back to re-delegation.
All 10 were answered correctly; tokens were −9.9k against no recovery (CI −23.4k to +3.6k, n.s.).
Recovery is bounded and costs nothing extra when it cannot help.

## 5. Negative result: when the Lead cannot re-delegate

With `max_batches: 1`, H4 predicted that recovery would raise success. It did not: no recovery scored
10/10, because the Lead answered from the healthy sibling's evidence. It also used **fewer**
tokens than recovery (checkpoint resume +18.8k, CI +8.0k to +33.6k; worker restart +15.2k).
On these questions the faulted worker's article was not needed for a correct answer, so
recovering it was pure cost. Recovery buys robustness, not accuracy, unless the lost
evidence is necessary. Showing a success benefit needs questions where each article is required
(for example, items from the 50-question set outside the stable 38).

## 6. Latency

Δ solve seconds against clean: checkpoint resume −0.9 / −0.4 / +4.6 / +0.7 s (tool1, gen128, turn1,
tool1 on all of batch 1), against no recovery +7.7 / +6.6 / +10.3 / +4.5 s and full restart +11.5 to +17.7 s.
Latency is **confounded by endpoint load**, because conditions ran one after another at different times.
For example, per-call latency during turn1-wrckpt was the highest of any condition (0.88 s per
100 output tokens against 0.70–0.79), so its +4.6 s should not be read as a method cost. Tokens are the
primary measure.

## 7. Hypotheses

| | Hypothesis | Outcome |
|---|---|---|
| H1 | Checkpoint resume removes the Lead round trip at equal success | **Supported**: 0 re-delegations, 1.0–1.1 batches, 10/10 |
| H2 | Checkpoint resume uses fewer recovery tokens than worker restart | **Supported for tool faults** (−30%, −37%); not significant for gen/turn, where the failure is at the 2nd turn and re-issuing it re-reads the whole page as input |
| H3 | Online recovery is cheaper than full restart and PR15 selective | Supported against full restart for every fault; against PR15 selective for tool faults only (gen and turn n.s.) |
| H4 | Recovery raises success when the Lead cannot re-delegate | **Not supported** (ceiling; recovery cost +15–19k) |
| H5 | Persistent faults terminate within the attempt cap with bounded waste | **Supported** (0/10 recovered, 0 slot model calls) |

## 8. Limitations

- n = 10 per condition, one repetition. The endpoint is not deterministic at temperature 0, and the
  single clean reference is noisy (several resume cells are "below clean").
- Success is at the ceiling everywhere, so no accuracy claim is made.
- PR15 selective and full restart use oracle detection and the online strategies do not.
  Despite that advantage, the oracle strategies cost more.
- Worker restart is not resource-matched (it gets a fresh envelope); checkpoint resume is.
- Natural-limit triggers are frequent only on the harder pilot questions, so the shared-10 precision
  of 1.00 is optimistic.
