"""Run budget-fault conditions with the `mar` CLI, resuming where earlier runs stopped.

Each condition writes to runs/budget/<condition>/. A question is skipped once any batch
there records its final result in batch.json, so an interrupted campaign restarts without
repeating finished work. Credentials come from OPENAI_API_KEY / OPENAI_BASE_URL.

    uv run python eval/budget_faults/run.py --set pilot
    uv run python eval/budget_faults/run.py --set main
"""

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SHARED_10 = (ROOT / "eval" / "shared_10_question_ids.txt").read_text().split()
PILOT_QUESTIONS = ["6", "25"]  # stable_38, outside the shared 10: development only
PILOT = ["tool1-wrckpt", "tool1-wrstart", "gen128-wrckpt", "turn1-wrckpt",
         "tool1persist-wrckpt2", "tool1-selective"]
MAIN = sorted(p.stem for p in (HERE / "configs").glob("*.yaml"))


def finished(condition_dir: Path) -> set[str]:
    done = set()
    for manifest in condition_dir.glob("*/batch.json"):
        for result in json.loads(manifest.read_text(encoding="utf-8")).get("results", []):
            attempt = result.get("selected_attempt")
            if attempt is None:  # Preparation failures have no completed run.
                continue
            qid = str(result["question_id"])
            final = manifest.parent / "questions" / qid / f"attempt-{attempt}" / "run.json"
            if final.is_file():
                done.add(qid)
    return done


def run(condition, questions, runs_root):
    out = runs_root / condition
    todo = [q for q in questions if q not in finished(out)] if out.exists() else questions
    if not todo:
        return condition, "skipped", 0
    log = runs_root / f"{condition}.log"
    with log.open("a", encoding="utf-8") as handle:
        code = subprocess.call(
            ["uv", "run", "mar", "--config", str(HERE / "configs" / f"{condition}.yaml"),
             "--question-ids", *todo, "--output-dir", str(out)],
            cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT,
        )
    return condition, f"exit {code}", len(todo)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--set", choices=["pilot", "main"], required=True)
    parser.add_argument("--conditions", nargs="+", help="Subset of condition names")
    # The endpoint allows 7 parallel requests per key and one question can use 5:
    # run conditions one at a time, or 429s (SDK retries are off) fail workers.
    parser.add_argument("--parallel", type=int, default=1)
    args = parser.parse_args()
    missing = [k for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Export {', '.join(missing)} first")
    if args.set == "pilot":
        conditions, questions, runs_root = PILOT, PILOT_QUESTIONS, ROOT / "runs" / "budget-pilot"
    else:
        conditions, questions, runs_root = MAIN, SHARED_10, ROOT / "runs" / "budget"
    conditions = args.conditions or conditions
    runs_root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(args.parallel) as pool:
        for condition, status, count in pool.map(
                lambda c: run(c, questions, runs_root), conditions):
            print(f"{condition}: {status} ({count} questions)", flush=True)


if __name__ == "__main__":
    main()
