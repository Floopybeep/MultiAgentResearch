"""PR15 additions preserve legacy configs, replay, faults and accounting."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_replay_cache import ScriptedModel, documents, read_events

from multi_agent_research.config import RunConfig
from multi_agent_research.recovery import list_recovery_points, recover
from multi_agent_research.runner import run_qa

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("path", sorted((ROOT / "configs").glob("*.yaml")))
def test_configs_load(path):
    RunConfig.load(path)


def test_strategies_are_explicit_and_legacy_options_remain():
    assert RunConfig().strategy == "baseline"
    assert RunConfig(full_restart=True).strategy == "full-restart"
    assert RunConfig(always_verify=True).strategy == "always-verify"
    assert RunConfig(delegation_recovery={"enabled": True}).strategy == "delegation-recovery"
    for other in ({"full_restart": True}, {"always_verify": True},
                  {"delegation_recovery": {"enabled": True}}):
        with pytest.raises(ValidationError):
            RunConfig(selective_recovery={"enabled": True}, **other)


FAULTS = [
    {"connection_drop": {"enabled": True, "num_delivered": 1}},
    {"result_timeout": {"enabled": True, "num_delivered": 1, "timeout_seconds": 0.01}},
    {"pipeline_fault": {"enabled": True, "assignment_ids": ["batch1-worker2"]}},
    {"tool_failure": {"enabled": True, "document_ids": ["doc2"], "max_failures": 1}},
    {"worker_budget_faults": {"tool_call_budget": {
        "enabled": True, "max_tool_calls": 1, "target_workers": ["batch1-worker2"]}}},
    {"worker_budget_faults": {"turn_budget": {
        "enabled": True, "max_turns": 1, "target_workers": ["batch1-worker2"]}}},
    {"document_truncation": {"enabled": True, "num_docs": 1}},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", FAULTS)
async def test_automatic_recovery_preserves_siblings_and_counts_once(tmp_path, fault):
    result = await run_qa(
        "What is the value?", RunConfig(output_dir=tmp_path, max_worker_turns=3,
                                        selective_recovery={"enabled": True}, **fault),
        ScriptedModel(), documents(), reference_answer="42", question_root=tmp_path / "q",
    )
    assert result["status"] == "completed", result["stop_reason"]
    assert result["strategy"] == "selective-recovery"
    first, second = result["attempts"]
    assert first["status"] == "interrupted"
    assert second["recovered_from"]
    assert not second["faults_enabled"] and not second["fault_injected"]
    events = read_events(second["output_dir"], second["run_id"])
    started = {e["agent_id"] for e in events if e["event_type"] == "worker.started"}
    reused = {e["agent_id"] for e in events if e["event_type"] == "worker.reused"}
    assert started and reused and not started & reused
    assert started | reused == {f"batch1-worker{i}" for i in (1, 2, 3)}
    assert result["usage"]["total_tokens"] == sum(
        a["usage"]["total_tokens"] for a in result["attempts"])
    # Attempt 2 gets a fresh usage ledger, rather than recounting copied source events.
    tokens = 0
    for e in events:
        if e["event_type"] == "model.response":
            payload = json.loads((Path(second["output_dir"]) / "artifacts" /
                                  f"{e['payload_ref']}.json").read_text())
            tokens += (payload.get("usage_metadata") or {}).get("total_tokens", 0)
    assert second["usage"]["total_tokens"] == tokens


@pytest.mark.asyncio
async def test_clean_second_attempt_stays_clean_on_manual_replay(tmp_path):
    result = await run_qa(
        "What is the value?", RunConfig(output_dir=tmp_path, full_restart=True,
            tool_failure={"enabled": True, "document_ids": ["doc2"], "max_failures": 1}),
        ScriptedModel(), documents(),
    )
    root = Path(result["output_dir"])
    point = next(p for p in list_recovery_points(root, agent="batch1-worker2")
                 if p["call_name"] == "read_document")
    replay = await recover(root, point["recovery_point_id"], model=ScriptedModel(),
                           output_dir=tmp_path / "replay")
    assert replay["status"] == "completed"
    assert not [e for e in read_events(replay["output_dir"], replay["run_id"])
                if e["event_type"] == "tool.failure_injected"]


class TwoBatches(ScriptedModel):
    async def invoke(self, role, agent, messages, tools, config):
        from langchain_core.messages import AIMessage
        turn = 1 + sum(isinstance(m, AIMessage) for m in messages)
        if role == "lead" and turn == 3:
            return AIMessage(content="", tool_calls=[
                {"id": f"second-{i}", "name": "run_blocking_subagent", "args": {
                    "prompt": f"Read doc{i} and report its value.", "document_id": f"doc{i}"}}
                for i in (1, 2, 3)
            ], usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})
        return await super().invoke(role, agent, messages, tools, config)


@pytest.mark.asyncio
async def test_delayed_recovery_only_reuses_rollback_batch(tmp_path):
    result = await run_qa(
        "Value?", RunConfig(output_dir=tmp_path,
            selective_recovery={"enabled": True, "detect_after": 1},
            document_truncation={"enabled": True}), TwoBatches(), documents(),
    )
    assert result["status"] == "completed"
    first, second = result["attempts"]
    before = read_events(first["output_dir"], first["run_id"])
    after = read_events(second["output_dir"], second["run_id"])
    assert {e["batch_id"] for e in before if e["event_type"] == "delegation.request"} == {1, 2}
    assert {e["assignment_id"] for e in after if e["event_type"] == "worker.reused"} == {
        "batch1-worker2", "batch1-worker3"}
    assert {e["agent_id"] for e in after if e["event_type"] == "worker.started"} == {
        "batch1-worker1", "batch2-worker1", "batch2-worker2", "batch2-worker3"}


@pytest.mark.asyncio
async def test_submission_ends_detection_delay(tmp_path):
    result = await run_qa(
        "Value?", RunConfig(output_dir=tmp_path,
            selective_recovery={"enabled": True, "detect_after": 20},
            document_truncation={"enabled": True}), ScriptedModel(), documents(),
    )
    assert result["status"] == "completed" and len(result["attempts"]) == 2
    assert result["attempts"][0]["status"] == "interrupted"


class DuplicateAssignments(ScriptedModel):
    order = (1, 1, 3)

    async def invoke(self, role, agent, messages, tools, config):
        # The second position receives the same assignment as the first.
        if role == "worker" and agent == "batch1-worker2":
            agent = "batch1-worker1"
        return await super().invoke(role, agent, messages, tools, config)


@pytest.mark.asyncio
async def test_healthy_duplicate_cannot_mask_faulted_assignment(tmp_path):
    result = await run_qa(
        "Value?", RunConfig(output_dir=tmp_path,
            selective_recovery={"enabled": True},
            pipeline_fault={"enabled": True, "assignment_ids": ["batch1-worker1"]}),
        DuplicateAssignments(), documents(),
    )
    assert result["status"] == "completed"
    second = result["attempts"][1]
    events = read_events(second["output_dir"], second["run_id"])
    assert {e["agent_id"] for e in events if e["event_type"] == "worker.started"} == {
        "batch1-worker1", "batch1-worker2"}
    assert {e["agent_id"] for e in events if e["event_type"] == "worker.reused"} == {
        "batch1-worker3"}


@pytest.mark.asyncio
async def test_manual_worker_replay_disables_snapshotted_budget(tmp_path):
    result = await run_qa(
        "Value?", RunConfig(output_dir=tmp_path, worker_budget_faults={
            "tool_call_budget": {"enabled": True, "max_tool_calls": 1,
                                 "target_workers": ["batch1-worker2"]}}),
        ScriptedModel(), documents(),
    )
    root = Path(result["output_dir"])
    point = next(p for p in list_recovery_points(root, agent="batch1-worker2")
                 if p["call_name"] == "read_document")
    replay = await recover(root, point["recovery_point_id"], model=ScriptedModel(),
                           disable_faults=True, output_dir=tmp_path / "replay")
    assert replay["status"] == "completed"
    assert not [e for e in read_events(replay["output_dir"], replay["run_id"])
                if e["event_type"] == "fault.budget.exhausted"]
