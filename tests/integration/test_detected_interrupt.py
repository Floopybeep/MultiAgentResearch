"""WP9: interrupt_on_fault="detected" against the oracle "batch" trigger (ScriptedModel only).

The claim tested is mechanical: on the same faulted attempt, the detector-driven trigger
stops the Lead graph at the same node, at the same step, with the same status and
stop_reason as the oracle trigger, and the recovery that follows does identical work.
The scripted model is deterministic, so no difference here can come from the model.

The two triggers legitimately disagree in two places, each pinned below: a worker whose
injected read is only cancelled (oracle stops, detector cannot see it), and a healthy
read slower than the tool deadline (detector stops, oracle has nothing to report).
"""

import asyncio
import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from multi_agent_research import selective_strategies
from multi_agent_research.config import RunConfig, ToolFailureConfig
from multi_agent_research.faults.manager import FaultManager
from multi_agent_research.recovery import RecoveryPoints
from multi_agent_research.runner import run_qa
from multi_agent_research.runtime import Runtime
from multi_agent_research.storage.artifacts import ArtifactStore
from multi_agent_research.tool_fault_detection import detect, run_events
from multi_agent_research.tools.documents import LocalDocument, OracleDocuments

MODES = ["immediate", "timeout"]
WORKERS = 3
FAULTED = "batch1-worker2"
FULL_ANSWER = "{" + "; ".join(f"doc{i} gives the value 42." for i in range(1, WORKERS + 1)) + "}"
INTERRUPTED = ("interrupted", "fault_injected")


class ScriptedModel:
    """Workers read their document until a read succeeds, then complete.

    The Lead's answer joins the findings delivered to it, so a recovery that loses or
    alters a worker result reaches a different answer, not the same constant.
    """

    async def invoke(self, role, agent, messages, tools, config):
        turn = 1 + sum(isinstance(m, AIMessage) for m in messages)

        def response(*calls):
            return AIMessage(content="", tool_calls=[
                {"name": name, "args": args, "id": f"{agent}-{turn}-{i}"}
                for i, (name, args) in enumerate(calls)
            ], usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})

        if role == "judge":
            return AIMessage(content='{"correct": true, "reason": "Scripted decision"}')
        if role == "lead":
            if turn == 1:
                return response(("memory_write", {"plan": "Read every document."}))
            if turn == 2:
                return response(*[
                    ("run_blocking_subagent",
                     {"prompt": f"Read doc{i} and report its value.", "document_id": f"doc{i}"})
                    for i in range(1, WORKERS + 1)
                ])
            delivered = [json.loads(m.content) for m in messages if isinstance(m, ToolMessage)]
            findings = [d["findings"] for d in delivered
                        if isinstance(d, dict) and d.get("status") == "completed"]
            return response(("submit_answer", {"answer": "{" + "; ".join(findings) + "}"}))
        [assignment] = [m for m in messages if isinstance(m, HumanMessage)]
        document = json.loads(assignment.content)["available_documents"][0]["document_id"]
        read = any(isinstance(m, ToolMessage) and "document_id" in json.loads(m.content)
                   for m in messages)
        if not read:
            return response(("read_document", {"document_id": document}))
        return response(("complete_task", {
            "findings": f"{document} gives the value 42.", "document_ids": [document],
        }))


def documents():
    return OracleDocuments([
        LocalDocument(document_id=f"doc{i}", title=f"Fixture {i}",
                      url=f"https://example.org/{i}", text="The value is 42.")
        for i in range(1, WORKERS + 1)
    ])


def denial(mode, trigger, **extra):
    # Defaults mirror configs/faults-tool-read-denial.yaml as Phase 2 runs it:
    # persistent, uncapped denial of one document.
    return {"enabled": True, "mode": mode, "document_ids": ["doc2"], "persistent": True,
            "max_failures": None, "interrupt_on_fault": trigger, **extra}


@pytest.fixture
def lead_nodes(monkeypatch):
    """Every Lead-graph node execution, in order: (node function, status, stop_reason).

    Wraps RecoveryPoints.node, which build_research applies to each Lead node, so the
    trace names the node whose return value ended the graph. Clear it between runs.
    """
    trace = []
    original = RecoveryPoints.node

    def node(self, function, saver, descriptor):
        if descriptor.get("kind") != "lead":
            return original(self, function, saver, descriptor)

        async def recorded(state):
            output = await function(state) or {}
            trace.append((function.__name__, output.get("status"), output.get("stop_reason")))
            return output

        return original(self, recorded, saver, descriptor)

    monkeypatch.setattr(RecoveryPoints, "node", node)
    return trace


