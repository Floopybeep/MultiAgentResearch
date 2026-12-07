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
| exp4 (`drop_online`) | assignment drop | 11 | 11 | 11/11 | 0 | 0.00 s / 0.00 s |
| exp4 (`drop_online_b`, Q95 and Q251 rerun) | assignment drop | 3 | 3 | 3/3 | 0 | 0.00 s / 0.00 s |

exp4 together covers all 14 assignment drops (11 + 3). exp4 did not rerun result drop, so the
result-drop row comes from exp3. False positives count every recovery event that has no matching
injection, over all questions and attempts of the run. This includes the first attempts of Q95 and
Q251 in exp4, which failed on a natural `ModelCallTimeout` before delegation and triggered no recovery.

## Timing

An oracle would know of a fault the moment it happens. The event rules are detection, not an oracle,
so the comparison below is a theoretical analysis from log timestamps, not a measured oracle run.
We did not rerun an oracle: the Lead behaves differently on every run, so a rerun would mix run
noise into a difference that is about detection time only.

- **Assignment drop:** the connection error is raised at the send step, and the retry is logged in
  the same step (0.00 s at millisecond resolution). Oracle and rules both know at that step, so
  there is no detection delay.
- **Result drop:** `result.timed_out` is logged when the withheld Worker finishes, so an oracle
  knows then. The rules cannot tell a lost result from a slow Worker before the 180 s deadline, so
  they act when it expires: `result.retrieved` is logged 180.00 to 180.02 s after `worker.started`
  in all 14 cases, which is 170.0 s (median) and 176.2 s (max) after the injection. This wait is the
  detection cost of not reading ground truth. It is a gap in when the fault is known, not a measured
  end-to-end saving, since it depends on whether recovery can act in the middle of a blocking batch.

## Limits

- Each fault was evaluated once per question on 10 questions, and natural errors were rare (two natural
  `ModelCallTimeout`s in exp4), so 0 false positives only shows that natural errors did not match
  these rules in these runs.
  A natural transport error before `worker.started` would be resent, and a natural delivery failure
  after `worker.finished` would be retrieved. Both are harmless actions, but they would be counted
  as false positives by this check.
- Persistent drops (retries exhausted) are not part of this table.

## Reproduce

```bash
cd runs
python ../eval/delegation_faults/detection_eval.py \
    exp3_drop=exp3/drop_online exp3_timeout=exp3/timeout_online \
    exp4_drop=exp4/drop_online exp4_drop_b=exp4/drop_online_b
```

`results/detection.csv` is the script output. The last column, `median_dispatch_to_recovery_s`,
is the offset from `worker.started` to `result.retrieved` (180.01 s for result drop).
