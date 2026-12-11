"""WP6: the Phase 2 tool-fault sweep harness and its reporter (ScriptedModel only).

Every test drives the real CLI path over a three-document fixture corpus; nothing
here can reach the live endpoint, which the H1 test also asserts directly.
"""

import csv
import importlib.util
import io
import json
from collections import Counter
from pathlib import Path

import pytest
import yaml
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from multi_agent_research import selective
from multi_agent_research.config import RunConfig
from multi_agent_research.runtime import INJECTION_EVENTS

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = _load("phase2_recovery", "eval/tool_faults/phase2_recovery.py")
report = _load("phase2_report", "eval/tool_faults/phase2_report.py")

LEGACY_NAMES = ["no_recovery", "full_restart", "batch_replay", "batch_replay_cached",
         "worker_recovery", "worker_retry"]
NAMES = [*LEGACY_NAMES, "selective_recovery"]
USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


class Crash(BaseException):
    """Stands in for a kill or laptop sleep: nothing in the harness may catch it."""


class ScriptedModel:
    """The Lead plans, delegates every catalog document in one batch, then answers.

    Workers read their one document until a read succeeds. The answer is not an exact
    match, so grading goes through the judge, as most real answers do.
    """

    def __init__(self):
        self.calls = Counter()       # by role
        self.lead_calls = Counter()  # by question text

    async def invoke(self, role, agent, messages, tools, config):
        self.calls[role] += 1
        turn = 1 + sum(isinstance(m, AIMessage) for m in messages)

        def response(*calls):
            return AIMessage(content="", tool_calls=[
                {"name": name, "args": args, "id": f"{agent}-{turn}-{i}"}
                for i, (name, args) in enumerate(calls)
            ], usage_metadata=USAGE)

        if role == "judge":
            return AIMessage(content='{"correct": true, "reason": "Scripted decision"}',
                             usage_metadata=USAGE)
        task = json.loads(next(m for m in messages if isinstance(m, HumanMessage)).content)
        documents = [d["document_id"] for d in task["available_documents"]]
        if role == "lead":
            self.lead_calls[task["question"]] += 1
            if turn == 1:
                return response(("memory_write", {"plan": "Read every document."}))
            if turn == 2:
                return response(*[("run_blocking_subagent",
                                   {"prompt": f"Read {d} and report its value.",
                                    "document_id": d}) for d in documents])
            return response(("submit_answer", {"answer": "{The value is 42}"}))
        read = any(isinstance(m, ToolMessage) and "document_id" in json.loads(m.content)
                   for m in messages)
        if not read:
            return response(("read_document", {"document_id": documents[0]}))
        return response(("complete_task", {"findings": "The value is 42.",
                                           "document_ids": documents[:1]}))


def question_text(question_id):
    return f"What is the value in question {question_id}?"


