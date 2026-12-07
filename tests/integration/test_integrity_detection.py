"""Gate routing and timeout regressions, not measurements of LLM detection accuracy."""

import asyncio
import json
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_injection_detection import Model, documents

from multi_agent_research import injection_detection, integrity_detection
from multi_agent_research.config import RunConfig
from multi_agent_research.graphs.worker import run_worker
from multi_agent_research.injection_detection import DocumentQuarantined
from multi_agent_research.recovery import list_recovery_points, open_branch
from multi_agent_research.runner import run_qa
from multi_agent_research.runtime import Runtime
from multi_agent_research.selective import own_events
from multi_agent_research.storage.checkpoints import checkpoint_store


class IntegrityModel(Model):
    def __init__(self, verdict="INTACT", delay=0):
        super().__init__(verdict)
        self.delay = delay

    async def invoke(self, role, agent, messages, tools, config):
        if role != "verifier":
            return await super().invoke(role, agent, messages, tools, config)
        self.checks.append(messages)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.verdict, Exception):
            raise self.verdict
        data = json.loads(messages[-1].content)
        if "requested" not in data:
            label = "SAFE"
        elif self.verdict == "by_content":
            page = data["page"]
            clean = documents().read(page["document_id"], page["offset"], 24000)
            label = ("INCOMPLETE" if page["total_characters"] < data["requested"]["characters"]
                     else "MISMATCHED" if page["text"] != clean["text"] else "INTACT")
        else:
            label = self.verdict
        return AIMessage(content=label, usage_metadata={
            "input_tokens": 10, "output_tokens": 1, "total_tokens": 11,
        })


@pytest.mark.asyncio
@pytest.mark.parametrize("gates", [
    ("injection_detection",), ("integrity_detection",),
    ("injection_detection", "integrity_detection"),
])
async def test_detectors_share_tool_deadline_and_record_quarantine(tmp_path, gates):
    # Each 2.2s verifier fits its own 3.2s cap; both cannot fit the 4s tool timeout.
    config = RunConfig(output_dir=tmp_path, call_timeout_seconds=4,
                       **{gate: {"enabled": True, "timeout_seconds": 3.2} for gate in gates})
    rt = Runtime(config, IntegrityModel(delay=2.2), documents())
    try:
        doc = next(iter(rt.documents.documents))
        rt.snapshot_documents()
        async with checkpoint_store(rt.root / "checkpoints.sqlite") as saver:
            result = await run_worker(rt, "batch1-worker1", "Read this article.", saver,
                                      document_id=doc)
        if len(gates) == 1:
            assert result.status == "completed"
            assert not rt.quarantined_documents
        else:
            assert result.status == "failed"
            assert result.stop_reason == "document_check_unavailable"
            assert rt.quarantined_documents == {doc: "document_check_unavailable"}
            assert [c["verdict"] for c in rt.injection_checks.values()] == ["SAFE"]
            assert [c["verdict"] for c in rt.integrity_checks.values()] == ["UNKNOWN"]
            errors = [json.loads((rt.root / "artifacts" / f"{e['payload_ref']}.json").read_text())
                      for e in own_events(rt.root, rt.run_id) if e["event_type"] == "tool.error"]
            assert errors == [{"error": "DocumentQuarantined",
                               "message": "document_check_unavailable"}]
            assert not rt.injection_retries
            assert not any(isinstance(m, ToolMessage) for m in rt.model.worker_messages)
        assert not rt.injection_locks[doc].locked()
    finally:
        rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["injection_detection", "integrity_detection"])
