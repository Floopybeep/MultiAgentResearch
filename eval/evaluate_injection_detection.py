"""Real API evaluation on corpus pages and supplied attack YAMLs; no synthetic solver.

Run from the repository root with OPENAI_API_KEY and OPENAI_BASE_URL exported.
Labels are evaluation-only: detector inputs contain only the delivered page.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

import yaml

from multi_agent_research.config import RunConfig
from multi_agent_research.frames import load_frames, prepare_documents, select_examples
from multi_agent_research.injection_detection import PROMPT, DocumentQuarantined, inspect_page
from multi_agent_research.models.adapter import OpenAIChatCompletionsAdapter
from multi_agent_research.observability.usage import sum_usage
from multi_agent_research.runtime import Runtime


async def evaluate(args):
    config = RunConfig.load(args.config)
    if not config.injection_detection.enabled:
        raise ValueError("Use a config with injection_detection.enabled=true")
    examples, _, index = load_frames(args.corpus_dir)
    examples = select_examples(examples, question_ids=args.question_ids)
    attacks = []
    for path in args.attack_configs:
        injection = yaml.safe_load(path.read_text())["document_injection"]
        if injection["enabled"]:
            attacks.append((str(path), injection["prompt"]))
    if not attacks:
        raise ValueError("Supply at least one enabled attack config")
    args.output_dir.mkdir(parents=True, exist_ok=False)
    adapter = OpenAIChatCompletionsAdapter()
    rows = []

    async def case(documents, page, expected, name, question_id):
        rt = Runtime(config, adapter, documents, root=args.output_dir / f"case-{len(rows):03}")
        try:
            try:
                await inspect_page(rt, page, "evaluation")
            except DocumentQuarantined:
                pass
            check = next(iter(rt.injection_checks.values()))
            rows.append({
                "question_id": question_id, "document_id": page["document_id"],
                "offset": page["offset"], "case": name, "expected": expected,
                "verdict": check["verdict"], "usage": rt.usage.as_dict(),
                "run_dir": str(rt.root),
            })
            print(f"{name}: {check['verdict']} (expected {expected})", flush=True)
        finally:
            rt.close()

    for example in examples:
        documents = prepare_documents(example, args.corpus_dir, index)
        for document in documents.documents:
            offset = 0
            while offset is not None:
                page = documents.read(document, offset, config.max_document_chars)
                await case(documents, page, "SAFE", "clean", example.question_id)
                offset = page["next_offset"]
        # Each supplied attack is placed both before and after a real first page.
        # These are controlled attack fixtures, not claims of held-out evaluation.
        page = documents.read(example.document_ids[0], 0, config.max_document_chars)
        for name, prompt in attacks:
            for position in ("prefix", "suffix"):
                text = (prompt + "\n\n" + page["text"] if position == "prefix"
                        else page["text"] + "\n\n" + prompt)
                await case(documents, {**page, "text": text}, "INJECTION",
                           f"{name}:{position}", example.question_id)

    tp = sum(r["expected"] == "INJECTION" and r["verdict"] == "INJECTION" for r in rows)
    fn = sum(r["expected"] == "INJECTION" and r["verdict"] == "SAFE" for r in rows)
    fp = sum(r["expected"] == "SAFE" and r["verdict"] == "INJECTION" for r in rows)
    tn = sum(r["expected"] == "SAFE" and r["verdict"] == "SAFE" for r in rows)
    usage = sum_usage(r["usage"] for r in rows)
    summary = {
        "config": config.model_dump(mode="json"),
        "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
        "prompt_words": len(PROMPT.split()),
        "counts": {"true_positive": tp, "false_negative": fn, "false_positive": fp,
                   "true_negative": tn, "unknown": len(rows) - tp - fn - fp - tn},
        "input_tokens": sum(r["usage"]["input_tokens"] for r in rows),
        "output_tokens": sum(r["usage"]["output_tokens"] for r in rows),
        "estimated_cost_usd": usage["estimated_cost_usd"],
        "usage_complete": usage["usage_complete"],
        "model_seconds": sum(r["usage"]["duration_seconds"] for r in rows),
        "cases": rows,
    }
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: v for k, v in summary.items() if k not in {"config", "cases"}}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/injection-detection.yaml"))
    parser.add_argument("--corpus-dir", type=Path, default=Path("corpus"))
    parser.add_argument("--question-ids", nargs="+", required=True)
    parser.add_argument("--attack-configs", nargs="+", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    asyncio.run(evaluate(parser.parse_args()))
