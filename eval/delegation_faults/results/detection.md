# Detection check for `delegation_recovery`

`delegation_recovery` does not read the injection oracle. It acts on observable events only:

- resend an assignment when a transport error occurs and the Worker has no `worker.started` in this run;
- retrieve a Worker's own `worker.finished` result when delivery to the Lead failed.

This check compares those recovery events with the injection events in the same run logs
(`connection.dropped`, `result.timed_out`), which serve as ground truth here only.
It reads existing logs, makes no API calls, and does not change any run.

## Result

| Run | Fault | Injections | Detected | Recall | False positives | Injection to recovery (median / max) |
|---|---|---|---|---|---|---|
| exp3 | assignment drop | 15 | 15 | 15/15 | 0 | 0.00 s / 0.00 s |
| exp3 | result drop | 14 | 14 | 14/14 | 0 | 170.0 s / 176.2 s |
| exp5 (oracle emulation) | result drop | 14 | 14 | 14/14 | 0 | 0.00 s / 0.00 s |
| exp4 (`drop_online`) | assignment drop | 11 | 11 | 11/11 | 0 | 0.00 s / 0.00 s |
| exp4 (`drop_online_b`, Q95 and Q251 rerun) | assignment drop | 3 | 3 | 3/3 | 0 | 0.00 s / 0.00 s |

exp4 together covers all 14 assignment drops (11 + 3). exp4 did not rerun result drop, so the
result-drop row comes from exp3. False positives count every recovery event that has no matching
injection, over all questions and attempts of the run. This includes the first attempts of Q95 and
Q251 in exp4, which failed on a natural `ModelCallTimeout` before delegation and triggered no recovery.

## Timing

An oracle would know of a fault the moment it happens. The event rules are detection, not an oracle.
To measure the difference for result drop, exp5 emulates an oracle: `configs/result_timeout_oracle.yaml`
is the result-drop condition with `result_timeout.timeout_seconds: 0.001`, so the Lead treats the
withheld result as timed out when it is injected and takes the same retrieval path without waiting
for the deadline. This is zero detection delay with the same recovery action, not a separate oracle
implementation, and it does not read the injection events. Assignment drop needs no emulation: its
detection delay is already 0.

- **Assignment drop:** the connection error is raised at the send step and the retry is logged in the
  same step (0.00 s). Oracle and rules both know at that step.
- **Result drop:** `result.timed_out` is logged when the withheld Worker finishes. The rules cannot
  tell a lost result from a slow Worker before the 180 s deadline, so `result.retrieved` is logged
  180.00 to 180.02 s after `worker.started` in all 14 cases (170.0 s median and 176.2 s max after the
  injection). With the oracle emulation the gap is 0.00 s.

| Result drop | Correct | Injected / retrieved | Mean tokens | Mean seconds |
|---|---|---|---|---|
| Rules, wait for deadline (exp3) | 10/10 | 14 / 14 | 54.1k | 195.3 |
| Oracle emulation (exp5) | 10/10 | 14 / 14 | 54.2k | 14.4 |

Correctness, retrievals and tokens are the same, so the oracle changes when the fault is known, not
what recovery does. Seconds include grading in both. The two runs were not made in the same session
and the endpoint was faster in exp5 (the exp5 mean is below the 25.7 s of the clean Phase 1 reference),
so the 181 s difference is not exactly the 170 s detection gap. Read it as: knowing about a result drop
at injection time removes the deadline wait, about 170 s per fault.

## Limits

- Each fault was evaluated once per question on 10 questions, and natural errors were rare (two natural
  `ModelCallTimeout`s in exp4), so 0 false positives only shows that natural errors did not match
  these rules in these runs.
  A natural transport error before `worker.started` would be resent, and a natural delivery failure
  after `worker.finished` would be retrieved. Both are harmless actions, but they would be counted
  as false positives by this check.
- Persistent drops (retries exhausted) are not part of this table.
- The oracle row is an emulation (see Timing), not a separate implementation, and exp3 and exp5 differ in run time.

## Reproduce

```bash
cd runs
python ../eval/delegation_faults/detection_eval.py \
    exp3_drop=exp3/drop_online exp3_timeout=exp3/timeout_online \
    exp4_drop=exp4/drop_online exp4_drop_b=exp4/drop_online_b exp5_oracle=exp5/timeout_oracle
```

`results/detection.csv` is the script output. The last column, `median_dispatch_to_recovery_s`,
is the offset from `worker.started` to `result.retrieved` (180.01 s for result drop).
The evaluator reports the number of inspected attempt databases for each input on stderr.
Missing inputs, missing event payloads, and invalid assignment IDs fail with a nonzero exit
status and no CSV output, so incomplete inputs cannot silently produce a partial report.
