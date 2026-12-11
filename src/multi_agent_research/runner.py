"""QA attempts, oracle-triggered full restart and combined accounting."""

import asyncio
import json
import logging
import time
from contextlib import AsyncExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from . import automatic_recovery, prompts, selective
from .config import RunConfig
from .grading import grade_answer
from .graphs.research import build_research
from .models.adapter import ModelAdapter
from .observability.usage import sum_usage
from .recovery import open_branch
from .runtime import Runtime
from .storage.checkpoints import checkpoint_store
from .tools.documents import OracleDocuments

logger = logging.getLogger(__name__)


def _build_clean_restart_config(base_config: RunConfig) -> RunConfig:
    """Copy the saved experimental baseline without normalizing any resource limits."""
    clean = base_config.model_copy(deep=True)
    for name in (
        "document_injection", "pipeline_fault", "connection_drop", "result_timeout", "tool_failure",
        "document_truncation", "document_misrouting",
    ):
        getattr(clean, name).enabled = False
    clean.worker_budget_faults.turn_budget.enabled = False
    clean.worker_budget_faults.generation_budget.enabled = False
    clean.worker_budget_faults.tool_call_budget.enabled = False
    return clean


async def _run_attempt(
    runtime: Runtime, question: str, reference_answer: str | None,
    metadata: dict[str, Any] | None, attempt_number: int, previous_run_id: str | None,
    point: dict | None = None,
) -> dict[str, Any]:
    config = runtime.config
    started = time.monotonic()
    prompt_hashes = prompts.hashes(config, include_verifier=config.always_verify)
    runtime.db.record("prompts", prompt_hashes)
    runtime.event("run.started", "lead", {
        "task_type": "frames_qa", "query": question, "metadata": metadata or {},
        "prompt_hashes": prompt_hashes, "attempt_number": attempt_number,
        "previous_run_id": previous_run_id, "strategy": config.strategy,
        "faults_enabled": runtime.faults_enabled,
    })
    snapshots = runtime.snapshot_documents()
    async with AsyncExitStack() as stack:
        # Each restart attempt owns a new, empty checkpointer, not a resumed checkpoint.
        saver = await stack.enter_async_context(
            checkpoint_store(runtime.root / "checkpoints.sqlite")
        )
        invocation_config = {
            "configurable": {"thread_id": runtime.run_id},
            # One step per tool plus routing/model steps; turn limits still apply.
            "recursion_limit": (config.lead.max_output_tokens + 4) * config.max_lead_turns + 10,
        }
        initial_state = {
            "messages": [
                SystemMessage(
                    content=prompts.render(
                        prompts.load("lead", config.lead_prompt), runtime.prompt_context,
                    )
                    + f"\nLimits: {config.max_lead_turns} lead turns, "
                    f"{config.max_batches} batches, "
                    f"{config.max_workers_per_batch} workers per batch. "
                    f"Spawn at least {config.minimum_worker} workers in each delegation batch."
                ),
                HumanMessage(content=json.dumps({
                    "question": question, "available_documents": runtime.documents.catalog(),
                })),
            ],
            "results": {}, "batches": 0, "turns": 0,
        }
        graph = build_research(runtime, saver)
        if point is not None:
            invocation_config = point["graph_config"]
            restored = await graph.aget_state(invocation_config)
            if not restored.next:
                raise ValueError("Recovery point has no pending operation")
            initial_state = restored.values
        reset_audit = {
            "previous_run_id": previous_run_id,
            "previous_runtime_closed": previous_run_id is not None,
            "thread_id": invocation_config["configurable"]["thread_id"],
            "checkpointer_type": type(saver).__name__,
            "empty_checkpointer": await saver.aget_tuple(invocation_config) is None,
            "initial_plan_ref": runtime.memory.ref,
            "initial_message_count": len(initial_state["messages"]),
            "initial_worker_results": len(initial_state["results"]),
            "initial_lead_turns": initial_state["turns"],
            "initial_batches": initial_state["batches"],
            "initial_model_inputs": len(runtime.model_inputs),
            "initial_verifications": len(runtime.verifications),
            "initial_model_calls": runtime.usage.calls,
            "initial_document_injection_count": runtime.document_injection_count,
            "initial_tool_failure_count": runtime.tool_failure_state.failures,
            "initial_tool_failure_attempts": len(runtime.tool_failure_state.attempts),
            "initial_denied_pages": len(runtime.tool_failure_state.denied),
            "initial_injected_faults": len(runtime.injected_faults),
            "faults_enabled": runtime.faults_enabled,
        }
        runtime.event("attempt.started", "system", reset_audit)
        try:
            # Fault events never cancel calls. The graph stops at a completed node/batch.
            # Ordinary configured deadlines still apply and produce native failures.
            state = await asyncio.wait_for(
                graph.ainvoke(None if point else initial_state, invocation_config, durability="sync"),
                config.run_timeout_seconds,
            )
        except TimeoutError:
            state = {"status": "budget_exhausted", "stop_reason": "run_timeout"}
        except Exception as exc:
            state = {
                "status": "failed",
                "stop_reason": f"{type(exc).__name__}: {runtime.log.redact(str(exc))}",
            }
        if state.get("status") == "interrupted":
            runtime.event("attempt.interrupted", "system", {
                "reason": "fault_injected", "injected_faults": runtime.injected_faults.copy(),
                "active_calls_cancelled": False,
            }, [ids[-1] for ids in runtime.observed.values() if ids])
        snapshot = await graph.aget_state({"configurable": {
            "thread_id": invocation_config["configurable"]["thread_id"],
        }})
        if snapshot.values:
            state = {**snapshot.values, **state}
        checkpoint_id = (
            snapshot.config.get("configurable", {}).get("checkpoint_id")
            if snapshot.config else None
        )
    solve_seconds = time.monotonic() - started
    runtime.event("solve.finished", "system", {
        "status": state.get("status", "failed"), "duration_seconds": solve_seconds,
        "answer": state.get("answer"), "stop_reason": state.get("stop_reason"),
    }, [ids[-1] for ids in runtime.observed.values() if ids])
    grade = None
    will_restart = (config.full_restart or config.selective_recovery.enabled) and (
        attempt_number == 1 and bool(runtime.injected_faults))
    if reference_answer is not None and not will_restart:
        if state.get("answer"):
            grade = await grade_answer(runtime, question, reference_answer, state["answer"])
        else:
            grade = {
                "method": "not_answered", "correct": False, "format_valid": False,
                "exact_match": False, "extracted_answer": None,
                "duration_seconds": 0, "usage": runtime.usage_by_role["judge"].as_dict(),
            }
            runtime.event("grade.finished", "judge", grade)
    elapsed = time.monotonic() - started
    result = dict(
        run_id=runtime.run_id, output_dir=str(runtime.root), task_type="frames_qa",
        attempt_number=attempt_number, strategy=config.strategy,
        config=config.model_dump(mode="json"),
        faults_enabled=runtime.faults_enabled,
        fault_injected=bool(runtime.injected_faults),
        injected_faults=runtime.injected_faults.copy(),
        document_injection_count=runtime.document_injection_count, state_reset=reset_audit,
        reference_answer=reference_answer, question=question, metadata=metadata or {},
        status=state.get("status", "failed"), stop_reason=state.get("stop_reason"),
        answer=state.get("answer"), grade=grade, correct=grade.get("correct") if grade else None,
        worker_results=state.get("results", {}), verifications=runtime.verifications,
        injection_checks=runtime.injection_checks,
        integrity_checks=runtime.integrity_checks,
        injection_retries=runtime.injection_retries,
        worker_recoveries=runtime.worker_recoveries,
        quarantined_documents=runtime.quarantined_documents,
        usage=runtime.usage.as_dict(),
        usage_by_role={k: v.as_dict() for k, v in runtime.usage_by_role.items()},
        solve_duration_seconds=solve_seconds, duration_seconds=elapsed, elapsed_seconds=elapsed,
        checkpoint_id=checkpoint_id,
        recovered_from=point["recovery_point_id"] if point else None,
    )
    if state.get("answer"):
        path = runtime.root / "answer.txt"
        path.write_text(runtime.log.redact(state["answer"]), encoding="utf-8")
        result["answer_path"] = str(path)
    (runtime.root / "documents.json").write_text(
        json.dumps(runtime.log.redact(snapshots), indent=2), encoding="utf-8"
    )
    return runtime.log.redact(result)


