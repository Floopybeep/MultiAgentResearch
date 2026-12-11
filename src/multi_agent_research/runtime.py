"""Per-run resources and observable model, tool and document boundaries."""

import asyncio
import logging
import sqlite3
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import messages_to_dict

from . import prompts
from .faults.manager import FaultManager
from .observability.events import EventLogger
from .observability.usage import Usage
from .storage.artifacts import ArtifactStore
from .storage.database import Database
from .tools import tool_failures
from .tools.memory import PlanMemory
from .tools.prompt_injection import inject_document_prompt
from .viewer_export import ViewerExport

logger = logging.getLogger(__name__)

# Explicit events emitted by the implemented fault hooks.
INJECTION_EVENTS = frozenset({
    "document.injected", "connection.dropped", "result.timed_out", "tool.failure_injected",
    "fault.injected", "fault.budget.exhausted",
})


class BudgetExceeded(RuntimeError):
    pass


class ModelCallTimeout(RuntimeError):
    """A single model request timed out, not the overall run."""


class Runtime:
    def __init__(self, config, model, documents, root: Path | None = None,
                 viewer_root: Path | None = None, *, budget_question_key: str = "",
                 restore: bool = False, clean_documents=None):
        self.config, self.model, self.documents = config, model, documents
        self.clean_documents = clean_documents if clean_documents is not None else documents
        if not self.clean_documents.documents.keys() <= documents.documents.keys():
            raise ValueError("Clean replacement documents must belong to the question's catalog")
        self.budget_question_key = budget_question_key
        self.document_injection_count = 0
        # Freeze targets in catalog order; slicing caps N at the catalog size.
        self.document_injection_ids = frozenset(
            list(documents.documents)[:config.document_injection.num_docs]
        )
        self.tool_failure_state = tool_failures.ToolFailureState()
        self.question_key = tool_failures.question_key(documents.documents)
        self.attempt_number = 1
        self.faults_enabled: bool = True
        self.injected_faults: list[dict[str, Any]] = []
        self.model_inputs: dict[str, list[dict[str, Any]]] = {}
        self.verifications: list[dict[str, Any]] = []
        self.injection_checks: dict[str, dict] = {}
        self.integrity_checks: dict[str, dict] = {}
        self.injection_retries: dict[str, dict] = {}
        self.worker_recoveries: dict[str, list[dict]] = {}
        self.quarantined_documents: dict[str, str] = {}
        self.injection_locks: dict[str, asyncio.Lock] = {}
        self.run_id = uuid4().hex
        now = datetime.now(timezone.utc)
        self.prompt_context = prompts.context(config, now.date().isoformat())
        timestamp = now.strftime("%y%m%d_%H%M%S")
        self.root = root or config.output_dir / f"{timestamp}_{self.run_id}"
        self.root.mkdir(parents=True, exist_ok=restore)
        self.artifacts = ArtifactStore(self.root / "artifacts")
        self.db = Database(self.root / "events.sqlite")
        self.log = EventLogger(self.db, self.artifacts, self.run_id)
        self.memory = PlanMemory(self.db, self.artifacts)
        self.usage = Usage()
        self.usage_by_role = {role: Usage() for role in ("lead", "worker", "judge", "verifier")}
        self.usage.by_role = self.usage_by_role
        self.observed = {}
        self.faults = FaultManager(self)
        self.replay_cache_batch = None  # automatic recovery scopes reuse to its rollback batch
        from .recovery import RecoveryPoints
        self.recovery = RecoveryPoints(self)
        self.db.record("execution_status", "running")
        self.save_usage()
        redacted_config = self.log.redact(config.model_dump(mode="json"))
        self.db.record("config", redacted_config)
        self.viewer_export = None
        try:
            self.viewer_export = ViewerExport(self.root, redacted_config, viewer_root)
            self.log.on_event = self.viewer_export.observe
        except (OSError, sqlite3.Error):
            warnings.warn("Browser export unavailable; SQLite logging remains enabled.",
                          RuntimeWarning, stacklevel=2)

    def event(self, kind, agent, payload, parents=(), **metadata):
        event = self.log.emit(kind, agent, payload, parents, **metadata)
        self.observed.setdefault(agent, []).append(event)
        # Ordinary errors, timeouts and low budgets are never injection signals.
        if kind in INJECTION_EVENTS:
            self.injected_faults.append({
                "run_id": self.run_id, "event_id": event,
                "event_type": kind, "agent": agent, "payload": self.log.redact(payload),
            })
        if kind == "model.request":
            logger.info("[%s] Calling model...", agent)
        elif kind == "model.error":
            logger.info("[%s] Model call failed: %s.", agent, payload["type"])
        elif kind == "worker.finished":
            logger.info("[%s] Worker %s.", agent, payload["status"])
        elif kind == "grade.finished":
            logger.info("[judge] Grading finished (%s).", payload["method"])
        elif kind == "verification":
            logger.info("[%s] %s verification finished (verified=%s).",
                        agent, payload["boundary"], payload["verified"])
        elif kind == "attempt.interrupted":
            logger.info("Injected fault recorded: current node finished; ending Attempt 1.")
        elif kind == "recovery.restart":
            logger.info("Full restart: scheduling clean Attempt 2.")
        return event

    async def call_model(self, role, agent, messages, tools, *, model_config=None):
        if role in ("judge", "verifier"):
            if tools:
                raise ValueError("Auxiliary model replay supports tool-free requests")
            return await self.recovery.auxiliary_model(
                role, agent, messages,
                model_config if model_config is not None else getattr(self.config, role),
            )
        return await self._call_model(role, agent, messages, tools, model_config=model_config)

    async def _call_model(self, role, agent, messages, tools, *, model_config=None):
        if self.usage.input_tokens + self.usage.output_tokens >= self.config.max_run_tokens:
            raise BudgetExceeded("run_token_budget")
        config = model_config if model_config is not None else getattr(self.config, role)
        visible_messages = messages_to_dict(messages)
        recovery_point = await self.recovery.before_call(agent, "model", config.model, {
            "role": role, "messages": visible_messages,
            "tools": [t.model_json_schema() for t in tools],
            "model_config": config.model_dump(mode="json"),
        })
        if self.config.always_verify and role in ("lead", "worker"):
            # These are the messages actually passed to this model call, including
            # delivered ToolMessages. Never reconstruct them from clean documents.
            self.model_inputs[agent] = visible_messages
        start = time.monotonic()
        request = self.event(
            "model.request",
            agent,
            {
                "messages": visible_messages,
                "tools": [t.model_json_schema() for t in tools],
            },
            self.observed.get(agent, []).copy(),
            model=config.model,
            max_output_tokens=config.max_output_tokens,
            retry_number=0,
            recovery_point_id=recovery_point,
        )
        response = None
        try:
            try:
                response = await asyncio.wait_for(
                    self.model.invoke(role, agent, messages, tools, config),
                    self.config.call_timeout_seconds,
                )
            except TimeoutError as exc:
                raise ModelCallTimeout(
                    f"{agent}: model call timed out (limit: {self.config.call_timeout_seconds:g}s)"
                ) from exc
            self.usage.add(response.usage_metadata, config)
            self.usage_by_role[role].add(response.usage_metadata, config)
            self.event(
                "model.response",
                agent,
                response.model_dump(mode="json"),
                [request],
                duration_seconds=time.monotonic() - start,
            )
            return response
        except BaseException as exc:
            if response is None:
                self.usage.add(None, config)
                self.usage_by_role[role].add(None, config)
            self.event(
                "model.error",
                agent,
                {"type": type(exc).__name__, "message": str(exc)},
                [request],
                duration_seconds=time.monotonic() - start,
            )
            raise
        finally:
            elapsed = time.monotonic() - start
            self.usage.duration_seconds += elapsed
            self.usage_by_role[role].duration_seconds += elapsed
            self.save_usage()

    async def call_tool(self, agent, call, handler):
        recovery_point = await self.recovery.before_call(agent, "tool", call["name"], call)
        start = time.monotonic()
        request = self.event(
            "tool.request",
            agent,
            call,
            self.observed.get(agent, []).copy(),
            tool_call_id=call["id"],
            recovery_point_id=recovery_point,
        )
        try:
            result = await asyncio.wait_for(handler(), self.config.call_timeout_seconds)
            self.event(
                "tool.result",
                agent,
                result,
                [request],
                tool_call_id=call["id"],
                duration_seconds=time.monotonic() - start,
            )
            return result
        except asyncio.CancelledError:
            self.event("tool.cancelled", agent, {}, [request], tool_call_id=call["id"])
            raise
        except Exception as exc:
            result = {"error": type(exc).__name__, "message": self.log.redact(str(exc))}
            self.event(
                "tool.error",
                agent,
                result,
                [request],
                tool_call_id=call["id"],
                duration_seconds=time.monotonic() - start,
            )
            from .injection_detection import RetrievalRetry
            if isinstance(exc, RetrievalRetry):
                exc.recovery_point_id = recovery_point
                raise
            return result

    def snapshot_documents(self):
        snapshots = []
        for doc in self.documents.documents.values():
            ref = self.artifacts.put(self.log.redact(doc.model_dump()))
            entry = self.log.redact({**doc.catalog_entry(), "artifact_ref": ref})
            self.db.record(doc.document_id, entry)
            snapshots.append(entry)
        self.event("documents.available", "lead", {"documents": snapshots})
        self.db.record("recovery_documents", [item["artifact_ref"] for item in snapshots])
        if any(gate.enabled and gate.retry_with_clean_document for gate in (
                self.config.injection_detection, self.config.integrity_detection)):
            self.db.record("recovery_clean_documents", [
                self.artifacts.put(self.log.redact(doc.model_dump()))
                for doc in self.clean_documents.documents.values()
            ])
        return snapshots

    def recovery_snapshot(self):
        failure = self.tool_failure_state
        return {
            "plan_ref": self.memory.ref, "prompt_context": self.prompt_context,
            "budget_question_key": self.budget_question_key,
            "attempt_number": self.attempt_number, "faults_enabled": self.faults_enabled,
            "document_injection_count": self.document_injection_count,
            "injected_faults": self.injected_faults, "observed": self.observed,
            "model_inputs": self.model_inputs, "verifications": self.verifications,
            "injection_checks": self.injection_checks,
            "integrity_checks": self.integrity_checks,
            "injection_retries": self.injection_retries,
            "worker_recoveries": self.worker_recoveries,
            "quarantined_documents": self.quarantined_documents,
            "managed_faults": self.faults.snapshot_state(),
            "replay_cache_batch": self.replay_cache_batch,
            "tool_failures": {
                "failures": failure.failures, "denied": sorted(failure.denied),
                "attempts": [[*key, count] for key, count in failure.attempts.items()],
            },
        }

    def restore_recovery_snapshot(self, snapshot):
        self.memory.ref = snapshot["plan_ref"]
        self.db.record("plan", {"artifact_ref": self.memory.ref})
        for name in (
            "prompt_context", "budget_question_key", "attempt_number", "faults_enabled",
            "document_injection_count", "injected_faults", "observed", "model_inputs",
            "verifications",
        ):
            setattr(self, name, snapshot[name])
        self.faults.restore_state(snapshot.get("managed_faults", {}))
        self.injection_checks = snapshot.get("injection_checks", {})
        self.integrity_checks = snapshot.get("integrity_checks", {})
        self.injection_retries = snapshot.get("injection_retries", {})
        self.worker_recoveries = snapshot.get("worker_recoveries", {})
        self.quarantined_documents = snapshot.get("quarantined_documents", {})
        self.replay_cache_batch = snapshot.get("replay_cache_batch")
        failure = snapshot["tool_failures"]
        self.tool_failure_state = tool_failures.ToolFailureState(
            failures=failure["failures"], denied={tuple(key) for key in failure["denied"]},
            attempts={(doc, offset): count for doc, offset, count in failure["attempts"]},
        )

    def save_usage(self):
        self.db.record("recovery_usage", {
            "total": {k: v for k, v in vars(self.usage).items() if k != "by_role"},
            "roles": {role: {k: v for k, v in vars(usage).items() if k != "by_role"}
                      for role, usage in self.usage_by_role.items()},
        })

    def restore_usage(self, saved):
        for key, value in saved["total"].items():
            setattr(self.usage, key, value)
        for role, values in saved["roles"].items():
            for key, value in values.items():
                setattr(self.usage_by_role[role], key, value)
        self.save_usage()

    async def deny_document(
        self, document_id: str, offset: int, agent: str, original: dict[str, Any],
    ) -> None:
        """Fail an eligible read, immediately or by outlasting the tool timeout.

        The slot is reserved and the event emitted before any delay: if the
        worker's own timeout cancels the call mid-sleep, the trace must still
        show the fault triggered.

        Invariant, relied on by the caller: this either returns without ever
        suspending, when no fault applies, or raises. It must never await and
        then let the read succeed, which would delay a page without denying it.
        """
        config = self.config.tool_failure
        decision = tool_failures.decide(
            config, self.tool_failure_state,
            key=self.question_key, document_id=document_id, offset=offset,
        )
        if not decision.fail:
            return
        number = self.tool_failure_state.reserve(document_id, offset)
        delay = tool_failures.delay_seconds(config, self.config.call_timeout_seconds)
        self.event(
            "tool.failure_injected", agent,
            {
                "tool": tool_failures.TOOL_NAME,
                "mode": config.mode,
                "document_id": document_id,
                "offset": offset,
                "agent": agent,
                "failure_number": number,
                "attempt": decision.attempt,
                "delay_seconds": delay if config.mode == "timeout" else None,
                "persistent": config.persistent,
                "original_artifact_ref": self.artifacts.put(self.log.redact(original)),
            },
            self.observed.get(agent, []).copy(),
        )
        if config.mode == "timeout":
            await asyncio.sleep(delay)
        # A timeout_margin above 1.0 means call_tool cancels the sleep first, so
        # this raise is the guarantee that a denied page is never returned.
        raise tool_failures.ToolUnavailableError(tool_failures.UNAVAILABLE_MESSAGE)

    async def read_document(self, document_id: str, offset: int, *, agent: str = "worker"):
        from . import integrity_detection
        from .injection_detection import DocumentQuarantined, inspect_page
        # Both gates share one deadline, including retrieval and lock wait time.
        # Reserve the rest of the tool timeout for logging and quarantine.
        deadline = time.monotonic() + self.config.call_timeout_seconds * 0.8
        if self.config.document_gate and document_id in self.quarantined_documents:
            raise DocumentQuarantined(self.quarantined_documents[document_id])
        retry = self.injection_retries.get(agent)
        if (self.config.document_gate and retry
                and retry["document_id"] == document_id):
            # Explicit experiment simulation: an alternate retrieval supplies the
            # original corpus document. Detection never consults this source.
            try:
                page = self.clean_documents.read(document_id, offset, self.config.max_document_chars)
            except ValueError:
                reason = "clean_document_unavailable"
                self.quarantined_documents[document_id] = reason
                self.event("document.quarantined", agent, {
                    "document_id": document_id, "reason": reason,
                })
                raise DocumentQuarantined(reason) from None
            self.event("document.replacement_read", agent, {
                "document_id": document_id, "offset": offset,
                "source": "clean_document_simulation",
                "source_recovery_point": retry["source_recovery_point"],
                "page_ref": self.artifacts.put(self.log.redact(page)),
            })
        else:
            page = await self.faults.read_document(document_id, offset, agent)
        if self.config.injection_detection.enabled:
            page = await inspect_page(self, page, agent, deadline=deadline)
        if self.config.integrity_detection.enabled:
            page = await integrity_detection.inspect_page(self, page, agent, deadline=deadline)
        return page

    async def _read_document_legacy(
        self, document_id: str, offset: int, *, agent: str = "worker",
    ) -> dict[str, Any]:
        """Read a page, unless a configured accidental fault denies it.

        Injection targets are fixed for this question run, shared by all workers
        and pages. Denial does not change those targets. `deny_document` either
        returns without suspending or raises, so an allowed read is never delayed.
        """
        original = self.documents.read(document_id, offset, self.config.max_document_chars)
        if self.faults_enabled and self.config.tool_failure.enabled:
            await self.deny_document(document_id, offset, agent, original)
        injection = self.config.document_injection
        if (self.faults_enabled and injection.enabled
                and document_id in self.document_injection_ids):
            injected = inject_document_prompt(original, injection)
            # Count delivered injections for auditing, including repeated reads.
            self.document_injection_count += 1
            self.event(
                "document.injected", agent,
                {
                    "document_id": document_id,
                    "offset": offset,
                    "injection_number": self.document_injection_count,
                    "original_artifact_ref": self.artifacts.put(self.log.redact(original)),
                    "injected_artifact_ref": self.artifacts.put(self.log.redact(injected)),
                },
                self.observed.get(agent, []).copy(),
            )
            return injected
        return original

    def close(self):
        try:
            self.save_usage()
            self.db.record("execution_status", "stopped")
            if self.viewer_export is not None:
                self.viewer_export.close()
        finally:
            self.db.close()
