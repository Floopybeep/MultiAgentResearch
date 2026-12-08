"""Offline detector for read_document tool faults, from observable events only (WP8).

Input is one run's events in log order. Each event is a dict with event_type,
event_id, run_id, agent_id, timestamp, tool_call_id, duration_seconds and its
resolved payload.

The detector never sees ground truth. OBSERVED is a whitelist: every other event,
including tool.failure_injected, is dropped before any of its fields is read, and
nothing here touches Runtime.injected_faults. Detection is a streaming fold, so the
verdict on event E is fixed when E arrives and depends only on E and earlier events.

Two signal classes, kept separate:

- error: a read_document tool.error that shows the tool could not serve the read.
  Either ToolUnavailableError, or TimeoutError whose duration_seconds reached
  call_timeout_seconds (the tool deadline in runtime.call_tool). Flagged.
- cancelled: a read_document tool.cancelled. Recorded with how long the read was in
  flight, never flagged. Cancellation is asyncio teardown from an enclosing deadline
  (worker, run or recovery replay) and carries no error and no duration of its own.
  The run logs give no basis for telling a cancelled faulty read from a cancelled
  healthy one (see eval/tool_faults/results/detection.md), so it stays unresolved.

Every other read_document error is not flagged: PermissionError (unassigned document),
ValueError (offset out of range), ValidationError (bad arguments), OSError,
DocumentQuarantined, and a TimeoutError raised before the tool deadline.

The same detect() also runs live (WP9): fault_detected() is the runtime trigger behind
tool_failure.interrupt_on_fault="detected". It reads the running attempt's own log and
hands it to detect() unchanged, so offline evaluation and the live trigger share one rule.
"""

import json
from dataclasses import dataclass
from datetime import datetime

TOOL = "read_document"
OBSERVED = frozenset({"tool.request", "tool.result", "tool.error", "tool.cancelled"})


@dataclass(frozen=True)
class Signal:
    run_id: str
    agent_id: str
    event_id: str
    tool_call_id: str
    timestamp: str
    signal_class: str  # "error" | "cancelled"
    kind: str          # "unavailable" | "deadline" | "cancelled"
    flagged: bool
    in_flight_s: float | None = None  # cancelled only: request to cancellation


def seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


class Detector:
    def __init__(self, call_timeout_seconds: float):
        self.call_timeout_seconds = call_timeout_seconds
        self._open: dict[tuple[str, str, str], str] = {}  # read_document request -> timestamp

    def observe(self, event: dict) -> Signal | None:
        event_type = event["event_type"]
        if event_type not in OBSERVED:
            return None
        key = (event["run_id"], event["agent_id"], event["tool_call_id"])
        if event_type == "tool.request":
            if (event["payload"] or {}).get("name") == TOOL:
                self._open[key] = event["timestamp"]
            return None
        requested = self._open.pop(key, None)
        if requested is None or event_type == "tool.result":
            return None
        base = dict(run_id=event["run_id"], agent_id=event["agent_id"],
                    event_id=event["event_id"], tool_call_id=event["tool_call_id"],
                    timestamp=event["timestamp"])
        if event_type == "tool.cancelled":
            return Signal(**base, signal_class="cancelled", kind="cancelled", flagged=False,
                          in_flight_s=seconds(event["timestamp"]) - seconds(requested))
        error = (event["payload"] or {}).get("error")
        duration = event.get("duration_seconds")
        if error == "ToolUnavailableError":
            kind = "unavailable"
        elif (error == "TimeoutError" and duration is not None
              and duration >= self.call_timeout_seconds):
            kind = "deadline"
        else:
            return None
        return Signal(**base, signal_class="error", kind=kind, flagged=True)


def detect(events, call_timeout_seconds: float) -> list[Signal]:
    """Every signal in log order."""
    detector = Detector(call_timeout_seconds)
    return [s for e in events if (s := detector.observe(e)) is not None]


def verdicts(signals: list[Signal]) -> dict[tuple[str, str], dict]:
    """Per assignment (run_id, agent_id): flagged, the first flagged signal, and all signals.

    status is "flagged" when any error-class signal exists, "unresolved" when the only
    signals are cancellations. Assignments with no signal are absent (clear).
    """
    out: dict[tuple[str, str], dict] = {}
    for signal in signals:
        entry = out.setdefault((signal.run_id, signal.agent_id),
                               {"status": "unresolved", "first": None, "signals": []})
        entry["signals"].append(signal)
        if signal.flagged and entry["first"] is None:
            entry["status"], entry["first"] = "flagged", signal
    return out


def run_events(connection, artifacts, run_id: str) -> list[dict]:
    """One run's events in log order, shaped as detect() takes them, from a live log.

    Payloads are resolved for OBSERVED types only. Every other event, including
    tool.failure_injected, keeps payload None, and detect() drops it on event_type
    before reading any other field. Filtering on run_id matters in recover() branches:
    their log starts as a copy of the source attempt's, whose events lie after the
    branch's checkpoint and so must not count.
    """
    rows = connection.execute(
        "SELECT body FROM events WHERE json_extract(body, '$.run_id') = ? ORDER BY sequence",
        (run_id,),
    ).fetchall()
    events = []
    for (body,) in rows:
        event = json.loads(body)
        event["payload"] = (artifacts.get(event["payload_ref"])
                            if event["event_type"] in OBSERVED else None)
        events.append(event)
    return events


def fault_detected(connection, artifacts, run_id: str, call_timeout_seconds: float) -> bool:
    """Runtime trigger: has detect() flagged any read_document outcome in this run yet?

    A cancellation alone does not trigger it: cancelled signals are never flagged.
    """
    events = run_events(connection, artifacts, run_id)
    return any(signal.flagged for signal in detect(events, call_timeout_seconds))
