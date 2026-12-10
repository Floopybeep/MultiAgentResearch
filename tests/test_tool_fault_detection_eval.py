"""Request matching regressions for the offline evaluator; no model calls."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "tool_fault_detection_eval",
    Path(__file__).resolve().parents[1] / "eval/tool_faults/detection_eval.py",
)
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


@pytest.mark.parametrize("previous_agent", ["batch1-worker1", "batch1-worker2"])
def test_ground_truth_matches_reused_call_ids_by_request_event(previous_agent):
    agent = "batch1-worker2"

    def event(kind, ident, *, owner=agent, parents=(), payload=None):
        return {"event_type": kind, "event_id": ident, "agent_id": owner,
                "tool_call_id": "reused-call-id", "parent_event_ids": list(parents),
                "payload": payload}

    request = {"name": "read_document", "args": {"document_id": "doc1"}}
    injection = {"agent": agent, "document_id": "doc1", "offset": 0, "mode": "immediate"}
    events = [
        event("tool.request", "old-request", owner=previous_agent, payload=request),
        event("tool.result", "old-result", owner=previous_agent, parents=["old-request"]),
        event("tool.request", "new-request", payload=request),
        event("tool.failure_injected", "injection", parents=["new-request"], payload=injection),
        event("tool.error", "new-error", parents=["new-request"],
              payload={"error": "ToolUnavailableError"}),
    ]
    [truth] = evaluation.ground_truth(events)
    assert truth["request"]["event_id"] == "new-request"
    assert truth["outcome"]["event_id"] == "new-error"
    assert truth["parent_agrees"]
