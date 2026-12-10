"""WP8: offline read_document fault detector (ScriptedModel only, no API calls).

Every event log here is produced by the real run_qa pipeline: Runtime.call_tool writes
the tool events, and the scripted model only chooses which reads to request. Negatives
are constructed by making a read fail, stall or be cancelled for a reason other than
the injector, then checking the detector leaves it unflagged.
"""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from multi_agent_research.config import RunConfig
from multi_agent_research.faults.manager import FaultManager
from multi_agent_research.runner import run_qa
from multi_agent_research.tool_fault_detection import detect, verdicts
from multi_agent_research.tools.documents import LocalDocument, OracleDocuments

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "tool_fault_detection_eval", ROOT / "eval/tool_faults/detection_eval.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)

FAULTED = "batch1-worker1"  # reads doc1; batch1-worker2 reads doc2 cleanly in every run


class Script:
    """The Lead delegates doc1 and doc2 once, then answers.

    A worker issues its scripted reads first, then rereads its own document until a
    read succeeds, then completes.
    """

    def __init__(self, doc1_reads=()):
        self.doc1_reads = list(doc1_reads)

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
                return response(("memory_write", {"plan": "Read both documents."}))
            if turn == 2:
                return response(*[
                    ("run_blocking_subagent",
                     {"prompt": f"Read doc{i} and report its value.", "document_id": f"doc{i}"})
                    for i in (1, 2)
                ])
            return response(("submit_answer", {"answer": "{42}"}))
        document = f"doc{agent[-1]}"
        results = [json.loads(m.content) for m in messages if isinstance(m, ToolMessage)]
        if any("document_id" in r for r in results):
            return response(("complete_task", {
                "findings": "The document gives the value 42.", "document_ids": [document],
            }))
        scripted = self.doc1_reads if document == "doc1" else []
        done = len(results)
        return response(("read_document",
                         scripted[done] if done < len(scripted) else {"document_id": document}))


class Documents(OracleDocuments):
    """Fixture corpus; optionally raises `fail` once on the first read of doc1."""

    def __init__(self, fail=None):
        super().__init__([
            LocalDocument(document_id=f"doc{i}", title=f"Fixture {i}",
                          url=f"https://example.org/{i}", text="The value is 42.")
            for i in (1, 2)
        ])
        self.fail = fail

    def read(self, key, offset, limit):
        if key == "doc1" and self.fail is not None:
            fail, self.fail = self.fail, None
            raise fail
        return super().read(key, offset, limit)


def stall_first_doc1_read(monkeypatch, seconds):
    """A healthy but slow read: the first doc1 read waits, then returns the real page."""
    original = FaultManager.read_document
    stalled = []

    async def read(self, document_id, offset, agent):
        if document_id == "doc1" and not stalled:
            stalled.append(document_id)
            await asyncio.sleep(seconds)
        return await original(self, document_id, offset, agent)

    monkeypatch.setattr(FaultManager, "read_document", read)


async def run(tmp_path, model=None, documents=None, call_timeout_seconds=0.4, **settings):
    config = RunConfig(output_dir=tmp_path / "runs",
                       call_timeout_seconds=call_timeout_seconds, **settings)
    result = await run_qa("What is the value?", config, model or Script(),
                          documents or Documents(), reference_answer="42")
    events, config = evaluation.load_run(Path(result["output_dir"]) / "events.sqlite")
    return events, config["call_timeout_seconds"]


def errors(events):
    return [e["payload"]["error"] for e in events if e["event_type"] == "tool.error"]


def injected(events):
    return [e for e in events if e["event_type"] == "tool.failure_injected"]


def denial(mode, **extra):
    return {"enabled": True, "mode": mode, "document_ids": ["doc1"],
            "max_failures": 1, "persistent": False, **extra}


# --- Constructed negatives: each must reach the shape it claims, with no injection.