def _open_selective_branch(source, rollback, *, model, output_dir=None):
    """Shared setup for automatic recovery and evaluation of a stopped source."""
    source = Path(source).resolve()
    cache_dir = Path(output_dir).parent if output_dir else source.parent
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{selective.record(source, 'run')['run_id']}-selective-cache.json"
    selective.write_cache(cache_path, rollback[1])
    runtime, point, _ = open_branch(
        source, rollback[0], model=model, disable_faults=True,
        replay_cache_path=str(cache_path), output_dir=output_dir,
    )
    if rollback[1]:
        runtime.replay_cache_batch = int(
            automatic_recovery.WORKER.fullmatch(next(iter(rollback[1])))[1])
    # Keep causal history; count only this new attempt's work.
    runtime.injected_faults = []
    runtime.document_injection_count = 0
    return runtime, point


async def resume_selective(run_dir, *, model, output_dir):
    """Evaluate PR15's clean replay from a shared stopped, fault-interrupted source.

    Uses the same selector, cache scoping and attempt executor as run_qa. It measures
    recovery after detection, not detection latency. Usage is fresh, unlike recover().
    Grading is left to the caller, so recovery tokens exclude evaluation costs.
    """
    if model is None:
        raise ValueError("Pass an explicit model")
    source = Path(run_dir).resolve()
    previous = selective.record(source, "run")
    if previous["status"] != "interrupted" or previous["stop_reason"] != "fault_injected":
        raise ValueError("Selective replay requires a fault-interrupted source")
    runtime, point = _open_selective_branch(
        source, automatic_recovery.plan(source), model=model, output_dir=output_dir,
    )
    try:
        runtime.config.full_restart = runtime.config.always_verify = False
        runtime.config.delegation_recovery.enabled = False
        runtime.config.selective_recovery.enabled = True
        runtime.config.selective_recovery.detect_after = 0
        runtime.db.record("config", runtime.config.model_dump(mode="json"))
        runtime.attempt_number = 2
        runtime.faults_enabled = False
        result = await _run_attempt(runtime, previous["question"], None,
                                    previous.get("metadata"), 2, previous["run_id"], point)
        result.update(scope=point["graph"], usage_is_incremental=True,
                      error=result["stop_reason"] if result["status"] == "failed" else None)
        runtime.event("run.finished", "system", result)
        runtime.db.record("run", result)
        for name in ("run.json", "recovery.json"):
            (runtime.root / name).write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result
    finally:
        runtime.close()


