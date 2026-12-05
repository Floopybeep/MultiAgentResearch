"""New document faults and optional distractor catalogs use existing local artifacts."""

import json

import pytest

from multi_agent_research.config import DistractorConfig, RunConfig
from multi_agent_research.runtime import Runtime
from multi_agent_research.tools.distractors import DistractorIndex
from multi_agent_research.tools.documents import LocalDocument, OracleDocuments


def docs():
    return OracleDocuments([LocalDocument(document_id="doc1", title="Original",
                                          url="https://example.org/1", text="first\n\nsecond\n\nlast")])


@pytest.mark.asyncio
async def test_new_document_fault_state_and_disabled_replay(tmp_path):
    cfg = RunConfig(output_dir=tmp_path, document_truncation={"enabled": True})
    runtime = Runtime(cfg, None, docs(), root=tmp_path / "source")
    restored = None
    try:
        with pytest.raises(ValueError):
            await runtime.read_document("outside", 0)
        assert runtime.faults.snapshot_state()["document_truncation"] == {}
        first = await runtime.read_document("doc1", 0)
        assert first["total_characters"] < len(docs().documents["doc1"].text)
        assert first["next_offset"] is None
        snapshot = runtime.recovery_snapshot()
        assert (await runtime.read_document("doc1", 0))["text"] == docs().documents["doc1"].text
        restored = Runtime(cfg, None, docs(), root=tmp_path / "restored")
        restored.restore_recovery_snapshot(snapshot)
        assert (await restored.read_document("doc1", 0))["text"] == docs().documents["doc1"].text
        restored.faults_enabled = False
        snapshot = restored.recovery_snapshot()
        restored.faults_enabled = True
        restored.restore_recovery_snapshot(snapshot)
        assert not restored.faults_enabled
    finally:
        runtime.close()
        if restored:
            restored.close()


@pytest.mark.asyncio
async def test_misrouting_keeps_requested_id_and_is_capped(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "replacement.md").write_text("wrong article with ample text")
    (corpus / "index.json").write_text(json.dumps({"documents": {
        "other": {"url": "https://example.org/other", "file": "replacement.md"}}}))
    cfg = RunConfig(output_dir=tmp_path, document_misrouting={
        "enabled": True, "corpus_dir": corpus, "overrides": {"doc1": "other"}})
    runtime = Runtime(cfg, None, docs(), root=tmp_path / "run")
    try:
        page = await runtime.read_document("doc1", 0)
        assert page["document_id"] == "doc1" and page["text"].startswith("wrong article")
        assert runtime.injected_faults[-1]["payload"]["served_document_id"] == "other"
        assert (await runtime.read_document("doc1", 0))["text"] == docs().documents["doc1"].text
    finally:
        runtime.close()


def test_distractors_are_deterministic_and_keep_canonical_ids(tmp_path):
    index = {}
    for i, text in enumerate(("alpha science science", "alpha science research",
                              "beta history history", "beta history research"), 1):
        key = f"doc_{i:04d}"
        index[key] = {"file": f"{key}.md", "title": key, "url": f"https://example.org/{i}"}
        (tmp_path / f"{key}.md").write_text(text)
    search = DistractorIndex(tmp_path, index)
    cfg = DistractorConfig(enabled=True, min_per_oracle=1, max_per_oracle=1, top_m=1)
    assert search.nearest("doc_0001", 1, {"doc_0001"}) == ["doc_0002"]
    first, metadata = search.documents(["doc_0001"], "q", cfg)
    second, again = search.documents(["doc_0001"], "q", cfg)
    assert metadata == again and first.catalog() == second.catalog()
    assert set(first.documents) == {"doc_0001", "doc_0002"}
    assert metadata == {"oracle_doc_ids": ["doc_0001"], "distractor_doc_ids": ["doc_0002"]}
