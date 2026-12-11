import asyncio
import json
from copy import deepcopy

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from .. import prompts
from ..fault_injections import GENERATION_STOPS
from ..injection_detection import RetrievalRetry
from ..runtime import BudgetExceeded
from ..schemas import AgentState, WorkerResult, complete_task, read_document

TOOLS = [read_document, complete_task]


def build_worker(runtime, agent, checkpointer, *, document_id: str, faults=None):
    cfg = runtime.config
    faults = faults if faults is not None else runtime.faults.worker_budget(agent)

    def finish(state, status, reason, **kwargs):
        return {
            "result": WorkerResult(
                assignment_id=agent, status=status, stop_reason=reason, **kwargs
            ).model_dump()
        }

    async def model_turn(state):
        if state.get("turns", 0) >= cfg.max_worker_turns:
            return finish(
                state, "budget_exhausted", "worker_turn_limit", document_ids=state.get("documents", [])
            )
        try:
            runtime.faults.check_turn_budget(agent, state.get("turns", 0))
            consumed = state.get("output_tokens", 0)
            limit = faults.generation_limit(consumed)
            if limit == 0:
                reason = "injected_generation_budget_exhausted"
                faults.log(runtime, agent, "exhausted", {
                    "fault_type": "generation_budget", "stop_reason": reason,
                    "output_tokens": consumed,
                })
                return finish(state, "budget_exhausted", reason,
                              document_ids=state.get("documents", []))
            config = cfg.worker.model_copy(update={"max_output_tokens": limit})
            answer = await runtime.call_model(
                "worker", agent, state["messages"], TOOLS, model_config=config,
            )
            total, reason = faults.inspect_generation(answer, consumed)
            update = {"messages": state["messages"] + [answer],
                      "turns": state.get("turns", 0) + 1,
                      "pending_tools": answer.tool_calls, "tool_index": 0}
            if faults.generation_active:
                update["output_tokens"] = total
                faults.log(runtime, agent, "generation", {
                    "fault_type": "generation_budget", "effective_max_output_tokens": limit,
                    "reported_output_tokens": (answer.usage_metadata or {}).get("output_tokens"),
                    "cumulative_output_tokens": total,
                    "finish_reason": answer.response_metadata.get("finish_reason"),
                })
            if reason:
                status, kind = GENERATION_STOPS[reason]
                faults.log(runtime, agent, kind, {
                    "fault_type": "generation_budget", "stop_reason": reason,
                    "output_tokens": total,
                })
                return {**update, **finish(
                    state, status, reason,
                    document_ids=state.get("documents", []),
                )}
            return update
        except BudgetExceeded as exc:
            return finish(state, "budget_exhausted", str(exc), document_ids=state.get("documents", []))

    async def tools(state):
        calls = state.get("pending_tools", [])
        index = state.get("tool_index", 0)
        messages, documents = list(state["messages"]), list(state.get("documents", []))
        if not calls:
            messages.append(
                HumanMessage(content="Submit findings with complete_task, including document_ids.")
            )
            return {"messages": messages}
        used = state.get("tool_calls", 0)
        reason = "injected_tool_call_budget_exhausted" if faults.tools_active else "worker_tool_limit"
        if used >= faults.tool_limit:
            blocked = calls[index:]
            messages.extend(ToolMessage(content=json.dumps({"error": reason}),
                                        tool_call_id=call["id"]) for call in blocked)
            if faults.tools_active:
                faults.log(runtime, agent, "exhausted", {
                    "fault_type": "tool_call_budget", "stop_reason": reason,
                    "tool_calls": used, "limit": faults.tool_limit,
                    "blocked_tool_call_ids": [call["id"] for call in blocked],
                })
            update = {"messages": messages, "tool_index": len(calls)}
            if index == 0 or faults.tools_active:
                update.update(finish(state, "budget_exhausted", reason, document_ids=documents))
            return update

        call = calls[index]

        async def handler():
            if call["name"] == "read_document":
                args = read_document.model_validate(call["args"])
                if args.document_id != document_id:
                    raise PermissionError("Document is not assigned to this worker")
                return await runtime.read_document(args.document_id, args.offset, agent=agent)
            if call["name"] == "complete_task":
                if len(calls) != 1:
                    raise ValueError("complete_task must be the only call")
                args = complete_task.model_validate(call["args"])
                if not set(args.document_ids) <= set(documents):
                    raise ValueError("Reference document IDs successfully read in this assignment")
                return {"completed": args.model_dump()}
            raise ValueError("Unknown worker tool")

        output = await runtime.call_tool(agent, call, handler)
        update = {"tool_calls": used + 1, "tool_index": index + 1}
        if isinstance(output, dict) and output.get("error") == "DocumentQuarantined":
            return {**update, **finish(state, "failed", output["message"])}
        if isinstance(output, dict) and "completed" in output:
            args = output["completed"]
            return {**update, **finish(
                state, "completed", "complete_task", findings=args["findings"],
                document_ids=args["document_ids"], uncertainties=args["uncertainties"],
            )}
        if isinstance(output, dict) and "document_id" in output:
            documents.append(output["document_id"])
        messages.append(ToolMessage(content=json.dumps(output), tool_call_id=call["id"]))
        return {**update, "messages": messages, "documents": sorted(set(documents))}

    descriptor = {"kind": "worker", "document_id": document_id,
                  "generation_active": faults.generation_active, "tools_active": faults.tools_active}
    graph = StateGraph(AgentState)
    graph.add_node("worker", runtime.recovery.node(model_turn, checkpointer, descriptor))
    graph.add_node("tools", runtime.recovery.node(tools, checkpointer, descriptor))
    graph.add_edge(START, "worker")
    graph.add_conditional_edges("worker", lambda s: END if s.get("result") else "tools")
    graph.add_conditional_edges("tools", lambda s: END if s.get("result") else (
        "tools" if s.get("tool_index", 0) < len(s.get("pending_tools", [])) else "worker"
    ))
    return graph.compile(checkpointer=checkpointer)


