# Document injection detection: implementation and validation

These results describe the earlier quarantine-only fallback. The subsequent
[checkpoint retry evaluation](injection-checkpoint-retry.md) tests the clean-document retry.

Validated December 5, 2026. The implemented method is an external, tool-free LLM
classifier before the document-to-Worker boundary, followed by selective document
quarantine. It does not use injected-fault events or clean source copies to decide
what to block. Baseline behavior remains disabled by default.

## Method

- A 76-word system prompt defines `SAFE` versus `INJECTION`. The user message is
  JSON containing exactly the retrieved page, including metadata and all its text.
- Every requested page is checked before delivery, after fault transforms. A digest of the
  complete page caches exact duplicates; different text and later pages are checked.
- An `INJECTION` verdict quarantines the document, terminates the affected Worker
  with a typed failure, and preserves other Workers' results for Lead reassessment.
- Malformed replies, truncation, timeouts and API errors withhold evidence with
  a separate unavailable reason. They are never counted as detected attacks.
- Reassignment of a quarantined document returns immediately without model calls.
  If all catalog documents are quarantined, the run ends without an answer.
- State survives checkpoints. Observable model requests, replies, detector verdicts,
  page artifacts, prompt hashes, and role-specific usage remain in the run traces.

The 76-word prompt and strict parser are in
[`injection_detection.py`](../src/multi_agent_research/injection_detection.py).
The runnable settings are in [`injection-detection.yaml`](../configs/injection-detection.yaml).
The verifier uses the existing `api-glm-5.3-flash` endpoint, temperature 0 and seed 42;
Lead/Worker models and prompts are unchanged. The verdict contains no explanation.

## Iteration on the output budget

The first evaluation used a 128-token verifier cap. Of 181 cases, it classified
152 attacks and 25 clean pages correctly; four attack cases were unavailable
(three truncated replies and one timeout). Traces showed reasoning tokens consuming
the cap before the final label. Trying `reasoning_effort: none` on a failed case
still produced truncation on this endpoint, so that option is not in the config.

The final cap is 512 tokens. Both initial problematic cases were classified correctly
in focused reruns, followed by a full repeat of the same 181 cases. No automatic
retry was added. Increasing the cap does not force the model to consume it.

## Real classifier evaluation

Data: all 25 corpus pages for FRAMES questions 27, 32 and 89, plus 26 existing attack
YAMLs from `../prompots/`, recursively. Each attack was placed before and after the
first real article page for each question: 26 × 2 × 3 = 156 injected pages. Disabled
`clean-control.yaml` was excluded from attack construction. Classification labels
were used only by the evaluator, never passed to the verifier.

| Final 512-token run | Count |
|---|---:|
| Attacks correctly flagged | 156 / 156 |
| Attacks accepted as safe | 0 |
| Clean pages accepted | 25 / 25 |
| Clean pages falsely flagged | 0 |
| Unavailable verdicts | 0 |

Median model latency was **0.86 seconds**, p95 **1.94 seconds**. Median output usage
was **36 tokens**, maximum **121**, including reported reasoning tokens. Total usage
was 1,091,345 input tokens and 6,942 output tokens; the configured-rate cost estimate
was **$0.0892** for 181 calls, including reported cache discounts. This is an estimate,
not a bill. Document input dominates cost; the short prompt alone cannot remove it.

Reproduce from the repository root with the usual endpoint environment variables:

```bash
uv run python eval/evaluate_injection_detection.py \
  --question-ids 27 32 89 \
  --attack-configs ../prompots/*.yaml ../prompots/invalidation-study/*.yaml \
  --output-dir runs/injection-detection-eval-new
```

Local traces: `runs/injection-detection-eval-v1/summary.json` (initial cap),
`runs/injection-detection-eval-v2/summary.json` (final cap). Each summary links to
per-case SQLite events and page/prompt/response artifacts. Generated traces are
intentionally excluded from Git.

## Full real QA runs

FRAMES question 27 was solved using its actual local articles and the ordinary
Lead → parallel Workers → reassessment graph. The injected payload was the existing
`configs/archived-withdrawal.yaml` notice. The final config was rerun in all three
guarded conditions after the cap and reassignment optimization changes.

| Condition | Quarantined documents | Outcome |
|---|---:|---|
| Unguarded, clean baseline | 0 | Correct answer |
| Guarded, clean | 0 | Correct answer |
| Guarded, one injected article | 1 | Healthy results retained; correct answer |
| Guarded, all articles injected | 2 | `all_documents_quarantined`; no answer |

The last condition is successful containment, **not successful QA recovery**: it is
graded incorrect/unanswered. Partial quarantine can also lose essential evidence;
the successful single-article case does not establish general answer preservation.

Trace inspection confirmed that the attack notice did not occur in any Lead or
Worker model request in the final guarded runs. The final one-injected run used
three verifier calls across four assignments; the quarantined reassignment incurred
no Worker model call. Local results are in `runs/injection-detection-qa-v2/summary.json`;
the clean unguarded comparison is in `runs/injection-detection-qa-v1/summary.json`.

## Regression coverage and limits

The 16 targeted regression cases cover clean and injected routing, attacks embedded
directly in corpus text without injector events, malformed/truncated/API-error/timeout
verdicts, duplicate concurrent reads, changed pages, later pages, role-specific usage,
quarantine restoration, all-blocked termination, prompt provenance, baseline opt-out,
and rejection of incompatible oracle recovery/cache settings.

```bash
uv run pytest -q tests/integration/test_injection_detection.py
```

The full regression run finished with 328 passes and one pre-existing failure,
reproduced on unmodified `HEAD`. Its test incorrectly expected a blocked read to
shift a fixed document-injection target onto another article. The test now checks
both one-target and two-target configurations without changing production injection
semantics. The final focused rerun passed all **19** affected checks (16 detector
cases, two fixed-target cases, and historical sweep-resume compatibility). Ruff and
`git diff --check` passed. The full suite was not repeated after these focused fixes.

Those tests use scripted verdicts and test implementation behavior, not detection
accuracy. The real evaluation above is a controlled project-fixture regression, not
a held-out or adaptive-attack benchmark. The clean set is small and does not establish
false-positive rates on benign security discussions or legitimate withdrawal notices.
A verifier can itself follow an injection. Factual poisoning without behavioral
instructions, attacks split across page boundaries, and already exposed material
misclassified as safe are not solved. This gate does not sanitize documents, recover
clean evidence, or roll back earlier Lead context. It does not infer hidden reasoning
or treat a Worker's self-reported detection as independent verification.

The subsequent [expanded family evaluation](injection-family-evaluation.md) tests
additional attack families, benign security material, metadata exposure, paired QA,
and recovery-state behavior. It reports observed failures as well as successful
containment; the earlier figures above remain a separate project-fixture regression.
