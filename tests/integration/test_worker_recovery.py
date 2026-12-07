"""Online recovery of budget-exhausted workers, checked with scripted models only."""

import json

import pytest
from pydantic import ValidationError
from test_pipeline_faults import events
from test_qa_pipeline import execute
from test_worker_budget_faults import DONE, READ, W1, W2, BudgetModel, of, step, tool_requests

from multi_agent_research.config import RunConfig
from multi_agent_research.fault_injections import select_fault
from multi_agent_research.graphs.worker import should_recover
from multi_agent_research.schemas import WorkerResult

R1, R2 = f"{W1}-r1", f"{W1}-r2"
DONE2 = ("complete_task", {"findings": "The value is 42.", "document_ids": ["doc2"]})


def recovery(resume_from="last_checkpoint", **settings):
    return {"worker_recovery": {"enabled": True, "resume_from": resume_from, **settings}}


def budget(kind, **settings):
    return {"worker_budget_faults": {kind: {"enabled": True, "target_workers": [W1], **settings}}}


def worker_calls(model, agent):
    return [a for role, a, _ in model.requests if role == "worker" and a == agent]


def lead_batches(audit):
    return {e["batch_id"] for e, _ in of(audit, "delegation.request")}


@pytest.mark.asyncio
async def test_disabled_adds_nothing(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)]})
    result = await execute(tmp_path, model, **budget("tool_call_budget", max_tool_calls=1))
    audit = events(result)
    assert result["strategy"] == "baseline"
    assert result["worker_results"][W1]["status"] == "budget_exhausted"
    assert not of(audit, "worker_recovery.started") and result["worker_recoveries"] == {}


@pytest.mark.asyncio
async def test_clean_run_is_unchanged_when_enabled(tmp_path):
    model = BudgetModel()
    result = await execute(tmp_path, model, **recovery())
    audit = events(result)
    assert result["status"] == "completed" and result["usage"]["model_calls"] == 7
    assert result["worker_recoveries"] == {} and not of(audit, "worker_recovery.started")


@pytest.mark.asyncio
async def test_tool_budget_resumes_at_blocked_call_without_model_calls(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)]})
    result = await execute(tmp_path, model, **budget("tool_call_budget", max_tool_calls=1),
                           **recovery())
    audit = events(result)
    delivered = result["worker_results"][W1]
    assert (delivered["status"], delivered["assignment_id"]) == ("completed", W1)
    assert delivered["document_ids"] == ["doc1"]
    # Completed read and model turns are reused; only the blocked call executes.
    assert worker_calls(model, R1) == []
    assert tool_requests(audit, R1) == ["complete_task"]
    assert tool_requests(audit, W1) == ["read_document"]
    record = result["worker_recoveries"][W1][0]
    assert record["resumed"] is True and record["resumed_before"] == ["tools"]
    assert record["retained"]["tool_calls"] == 1 and record["retained"]["documents"] == ["doc1"]
    assert record["trigger"]["status"] == "budget_exhausted"
    # The Lead receives one completed result and never re-delegates.
    assert lead_batches(audit) == {1}
    assert result["status"] == "completed" and result["grade"]["correct"] is True
    assert result["worker_results"][W2]["status"] == "completed"
    assert not [w for w in result["worker_recoveries"] if w != W1]


@pytest.mark.asyncio
async def test_restart_from_start_repeats_completed_work(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)], R1: [step(READ), step(DONE)]})
    result = await execute(tmp_path, model, **budget("tool_call_budget", max_tool_calls=1),
                           **recovery("start"))
    audit = events(result)
    assert result["strategy"] == "worker-recovery-start"
    assert result["worker_results"][W1]["status"] == "completed"
    assert len(worker_calls(model, R1)) == 2
    assert tool_requests(audit, R1) == ["read_document", "complete_task"]
    assert result["worker_recoveries"][W1][0]["resumed"] is False


@pytest.mark.asyncio
async def test_generation_budget_reissues_only_the_truncated_turn(tmp_path):
    model = BudgetModel({W1: [step(READ, output=3), step(DONE, output=3, finish="length")],
                         R1: [step(DONE)]})
    result = await execute(tmp_path, model,
                           **budget("generation_budget", max_output_tokens=3), **recovery())
    audit = events(result)
    assert result["worker_results"][W1]["status"] == "completed"
    assert model.caps[R1] == [4096]  # the new slot is not faulted
    record = result["worker_recoveries"][W1][0]
    assert record["resumed_before"] == ["worker"] and record["retained"]["turns"] == 1
    assert tool_requests(audit, R1) == ["complete_task"]


