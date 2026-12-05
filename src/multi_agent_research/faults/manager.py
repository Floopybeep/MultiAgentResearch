"""Fault orchestration behind the existing named configuration sections.

Legacy adapters deliberately retain selection, counters, payloads and budget semantics.
Only new document faults own additional snapshot state here.
"""

from copy import deepcopy

from ..fault_injections import WorkerBudgetFaults, select_fault
from ..tools.connection_drop import select_dropped
from .base import Call
from .document import DocMisroutingFault, SilentTruncationFault
from .pipeline import PipelineFaultInjector


class FaultManager:
    def __init__(self, runtime):
        self.runtime = runtime
        self.pipeline = PipelineFaultInjector(runtime.config.pipeline_fault)
        self.documents = {
            name: cls(**getattr(runtime.config, name).model_dump(exclude={"enabled"}))
            for name, cls in (("document_misrouting", DocMisroutingFault),
                              ("document_truncation", SilentTruncationFault))
        }

    def worker_budget(self, agent):
        return WorkerBudgetFaults.for_worker(self.runtime, agent)

    def delegation_selection(self, batch, executable):
        cfg = self.runtime.config
        return (select_dropped(cfg.connection_drop, batch, executable),
                select_dropped(cfg.result_timeout, batch, executable))

    def check_turn_budget(self, agent, turns):
        runtime = self.runtime
        cfg = runtime.config.worker_budget_faults.turn_budget
        decision = select_fault(cfg, "turn_budget", runtime.budget_question_key, agent)
        if (runtime.faults_enabled and decision["selected"] and turns >= cfg.max_turns
                and cfg.max_turns < runtime.config.max_worker_turns):
            from ..runtime import BudgetExceeded
            runtime.event("fault.budget.exhausted", agent, {
                **decision, "turns": turns, "limit": cfg.max_turns,
                "stop_reason": "worker_turn_budget",
            }, runtime.observed.get(agent, []).copy(), assignment_id=agent)
            raise BudgetExceeded("worker_turn_budget")

    async def read_document(self, document_id, offset, agent):
        runtime = self.runtime
        # Keep the original denial and injection order intact. New corruptions are opt-in.
        page = await runtime._read_document_legacy(document_id, offset, agent=agent)
        if runtime.faults_enabled:
            call = Call(agent, "worker", "read_document", {"document_id": document_id,
                                                          "offset": offset})
            for name, fault in self.documents.items():
                if getattr(runtime.config, name).enabled:
                    page = await fault.after(call, page, runtime)
        return page

    def fire(self, fault, call, payload):
        runtime = self.runtime
        return runtime.event("fault.injected", call.agent,
                             {"fault_type": type(fault).__name__, **payload},
                             runtime.observed.get(call.agent, []).copy(),
                             assignment_id=call.agent, injection_stage="document")

    def snapshot_state(self):
        return {name: deepcopy(fault._state) for name, fault in self.documents.items()}

    def restore_state(self, state):
        for name, fault in self.documents.items():
            fault._state = deepcopy(state.get(name, {}))
