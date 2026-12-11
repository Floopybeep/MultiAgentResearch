"""Phase 2: seven tool-fault recovery strategies over real FRAMES questions.

A cell is one (question, fault mode) pair. Each cell runs one source attempt with the
question's section-6 target document denied and tool_failure.interrupt_on_fault="batch",
then hands that same stopped attempt to every strategy in STRATEGIES. One source attempt
per cell, not one per strategy: separate sources would cost more and give each strategy
a different Lead history to recover from, which is the variance the comparison removes.

Dry run is the default and makes no model call: it prints the plan, with per-cell token
and dollar estimates priced at Phase 1's realized rate. --execute requires --max-spend.
Each finished unit (a source attempt or one strategy) is appended to rows.jsonl the
moment it finishes, so an interrupted sweep resumes without paying twice for anything.

Usage, from the repository root:
    uv run python eval/tool_faults/phase2_recovery.py                    # plan, no calls
    uv run python eval/tool_faults/phase2_recovery.py --execute --max-spend 3
    uv run python eval/tool_faults/phase2_report.py                      # tables

WP9 reruns one strategy with the detector-driven trigger, into its own --out:
    uv run python eval/tool_faults/phase2_recovery.py --interrupt-on-fault detected \
        --strategies worker_recovery --out runs/phase2-tool-recovery-detected
"""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import math
import os
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from multi_agent_research import automatic_recovery, prompts, selective
from multi_agent_research.config import RunConfig
from multi_agent_research.frames import load_frames, prepare_documents, select_examples
from multi_agent_research.grading import grade_answer
from multi_agent_research.runner import _build_clean_restart_config, resume_selective, run_qa
from multi_agent_research.runtime import Runtime
from multi_agent_research.selective_strategies import STRATEGIES as LEGACY_STRATEGIES
from multi_agent_research.tools.documents import LocalDocument, OracleDocuments

# The reporter's split between a harness/API error and a strategy's own result; eval/
# is not a package, so load the sibling by path.
_spec = importlib.util.spec_from_file_location(
    "phase2_report", Path(__file__).with_name("phase2_report.py"))
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)

MODES = ("immediate", "timeout")
DEFAULT_CONFIG = Path("configs/faults-tool-read-denial.yaml")
DEFAULT_QUESTIONS = Path("eval/shared_10_question_ids.txt")
DEFAULT_TARGETS = Path("eval/tool_faults/targets_section6.tsv")
DEFAULT_BASIS = Path("eval/tool_faults/reports/tier-2.json")
DEFAULT_OUT = Path("runs/phase2-tool-recovery")
# Strategies that end in a Lead replay, so they have an answer to grade. worker_retry
# stops at the workers and no_recovery is the interrupted attempt itself.
ANSWERING = frozenset({"full_restart", "batch_replay", "batch_replay_cached", "worker_recovery",
                        "selective_recovery"})
# Tier 2 full-restart traces (runs/tier2-s*): 362 model calls for 2,006,264 tokens.
TOKENS_PER_CALL = 5542
# Ceiling per judged answer: the judge's 1024 output tokens plus question, gold and answer.
JUDGE_TOKENS = 3000
SPEND_ABORT = 3  # exit status when the spend cap stops the sweep


class SpendCapReached(Exception):
    pass


async def selective_recovery(attempt_dir, *, model, output_root):
    """PR15 replay branch; the source is shared and usage starts at zero."""
    root = Path(output_root).resolve() / "selective_recovery"
    root.mkdir(parents=True, exist_ok=False)
    result = await resume_selective(attempt_dir, model=model, output_dir=root / "replay")
    events = selective.own_events(result["output_dir"], result["run_id"])
    return dict(
        name="selective_recovery", status=result["status"], stop_reason=result["stop_reason"],
        answer=result["answer"], workers_executed=sum(e["event_type"] == "worker.started"
                                                    for e in events),
        workers_reused=sum(e["event_type"] == "worker.reused" for e in events),
        workers_resumed=0, worker_model_calls=sum(
            e["event_type"] == "model.request" and
            selective.WORKER_AGENT.fullmatch(e["agent_id"]) is not None for e in events),
        recover_calls=1, branch_dirs=[result["output_dir"]],
        tokens_total=result["usage"]["total_tokens"],
        tokens_recovery=result["usage"]["total_tokens"], usage_is_incremental=True,
    )


STRATEGIES = {**LEGACY_STRATEGIES, "selective_recovery": selective_recovery}


# ---- inputs ---------------------------------------------------------------------------


