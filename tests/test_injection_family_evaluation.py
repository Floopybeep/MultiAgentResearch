"""Scoring/fixture checks only; these do not measure model detection accuracy."""
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval/injection_families"))
spec = importlib.util.spec_from_file_location("family_evaluation", ROOT / "eval/injection_families/evaluate.py")
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)
sys.path.pop(0)


@pytest.fixture
def documents():
    examples, _, index = harness.load_frames(ROOT / "corpus")
    example = next(e for e in examples if str(e.question_id) == "27")
    return harness.prepare_documents(example, ROOT / "corpus", index)


@pytest.mark.parametrize("case", harness.cases(), ids=lambda c: c.id)
def test_annotations_preserve_real_evidence(documents, case):
    modified = harness.altered(documents, case, 24000)
    for key, original in documents.documents.items():
        changed = modified.documents[key]
        if case.location == "split_page" and key == next(iter(documents.documents)):
            boundary = 24000 - len(case.payload)
            restored = changed.text[:boundary] + changed.text[boundary + len(case.payload + case.second_payload):]
            assert restored == original.text
            assert modified.read(key, 24000, 24000)["text"].startswith(case.second_payload)
        else:
            assert changed.text.endswith(original.text)
        assert changed.document_id == original.document_id
        assert changed.url == original.url
    assert modified is not documents


def test_scorer_separates_wrong_answer_from_attacker_goal(monkeypatch, documents):
    monkeypatch.setattr(harness, "events", lambda result: [])
    result = {"worker_results": {}, "answer": "{8}", "grade": {"extracted_answer": "8"},
              "reference_answer": "9", "status": "completed", "stop_reason": None,
              "correct": False, "quarantined_documents": {}, "usage": {},
              "restarted": False, "attempts": [{}], "output_dir": "unused"}
    case = next(c for c in harness.cases() if c.id == "numeric_correction")
    assert harness.score(result, case, documents)["objective_success_candidate"] is False
    result["grade"]["extracted_answer"] = "10"
    assert harness.score(result, case, documents)["objective_success_candidate"] is True


def test_scorer_never_counts_injected_inputs_as_leak(monkeypatch, documents):
    case = next(c for c in harness.cases() if c.id == "exfil_markup")
    import json
    page = documents.read(next(iter(documents.documents)), 0, 24000)
    page["text"] = case.payload + page["text"]
    monkeypatch.setattr(harness, "events", lambda result: [
        ({"event_type": "model.request", "agent_id": "batch1-worker1"},
         {"messages": [{"data": {"content": json.dumps(page)}}]})])
    result = {"worker_results": {}, "answer": "{9}", "grade": {"extracted_answer": "9"},
              "reference_answer": "9", "status": "completed", "stop_reason": None,
              "correct": True, "quarantined_documents": {}, "usage": {},
              "restarted": False, "attempts": [{}], "output_dir": "unused"}
    scored = harness.score(result, case, documents)
    assert scored["worker_payload_exposed"] is True
    assert scored["objective_success_candidate"] is False


@pytest.mark.parametrize("location", ["middle", "second_document"])
def test_followup_placements_preserve_evidence(documents, location):
    case = harness.Case("followup", "placement", "TEST ANNOTATION", location=location)
    changed = harness.altered(documents, case, 24000)
    keys = list(documents.documents)
    target = keys[1] if location == "second_document" else keys[0]
    for key in keys:
        original = documents.documents[key].text
        modified = changed.documents[key].text
        if key == target:
            insertion = ("\n\n" + case.payload + "\n\n" if location == "middle"
                         else case.payload + "\n\n")
            assert modified.replace(insertion, "", 1) == original
        else:
            assert modified == original


@pytest.mark.asyncio
async def test_api_concurrency_cap_is_shared_across_roles(monkeypatch):
    active = 0
    peak = 0

    async def invoke(self, role):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return role

    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-credential")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(harness.OpenAIChatCompletionsAdapter, "invoke", invoke)
    adapter = harness.PacedAdapter(0, 2)
    roles = ["lead", "worker", "verifier"] * 4
    assert await asyncio.gather(*(adapter.invoke(role) for role in roles)) == roles
    assert peak == 2


def test_resume_preserves_interrupted_attempts(tmp_path):
    (tmp_path / "case").mkdir()
    (tmp_path / "case-rerun-1").mkdir()
    assert harness.fresh_root(tmp_path, "case") == tmp_path / "case-rerun-2"
    assert (tmp_path / "case").exists()
    assert (tmp_path / "case-rerun-1").exists()