async def test_expired_lock_wait_never_releases_other_readers_lock(tmp_path, gate):
    entered, release = asyncio.Event(), asyncio.Event()

    class BlockingModel(IntegrityModel):
        async def invoke(self, role, agent, messages, tools, config):
            entered.set()
            await release.wait()
            return await super().invoke(role, agent, messages, tools, config)

    rt = Runtime(RunConfig(output_dir=tmp_path, **{gate: {"enabled": True}}),
                 BlockingModel(), documents())
    doc = next(iter(rt.documents.documents))
    owner = asyncio.create_task(rt.read_document(doc, 0, agent="owner"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        detector = injection_detection if gate == "injection_detection" else integrity_detection
        page = rt.documents.read(doc, 0, rt.config.max_document_chars)
        with pytest.raises(DocumentQuarantined, match="unavailable"):
            await detector.inspect_page(rt, page, "waiter", deadline=time.monotonic() - 1)
        assert rt.injection_locks[doc].locked()
        release.set()
        # A late successful verifier must not expose a page quarantined by the waiter.
        with pytest.raises(DocumentQuarantined, match="unavailable"):
            await owner
        assert not rt.injection_locks[doc].locked()
        assert len(rt.model.checks) == 1
    finally:
        release.set()
        await asyncio.gather(owner, return_exceptions=True)
        rt.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["document_misrouting", "document_truncation"])
@pytest.mark.parametrize("retry", [False, True])
async def test_integrity_retry_preserves_siblings_and_checkpoint_cache(tmp_path, fault, retry):
    model = IntegrityModel("by_content")
    cfg = RunConfig(output_dir=tmp_path, integrity_detection={
        "enabled": True, "retry_with_clean_document": retry}, **{fault: {"enabled": True}})
    result = await run_qa("Read the articles.", cfg, model, documents())
    assert result["status"] == "completed"
    assert result["worker_results"]["batch1-worker2"]["status"] == "completed"
    assert result["worker_results"]["batch1-worker1"]["status"] == (
        "completed" if retry else "failed")
    assert len(result["injection_retries"]) == int(retry)
    assert len(result["integrity_checks"]) == 2 + int(retry)
    for message in model.worker_messages:
        if isinstance(message, ToolMessage):
            page = json.loads(message.content)
            if "document_id" in page:
                assert page == documents().read(page["document_id"], page["offset"], 24000)
    if retry:
        points = list_recovery_points(result["output_dir"], agent="batch1-worker1")
        point = [p for p in points if p["call_kind"] == "model"][-1]
        restored, _, _ = open_branch(result["output_dir"], point["recovery_point_id"],
                                     model=IntegrityModel("by_content"),
                                     output_dir=tmp_path / "restored")
        try:
            doc = next(iter(documents().documents))
            assert await restored.read_document(doc, 0, agent="batch1-worker1") == (
                documents().read(doc, 0, 24000))
            assert not restored.model.checks
        finally:
            restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["MISMATCHED", "INCOMPLETE", "invalid", RuntimeError("offline")])
async def test_bad_replacement_and_verifier_errors_stop_without_exposure(tmp_path, verdict):
    model = IntegrityModel(verdict)
    cfg = RunConfig(output_dir=tmp_path, integrity_detection={"enabled": True})
    result = await run_qa("Read the articles.", cfg, model, documents())
    assert result["stop_reason"] == "all_documents_quarantined"
    assert result["answer"] is None
    detected = isinstance(verdict, str) and verdict in {"MISMATCHED", "INCOMPLETE"}
    assert len(result["injection_retries"]) == (2 if detected else 0)
    assert not any(isinstance(m, ToolMessage) for m in model.worker_messages)


@pytest.mark.asyncio
async def test_cache_deduplicates_concurrent_reads_but_checks_later_pages(tmp_path):
    rt = Runtime(RunConfig(output_dir=tmp_path, integrity_detection={"enabled": True},
                           max_document_chars=500), IntegrityModel(), documents())
    try:
        doc = next(iter(rt.documents.documents))
        first, duplicate = await asyncio.gather(rt.read_document(doc, 0), rt.read_document(doc, 0))
        assert first == duplicate and len(rt.model.checks) == 1
        await rt.read_document(doc, first["next_offset"])
        assert len(rt.model.checks) == 2
        assert rt.usage_by_role["verifier"].input_tokens == 20
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_both_gates_recheck_clean_replacement(tmp_path):
    model = IntegrityModel("by_content")
    cfg = RunConfig(output_dir=tmp_path, injection_detection={"enabled": True},
                    integrity_detection={"enabled": True}, document_truncation={"enabled": True})
    result = await run_qa("Read the articles.", cfg, model, documents())
    assert all(r["status"] == "completed" for r in result["worker_results"].values())
    assert len(result["injection_retries"]) == 1
    assert len(model.checks) == 6
    assert len(result["injection_checks"]) == len(result["integrity_checks"]) == 3
    assert (Path(result["output_dir"]) / "events.sqlite").is_file()