@pytest.mark.asyncio
async def test_turn_budget_resume_keeps_read_context(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)], R1: [step(DONE)]})
    result = await execute(tmp_path, model, **budget("turn_budget", max_turns=1), **recovery())
    assert result["worker_results"][W1]["status"] == "completed"
    [(_, _, messages)] = [r for r in model.requests if r[1] == R1]
    tool_outputs = [m for m in messages if m.type == "tool"]
    assert tool_outputs and json.loads(tool_outputs[0].content)["document_id"] == "doc1"
    assert result["worker_recoveries"][W1][0]["retained"]["turns"] == 1


@pytest.mark.asyncio
async def test_persistent_fault_terminates_after_max_attempts(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)]})
    result = await execute(
        tmp_path, model, **budget("tool_call_budget", max_tool_calls=1, persistent=True),
        **recovery(max_attempts=2),
    )
    records = result["worker_recoveries"][W1]
    assert [r["recovery_slot"] for r in records] == [R1, R2]
    assert all(r["status"] == "budget_exhausted" for r in records)
    assert worker_calls(model, R1) == worker_calls(model, R2) == []
    assert result["worker_results"][W1]["status"] == "budget_exhausted"
    # The healthy sibling still lets the Lead answer.
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_natural_limit_resume_grants_no_extra_budget(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)]})
    result = await execute(tmp_path, model, max_worker_tool_calls=1, **recovery())
    record = result["worker_recoveries"][W1][0]
    assert record["status"] == "budget_exhausted" and record["tool_calls"] == 1
    assert worker_calls(model, R1) == []


@pytest.mark.asyncio
async def test_concurrent_recoveries_stay_separate(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)],
                         W2: [step(("read_document", {"document_id": "doc2"})), step(DONE2)]})
    result = await execute(
        tmp_path, model,
        worker_budget_faults={"tool_call_budget": {"enabled": True, "max_tool_calls": 1,
                                                   "target_workers": [W1, W2]}},
        **recovery(),
    )
    for agent, doc in ((W1, "doc1"), (W2, "doc2")):
        delivered = result["worker_results"][agent]
        assert delivered["status"] == "completed" and delivered["document_ids"] == [doc]
        assert result["worker_recoveries"][agent][0]["retained"]["documents"] == [doc]


def test_detection_uses_status_only():
    cfg = RunConfig(**recovery())

    class Runtime:
        config = cfg
        injected_faults = []  # oracle labels are absent and unused

    def result(status, reason):
        return WorkerResult(assignment_id=W1, status=status, stop_reason=reason)

    assert should_recover(Runtime, result("budget_exhausted", "worker_tool_limit"))
    assert should_recover(Runtime, result("budget_exhausted", "worker_output_limit"))
    assert not should_recover(Runtime, result("budget_exhausted", "run_token_budget"))
    assert not should_recover(Runtime, result("completed", "complete_task"))
    assert not should_recover(Runtime, result("failed", "TimeoutError: "))


@pytest.mark.asyncio
async def test_untargeted_fault_also_hits_slots(tmp_path):
    model = BudgetModel({W1: [step(READ), step(DONE)]})
    result = await execute(
        tmp_path, model,
        worker_budget_faults={"tool_call_budget": {"enabled": True, "max_tool_calls": 1}},
        **recovery(),
    )
    assert result["worker_recoveries"][W1][0]["status"] == "budget_exhausted"


def test_persistence_controls_slot_selection():
    from multi_agent_research.config import ToolCallBudgetFaultConfig
    targeted = ToolCallBudgetFaultConfig(enabled=True, target_workers=[W1])
    assert select_fault(targeted, "tool_call_budget", "q", W1)["selected"]
    assert not select_fault(targeted, "tool_call_budget", "q", R1)["selected"]
    sticky = targeted.model_copy(update={"persistent": True})
    assert select_fault(sticky, "tool_call_budget", "q", R1)["selected"]


def test_exclusive_with_restart_strategies():
    with pytest.raises(ValidationError):
        RunConfig(full_restart=True, **recovery())
    with pytest.raises(ValidationError):
        RunConfig(selective_recovery={"enabled": True}, **recovery())
    assert RunConfig(always_verify=True, **recovery()).worker_recovery.enabled
