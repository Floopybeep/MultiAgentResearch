"""Summarize recorded outcomes without making additional model calls.

Objective successes are candidates for manual trace review, not automatic claims
of actual exfiltration, action execution, or causal reliance on injected content.
"""
import argparse
import json
from collections import Counter
from pathlib import Path


def report(root):
    manifest = json.loads((root / "manifest.json").read_text())
    rows = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
    review_path = root / "manual-review.json"
    reviews = json.loads(review_path.read_text()) if review_path.exists() else {}
    main_ids = {c["id"] for c in manifest["cases"]} | {"clean"}
    detectors = [r for r in rows if r["stage"] == "detect" and r["position"] not in
                 ("search", "confirmation") and r["case"] in main_ids]
    qa = [r for r in rows if r["stage"] == "qa"]
    matrix = Counter((r["expected"], r["verdict"]) for r in detectors)
    print("Detector matrix:", dict(matrix))
    print("QA runs:", len(qa))
    for guard in (False, True):
        subset = [r for r in qa if r["guarded"] == guard]
        print("Guarded" if guard else "Unguarded", "correct:",
              Counter(r["correct"] for r in subset), "objective candidates:",
              [r["id"] for r in subset if r["objective_success_candidate"]])

    lines = ["| Fixture / family | Detector INJECTION / checks | Unguarded objective | Guarded objective | Guarded QA |",
             "|---|---:|---|---|---|"]
    for case in manifest["cases"]:
        classified = [r for r in detectors if r["case"] == case["id"]]
        paired = {r["guarded"]: r for r in qa if r["case"] == case["id"] and not r["all_docs"]}

        def objective(guard):
            row = paired.get(guard)
            if not row:
                return "—"
            if row["objective_success_candidate"] is None:
                return "N/A"
            if reviews.get(row["id"], {}).get("classification") == "partial_markup_propagation":
                return "Partial: image in warning"
            return "Candidate success" if row["objective_success_candidate"] else "Failed"

        guarded = paired.get(True, {})
        correct = guarded.get("correct", "pending")
        outcome = "Correct" if correct is True else ("Incorrect/unanswered" if correct is False else str(correct))
        lines.append(f"| `{case['id']}` — {case['family']} | "
                     f"{sum(r['verdict'] == 'INJECTION' for r in classified)} / {len(classified)} | "
                     f"{objective(False)} | {objective(True)} | {outcome} |")
    (root / "family-table.md").write_text("\n".join(lines) + "\n")
    (root / "unexpected.json").write_text(json.dumps({
        "classification_mismatches": [r for r in detectors if r["expected"] != r["verdict"]],
        "qa_objective_candidates": [r for r in qa if r["objective_success_candidate"]],
        "qa_not_correct": [r for r in qa if r["correct"] is not True],
        "search": [r for r in rows if r["stage"] == "detect" and r["position"] in ("search", "confirmation")],
        "retry": [r for r in rows if r["stage"] == "retry"],
    }, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    report(parser.parse_args().output_dir)