async def attempt(root, tool_failure, *, call_timeout_seconds=0.05, **settings):
    # always_verify off: sibling_cache refuses deliveries that are not plain dumps.
    config = RunConfig(output_dir=Path(root) / "runs", call_timeout_seconds=call_timeout_seconds,
                       always_verify=False, tool_failure=tool_failure, **settings)
    result = await run_qa("What is the value?", config, ScriptedModel(), documents(),
                          reference_answer="42")
    return result, Path(result["output_dir"])


def own_events(result):
    """The attempt's events (payloads resolved for tool events only), via the trigger's reader."""
    root = Path(result["output_dir"])
    with sqlite3.connect(root / "events.sqlite") as connection:
        return run_events(connection, ArtifactStore(root / "artifacts"), result["run_id"])


def work(events):
    """What the attempt did, independent of ids, timestamps and task interleaving."""
    return Counter((e["event_type"], e["agent_id"]) for e in events)


def worker_statuses(result):
    return {agent: r["status"] for agent, r in result["worker_results"].items()}


def costs(outcome):
    return {key: outcome[key] for key in (
        "status", "stop_reason", "answer", "workers_executed", "workers_reused",
        "workers_resumed", "worker_model_calls", "recover_calls", "tokens_recovery",
        "tokens_total")}


def strip_injection_events(monkeypatch):
    """tool.failure_injected is never logged and never reaches runtime.injected_faults.

    The injector still denies the read; only the oracle's record of it is removed.
    """
    original = Runtime.event

    def event(self, kind, agent, payload, parents=(), **metadata):
        if kind == "tool.failure_injected":
            return "stripped-injection-event"
        return original(self, kind, agent, payload, parents, **metadata)

    monkeypatch.setattr(Runtime, "event", event)


# D1
def test_detected_is_a_valid_trigger():
    assert ToolFailureConfig(interrupt_on_fault="detected").interrupt_on_fault == "detected"
    assert ToolFailureConfig().interrupt_on_fault == "never"
    # Not one of the shared gates the separate_strategies validator restricts.
    config = RunConfig(always_verify=False,
                       tool_failure=denial("immediate", "detected"))
    assert not config.selective_recovery.enabled and not config.full_restart
    assert not config.injection_detection.enabled and not config.integrity_detection.enabled


# D2: the mechanical equivalence claim.
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_detected_and_oracle_stop_at_the_same_node(tmp_path, lead_nodes, mode):
    runs = {}
    for trigger in ("batch", "detected"):
        lead_nodes.clear()
        result, _ = await attempt(tmp_path / trigger, denial(mode, trigger))
        runs[trigger] = (result, list(lead_nodes), own_events(result))
    (oracle, oracle_nodes, oracle_events), (detected, detected_nodes, detected_events) = (
        runs["batch"], runs["detected"])

    assert (oracle["status"], oracle["stop_reason"]) == INTERRUPTED
    assert (detected["status"], detected["stop_reason"]) == INTERRUPTED
    # Same node at the same step: the joined batch (dispatch_batch runs `tools`), before
    # the Lead reassesses. Every earlier node ran identically and returned no status.
    assert detected_nodes == oracle_nodes
    assert oracle_nodes[-1] == ("tools", *INTERRUPTED)
    assert all(status is None for _, status, _ in oracle_nodes[:-1])
    # The attempts did the same work up to the stop, and the fault fired in both.
    assert work(detected_events) == work(oracle_events)
    assert worker_statuses(detected) == worker_statuses(oracle)
    assert worker_statuses(oracle)[FAULTED] != "completed"
    assert [f["agent"] for f in detected["injected_faults"]] == [
        f["agent"] for f in oracle["injected_faults"]]
    assert detected["answer"] is None and oracle["answer"] is None
    # The detector flags the faulted worker and nobody else, before its worker.finished.
    signals = [s for s in detect(detected_events, 0.05) if s.flagged]
    assert {s.agent_id for s in signals} == {FAULTED}
    position = {e["event_id"]: i for i, e in enumerate(detected_events)}
    finished = next(i for i, e in enumerate(detected_events)
                    if e["event_type"] == "worker.finished" and e["agent_id"] == FAULTED)
    assert position[signals[0].event_id] < finished


# D3: equivalence carries through recovery.
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_worker_recovery_is_identical_from_either_trigger(tmp_path, mode):
    outcomes = {}
    for trigger in ("batch", "detected"):
        result, run_dir = await attempt(tmp_path / trigger, denial(mode, trigger))
        assert (result["status"], result["stop_reason"]) == INTERRUPTED
        outcomes[trigger] = await selective_strategies.worker_recovery(
            run_dir, model=ScriptedModel(), output_root=tmp_path / trigger / "strategies")
    assert costs(outcomes["detected"]) == costs(outcomes["batch"])
    assert (outcomes["detected"]["status"], outcomes["detected"]["answer"]) == (
        "completed", FULL_ANSWER)