async def run_worker(runtime, agent, prompt, checkpointer, *, document_id: str):
    document = runtime.documents.documents.get(document_id)
    if document is None:
        raise ValueError("Assigned document is outside this question's catalog")
    started = asyncio.get_running_loop().time()
    runtime.event(
        "worker.started", agent, {"assignment": prompt, "document_id": document_id},
        runtime.observed.get(agent, []).copy(),
    )
    if quarantine_reason := (runtime.quarantined_documents.get(document_id)
                             if runtime.config.document_gate else None):
        result = WorkerResult(assignment_id=agent, status="failed", stop_reason=quarantine_reason)
        runtime.event("worker.finished", agent, result.model_dump(),
                      runtime.observed[agent].copy(),
                      duration_seconds=asyncio.get_running_loop().time() - started)
        return result
    faults = runtime.faults.worker_budget(agent)
    graph = build_worker(runtime, agent, checkpointer, document_id=document_id, faults=faults)
    initial = {
        "messages": [
            SystemMessage(
                content=prompts.render(
                    prompts.load("worker", runtime.config.worker_prompt),
                    runtime.prompt_context,
                )
                + f"\nLimits: {runtime.config.max_worker_turns} model turns, "
                f"{runtime.config.max_worker_tool_calls} tool calls."
            ),
            HumanMessage(content=json.dumps({
                "assignment": prompt, "available_documents": [document.catalog_entry()],
            })),
        ],
        "documents": [],
        "turns": 0,
    }
    state = None
    try:
        state = await asyncio.wait_for(
            _invoke_with_retry(runtime, agent, graph, checkpointer, initial, {
                "configurable": {"thread_id": f"{runtime.run_id}:{agent}", "checkpoint_ns": ""},
                "recursion_limit": _recursion_limit(runtime),
            }),
            runtime.config.worker_timeout_seconds,
        )
        result = WorkerResult.model_validate(state["result"])
    except Exception as exc:
        result = WorkerResult(
            assignment_id=agent,
            status="failed",
            stop_reason=f"{type(exc).__name__}: {runtime.log.redact(str(exc))}",
        )
    if retry := runtime.injection_retries.get(agent):
        retry.update(status=result.status, stop_reason=result.stop_reason)
        runtime.event("injection_recovery.finished", agent, retry,
                      runtime.observed.get(agent, [])[-1:])
    faults.log(runtime, agent, "outcome", {
        "generation_active": faults.generation_active, "tool_call_active": faults.tools_active,
        "budget_exhausted": result.stop_reason in {
            "injected_generation_budget_exhausted", "injected_tool_call_budget_exhausted",
        }, "worker_result": result.model_dump(),
        # Null: the graph ended abnormally, so its final counters are unavailable here.
        "tool_calls": state.get("tool_calls", 0) if state else None,
        "output_tokens": state.get("output_tokens") if state else None,
    })
    # Online worker recovery: triggered by the observable status only, never fault events.
    source_thread = ((runtime.injection_retries.get(agent) or {}).get("retry_graph_config", {})
                     .get("configurable", {}).get("thread_id") or f"{runtime.run_id}:{agent}")
    source_graph, attempt = graph, 0
    while (should_recover(runtime, result)
           and attempt < runtime.config.worker_recovery.max_attempts):
        attempt += 1
        result, source_graph, source_thread = await _recover(
            runtime, agent, checkpointer, document_id, initial, result, attempt,
            source_graph, source_thread,
        )
    runtime.event(
        "worker.finished", agent, result.model_dump(), runtime.observed[agent].copy(),
        duration_seconds=asyncio.get_running_loop().time() - started,
    )
    return result


def _recursion_limit(runtime):
    return 2 * runtime.config.max_worker_turns + runtime.config.max_worker_tool_calls + 10


async def _invoke_with_retry(runtime, agent, graph, checkpointer, initial, graph_config):
    try:
        return await graph.ainvoke(initial, graph_config, durability="sync")
    except RetrievalRetry as retry:
        # Recovery slots use the same verified replacement path as ordinary workers.
        if agent in runtime.injection_retries:
            raise
        locator = await runtime.recovery.fork_retrieval(checkpointer, retry, agent)
        return await graph.ainvoke(None, locator, durability="sync")