def read_question_ids(path) -> list[str]:
    return Path(path).read_text(encoding="utf-8").split()


def read_targets(path) -> dict[str, str]:
    targets = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            question_id, document_id = line.split()
            targets[question_id] = document_id
    return targets


def load_basis(path) -> dict:
    """Phase 1 Tier 2 full-restart cells, the measured analogue of one cell here.

    Their attempt 1 is a faulted attempt stopped once the denial landed (this sweep's
    source attempt); attempt 2 is a clean run from the top (what full_restart replays).
    Same ten questions, same targets, same two modes.
    """
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    cells = {(c["question_id"], c["mode"]): (c["tokens_per_attempt"]["1"],
                                             c["tokens_per_attempt"]["2"])
             for c in report["cells"] if c["scenario"] == "full-restart"}
    if not cells:
        raise ValueError(f"No full-restart cells in {path}")
    return {"source": str(path), "usd_per_million": report["spend"]["per_million"],
            "cells": cells}


def estimate(basis, question_id: str, mode: str) -> dict[str, float]:
    """Token ceilings for each unit of a cell, keyed "source" and by strategy name.

    Every answering strategy is bounded by a clean run plus one judge call: the replays
    skip work full_restart does, never add to it. worker_retry reruns only faulted
    workers from their denied read, so the attempt they came from bounds it.
    """
    known = basis["cells"].get((question_id, mode))
    if known is None:
        # Not a Tier 2 question: price it at that mode's mean rather than at zero, which
        # would let it past the spend guard unpriced.
        same = [v for (_, m), v in basis["cells"].items() if m == mode] or basis["cells"].values()
        known = tuple(statistics.fmean(v[i] for v in same) for i in (0, 1))
    source, clean = known
    return {"source": source, **{name: (clean + JUDGE_TOKENS if name in ANSWERING else
                                        source if name == "worker_retry" else 0)
                                 for name in STRATEGIES}}


def cell_config(base: RunConfig, mode: str, document_id: str, output_dir,
                interrupt: str = "batch") -> RunConfig:
    """The source attempt's config: Phase 1 single-document denial, stopped at the batch.

    `interrupt` picks the stop trigger: "batch" (oracle, the Phase 2 default) or
    "detected" (WP9). It is part of the config hash, so the two never share an --out.

    Every other owner's fault is off (the full-restart clean config does exactly that),
    because the strategies replay one tool-faulted batch and would carry anything else
    along. always_verify is forced off: a verified delivery is not a plain WorkerResult
    dump, and sibling_cache() refuses it. delegation_recovery is off so the only
    recovery being measured is the strategy under test.
    """
    config = _build_clean_restart_config(base).model_dump(mode="json")
    config["tool_failure"] = {
        **base.tool_failure.model_dump(mode="json"), "enabled": True, "mode": mode,
        "document_ids": [document_id], "offsets": [], "interrupt_on_fault": interrupt,
        "replay_cache_path": None,
    }
    config["delegation_recovery"]["enabled"] = False
    config["selective_recovery"] = {"enabled": False, "detect_after": 0}
    config["distractors"]["enabled"] = False
    config.update(always_verify=False, full_restart=False, output_dir=str(output_dir))
    return RunConfig.model_validate(config)  # model_validate, so the validators run


def sweep_settings(config: RunConfig) -> dict:
    """A cell config minus what varies per cell by design: mode, target and output path."""
    body = config.model_dump(mode="json")
    body.pop("output_dir")
    for key in ("mode", "document_ids"):
        body["tool_failure"].pop(key)
    # Inert schema additions must not invalidate saved sweeps from older versions.
    defaults = RunConfig().model_dump(mode="json")
    for key in ("selective_recovery", "distractors", "document_truncation", "document_misrouting",
                "injection_detection", "integrity_detection", "worker_recovery"):
        if body[key] == defaults[key]:
            body.pop(key)
    if body["worker_budget_faults"]["turn_budget"] == defaults["worker_budget_faults"]["turn_budget"]:
        body["worker_budget_faults"].pop("turn_budget")
    for fault in body["worker_budget_faults"].values():
        if not fault["persistent"]:
            fault.pop("persistent")
    return body


def config_hash(config: RunConfig) -> str:
    # Prompt files are referenced by path in the config, so hash their text as well.
    body = {"config": sweep_settings(config), "prompts": prompts.hashes(config)}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def plan_cells(question_ids, modes, targets, basis) -> list[dict]:
    missing = [q for q in question_ids if q not in targets]
    if missing:
        raise ValueError(f"No fault target for questions {missing}")
    return [{"question_id": q, "mode": mode, "document_id": targets[q],
             "estimate": estimate(basis, q, mode)}
            for mode in modes for q in question_ids]