async def run_qa(
    question: str, config: RunConfig, model: ModelAdapter, documents: OracleDocuments,
    *, reference_answer: str | None = None, metadata: dict[str, Any] | None = None,
    question_root: Path | None = None,
    clean_documents: OracleDocuments | None = None,
) -> dict[str, Any]:
    """Solve QA; optional clean_documents supplies simulated alternate retrievals.

    The initial detection uses only retrieved content, without this clean reference;
    replacement pages are verified normally. Omitted replacements use the original input
    corpus before retrieval fault transforms. Gold answers remain grading-only.
    """
    if not question.strip():
        raise ValueError("Question cannot be empty")
    # Save the experimental baseline before any injector can mutate attempt settings.
    base_config = config.model_copy(deep=True)
    clean_config = _build_clean_restart_config(base_config)
    attempts = []
    rollback = None
    wall_started = time.monotonic()
    for number in (1, 2):
        attempt_config = (base_config if number == 1 else clean_config).model_copy(deep=True)
        point = None
        if rollback is None:
            # Existing full restart retains its fresh runtime and checkpoint store.
            runtime = Runtime(
                attempt_config, model, deepcopy(documents),
                root=question_root / f"attempt-{number}" if question_root else None,
                viewer_root=config.output_dir if question_root else None,
                budget_question_key=str((metadata or {}).get("question_id", question)),
                clean_documents=deepcopy(clean_documents),
            )
        else:
            source = Path(attempts[0]["output_dir"])
            runtime, point = _open_selective_branch(
                source, rollback, model=model,
                output_dir=question_root / "attempt-2" if question_root else None,
            )
        runtime.attempt_number = number
        runtime.faults_enabled = number == 1
        previous_run_id = attempts[-1]["run_id"] if attempts else None
        logger.info("Attempt %d: starting (strategy=%s).", number, config.strategy)
        try:
            attempt = await _run_attempt(
                runtime, question, reference_answer, metadata, number, previous_run_id, point,
            )
            attempts.append(attempt)
            runtime.event("attempt.finished", "system", attempt,
                          [ids[-1] for ids in runtime.observed.values() if ids])
            should_restart = (base_config.full_restart or base_config.selective_recovery.enabled) \
                and number == 1 and attempt["fault_injected"]
            if should_restart and base_config.selective_recovery.enabled:
                rollback = automatic_recovery.rollback(runtime)
            restarted = number == 2
            result = dict(attempt)
            # TODO: Derive propagation/adoption and wasted-work metrics from paired traces.
            combined_usage = sum_usage(a["usage"] for a in attempts)
            result.update(
                attempts=attempts.copy(), selected_attempt=number, restarted=restarted,
                base_config=base_config.model_dump(mode="json"),
                fault_injected=any(a["fault_injected"] for a in attempts),
                injected_faults=[fault for a in attempts for fault in a["injected_faults"]],
                restart_reason="fault_injected" if restarted or should_restart else None,
                clean_slate_reset=(
                    attempts[0]["run_id"] != attempt["run_id"]
                    and attempt["state_reset"]["empty_checkpointer"]
                    and attempt["state_reset"]["initial_plan_ref"] is None
                    and attempt["state_reset"]["checkpointer_type"] == "AsyncSqliteSaver"
                    and attempt["state_reset"]["previous_runtime_closed"]
                    and attempt["state_reset"]["initial_message_count"] == 2
                    and attempt["state_reset"]["initial_model_calls"] == 0
                    and attempt["state_reset"]["initial_worker_results"] == 0
                    and attempt["state_reset"]["initial_model_inputs"] == 0
                    and attempt["state_reset"]["initial_verifications"] == 0
                    and attempt["state_reset"]["initial_lead_turns"] == 0
                    and attempt["state_reset"]["initial_batches"] == 0
                    and attempt["state_reset"]["initial_document_injection_count"] == 0
                    and attempt["state_reset"]["initial_tool_failure_count"] == 0
                    and attempt["state_reset"]["initial_tool_failure_attempts"] == 0
                    and attempt["state_reset"]["initial_denied_pages"] == 0
                    and attempt["state_reset"]["initial_injected_faults"] == 0
                    and not attempt["faults_enabled"]
                    and not attempt["fault_injected"]
                ) if restarted else None,
                usage=combined_usage, usage_by_role=combined_usage["by_role"],
                solve_duration_seconds=sum(a["solve_duration_seconds"] for a in attempts),
                elapsed_seconds=sum(a["elapsed_seconds"] for a in attempts),
                wall_duration_seconds=time.monotonic() - wall_started,
            )
            result["duration_seconds"] = result["elapsed_seconds"]
            result["total_tokens"] = result["usage"]["total_tokens"]
            result["total_cost"] = result["usage"]["estimated_cost_usd"]
            if should_restart:
                runtime.event("recovery.restart", "system", {
                    "reason": "fault_injected", "injected_faults": attempt["injected_faults"],
                    "next_attempt": 2, "clean_config": clean_config.model_dump(mode="json"),
                }, runtime.observed.get("system", [])[-1:])
            runtime.event("run.finished", "system", result,
                          [ids[-1] for ids in runtime.observed.values() if ids])
            runtime.db.record("run", result)
            (runtime.root / "run.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        finally:
            runtime.close()
            del runtime
        logger.info("Attempt %d: finished (%s).", number, attempt["status"])
        if not should_restart:
            break
    return result