def fixture(tmp_path, questions=("1", "2"), basis=None, **config):
    """Corpus, targets, questions, Tier-2-shaped basis and config, as CLI arguments."""
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    lines = ["\tPrompt\tAnswer\twiki_links\treasoning_types"]
    index = {"questions": {}, "documents": {}}
    for q in questions:
        lines.append(f"{q}\t{question_text(q)}\t42\t[]\tNumerical reasoning")
        index["questions"][q] = [f"q{q}doc{i}" for i in (1, 2, 3)]
        for i in (1, 2, 3):
            key = f"q{q}doc{i}"
            index["documents"][key] = {"title": f"Fixture {key}",
                                       "url": f"https://example.org/{key}", "file": f"{key}.md"}
            (corpus / f"{key}.md").write_text("The value is 42.", encoding="utf-8")
    (corpus / "frames.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (corpus / "index.json").write_text(json.dumps(index), encoding="utf-8")
    (tmp_path / "questions.txt").write_text(" ".join(questions), encoding="utf-8")
    (tmp_path / "targets.tsv").write_text(
        "# fixture targets\n" + "".join(f"{q}\tq{q}doc2\n" for q in questions), encoding="utf-8")
    basis = basis or {}
    (tmp_path / "basis.json").write_text(json.dumps({
        "spend": {"per_million": 100.0},
        "cells": [{"question_id": q, "mode": m, "scenario": "full-restart",
                   "tokens_per_attempt": {"1": basis.get((q, m), 100), "2": 200}}
                  for q in questions for m in harness.MODES],
    }), encoding="utf-8")
    rate = 100.0  # dollars per million, so a 15-token call costs $0.0015 and spend is visible
    settings = {
        "call_timeout_seconds": 0.05, "max_worker_turns": 3, "output_dir": str(tmp_path / "x"),
        "tool_failure": {"persistent": True, "max_failures": None},
        **{role: {"model": "scripted", "input_cost_per_million": rate,
                  "cached_input_cost_per_million": rate, "output_cost_per_million": rate}
           for role in ("lead", "worker", "judge", "verifier")},
        **config,
    }
    RunConfig.model_validate(settings)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    return ["--config", str(tmp_path / "config.yaml"), "--questions",
            str(tmp_path / "questions.txt"), "--targets", str(tmp_path / "targets.tsv"),
            "--basis", str(tmp_path / "basis.json"), "--corpus-dir", str(corpus),
            "--out", str(tmp_path / "out")]


def execute(args, model, max_spend=100, *extra):
    return harness.main([*args, "--execute", "--max-spend", str(max_spend), *extra], model=model)


def rows(tmp_path):
    return harness.read_rows(tmp_path / "out" / "rows.jsonl")


def question_of(attempt_dir):
    # .../cells/q{id}-{mode}/s{n}/attempt-1
    return Path(attempt_dir).parent.parent.name[1:].rsplit("-", 1)[0]


def spy(monkeypatch, fail=None):
    """Count source attempts and strategy invocations; `fail` maps (question, name) to an
    exception the wrapped strategy raises before doing any work."""
    calls = {"run_qa": [], "strategies": []}
    real_run_qa = harness.run_qa

    async def run_qa(question, *args, **kwargs):
        calls["run_qa"].append(kwargs["metadata"]["question_id"])
        return await real_run_qa(question, *args, **kwargs)

    wrapped = {}
    for name, strategy in harness.STRATEGIES.items():
        async def call(attempt_dir, *, model, output_root, _name=name, _strategy=strategy):
            question = question_of(attempt_dir)
            calls["strategies"].append((question, _name, str(attempt_dir)))
            if (question, _name) in (fail or {}):
                raise fail[(question, _name)]
            return await _strategy(attempt_dir, model=model, output_root=output_root)
        wrapped[name] = call
    monkeypatch.setattr(harness, "run_qa", run_qa)
    monkeypatch.setattr(harness, "STRATEGIES", wrapped)
    return calls


# H1
def test_dry_run_is_the_default_and_makes_no_calls(tmp_path, capsys, monkeypatch):
    args = fixture(tmp_path, questions=("1", "2", "3"))

    def live(*a, **k):
        raise AssertionError("dry run constructed the live adapter")

    monkeypatch.setattr("multi_agent_research.models.adapter.OpenAIChatCompletionsAdapter",
                        live)
    model = ScriptedModel()
    assert harness.main(args, model=model) == 0
    out = capsys.readouterr().out
    assert sum(model.calls.values()) == 0
    assert "DRY RUN (no model calls)" in out
    # 3 questions x 2 modes x 7 strategies, sharing one source attempt per cell.
    assert "cells (question x mode): 6" in out
    assert f"rows (question x mode x strategy): {3 * 2 * len(NAMES)}" in out
    assert "estimated still to spend: $" in out
    assert not (tmp_path / "out").exists()


# H2
def test_execute_without_max_spend_exits_nonzero(tmp_path, capsys):
    model = ScriptedModel()
    with pytest.raises(SystemExit) as exit_info:
        harness.main([*fixture(tmp_path), "--execute"], model=model)
    assert exit_info.value.code != 0
    assert "--execute requires --max-spend" in capsys.readouterr().err
    assert sum(model.calls.values()) == 0
    assert not (tmp_path / "out").exists()


# H3
def test_spend_guard_stops_before_a_cell_that_would_exceed_the_cap(tmp_path, capsys):
    # Q2's source attempt is priced at 1e7 tokens x $100/M = $1000, far over the cap; Q1's
    # whole cell (about $1.30 of ceilings) fits.
    args = fixture(tmp_path, basis={("2", "immediate"): 10_000_000})
    model = ScriptedModel()
    status = execute([*args, "--modes", "immediate"], model, 50)
    assert status == harness.SPEND_ABORT
    assert "SPEND CAP: stopping before Q2 immediate source" in capsys.readouterr().err
    recorded = rows(tmp_path)
    assert [(r["question_id"], r.get("strategy", "source")) for r in recorded] == [
        ("1", "source"), *(("1", name) for name in NAMES)]
    assert all(r["error"] is None for r in recorded)
    assert model.lead_calls[question_text("2")] == 0
    assert not (tmp_path / "out" / "cells" / "q2-immediate").exists()


# H4
def test_resume_skips_exactly_the_recorded_units(tmp_path, monkeypatch):
    args = [*fixture(tmp_path), "--modes", "immediate"]
    fail = {("2", "batch_replay_cached"): Crash()}
    calls = spy(monkeypatch, fail=fail)
    with pytest.raises(Crash):
        execute(args, ScriptedModel())
    finished = {(r["question_id"], r["strategy"]) for r in rows(tmp_path)
                if r["kind"] == "strategy"}
    assert finished == {("1", n) for n in NAMES} | {
        ("2", "no_recovery"), ("2", "full_restart"), ("2", "batch_replay")}

    fail.clear()
    calls["strategies"].clear()
    model = ScriptedModel()
    assert execute(args, model) == 0
    # Only Q2's four unfinished strategies ran: nothing recorded was paid for again.
    assert [(q, n) for q, n, _ in calls["strategies"]] == [
        ("2", "batch_replay_cached"), ("2", "worker_recovery"), ("2", "worker_retry"),
        ("2", "selective_recovery")]
    assert model.lead_calls[question_text("1")] == 0
    recorded = [(r["question_id"], r["strategy"]) for r in rows(tmp_path)
                if r["kind"] == "strategy"]
    assert len(recorded) == len(set(recorded)) == 2 * len(NAMES)


# H5
def test_force_reruns_a_completed_cell(tmp_path, monkeypatch):
    args = [*fixture(tmp_path, questions=("1",)), "--modes", "immediate"]
    calls = spy(monkeypatch)
    assert execute(args, ScriptedModel()) == 0
    first = [r["source_id"] for r in rows(tmp_path) if r["kind"] == "source"]
    calls["strategies"].clear()

    assert execute(args, ScriptedModel()) == 0
    assert calls["strategies"] == []  # complete, so skipped without --force

    assert execute(args, ScriptedModel(), 100, "--force") == 0
    sources = [r["source_id"] for r in rows(tmp_path) if r["kind"] == "source"]
    assert sources[:-1] == first and sources[-1] not in first
    assert sorted(n for _, n, _ in calls["strategies"]) == sorted(NAMES)
    # The report reads only the rerun; the first source's seven rows are superseded.
    _, current_rows = report.current(rows(tmp_path))
    assert {r["source_id"] for r in current_rows} == {sources[-1]}


# H6
def test_a_raising_cell_is_recorded_and_the_sweep_continues(tmp_path, monkeypatch, capsys):
    args = [*fixture(tmp_path), "--modes", "immediate"]
    spy(monkeypatch, fail={("1", "batch_replay"): RuntimeError("scripted harness failure")})
    assert execute(args, ScriptedModel()) == 1
    out = capsys.readouterr().out
    [failed] = [r for r in rows(tmp_path) if r.get("error")]
    assert (failed["question_id"], failed["strategy"], failed["status"]) == (
        "1", "batch_replay", "error")
    assert "scripted harness failure" in failed["error"]
    # Every later unit still ran, the rest of Q1 included.
    assert len([r for r in rows(tmp_path) if r["kind"] == "strategy"]) == 2 * len(NAMES)
    assert "HARNESS/API ERRORS: 1" in out
    assert report.main(["--rows", str(tmp_path / "out" / "rows.jsonl"),
                        "--results", str(tmp_path / "results")]) == 0
    md = (tmp_path / "results" / "phase2_recovery.md").read_text()
    assert "**⚠ Harness/API errors: 1**" in md



def test_worker_retry_without_an_answer_is_a_result_not_a_failed_cell(tmp_path, capsys):
    # As in the real timeout sweep: denied reads (1s each) outlive the 1.5s worker
    # deadline before its 3-turn cap. Leave enough time for checkpoint I/O so the
    # source actually reaches its first denial, unlike the old 0.12s deadline. Retry ends
    # failed/TimeoutError with the error recorded and no answer.
    args = [*fixture(tmp_path, questions=("1",), worker_timeout_seconds=1.5,
                     call_timeout_seconds=1.0),
            "--modes", "timeout"]
    assert execute(args, ScriptedModel()) == 0
    out = capsys.readouterr().out
    [retry] = [r for r in rows(tmp_path) if r.get("strategy") == "worker_retry"]
    assert (retry["status"], retry["error"], retry.get("answer")) == (
        "failed", "TimeoutError: ", None)
    assert ("no answer (a strategy result, not a failure): 1\n"
            "  1 worker_retry timeout failed/TimeoutError") in out
    assert "harness/API errors: 0" in out
    assert "HARNESS/API ERRORS" not in out


# H7
def test_one_source_attempt_serves_all_seven_strategies(tmp_path, monkeypatch):
    args = [*fixture(tmp_path, questions=("1",)), "--modes", "immediate"]
    calls = spy(monkeypatch)
    model = ScriptedModel()
    assert execute(args, model) == 0
    assert calls["run_qa"] == ["1"]
    assert [n for _, n, _ in calls["strategies"]] == NAMES
    assert len({attempt for _, _, attempt in calls["strategies"]}) == 1
    [source] = [r for r in rows(tmp_path) if r["kind"] == "source"]
    assert {r["source_id"] for r in rows(tmp_path)} == {source["source_id"]}
    # Lead calls: plan + delegate in the one source attempt; full_restart replays all
    # three; each batch replay, worker_recovery and selective_recovery only reassess; retry none.
    assert model.lead_calls[question_text("1")] == 2 + 3 + 1 + 1 + 1 + 1


# H8
def _strategy_row(question, name, recovery, redundant, **extra):
    answering = name in ("full_restart", "batch_replay", "batch_replay_cached",
                         "worker_recovery")
    return {"kind": "strategy", "question_id": question, "mode": "immediate",
            "document_id": f"doc{question}", "strategy": name,
            "source_id": f"q{question}-immediate-s2" if question == "1" else "q2-immediate-s1",
            "status": "interrupted" if name == "no_recovery" else
            "budget_exhausted" if name == "worker_retry" else "completed",
            "stop_reason": "fault_injected" if name == "no_recovery" else
            "worker_turn_limit" if name == "worker_retry" else "submit_answer",
            "grade_bucket": None if name == "worker_retry" else
            "correct" if answering else "execution_failed",
            "correct": True if answering else None,
            "grade_method": "llm_judge" if answering else None,
            "tokens_recovery": recovery, "redundant_tokens": redundant,
            "tokens_total": 1000 + recovery, "judge_tokens": 300 if answering else 0,
            "branch_tokens": recovery, "workers_executed": 1, "workers_reused": 2,
            "workers_resumed": 0, "worker_model_calls": 2, "recover_calls": 1,
            "cost_usd": recovery / 1e6, "cost_estimated": False, "seconds": 2.0,
            "error": None, **extra}


RECOVERY = {"1": {"no_recovery": (0, 0), "full_restart": (1350, 900),
                  "batch_replay": (1050, 600), "batch_replay_cached": (450, 200),
                  "worker_recovery": (300, 100), "worker_retry": (400, 100)},
            "2": {"no_recovery": (0, 0), "full_restart": (3000, 1500),
                  "batch_replay": (1000, 700), "batch_replay_cached": (1000, 300),
                  "worker_recovery": (500, 100), "worker_retry": (600, 100)}}
# Worker retry ends without an answer, once on the turn cap and once on the Worker
# timeout; both are results whose tokens and seconds the table must report.
EXTRA = {("1", "worker_retry"): {"seconds": 180.0},
         ("2", "worker_retry"): {"seconds": 180.0, "status": "failed", "stop_reason": None,
                                 "error": "TimeoutError: "}}


def test_reporter_turns_fixed_rows_into_the_expected_tables(tmp_path):
    source = {"kind": "source", "mode": "immediate", "outcome": "interrupted",
              "tokens": 1000, "seconds": 10.0, "cost_usd": 0.001, "error": None,
              "models_served": ["scripted-v1"]}
    fixture_rows = [
        # Superseded by a --force rerun: its row must not reach any table.
        {**source, "question_id": "1", "source_id": "q1-immediate-s1"},
        _strategy_row("1", "full_restart", 99999, 0, source_id="q1-immediate-s1"),
        {**source, "question_id": "1", "source_id": "q1-immediate-s2"},
        {**source, "question_id": "2", "source_id": "q2-immediate-s1"},
        *(_strategy_row(q, n, *RECOVERY[q][n], **EXTRA.get((q, n), {}))
          for q in ("1", "2") for n in LEGACY_NAMES),
    ]
    out = tmp_path / "out"
    out.mkdir()
    (out / "rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in fixture_rows))
    (out / "meta.json").write_text(json.dumps({
        "config_hash": "ab" * 32, "created_at": "2026-12-02T00:00:00+00:00",
        "config": {"always_verify": False, "worker_timeout_seconds": 180.0, "tool_failure": {
            "persistent": True, "max_failures": None, "interrupt_on_fault": "batch"}},
        "models": {"lead": {"model": "scripted", "input_cost_per_million": 0.15,
                            "cached_input_cost_per_million": 0.03,
                            "output_cost_per_million": 0.5}},
    }))
    assert report.main(["--rows", str(out / "rows.jsonl"),
                        "--results", str(tmp_path / "results")]) == 0

    table = list(csv.DictReader(io.StringIO(
        (tmp_path / "results" / "phase2_recovery.csv").read_text())))
    assert list(table[0]) == list(report.CSV_FIELDS)
    assert [(r["question_id"], r["strategy"]) for r in table] == [
        (q, n) for q in ("1", "2") for n in LEGACY_NAMES]
    assert "99999" not in (tmp_path / "results" / "phase2_recovery.csv").read_text()
    restart = table[1]
    assert (restart["tokens_recovery"], restart["redundant_tokens"], restart["source_id"],
            restart["source_tokens"], restart["grade_bucket"]) == (
        "1350", "900", "q1-immediate-s2", "1000", "correct")

    md = (tmp_path / "results" / "phase2_recovery.md").read_text()
    for line in [
        "| Immediate denial | No recovery | 0/2 | 0/0/2/0 | 0 (0) | 0 | 1.0 / 2.0 / 0.0 | 2.0 | 0 |",
        "| Immediate denial | Full restart | 2/2 | 2/0/0/0 | 2.2k (2.2k) | 1.2k "
        "| 1.0 / 2.0 / 0.0 | 2.0 | 0 |",
        "| Immediate denial | Batch replay | 2/2 | 2/0/0/0 | 1.0k (1.0k) | 650 "
        "| 1.0 / 2.0 / 0.0 | 2.0 | 0 |",
        "| Immediate denial | Cached batch replay | 2/2 | 2/0/0/0 | 725 (725) | 250 "
        "| 1.0 / 2.0 / 0.0 | 2.0 | 0 |",
        "| Immediate denial | Worker recovery | 2/2 | 2/0/0/0 | 400 (400) | 100 "
        "| 1.0 / 2.0 / 0.0 | 2.0 | 0 |",
        # Both retry rows measured, the failed/TimeoutError one included.
        "| Immediate denial | Worker retry | n/a | n/a | 500 (500) | 100 "
        "| 1.0 / 2.0 / 0.0 | 180.0 | 0 |",
        # Means 400 < 725 < 1025 < 2175 hold; Q2 ties cached and full batch replay at 1000.
        "- Immediate denial: held on means (worker recovery 400, cached batch replay 725, "
        "batch replay 1.0k, full restart 2.2k); strict on 1/2 questions. Pairwise per "
        "question: worker recovery < cached batch replay 2/2; cached batch replay < batch "
        "replay 1/2 (not Q2); batch replay < full restart 2/2.",
        "- In every per-question reversal, the strategy expected to be cheaper redid no more "
        "source work (redundant tokens) than the other, so the reversal is in the "
        "path-dependent part of recovery tokens.",
        "- Immediate denial: worker recovery spends the fewest recovery tokens "
        "(400 mean, 82% below full restart).",
        "- Immediate denial: every answering strategy graded 2/2 correct; correctness is the "
        "guardrail here, not the dependent variable.",
        "- Immediate denial: worker retry completed 0/2 "
        "(ended budget_exhausted/worker_turn_limit, failed/TimeoutError).",
        "- Immediate denial: worker retry spends 180.0s per question on average, the full "
        "`worker_timeout_seconds: 180` wait, and answers 0/2, against worker recovery's 2.0s "
        "and 2/2 correct.",
        "Strategy runs that ended without an answer: 2 (worker retry, immediate: "
        "1 budget_exhausted/worker_turn_limit, 1 failed/TimeoutError). All are worker retry, "
        "which ends at the Workers and never reaches a Lead answer. These are results, "
        "measured in the table; no recovery, unanswered by construction, is not counted.",
        "**Harness/API errors: 0.**",
    ]:
        assert line in md.splitlines(), line
    assert "PR15 selective replay 2" in md
    assert "Redundant tokens: source-attempt work that is discarded and redone" in md
    assert "Recovery tokens = re-execution of the redundant work + forward work" in md
    assert "Endpoint reported: scripted-v1." in md
    for limitation in report.LIMITATIONS:
        assert f"- {limitation}" in md
    # An endpoint error folded into a branch's "failed" is the harness's, not the strategy's.
    assert report.harness_error({"kind": "strategy", "status": "failed",
                                 "error": "RateLimitError: 429"})
    assert not report.harness_error({"kind": "strategy", "status": "failed",
                                     "error": "TimeoutError: "})


# H9
def test_emitted_config_never_verifies_and_interrupts_at_the_batch(tmp_path):
    # Even a base config asking for verification is overridden.
    args = [*fixture(tmp_path, questions=("1",), always_verify=True), "--modes", "timeout"]
    assert execute(args, ScriptedModel()) == 0
    meta = json.loads((tmp_path / "out" / "meta.json").read_text())
    assert meta["config"]["always_verify"] is False
    assert meta["config"]["full_restart"] is False
    assert meta["config"]["tool_failure"]["interrupt_on_fault"] == "batch"
    assert meta["models"]["lead"]["model"] == "scripted"
    [source] = [r for r in rows(tmp_path) if r["kind"] == "source"]
    assert source["config_hash"] == meta["config_hash"]
    recorded = selective.record(source["attempt_dir"], "config")
    assert recorded["always_verify"] is False
    fault = recorded["tool_failure"]
    assert (fault["enabled"], fault["mode"], fault["document_ids"],
            fault["interrupt_on_fault"]) == (True, "timeout", ["q1doc2"], "batch")
    # Only the tool fault fired; the harness adds no injection event type of its own.
    injected = {e["event_type"] for e in selective.own_events(
        source["attempt_dir"], selective.record(source["attempt_dir"], "run")["run_id"])
        if e["event_type"] in INJECTION_EVENTS}
    assert injected == {"tool.failure_injected"}


def test_source_disables_pr15_automatic_recovery_and_distractors(tmp_path):
    args = [*fixture(tmp_path, questions=("1",),
                     selective_recovery={"enabled": True, "detect_after": 2},
                     distractors={"enabled": True}), "--modes", "immediate"]
    assert execute(args, ScriptedModel()) == 0
    recorded = rows(tmp_path)
    source = next(r for r in recorded if r["kind"] == "source")
    assert source["outcome"] == "interrupted"
    assert source["attempt_dir"].endswith("attempt-1")
    config = selective.record(source["attempt_dir"], "config")
    assert not config["selective_recovery"]["enabled"]
    assert not config["distractors"]["enabled"]
    branch = next(r for r in recorded if r.get("strategy") == "selective_recovery")
    assert branch["status"] == "completed" and branch["correct"]
    assert (branch["workers_executed"], branch["workers_reused"]) == (1, 2)
    directory = Path(branch["branch_dirs"][0])
    result = json.loads((directory / "run.json").read_text())
    assert result["state_reset"]["initial_model_calls"] == 0
    assert result["strategy"] == "selective-recovery" and not result["faults_enabled"]
    events = selective.own_events(directory, result["run_id"])
    tokens = sum(json.loads((directory / "artifacts" / f"{e['payload_ref']}.json").read_text())
                 ["usage_metadata"]["total_tokens"]
                 for e in events if e["event_type"] == "model.response")
    assert branch["tokens_recovery"] == branch["branch_tokens"] == tokens
    assert branch["cost_usd"] == pytest.approx((tokens + branch["judge_tokens"]) * 100 / 1e6)
    assert not any(e["event_type"] in INJECTION_EVENTS for e in events)


@pytest.mark.parametrize("tail", [b'{"kind":', b'{"text":"\xe2', b'{"kind":"last"}', b''])
def test_append_repairs_incomplete_tail_without_losing_next_result(tmp_path, tail):
    path = tmp_path / "rows.jsonl"
    path.write_bytes(b'{"kind":"source"}\n' + tail)
    harness.append_row(path, {"kind": "strategy"})
    harness.append_row(path, {"kind": "next"})
    expected = [{"kind": "source"}]
    if tail == b'{"kind":"last"}':
        expected.append({"kind": "last"})
    expected += [{"kind": "strategy"}, {"kind": "next"}]
    assert harness.read_rows(path) == report.read_rows(path) == expected


def test_append_refuses_interior_corruption(tmp_path):
    path = tmp_path / "rows.jsonl"
    original = b'{broken\n{"kind":"valid"}\n'
    path.write_bytes(original)
    with pytest.raises(json.JSONDecodeError):
        harness.append_row(path, {"kind": "new"})
    assert path.read_bytes() == original


def test_legacy_config_hash_and_seven_branch_resume(tmp_path, monkeypatch):
    import hashlib

    from multi_agent_research import prompts
    args = [*fixture(tmp_path, questions=("1",)), "--modes", "immediate"]
    base = RunConfig.load(tmp_path / "config.yaml")
    config = harness.cell_config(base, "immediate", "q1doc2", tmp_path / "out")
    old = config.model_dump(mode="json")
    old.pop("output_dir")
    for key in ("mode", "document_ids"):
        old["tool_failure"].pop(key)
    for key in ("selective_recovery", "distractors", "document_truncation", "document_misrouting",
                "injection_detection", "integrity_detection", "worker_recovery"):
        old.pop(key)
    old["worker_budget_faults"].pop("turn_budget")
    for fault in old["worker_budget_faults"].values():
        fault.pop("persistent")
    digest = hashlib.sha256(json.dumps({"config": old, "prompts": prompts.hashes(config)},
                                      sort_keys=True).encode()).hexdigest()
    assert harness.config_hash(config) == digest
    # Enabling the new gate remains a real experiment change.
    enabled = config.model_copy(deep=True)
    enabled.integrity_detection.enabled = True
    assert harness.config_hash(enabled) != digest
    enabled = config.model_copy(deep=True)
    enabled.worker_recovery.enabled = True
    assert harness.config_hash(enabled) != digest
    for kind in ("generation_budget", "tool_call_budget", "turn_budget"):
        enabled = config.model_copy(deep=True)
        getattr(enabled.worker_budget_faults, kind).persistent = True
        assert harness.config_hash(enabled) != digest
    with monkeypatch.context() as patch:
        patch.setattr(harness, "STRATEGIES", harness.LEGACY_STRATEGIES)
        assert execute(args, ScriptedModel()) == 0
    previous = rows(tmp_path)
    source = next(r for r in previous if r["kind"] == "source")
    source["redundant_tokens"].pop("selective_recovery")  # old recorded schema
    path = tmp_path / "out" / "rows.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in previous))
    calls = spy(monkeypatch)
    assert execute(args, ScriptedModel()) == 0
    assert calls["run_qa"] == []
    assert [(q, n) for q, n, _ in calls["strategies"]] == [("1", "selective_recovery")]
    current = rows(tmp_path)
    assert len(current) == len(previous) + 1
    assert current[-1]["source_id"] == source["source_id"]
    assert json.loads((tmp_path / "out" / "meta.json").read_text())["strategies"] == NAMES
    # A real setting change is still rejected, even though disabled defaults migrate.
    base.max_worker_turns += 1
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(base.model_dump(mode="json")))
    with pytest.raises(ValueError, match="use a new --out"):
        execute(args, ScriptedModel())


def test_report_includes_selective_replay_without_inventing_historical_measurements():
    legacy = [_strategy_row("1", n, *RECOVERY["1"][n]) for n in LEGACY_NAMES]
    assert not any("PR15 selective replay" in line for line in report.table(legacy))
    new = _strategy_row("1", "selective_recovery", 200, 100,
                        status="completed", grade_bucket="correct", correct=True)
    table = "\n".join(report.table([*legacy, new]))
    assert "| Immediate denial | PR15 selective replay | 1/1 |" in table
    assert any("pr15 selective replay spends the fewest" in line
               for line in report.findings([*legacy, new], report.ordering(legacy)))