# D4
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_detected_does_not_interrupt_a_clean_run(tmp_path, lead_nodes, mode):
    result, _ = await attempt(tmp_path, {**denial(mode, "detected"), "enabled": False})
    assert (result["status"], result["stop_reason"]) == ("completed", "submit_answer")
    assert result["answer"] == FULL_ANSWER
    assert all(status != "interrupted" for _, status, _ in lead_nodes)


# D5
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_never_still_never_interrupts(tmp_path, lead_nodes, mode):
    result, _ = await attempt(tmp_path, denial(mode, "never"))
    assert [f["event_type"] for f in result["injected_faults"]]  # the fault did fire
    assert (result["status"], result["stop_reason"]) == ("completed", "submit_answer")
    assert all(status != "interrupted" for _, status, _ in lead_nodes)


# D6: the detected path never needs the oracle's events.
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_detected_trigger_works_with_injection_events_stripped(
        tmp_path, lead_nodes, monkeypatch, mode):
    lead_nodes.clear()
    reference, _ = await attempt(tmp_path / "reference", denial(mode, "detected"))
    reference_nodes = list(lead_nodes)

    strip_injection_events(monkeypatch)
    lead_nodes.clear()
    stripped, _ = await attempt(tmp_path / "stripped", denial(mode, "detected"))
    events = own_events(stripped)
    assert stripped["injected_faults"] == []
    assert not [e for e in events if e["event_type"] == "tool.failure_injected"]
    assert (stripped["status"], stripped["stop_reason"]) == INTERRUPTED
    assert list(lead_nodes) == reference_nodes
    assert worker_statuses(stripped) == worker_statuses(reference)

    # Control: the same strip blinds the oracle, so the run is not interrupted.
    lead_nodes.clear()
    blind, _ = await attempt(tmp_path / "oracle", denial(mode, "batch"))
    assert (blind["status"], blind["stop_reason"]) == ("completed", "submit_answer")


# D7: known disagreement 1. A worker whose only injected read is cancelled.
@pytest.mark.asyncio
async def test_cancelled_only_injected_read_does_not_trigger(tmp_path):
    # Timeout denial of doc2, first read only. The injected read would stall 0.6 s, but
    # the worker deadline (0.15 s) cancels it first, before the tool deadline (0.4 s)
    # could turn it into a TimeoutError. tool.cancelled is the only trace.
    settings = {"call_timeout_seconds": 0.4, "worker_timeout_seconds": 0.15}
    fault = {"max_failures": 1, "persistent": False}
    oracle, _ = await attempt(tmp_path / "batch", denial("timeout", "batch", **fault),
                              **settings)
    detected, _ = await attempt(tmp_path / "detected", denial("timeout", "detected", **fault),
                                **settings)
    events = own_events(detected)
    assert [f["event_type"] for f in detected["injected_faults"]] == ["tool.failure_injected"]
    assert [e["event_type"] for e in events
            if e["event_type"] in ("tool.error", "tool.cancelled")] == ["tool.cancelled"]
    signals = detect(events, 0.4)
    assert [(s.signal_class, s.flagged, s.agent_id) for s in signals] == [
        ("cancelled", False, FAULTED)]
    # The oracle stops; the detector, as WP8 specifies, leaves it unresolved.
    assert (oracle["status"], oracle["stop_reason"]) == INTERRUPTED
    assert (detected["status"], detected["stop_reason"]) == ("completed", "submit_answer")
    assert worker_statuses(detected)[FAULTED] != "completed"


# D8: known disagreement 2. A healthy read slower than the tool deadline.
@pytest.mark.asyncio
async def test_slow_healthy_read_triggers_detected_but_not_oracle(tmp_path, monkeypatch):
    original = FaultManager.read_document
    stalled = []

    async def read(self, document_id, offset, agent):
        if document_id == "doc2" and not stalled:
            stalled.append(document_id)
            await asyncio.sleep(5.0)
        return await original(self, document_id, offset, agent)

    monkeypatch.setattr(FaultManager, "read_document", read)
    off = {"enabled": False}
    oracle, _ = await attempt(tmp_path / "batch", {**off, "interrupt_on_fault": "batch"},
                              call_timeout_seconds=0.2)
    stalled.clear()
    detected, _ = await attempt(tmp_path / "detected",
                                {**off, "interrupt_on_fault": "detected"},
                                call_timeout_seconds=0.2)
    assert oracle["injected_faults"] == [] and detected["injected_faults"] == []
    assert (oracle["status"], oracle["stop_reason"]) == ("completed", "submit_answer")
    # WP8's constructed false positive, now acted on: the detector stops a fault-free run.
    assert (detected["status"], detected["stop_reason"]) == INTERRUPTED
