"""Lead QA tool loop and synchronous parallel-worker batches."""

import asyncio
import json
from typing import Any

from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from .. import automatic_recovery, selective
from ..fault_injections import model_visible
from ..runtime import BudgetExceeded, Runtime
from ..schemas import (
    AgentState,
    WorkerResult,
    memory_read,
    memory_write,
    merge_results,
    run_blocking_subagent,
    submit_answer,
)
from ..tool_fault_detection import fault_detected
from ..verification import verify_boundary
from .worker import run_worker

TOOLS = [memory_read, memory_write, run_blocking_subagent, submit_answer]


def build_research(
    runtime: Runtime, checkpointer: BaseCheckpointSaver | None,
) -> CompiledStateGraph:
    cfg = runtime.config
    injector = runtime.faults.pipeline
    recovery = cfg.delegation_recovery

    def finished_result(agent):
        """The Worker's latest completed `worker.finished` record in this run, if any."""
        row = runtime.db.connection.execute(
            "SELECT body FROM events WHERE json_extract(body, '$.event_type') = 'worker.finished'"
            " AND json_extract(body, '$.agent_id') = ? AND json_extract(body, '$.run_id') = ?"
            " ORDER BY sequence DESC LIMIT 1",
            (agent, runtime.run_id),
        ).fetchone()
        if row is None:
            return None
        event = json.loads(row[0])
        result = WorkerResult.model_validate(runtime.artifacts.get(event["payload_ref"]))
        return (event["event_id"], result) if result.status == "completed" else None

    def finish_node(result):
        if automatic_recovery.should_interrupt(
            runtime, result.get("batches", 0), submitting=result.get("status") == "completed",
        ):
            return {**result, "status": "interrupted", "stop_reason": "fault_injected"}
        # Only explicit oracle events stop a completed node or joined worker batch.
        if (cfg.full_restart and runtime.attempt_number == 1 and runtime.injected_faults):
            return {**result, "status": "interrupted", "stop_reason": "fault_injected"}
        # Stop at a tool fault without committing to a restart, so selective recovery can
        # branch from the interrupted attempt. Narrowed to this fault class: injected_faults
        # is run-global and also collects other owners' injections.
        if (cfg.tool_failure.interrupt_on_fault == "batch" and runtime.attempt_number == 1
                and any(f["event_type"] == "tool.failure_injected"
                        for f in runtime.injected_faults)):
            return {**result, "status": "interrupted", "stop_reason": "fault_injected"}
        # "detected": the same stop at the same node, triggered by WP8's detector over this
        # run's own logged tool events. It never reads injected_faults, and the detector's
        # OBSERVED whitelist drops tool.failure_injected. stop_reason is kept identical so
        # the two triggers are directly comparable and feed the same recovery strategies.
        if (cfg.tool_failure.interrupt_on_fault == "detected" and runtime.attempt_number == 1
                and fault_detected(runtime.db.connection, runtime.artifacts, runtime.run_id,
                                   cfg.call_timeout_seconds)):
            return {**result, "status": "interrupted", "stop_reason": "fault_injected"}
        return result

    async def lead(state):
        if (cfg.document_gate and
                set(runtime.documents.documents) <= runtime.quarantined_documents.keys()):
            return {"status": "failed", "stop_reason": "all_documents_quarantined"}
        if state.get("turns", 0) >= cfg.max_lead_turns:
            return finish_node({"status": "budget_exhausted", "stop_reason": "lead_turn_limit"})
        try:
            response = await runtime.call_model("lead", "lead", state["messages"], TOOLS)
            return finish_node({
                "messages": state["messages"] + [response], "turns": state.get("turns", 0) + 1,
                "pending_tools": response.tool_calls, "tool_index": 0, "tool_outputs": {},
                "plan_diagnostic": None,
            })
        except BudgetExceeded as exc:
            return finish_node({"status": "budget_exhausted", "stop_reason": str(exc)})

    async def local_tool(state):
        calls = state.get("pending_tools", [])
        local = [(i, c) for i, c in enumerate(calls) if c["name"] != "run_blocking_subagent"]
        cursor = state.get("tool_index", 0)
        if cursor >= len(local):
            return {}
        index, call = local[cursor]
        results = state.get("results", {})

        async def handler():
            if call["name"] == "memory_write":
                args = memory_write.model_validate(call["args"])
                return runtime.memory.write(args.plan)
            if call["name"] == "memory_read":
                memory_read.model_validate(call["args"])
                return runtime.memory.read()
            if call["name"] == "submit_answer":
                if len(calls) != 1:
                    raise ValueError("Call submit_answer in its own turn")
                if not any(r["status"] == "completed" for r in results.values()):
                    raise ValueError("At least one successful worker result is required")
                return {"completed": submit_answer.model_validate(call["args"]).model_dump()}
            raise ValueError("Unknown lead tool")

        output = await runtime.call_tool("lead", call, handler)
        if "completed" in output:
            answer = output["completed"]["answer"]
            runtime.event("answer.submitted", "lead", {"answer": answer},
                          runtime.observed["lead"].copy())
            return finish_node({"answer": answer, "status": "completed",
                                "stop_reason": "submit_answer"})
        return {"tool_index": cursor + 1,
                "tool_outputs": {**state.get("tool_outputs", {}), str(index): output}}

    async def prepare_batch(state):
        calls = state.get("pending_tools", [])
        if cfg.always_verify and any(c["name"] == "run_blocking_subagent" for c in calls):
            diagnostic = await verify_boundary(
                runtime, "lead", "lead_plan", runtime.model_inputs.get("lead", []),
                {"content": state["messages"][-1].content, "tool_calls": calls},
                parents=runtime.observed.get("lead", []).copy(),
            )
            return {"plan_diagnostic": diagnostic}
        return {}

    async def tools(state):
        calls = state.get("pending_tools", [])
        messages = list(state["messages"])
        results = state.get("results", {})
        batches = state.get("batches", 0)
        if not calls:
            return {"messages": messages + [HumanMessage(
                content="Use the provided tools; submit your final {answer} via submit_answer."
            )]}
        outputs = {int(index): value for index, value in state.get("tool_outputs", {}).items()}
        plan_diagnostic = state.get("plan_diagnostic")
        delegated = [(i, c) for i, c in enumerate(calls) if c["name"] == "run_blocking_subagent"]
        if delegated:
            batch = batches + 1
            lead_dependencies = runtime.observed.get("lead", []).copy()
            if plan_diagnostic is not None:
                lead_dependencies.append(plan_diagnostic["event_id"])
            # All parallel delegations start from the same consistent batch state.
            # Index them before dispatching any worker or mutating shared runtime state.
            recovery_points = {}
            for index, call in delegated:
                recovery_points[index] = await runtime.recovery.before_call(
                    "lead", "tool", call["name"], call,
                )
            dropped, timed_out = [], []
            if (runtime.faults_enabled and runtime.memory.ref and batch <= cfg.max_batches):
                executable = min(len(delegated), cfg.max_workers_per_batch)
                dropped, timed_out = runtime.faults.delegation_selection(batch, executable)
            # Validated once per batch; a None path never touches the filesystem.
            replay_cache = (None if cfg.tool_failure.replay_cache_path is None
                            or runtime.replay_cache_batch not in (None, batch)
                            else selective.load_cache(cfg.tool_failure.replay_cache_path))
            delivery_parents = {}

            async def dispatch(position: int, index: int, call: dict[str, Any]):
                async def handler() -> dict[str, Any]:
                    if not runtime.memory.ref:
                        raise ValueError("Save a research plan before delegation")
                    if batch > cfg.max_batches:
                        raise ValueError(
                            "Research batch limit exhausted; synthesize available evidence"
                        )
                    if position >= cfg.max_workers_per_batch:
                        raise ValueError(
                            "Worker concurrency limit; this assignment was not executed"
                        )
                    args = run_blocking_subagent.model_validate(call["args"])
                    agent = f"batch{batch}-worker{position + 1}"

                    def send(attempt):
                        # A non-persistent drop affects only the first send of the batch.
                        if position in dropped and (attempt == 0 or cfg.connection_drop.persistent):
                            runtime.event(
                                "connection.dropped", "lead",
                                {
                                    "assignment_id": agent,
                                    "document_id": args.document_id,
                                    "position": position + 1,
                                    "drop_number": dropped.index(position) + 1,
                                    "assignment": args.prompt,
                                },
                                [start], batch_id=batch, assignment_id=agent,
                            )
                            raise ConnectionError(
                                "Connection to worker lost; assignment was not delivered"
                            )

                    cached_result = None
                    retries = recovery.max_retries if recovery.enabled else 0
                    for attempt in range(retries + 1):
                        try:
                            send(attempt)
                            runtime.observed[agent] = [start]
                            decision = injector.decide(agent)
                            fault_parent = injector.log_decision(
                                runtime, agent, batch, start, decision,
                            )
                            if (decision["selected"]
                                    and cfg.pipeline_fault.fault_type == "dispatch_failure"):
                                value, event = injector.inject(
                                    runtime, agent, batch, fault_parent, worker_executed=False,
                                )
                                delivery_parents[index] = [event]
                                return value
                            # Reuse replaces worker execution only: dispatch checks and
                            # retries still apply, as do delivery faults below.
                            cached = (None if replay_cache is None else selective.cache_lookup(
                                replay_cache, args.document_id, runtime.log.redact(args.prompt),
                            ))
                            if cached is not None:
                                result, reused = selective.reuse(cached, agent)
                                reused_event = runtime.event(
                                    "worker.reused", agent, reused, [start],
                                    batch_id=batch, assignment_id=agent,
                                )
                                cached_result = (reused_event, result)
                            else:
                                result = await run_worker(
                                    runtime, agent, args.prompt, checkpointer,
                                    document_id=args.document_id,
                                )
                            break
                        except (ConnectionError, TimeoutError) as exc:
                            # Retry observed transport failures only when this run's
                            # log confirms the assignment has not started executing.
                            worker_started = runtime.db.connection.execute(
                                "SELECT 1 FROM events WHERE "
                                "json_extract(body, '$.event_type') = 'worker.started'"
                                " AND json_extract(body, '$.agent_id') = ?"
                                " AND json_extract(body, '$.run_id') = ? LIMIT 1",
                                (agent, runtime.run_id),
                            ).fetchone()
                            if attempt == retries or worker_started:
                                raise
                            runtime.event(
                                "delegation.retried", "lead",
                                {"assignment_id": agent, "retry": attempt + 1,
                                 "error": type(exc).__name__, "message": str(exc)},
                                [start], batch_id=batch, assignment_id=agent,
                            )
                    parents = [runtime.observed[agent][-1]]
                    if position in timed_out:
                        deadline = cfg.result_timeout.timeout_seconds
                        elapsed = asyncio.get_running_loop().time() - started
                        injected = runtime.event(
                            "result.timed_out", "lead",
                            {
                                "assignment_id": agent,
                                "document_id": args.document_id,
                                "position": position + 1,
                                "timeout_number": timed_out.index(position) + 1,
                                "timeout_seconds": deadline,
                                "late": elapsed > deadline,
                                "worker_status": result.status,
                                "original_result_ref": runtime.artifacts.put(
                                    runtime.log.redact(result.model_dump())
                                ),
                            },
                            parents, batch_id=batch, assignment_id=agent,
                        )
                        parents.append(injected)
                        await asyncio.sleep(max(
                            deadline - (asyncio.get_running_loop().time() - started), 0,
                        ))
                        result = WorkerResult(
                            assignment_id=agent, status="failed", stop_reason="TimeoutError: ",
                        )
                    if recovery.enabled and result.status != "completed":
                        # A reused result has no worker.finished event in this run.
                        # Recover its completed value with the reuse event as provenance.
                        retrieved = cached_result or finished_result(agent)
                        if retrieved is not None:
                            finished, result = retrieved
                            parents.append(runtime.event(
                                "result.retrieved", "lead",
                                {"assignment_id": agent,
                                 ("worker_reused_event" if cached_result is not None
                                  else "worker_finished_event"): finished},
                                list(dict.fromkeys([finished, *parents])),
                                batch_id=batch, assignment_id=agent,
                            ))
                    delivery = result.model_dump()
                    if decision["selected"] and result.status == "completed":
                        delivery, event = injector.inject(
                            runtime, agent, batch, parents[-1], worker_executed=True,
                            original=delivery, decision_event=fault_parent,
                        )
                        parents = [event]
                    # Verify exactly what will be delivered, never the withheld artifact.
                    if cfg.always_verify:
                        diagnostic = await verify_boundary(
                            runtime, agent, "worker_result", runtime.model_inputs.get(agent, []),
                            model_visible(delivery), parents=parents,
                        )
                        delivery = {**delivery, "verification": diagnostic}
                        parents.append(diagnostic["event_id"])
                    delivery_parents[index] = parents
                    return delivery

                # Delegation is bounded by the worker timeout, not the shorter tool timeout.
                started = asyncio.get_running_loop().time()
                start = runtime.event(
                    "delegation.request", "lead", call, lead_dependencies, batch_id=batch,
                    recovery_point_id=recovery_points[index]
                )
                try:
                    value = await handler()
                except Exception as exc:
                    value = {"error": type(exc).__name__, "message": str(exc)}
                runtime.event(
                    "delegation.result",
                    "lead",
                    value,
                    [start],
                    batch_id=batch,
                    tool_call_id=call["id"],
                    duration_seconds=asyncio.get_running_loop().time() - started,
                )
                return index, value

            returned = await asyncio.gather(
                *(dispatch(p, i, c) for p, (i, c) in enumerate(delegated))
            )
            for index, value in returned:
                parents = delivery_parents.get(index, lead_dependencies).copy()
                outputs[index] = value
                if "assignment_id" in value:
                    runtime.event(
                        "worker.delivered", "lead", value, parents,
                        batch_id=batch, assignment_id=value["assignment_id"],
                    )
                    results = merge_results(results, {value["assignment_id"]: value})
            batches = batch
        for index, call in enumerate(calls):
            messages.append(
                ToolMessage(content=json.dumps(model_visible(outputs[index])),
                            tool_call_id=call["id"])
            )
        if plan_diagnostic is not None:
            # One batch-level diagnostic, after all matching tool responses.
            messages.append(HumanMessage(content=json.dumps({
                "batch_id": batch, "plan_verification": plan_diagnostic,
            })))
        return finish_node({"messages": messages, "results": results, "batches": batches})

    graph = StateGraph(AgentState)
    descriptor = {"kind": "lead", "scope": "agent"}
    graph.add_node("lead", runtime.recovery.node(lead, checkpointer, descriptor))
    graph.add_node("lead_tools", runtime.recovery.node(local_tool, checkpointer, descriptor))
    graph.add_node("prepare_batch", runtime.recovery.node(prepare_batch, checkpointer, descriptor))
    graph.add_node("dispatch_batch", runtime.recovery.node(
        tools, checkpointer, {"kind": "lead", "scope": "delegation_batch"},
    ))

    def after_local(state):
        if state.get("status"):
            return END
        count = sum(c["name"] != "run_blocking_subagent" for c in state.get("pending_tools", []))
        return "lead_tools" if state.get("tool_index", 0) < count else "prepare_batch"

    graph.add_edge(START, "lead")
    graph.add_conditional_edges("lead", lambda s: END if s.get("status") else "lead_tools")
    graph.add_conditional_edges("lead_tools", after_local)
    graph.add_edge("prepare_batch", "dispatch_batch")
    graph.add_conditional_edges("dispatch_batch", lambda s: END if s.get("status") else "lead")
    return graph.compile(checkpointer=checkpointer)