# A run-wide limit is not a worker failure; resuming would overrun the global budget.
GLOBAL_STOPS = frozenset({"run_token_budget"})


def should_recover(runtime, result: WorkerResult) -> bool:
    return (runtime.config.worker_recovery.enabled and result.status == "budget_exhausted"
            and result.stop_reason not in GLOBAL_STOPS)


async def fork_last_checkpoint(graph, saver, source_thread, target_thread):
    """Copy the newest checkpoint that still has the failing step pending.

    The terminal checkpoint holds the budget failure; its predecessor is the state just
    before the failing node (a model turn or one tool call), with every completed call,
    tool output and read document. Charge counters from the failed step even when its
    truncated response is discarded. Returns (locator, source snapshot, fork values)
    or None; the source checkpoint is unchanged.
    """
    source = {"configurable": {"thread_id": source_thread, "checkpoint_ns": ""}}
    spent = dict.fromkeys(("turns", "tool_calls", "output_tokens"), 0)
    async for snapshot in graph.aget_state_history(source):
        for key in spent:
            spent[key] = max(spent[key], snapshot.values.get(key, 0))
        if snapshot.next and not snapshot.values.get("result"):
            break
    else:
        return None
    saved = await saver.aget_tuple(snapshot.config)
    checkpoint = deepcopy(saved.checkpoint)
    checkpoint["channel_values"].update(spent)
    locator = await saver.aput(
        {"configurable": {"thread_id": target_thread, "checkpoint_ns": ""}}, checkpoint,
        {**saved.metadata, "source": "fork"}, checkpoint["channel_versions"],
    )
    return locator, snapshot, checkpoint["channel_values"]


async def _recover(runtime, agent, checkpointer, document_id, initial, trigger, attempt,
                   source_graph, source_thread):
    """Move the assignment to slot `<agent>-r<attempt>` and run it to a result.

    The slot is a new logical worker: its own thread, events and fault decision. The
    delivered result keeps the original assignment ID, so the Lead sees one result.
    """
    cfg = runtime.config.worker_recovery
    slot = f"{agent}-r{attempt}"
    thread = f"{runtime.run_id}:{slot}"
    started = asyncio.get_running_loop().time()
    runtime.observed[slot] = runtime.observed[agent][-1:]
    faults = runtime.faults.worker_budget(slot)
    graph = build_worker(runtime, slot, checkpointer, document_id=document_id, faults=faults)
    record = {"assignment_id": agent, "recovery_slot": slot, "attempt": attempt,
              "resume_from": cfg.resume_from, "trigger": trigger.model_dump(),
              "source_thread": source_thread, "resumed": False}
    graph_input, config = initial, {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    if cfg.resume_from == "last_checkpoint":
        forked = await fork_last_checkpoint(source_graph, checkpointer, source_thread, thread)
        if forked is not None:
            config, snapshot, values = forked
            graph_input = None
            record.update(resumed=True, resumed_before=list(snapshot.next),
                          source_checkpoint_id=snapshot.config["configurable"]["checkpoint_id"],
                          retained={"messages": len(values.get("messages", [])),
                                    "turns": values.get("turns", 0),
                                    "tool_calls": values.get("tool_calls", 0),
                                    "output_tokens": values.get("output_tokens", 0),
                                    "documents": values.get("documents", [])})
    config = {**config, "recursion_limit": _recursion_limit(runtime)}
    runtime.event("worker_recovery.started", slot, record, runtime.observed[slot].copy(),
                  assignment_id=agent)
    state = None
    try:
        state = await asyncio.wait_for(
            _invoke_with_retry(runtime, slot, graph, checkpointer, graph_input, config),
            runtime.config.worker_timeout_seconds,
        )
        result = WorkerResult.model_validate({**state["result"], "assignment_id": agent})
    except Exception as exc:
        result = WorkerResult(assignment_id=agent, status="failed",
                              stop_reason=f"{type(exc).__name__}: {runtime.log.redact(str(exc))}")
    if retry := runtime.injection_retries.get(slot):
        retry.update(status=result.status, stop_reason=result.stop_reason)
        runtime.event("injection_recovery.finished", slot, retry,
                      runtime.observed.get(slot, [])[-1:])
        thread = retry["retry_graph_config"]["configurable"]["thread_id"]
    finished = {**record, "status": result.status, "stop_reason": result.stop_reason,
                "tool_calls": state.get("tool_calls", 0) if state else None,
                "turns": state.get("turns", 0) if state else None,
                "duration_seconds": asyncio.get_running_loop().time() - started}
    runtime.worker_recoveries.setdefault(agent, []).append(finished)
    event = runtime.event("worker_recovery.finished", slot, finished,
                          runtime.observed[slot][-1:], assignment_id=agent)
    runtime.observed[agent].append(event)
    return result, graph, thread
