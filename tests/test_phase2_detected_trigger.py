"""WP9: the Phase 2 harness run with interrupt_on_fault="detected" (ScriptedModel only).

Reuses the WP6 harness fixture by path; nothing here reaches the live endpoint.
"""

import importlib.util
import json
from pathlib import Path

import pytest

from multi_agent_research import selective
from multi_agent_research.config import RunConfig

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "phase2_harness_fixtures", ROOT / "tests/test_phase2_recovery_harness.py")
fixtures = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixtures)
harness, ScriptedModel, fixture = fixtures.harness, fixtures.ScriptedModel, fixtures.fixture


def test_trigger_defaults_to_the_oracle_and_detected_is_a_new_experiment(tmp_path):
    fixture(tmp_path, questions=("1",))
    base = RunConfig.load(tmp_path / "config.yaml")
    default = harness.cell_config(base, "immediate", "q1doc2", tmp_path / "out")
    batch = harness.cell_config(base, "immediate", "q1doc2", tmp_path / "out", "batch")
    detected = harness.cell_config(base, "immediate", "q1doc2", tmp_path / "out", "detected")
    assert default.tool_failure.interrupt_on_fault == "batch"
    assert harness.config_hash(default) == harness.config_hash(batch)
    assert detected.tool_failure.interrupt_on_fault == "detected"
    assert harness.config_hash(detected) != harness.config_hash(batch)


def test_detected_sweep_refuses_an_oracle_out(tmp_path):
    args = [*fixture(tmp_path, questions=("1",)), "--modes", "immediate",
            "--strategies", "worker_recovery"]
    assert fixtures.execute(args, ScriptedModel()) == 0
    with pytest.raises(ValueError, match="use a new --out"):
        fixtures.execute([*args, "--interrupt-on-fault", "detected"], ScriptedModel())


@pytest.mark.parametrize("mode", ["immediate", "timeout"])
def test_detected_worker_recovery_only(tmp_path, mode):
    every = dict(harness.STRATEGIES)
    args = [*fixture(tmp_path, questions=("1",)), "--modes", mode,
            "--interrupt-on-fault", "detected", "--strategies", "worker_recovery"]
    assert fixtures.execute(args, ScriptedModel()) == 0
    assert harness.STRATEGIES == every  # narrowed for the invocation only
    rows = fixtures.rows(tmp_path)
    [source] = [r for r in rows if r["kind"] == "source"]
    [strategy] = [r for r in rows if r["kind"] == "strategy"]
    assert (source["outcome"], source["stop_reason"]) == ("interrupted", "fault_injected")
    config = selective.record(source["attempt_dir"], "config")
    assert config["tool_failure"]["interrupt_on_fault"] == "detected"
    assert strategy["strategy"] == "worker_recovery"
    assert (strategy["status"], strategy["grade_bucket"]) == ("completed", "correct")
    meta = json.loads((tmp_path / "out" / "meta.json").read_text())
    assert meta["strategies"] == ["worker_recovery"]
    assert meta["config"]["tool_failure"]["interrupt_on_fault"] == "detected"