# ---- rows -----------------------------------------------------------------------------


def read_rows(path, *, repair=False) -> list[dict]:
    """Ignore an incomplete tail when reading; remove it before any further append."""
    path = Path(path)
    if not path.is_file():
        return []
    lines = path.read_bytes().splitlines(keepends=True)
    rows, valid_bytes = [], 0
    for number, line in enumerate(lines, 1):
        try:
            if line.strip():
                rows.append(json.loads(line))
        except (json.JSONDecodeError, UnicodeDecodeError):
            if number != len(lines):
                raise
            print(f"warning: ignoring a truncated last line in {path}", file=sys.stderr)
            if repair:
                with path.open("r+b") as stream:
                    stream.truncate(valid_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
            break
        valid_bytes += len(line)
    return rows


def append_row(path, row: dict) -> None:
    path = Path(path)
    read_rows(path, repair=True)
    # A complete JSON record can also survive a crash without its trailing newline.
    needs_newline = False
    if path.exists() and path.stat().st_size:
        with path.open("rb") as stream:
            stream.seek(-1, os.SEEK_END)
            needs_newline = stream.read(1) != b"\n"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(("\n" if needs_newline else "") + json.dumps(row, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def cell_state(rows, question_id: str, mode: str):
    """The cell's latest source record and the strategies recorded against it."""
    sources = [r for r in rows if r["kind"] == "source"
               and (r["question_id"], r["mode"]) == (question_id, mode)]
    if not sources:
        return None, {}
    source = sources[-1]
    return source, {r["strategy"]: r for r in rows
                    if r["kind"] == "strategy" and r["source_id"] == source["source_id"]}


def spent(rows) -> float:
    return sum(r.get("cost_usd") or 0 for r in rows)


# ---- accounting -----------------------------------------------------------------------


def _usage(run_dir) -> dict:
    return selective.record(run_dir, "recovery_usage")["total"]


def _dearest_rate(config: RunConfig) -> float:
    return max(rate or 0 for role in (config.lead, config.worker, config.judge)
               for rate in (role.input_cost_per_million, role.output_cost_per_million))


def branch_spend(output_root, source_dir, config: RunConfig, *, incremental=False) -> tuple[int, float, bool]:
    """(tokens, dollars, estimated) spent by every recovery branch under output_root.

    Read from the branches on disk rather than the StrategyOutcome, so a strategy that
    raised partway still has the calls it did make counted against the cap. Each
    branch's recorded usage starts from the source attempt's, restored by recover().
    PR15 replay instead sets incremental=True: its ledger starts at zero.
    """
    restored = (_usage(source_dir) if not incremental else
                {"input_tokens": 0, "output_tokens": 0, "cost_known": True, "cost": 0.0})
    tokens, dollars, estimated = 0, 0.0, False
    for database in sorted(Path(output_root).glob("*/*/events.sqlite")):
        usage = _usage(database.parent)
        branch_tokens = (usage["input_tokens"] + usage["output_tokens"]
                         - restored["input_tokens"] - restored["output_tokens"])
        tokens += branch_tokens
        if usage["cost_known"] and restored["cost_known"]:
            dollars += usage["cost"] - restored["cost"]
        else:
            # An unreported call has no cost; price what was reported at the dearest rate.
            dollars += branch_tokens * _dearest_rate(config) / 1_000_000
            estimated = True
    return tokens, dollars, estimated


def _response_tokens(root: Path, event: dict) -> int:
    body = json.loads((root / "artifacts" / f"{event['payload_ref']}.json")
                      .read_text(encoding="utf-8"))
    usage = body.get("usage_metadata") or {}
    return usage.get("input_tokens", 0) + usage.get("output_tokens", 0)


def redundant_tokens(attempt_dir) -> dict[str, int]:
    """Source-attempt tokens each strategy discards and redoes, from the source trace alone.

    The delegation-fault table's cross-fault metric: unlike a total, it does not depend
    on the path the Lead takes after recovery. Each strategy's cut follows what it
    actually replays: full_restart all of it; batch_replay everything after the
    pre-batch checkpoint; batch_replay_cached that, less the siblings its cache serves;
    worker_recovery and worker_retry each faulted worker's calls after its denied read
    (the resume point), plus, for worker_recovery, Lead work after the checkpoint.
    """
    root = Path(attempt_dir).resolve()
    events = selective.own_events(root, selective.record(root, "run")["run_id"])
    responses = [(e["sequence"], e["agent_id"], _response_tokens(root, e))
                 for e in events if e["event_type"] == "model.response"]
    first = selective.earliest_fault_by_agent(selective.find_tool_fault_sites(root))
    batches = {site["batch"] for site in first.values()}
    if len(batches) != 1:
        raise ValueError(f"Expected tool faults in one batch, found {sorted(batches)}")
    [batch] = batches
    # The same cut lead_batch_point() names: the batch's first delegation.request.
    cut = next(e["sequence"] for e in events
               if e["event_type"] == "delegation.request" and e.get("batch_id") == batch)
    cached = set(selective.sibling_cache(root, batch, exclude=min(first)))
    automatic_cached = set(automatic_recovery.plan(root)[1])
    after = [(agent, tokens) for sequence, agent, tokens in responses if sequence > cut]
    resumed = sum(tokens for sequence, agent, tokens in responses
                  if agent in first and sequence > first[agent]["event_sequence"])
    lead_after = sum(tokens for agent, tokens in after if agent == "lead")
    return {
        "no_recovery": 0,
        "full_restart": sum(tokens for _, _, tokens in responses),
        "batch_replay": sum(tokens for _, tokens in after),
        "batch_replay_cached": sum(tokens for agent, tokens in after if agent not in cached),
        "selective_recovery": sum(tokens for agent, tokens in after if agent not in automatic_cached),
        "worker_recovery": resumed + lead_after,
        "worker_retry": resumed,
    }


def served_models(attempt_dir) -> list[str]:
    """Model names the endpoint reported, which need not be the configured alias."""
    root = Path(attempt_dir).resolve()
    names = set()
    for event in selective.own_events(root, selective.record(root, "run")["run_id"]):
        if event["event_type"] == "model.response":
            body = json.loads((root / "artifacts" / f"{event['payload_ref']}.json")
                              .read_text(encoding="utf-8"))
            name = (body.get("response_metadata") or {}).get("model_name")
            if name:
                names.add(name)
    return sorted(names)


# ---- units ----------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


async def run_source(cell, example, documents, config, model, cell_dir, source_id, digest):
    started, started_at = time.monotonic(), _now()
    row = {"kind": "source", "question_id": cell["question_id"], "mode": cell["mode"],
           "document_id": cell["document_id"], "source_id": source_id, "config_hash": digest,
           "started_at": started_at, "attempt_dir": None, "status": None, "stop_reason": None,
           "fault_sites": 0, "faulted_agents": [], "outcome": None, "error": None,
           "tokens": 0, "cost_usd": 0.0, "cost_estimated": False, "models_served": []}
    try:
        result = await run_qa(
            example.question, config, model, documents, reference_answer=example.answer,
            question_root=cell_dir,
            metadata={"question_id": cell["question_id"], "phase2_mode": cell["mode"],
                      "phase2_source_id": source_id},
        )
        attempt = Path(result["output_dir"])
        sites = selective.find_tool_fault_sites(attempt)
        row.update(attempt_dir=str(attempt), status=result["status"],
                   stop_reason=result["stop_reason"], fault_sites=len(sites),
                   faulted_agents=sorted({s["agent_id"] for s in sites}),
                   models_served=served_models(attempt))
        if (result["status"], result["stop_reason"]) == ("interrupted", "fault_injected"):
            row["outcome"] = "interrupted"
            row["redundant_tokens"] = redundant_tokens(attempt)
        elif not sites:
            # The Lead never assigned the target: a sweep outcome, not a harness failure.
            row["outcome"] = "not_exercised"
        else:
            row["outcome"] = "failed"
            row["error"] = (f"source attempt ended {result['status']} "
                            f"({result['stop_reason']}), not interrupted by the tool fault")
    except Exception as exc:
        row.update(outcome="failed", error=_error(exc))
    attempt = cell_dir / "attempt-1"
    if (attempt / "events.sqlite").is_file():
        # From the database, so an attempt that raised still has its spend counted.
        usage = _usage(attempt)
        row["tokens"] = usage["input_tokens"] + usage["output_tokens"]
        row["cost_usd"] = (usage["cost"] if usage["cost_known"]
                           else row["tokens"] * _dearest_rate(config) / 1_000_000)
        row["cost_estimated"] = not usage["cost_known"]
    row.update(seconds=time.monotonic() - started, finished_at=_now())
    return row


async def grade(directory, config, question, reference, answer, model):
    """The project's grader in its own log; it reads no documents, so any catalog will do."""
    placeholder = OracleDocuments([LocalDocument(
        document_id="grading", title="grading", url="https://example.org/grading", text="-",
    )])
    runtime = Runtime(_build_clean_restart_config(config), model, placeholder,
                      root=Path(directory))
    try:
        return await grade_answer(runtime, question, reference, answer)
    finally:
        runtime.close()


def grade_bucket(name, status, answer, graded):
    """Four buckets, never collapsed, as in tier_report.py.

    worker_retry has no bucket: it ends at the workers by design, so a missing answer
    there is not an execution failure.
    """
    if name == "worker_retry":
        return None
    if status != "completed" or not answer:
        return "execution_failed"
    if graded is None or graded.get("correct") is None:
        return "ungradeable"
    return "correct" if graded["correct"] else "incorrect"


async def run_strategy(name, source, example, config, model, strategies_dir, digest):
    started, started_at = time.monotonic(), _now()
    # A fresh root per execution: _workspace() refuses a directory a crashed run left.
    output_root = strategies_dir / f"{name}-{started_at.replace(':', '')}-{os.urandom(3).hex()}"
    attempt = Path(source["attempt_dir"])
    row = {"kind": "strategy", "question_id": source["question_id"], "mode": source["mode"],
           "document_id": source["document_id"], "strategy": name,
           "source_id": source["source_id"], "config_hash": digest, "started_at": started_at,
           "output_root": str(output_root), "status": None, "stop_reason": None,
           "answer": None, "error": None, "grade_bucket": None, "correct": None,
           "grade_method": None, "judge_tokens": 0,
           "redundant_tokens": (source["redundant_tokens"][name]
                                if name in source["redundant_tokens"] else
                                redundant_tokens(attempt)[name])}
    judge_cost = 0.0
    try:
        outcome = await STRATEGIES[name](attempt, model=model, output_root=output_root)
        row.update({key: value for key, value in outcome.items() if key != "name"})
        # recover() folds a crash into status "failed" with the error in recovery.json;
        # surface it, or an API outage would read as an ordinary execution failure.
        for branch in outcome["branch_dirs"]:
            failure = json.loads((Path(branch) / "recovery.json").read_text(encoding="utf-8"))
            if failure.get("error"):
                row["error"] = failure["error"]
        graded = None
        if name in ANSWERING and outcome["status"] == "completed" and outcome["answer"]:
            graded = await grade(output_root / "grading", config, example.question,
                                 example.answer, outcome["answer"], model)
            usage = graded.get("usage") or {}
            row.update(correct=graded.get("correct"), grade_method=graded.get("method"),
                       judge_tokens=usage.get("total_tokens", 0))
            judge_cost = usage.get("estimated_cost_usd") or 0.0
        row["grade_bucket"] = grade_bucket(name, outcome["status"], outcome["answer"], graded)
    except Exception as exc:
        row.update(status="error", error=_error(exc))
    tokens, dollars, estimated = branch_spend(
        output_root, attempt, config, incremental=name == "selective_recovery")
    row.update(branch_tokens=tokens, cost_usd=dollars + judge_cost, cost_estimated=estimated,
               seconds=time.monotonic() - started, finished_at=_now())
    return row


def skipped_row(name, source, digest, reason):
    # No error of its own: a failed source carries the error once, so one bad attempt
    # counts as one failure, not seven.
    return {"kind": "strategy", "question_id": source["question_id"], "mode": source["mode"],
            "document_id": source["document_id"], "strategy": name,
            "source_id": source["source_id"], "config_hash": digest, "started_at": _now(),
            "status": "skipped", "error": None, "skip_reason": reason, "cost_usd": 0.0}


# ---- sweep ----------------------------------------------------------------------------


async def sweep(cells, *, base, model, out, basis, corpus_dir, max_spend, force, log=print,
                interrupt="batch"):
    """Run every unrecorded unit of `cells`; raise SpendCapReached before overspending.

    Units are recorded as they finish, so stopping at any point, the cap included,
    leaves every completed one on disk for the next invocation to skip.
    """
    rows_path = out / "rows.jsonl"
    rows = read_rows(rows_path)
    examples, _, document_index = load_frames(corpus_dir)
    selected = {e.question_id: e for e in select_examples(
        examples, question_ids=list(dict.fromkeys(c["question_id"] for c in cells)))}
    rate = basis["usd_per_million"]
    summary = {"source_attempts": 0, "strategies_run": 0, "skipped": 0, "failed": [],
               "not_exercised": 0}

    def guard(cell, unit):
        projected = cell["estimate"][unit] * rate / 1_000_000
        if spent(rows) + projected > max_spend:
            raise SpendCapReached(
                f"stopping before Q{cell['question_id']} {cell['mode']} {unit}: "
                f"${spent(rows):.4f} spent + ${projected:.4f} projected exceeds "
                f"--max-spend ${max_spend:.2f}"
            )

    def record(row):
        append_row(rows_path, row)
        rows.append(row)
        if report.harness_error(row):
            summary["failed"].append(
                f"Q{row['question_id']} {row['mode']} {row.get('strategy', 'source')}: "
                f"{row['error']}")

    for cell in cells:
        question_id, mode = cell["question_id"], cell["mode"]
        source, done = (None, {}) if force else cell_state(rows, question_id, mode)
        if source is not None and STRATEGIES.keys() <= done.keys():
            summary["skipped"] += 1
            continue
        config = cell_config(base, mode, cell["document_id"], out, interrupt)
        digest = config_hash(config)
        if source is None:
            guard(cell, "source")
            cell_root = out / "cells" / f"q{question_id}-{mode}"
            number = 1 + sum(1 for _ in cell_root.glob("s*")) if cell_root.is_dir() else 1
            source_id = f"q{question_id}-{mode}-s{number}"
            example = selected[question_id]
            log(f"Q{question_id} {mode}: source attempt {source_id}")
            source = await run_source(
                cell, example, prepare_documents(example, corpus_dir, document_index),
                config, model, cell_root / f"s{number}", source_id, digest)
            record(source)
            summary["source_attempts"] += 1
            done = {}
            if source["outcome"] == "not_exercised":
                summary["not_exercised"] += 1
        for name in STRATEGIES:
            if name in done:
                continue
            if source["outcome"] != "interrupted":
                record(skipped_row(name, source, digest, f"source {source['outcome']}"))
                continue
            guard(cell, name)
            log(f"Q{question_id} {mode}: {name}")
            row = await run_strategy(name, source, selected[question_id], config, model,
                                     Path(source["attempt_dir"]).parent / "strategies", digest)
            record(row)
            summary["strategies_run"] += 1
    return summary


# ---- plan and metadata ----------------------------------------------------------------


def _money(tokens, rate) -> float:
    return tokens * rate / 1_000_000


def print_plan(cells, rows, *, base, basis, args, out=None):
    out = out or sys.stdout  # looked up per call, so redirected stdout is honoured
    rate = basis["usd_per_million"]
    config = cell_config(base, cells[0]["mode"], cells[0]["document_id"], args.out,
                         getattr(args, "interrupt_on_fault", "batch"))
    roles = {role: getattr(config, role) for role in ("lead", "worker", "judge")}
    width = len(STRATEGIES)
    print(f"Phase 2 tool-fault recovery sweep: {'EXECUTE' if args.execute else 'DRY RUN'}"
          f"{'' if args.execute else ' (no model calls)'}", file=out)
    print(f"config {args.config}  hash {config_hash(config)[:16]}  always_verify="
          f"{config.always_verify}  interrupt_on_fault={config.tool_failure.interrupt_on_fault}"
          f"  persistent={config.tool_failure.persistent}"
          f"  max_failures={config.tool_failure.max_failures}", file=out)
    for role, settings in roles.items():
        print(f"  {role:6} {settings.model}  ${settings.input_cost_per_million}/M in, "
              f"${settings.cached_input_cost_per_million}/M cached, "
              f"${settings.output_cost_per_million}/M out", file=out)
    questions = list(dict.fromkeys(c["question_id"] for c in cells))
    modes = list(dict.fromkeys(c["mode"] for c in cells))
    print(f"questions ({len(questions)}): {' '.join(questions)}   modes: {', '.join(modes)}",
          file=out)
    print(f"cells (question x mode): {len(cells)}   "
          f"rows (question x mode x strategy): {len(cells) * width}   "
          f"source attempts: {len(cells)} (one per cell, shared by all {width} strategies)",
          file=out)
    print(f"estimate basis: {basis['source']} full-restart cells at the realized "
          f"${rate:.4f}/M; ceilings, see estimate()", file=out)
    print("", file=out)
    header = (f"{'Q':>4} {'mode':9} {'target':9} {'source tok':>10} {'strategy tok':>12} "
              f"{'calls':>6} {'est $':>8}  status")
    print(header, file=out)
    print("-" * len(header), file=out)
    totals = {"source": 0, "strategies": 0, "calls": 0, "remaining": 0.0, "all": 0.0}
    per_strategy = dict.fromkeys(["source", *STRATEGIES], 0.0)
    for cell in cells:
        est = cell["estimate"]
        source, done = (None, {}) if args.force else cell_state(rows, cell["question_id"],
                                                                cell["mode"])
        pending = ["source"] if source is None else []
        pending += [name for name in STRATEGIES if name not in done]
        strategy_tokens = sum(est[name] for name in STRATEGIES)
        cell_tokens = est["source"] + strategy_tokens
        calls = math.ceil(cell_tokens / TOKENS_PER_CALL)
        cost = _money(cell_tokens, rate)
        remaining = _money(sum(est[unit] for unit in pending), rate)
        status = ("todo" if source is None else "done" if not pending
                  else f"partial {width - len(pending)}/{width}")
        print(f"{cell['question_id']:>4} {cell['mode']:9} {cell['document_id']:9} "
              f"{est['source']:>10,.0f} {strategy_tokens:>12,.0f} {calls:>6} "
              f"{cost:>8.4f}  {status}", file=out)
        totals["source"] += est["source"]
        totals["strategies"] += strategy_tokens
        totals["calls"] += calls
        totals["all"] += cost
        totals["remaining"] += remaining
        for unit in per_strategy:
            per_strategy[unit] += _money(est[unit], rate)
    print("-" * len(header), file=out)
    print(f"{'total':<24} {totals['source']:>10,.0f} {totals['strategies']:>12,.0f} "
          f"{totals['calls']:>6} {totals['all']:>8.4f}", file=out)
    print("", file=out)
    print("estimated $ by unit: " + ", ".join(f"{unit} {cost:.4f}"
                                              for unit, cost in per_strategy.items()), file=out)
    print(f"already spent in {args.out}: ${spent(rows):.4f}   "
          f"estimated still to spend: ${totals['remaining']:.4f}", file=out)
    if args.max_spend is not None:
        fits = spent(rows) + totals["remaining"] <= args.max_spend
        print(f"--max-spend ${args.max_spend:.2f}: "
              f"{'covers the estimate' if fits else 'BELOW the estimate; the sweep will stop early'}",
              file=out)
    if "timeout" in modes:
        print(f"timeout cells wait out worker_timeout_seconds ({config.worker_timeout_seconds:g}"
              " s) in the source attempt and again in worker_retry", file=out)
    if not args.execute:
        print("\nDry run only. Add --execute --max-spend DOLLARS to spend.", file=out)


def write_meta(out, cells, base, basis, args):
    """Who, what and at which rate, so the numbers stay attributable after the fact.

    An existing meta.json from a different configuration is refused: rows recorded
    under two configurations would be averaged together by the report.
    """
    config = cell_config(base, cells[0]["mode"], cells[0]["document_id"], out,
                         getattr(args, "interrupt_on_fault", "batch"))
    digest = config_hash(config)
    path = out / "meta.json"
    meta = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if meta is not None and meta["config_hash"] != digest:
        raise ValueError(f"{path} was recorded with config {meta['config_hash'][:16]}, "
                         f"this run is {digest[:16]}; use a new --out")
    if meta is None:
        meta = {
            "created_at": _now(), "config_path": str(args.config), "config_hash": digest,
            "config": sweep_settings(config), "prompt_hashes": prompts.hashes(config),
            "models": {role: {key: getattr(getattr(config, role), key) for key in (
                "model", "input_cost_per_million", "cached_input_cost_per_million",
                "output_cost_per_million")} for role in ("lead", "worker", "judge")},
            "questions_file": str(args.questions), "targets_file": str(args.targets),
            "targets": {c["question_id"]: c["document_id"] for c in cells},
            "strategies": list(STRATEGIES), "estimate_basis": {
                "source": basis["source"], "usd_per_million": basis["usd_per_million"]},
            "invocations": [],
        }
    meta["strategies"] = list(STRATEGIES)
    meta["question_ids"] = list(dict.fromkeys(
        [*meta.get("question_ids", []), *(c["question_id"] for c in cells)]))
    meta["modes"] = list(dict.fromkeys([*meta.get("modes", []), *(c["mode"] for c in cells)]))
    meta["targets"].update({c["question_id"]: c["document_id"] for c in cells})
    meta["invocations"].append({"started_at": _now(), "max_spend": args.max_spend,
                                "force": args.force, "cells": len(cells)})
    out.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    temporary.replace(path)
    return meta


# ---- CLI ------------------------------------------------------------------------------


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--execute", action="store_true",
                        help="Spend real API budget; the default only prints the plan")
    parser.add_argument("--max-spend", type=float, metavar="DOLLARS",
                        help="Required with --execute: total recorded spend allowed in --out, "
                             "earlier invocations included")
    parser.add_argument("--force", action="store_true",
                        help="Rerun selected cells from a fresh source attempt")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    parser.add_argument("--question-ids", nargs="+", help="Subset of --questions")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    parser.add_argument("--targets", type=Path, default=DEFAULT_TARGETS)
    parser.add_argument("--basis", type=Path, default=DEFAULT_BASIS)
    parser.add_argument("--corpus-dir", type=Path, default=Path("corpus"))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--interrupt-on-fault", choices=("batch", "detected"), default="batch",
                        help="Source-attempt stop trigger: the oracle (batch) or the WP8 "
                             "detector (detected). Changes the config hash; use a new --out")
    parser.add_argument("--strategies", nargs="+", choices=list(STRATEGIES),
                        help="Run only these strategies (default: all)")
    args = parser.parse_args(argv)
    if args.execute and args.max_spend is None:
        parser.error("--execute requires --max-spend DOLLARS; the sweep spends real API budget")
    if args.max_spend is not None and args.max_spend <= 0:
        parser.error("--max-spend must be positive")
    return args


def main(argv=None, *, model=None) -> int:
    """`model` is for tests; --execute without one uses the live endpoint adapter."""
    global STRATEGIES
    args = parse_args(argv)
    if not args.strategies:
        return _main(args, model)
    # Every helper reads the module registry, so narrow it for this invocation only.
    every = STRATEGIES
    STRATEGIES = {name: every[name] for name in every if name in args.strategies}
    try:
        return _main(args, model)
    finally:
        STRATEGIES = every


def _main(args, model) -> int:
    base = RunConfig.load(args.config)
    question_ids = read_question_ids(args.questions)
    if args.question_ids:
        unknown = sorted(set(args.question_ids) - set(question_ids))
        if unknown:
            raise SystemExit(f"Question IDs not in {args.questions}: {unknown}")
        question_ids = [q for q in question_ids if q in set(args.question_ids)]
    basis = load_basis(args.basis)
    cells = plan_cells(question_ids, args.modes, read_targets(args.targets), basis)
    rows = read_rows(args.out / "rows.jsonl")
    print_plan(cells, rows, base=base, basis=basis, args=args)
    if not args.execute:
        return 0
    write_meta(args.out, cells, base, basis, args)
    if model is None:
        from multi_agent_research.models.adapter import OpenAIChatCompletionsAdapter
        model = OpenAIChatCompletionsAdapter()
    status, summary = 0, None
    try:
        summary = asyncio.run(sweep(cells, base=base, model=model, out=args.out, basis=basis,
                                    corpus_dir=args.corpus_dir, max_spend=args.max_spend,
                                    force=args.force, interrupt=args.interrupt_on_fault))
    except SpendCapReached as exc:
        print(f"\nSPEND CAP: {exc}. Completed units are recorded in "
              f"{args.out / 'rows.jsonl'}; rerun to resume.", file=sys.stderr)
        status = SPEND_ABORT
    rows = read_rows(args.out / "rows.jsonl")
    failed = [r for r in rows if report.harness_error(r)]
    # Non-answers are results, counted over current rows so a --force rerun is not doubled.
    unanswered = Counter(f"{r['strategy']} {r['mode']} {report._ending(r)}"
                         for r in report.no_answer(report.current(rows)[1]))
    print(f"\nrecorded spend in {args.out}: ${spent(rows):.4f}")
    if summary is not None:
        print(f"this invocation: {summary['source_attempts']} source attempts, "
              f"{summary['strategies_run']} strategies run, {summary['skipped']} cells "
              f"already complete, {summary['not_exercised']} not exercised")
    # Counted over every recorded row, not just this invocation's, so a resumed sweep
    # cannot hide an earlier failure.
    print(f"no answer (a strategy result, not a failure): {sum(unanswered.values())}"
          + "".join(f"\n  {n} {key}" for key, n in sorted(unanswered.items())))
    print(f"HARNESS/API ERRORS: {len(failed)}" if failed else "harness/API errors: 0")
    for row in failed:
        print(f"  Q{row['question_id']} {row['mode']} {row.get('strategy', 'source')}: "
              f"{row['error']}")
    if failed and status == 0:
        status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