NEGATIVES = {
    "clean": ({}, None, "tool.result"),
    "permission_refusal": ({"model": Script([{"document_id": "doc2"}])}, None, "PermissionError"),
    "offset_out_of_range": ({"model": Script([{"document_id": "doc1", "offset": 10_000}])},
                            None, "ValueError"),
    "invalid_arguments": ({"model": Script([{"document_id": "doc1", "offset": -1}])},
                          None, "ValidationError"),
    "io_error": ({"documents": Documents(OSError("disk read failed"))}, None, "OSError"),
    "early_inner_timeout": ({"documents": Documents(TimeoutError("upstream deadline"))},
                            None, "TimeoutError"),
    # Read completes at 80% of the tool deadline.
    "slow_read_under_deadline": ({"call_timeout_seconds": 1.0}, 0.8, "tool.result"),
    # The worker deadline cancels a healthy read that is still in flight.
    "healthy_read_cancelled": ({"call_timeout_seconds": 5.0, "worker_timeout_seconds": 0.3},
                               10.0, "tool.cancelled"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", NEGATIVES)
async def test_constructed_negative_is_not_flagged(tmp_path, monkeypatch, case):
    settings, stall, shape = NEGATIVES[case]
    if stall is not None:
        stall_first_doc1_read(monkeypatch, stall)
    events, timeout = await run(tmp_path, **settings)
    assert not injected(events)
    kinds = {e["event_type"] for e in events}
    assert shape in kinds or shape in errors(events)
    signals = detect(events, timeout)
    assert not [s for s in signals if s.flagged]
    verdict = verdicts(signals)
    assert all(v["status"] != "flagged" for v in verdict.values())
    if case == "healthy_read_cancelled":
        assert verdict[(events[0]["run_id"], FAULTED)]["status"] == "unresolved"
        assert [s.signal_class for s in signals] == ["cancelled"]


@pytest.mark.asyncio
async def test_genuine_deadline_overrun_is_flagged_as_a_known_false_positive(tmp_path, monkeypatch):
    # A healthy read slower than call_timeout_seconds produces the same TimeoutError at
    # the same deadline as an injected timeout. The detector cannot tell them apart.
    stall_first_doc1_read(monkeypatch, 5.0)
    events, timeout = await run(tmp_path, call_timeout_seconds=0.2)
    assert not injected(events) and errors(events) == ["TimeoutError"]
    assert [(s.signal_class, s.kind, s.flagged) for s in detect(events, timeout)] == [
        ("error", "deadline", True)]


# --- Injected faults.

@pytest.mark.asyncio
@pytest.mark.parametrize("mode, kind", [("immediate", "unavailable"), ("timeout", "deadline")])
async def test_injected_fault_is_flagged_on_its_own_outcome(tmp_path, mode, kind):
    events, timeout = await run(tmp_path, tool_failure=denial(mode))
    signals = detect(events, timeout)
    assert [(s.signal_class, s.kind, s.agent_id) for s in signals] == [("error", kind, FAULTED)]
    (truth,) = evaluation.ground_truth(events)
    assert truth["outcome"]["event_id"] == signals[0].event_id
    assert truth["parent_agrees"]
    assert verdicts(signals)[(events[0]["run_id"], FAULTED)]["status"] == "flagged"


async def error_then_cancellation(tmp_path):
    # Leave two seconds for graph setup, durable logging and the second read's setup.
    # The first read times out at 4 s; the worker cancels the second before 8 s.
    return await run(tmp_path, call_timeout_seconds=4.0, worker_timeout_seconds=6.0,
                     tool_failure=denial("timeout", max_failures=None, persistent=True))


@pytest.mark.asyncio
async def test_error_and_cancellation_are_counted_in_separate_classes(tmp_path):
    events, timeout = await error_then_cancellation(tmp_path)
    signals = detect(events, timeout)
    assert [(s.signal_class, s.kind, s.flagged) for s in signals] == [
        ("error", "deadline", True), ("cancelled", "cancelled", False)]
    assert signals[1].in_flight_s is not None and signals[0].in_flight_s is None
    verdict = verdicts(signals)[(events[0]["run_id"], FAULTED)]
    assert verdict["status"] == "flagged" and verdict["first"] == signals[0]
    truth = evaluation.ground_truth(events)
    assert [t["outcome"]["event_type"] for t in truth] == ["tool.error", "tool.cancelled"]
    assert [t["outcome"]["event_id"] for t in truth] == [s.event_id for s in signals]


# --- The detector does not peek and does not look ahead.

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["immediate", "timeout", "error_then_cancellation"])
async def test_identical_without_injection_events(tmp_path, mode):
    if mode == "error_then_cancellation":
        events, timeout = await error_then_cancellation(tmp_path)
    else:
        events, timeout = await run(tmp_path, tool_failure=denial(mode))
    assert injected(events)
    stripped = [e for e in events if e["event_type"] != "tool.failure_injected"]
    assert detect(stripped, timeout) == detect(events, timeout)
    assert verdicts(detect(stripped, timeout)) == verdicts(detect(events, timeout))


@pytest.mark.asyncio
async def test_verdict_at_each_event_ignores_later_events(tmp_path):
    events, timeout = await error_then_cancellation(tmp_path)
    full = detect(events, timeout)
    position = {e["event_id"]: i for i, e in enumerate(events)}
    for k in range(len(events) + 1):
        prefix = detect(events[:k], timeout)
        assert prefix == [s for s in full if position[s.event_id] < k]
        assert verdicts(prefix) == verdicts([s for s in full if position[s.event_id] < k])


@pytest.mark.asyncio
async def test_deadline_rule_follows_configured_call_timeout(tmp_path):
    events, timeout = await run(tmp_path, tool_failure=denial("timeout"))
    assert timeout == 0.4
    assert [s.kind for s in detect(events, timeout)] == ["deadline"]
    # The same TimeoutError is not a deadline overrun under a longer configured deadline.
    assert detect(events, 60) == []
