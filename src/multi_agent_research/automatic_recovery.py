"""Optional oracle-triggered batch recovery using the existing replay/cache format."""

import json
import re
from pathlib import Path

from . import selective
from .storage.artifacts import ArtifactStore

WORKER = re.compile(r"batch([1-9]\d*)-worker[1-9]\d*")


def faulted_agents(runtime):
    """Normalize legacy fault attribution without renaming any recorded events."""
    from .runtime import INJECTION_EVENTS
    found = set()
    for (body,) in runtime.db.connection.execute(
        "SELECT body FROM events WHERE json_extract(body, '$.run_id') = ?", (runtime.run_id,)
    ):
        event = json.loads(body)
        if event["event_type"] not in INJECTION_EVENTS:
            continue
        payload = runtime.artifacts.get(event["payload_ref"])
        found.add(event.get("assignment_id") or payload.get("assignment_id")
                  or event["agent_id"])
    return found


def should_interrupt(runtime, batches, submitting=False):
    cfg = runtime.config.selective_recovery
    if not cfg.enabled or runtime.attempt_number != 1 or not runtime.faults_enabled:
        return False
    agents = faulted_agents(runtime)
    if not agents:
        return False
    matches = [WORKER.fullmatch(agent) for agent in agents]
    return (submitting or any(match is None for match in matches)
            or batches >= min(int(match[1]) for match in matches) + cfg.detect_after)


def rollback(runtime):
    """Earliest affected batch and healthy results. Unattributed faults replay from the top."""
    agents = faulted_agents(runtime)
    if not agents:
        return None
    return _rollback(runtime.root, runtime.run_id, agents, runtime.artifacts.get)


def plan(run_dir):
    """Select the same rollback/cache from a stopped run without opening a new runtime."""
    from .runtime import INJECTION_EVENTS
    root = Path(run_dir).resolve()
    run_id = selective.record(root, "run")["run_id"]
    artifacts = ArtifactStore(root / "artifacts")
    agents = set()
    for event in selective.own_events(root, run_id):
        if event["event_type"] in INJECTION_EVENTS:
            payload = artifacts.get(event["payload_ref"])
            agents.add(event.get("assignment_id") or payload.get("assignment_id")
                       or event["agent_id"])
    if not agents:
        raise ValueError("Selective recovery requires recorded injected faults")
    return _rollback(root, run_id, agents, artifacts.get)


def _rollback(root, run_id, agents, payload):
    matches = [WORKER.fullmatch(agent) for agent in agents]
    if any(match is None for match in matches):
        return selective.earliest_lead_point(root), {}
    batch = min(int(match[1]) for match in matches)
    cache = selective.sibling_cache(root, batch, exclude="")
    # The legacy cache matches by document + prompt, not worker position. Never let a
    # healthy duplicate assignment mask a faulted one. Collapse safe duplicate keys.
    requests = [e for e in selective.own_events(root, run_id)
                if e["event_type"] == "delegation.request" and e.get("batch_id") == batch]
    affected = set()
    for position, event in enumerate(requests, 1):
        if f"batch{batch}-worker{position}" in agents:
            args = payload(event["payload_ref"])["args"]
            affected.add((args["document_id"], selective.assignment_digest(args["prompt"])))
    reusable, seen = {}, set()
    for agent, entry in cache.items():
        key = entry["document_id"], entry["assignment_digest"]
        if agent not in agents and key not in affected and key not in seen:
            reusable[agent] = entry
            seen.add(key)
    return selective.lead_batch_point(root, batch), reusable
