from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from engine.models import DataRecord
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend

PROTOCOL_VERSION = 1

REQUIRED_SESSION_EVENT_KINDS = frozenset({
    "agent_message",
    "question_required",
    "build_checkpointed",
    "build_awaiting_input",
    "feedback_recorded",
    "feedback_applied",
    "build_resumed",
    "architecture_blocked",
    "verification_failed",
    "repair_integrity_failed",
})

ALLOWED_LIFECYCLE_EVENTS = REQUIRED_SESSION_EVENT_KINDS | frozenset({
    "routing_started",
    "route_selected",
    "project_created",
    "file_written",
    "generation_started",
    "generation_completed",
    "validation_started",
    "functional_testing_started",
    "functional_testing_completed",
    "requirements_acceptance_started",
    "requirements_acceptance_completed",
    "repair_started",
    "repair_completed",
    "validation_recorded",
    "builder_failed",
})

VALID_SESSION_STATES = frozenset({
    "running",
    "awaiting_input",
    "resume_ready",
    "interrupted",
    "completed",
})


class BuildSessionError(RuntimeError):
    """Raised on invalid build-session transitions, ownership mismatches, or conflicts."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]{3,48}", kind):
        raise ValueError(f"Invalid event kind: {kind!r}")
    if kind not in ALLOWED_LIFECYCLE_EVENTS:
        raise ValueError(f"Unsupported event kind: {kind!r}")
    return kind


def build_event_envelope(
    *,
    session_id: str,
    sequence: int,
    kind: str,
    stage: str,
    state_revision: int,
    requirements_revision: int,
    details: dict[str, Any] | None = None,
    event_id: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    _validate_id(session_id, "session_id")
    if type(sequence) is not int or sequence < 1:
        raise ValueError("sequence must be a positive integer.")
    _validate_kind(kind)
    if not isinstance(stage, str) or not stage.strip():
        raise ValueError("stage must be a non-empty string.")
    if type(state_revision) is not int or state_revision < 0:
        raise ValueError("state_revision must be a non-negative integer.")
    if type(requirements_revision) is not int or requirements_revision < 1:
        raise ValueError("requirements_revision must be a positive integer.")

    payload_details = dict(details or {})
    if kind == "question_required":
        qid = payload_details.get("question_id")
        prompt = payload_details.get("prompt")
        if not isinstance(qid, str) or not qid.strip():
            raise ValueError("question_required requires a non-empty details.question_id.")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("question_required requires a non-empty details.prompt.")
        payload_details.setdefault("blocking", True)
        payload_details.setdefault("reason", "Unresolved implementation decision")
    elif kind == "verification_failed":
        for req_key in ("stage", "execution_id", "source_hashes"):
            if req_key not in payload_details:
                raise ValueError(f"verification_failed requires details.{req_key}.")
    elif kind == "repair_integrity_failed":
        reason_kind = payload_details.get("failure_category")
        if reason_kind not in {"no_edits", "execution_failure", "audit_failure"}:
            raise ValueError(
                "repair_integrity_failed requires details.failure_category in "
                "{'no_edits', 'execution_failure', 'audit_failure'}."
            )

    return {
        "protocol_version": PROTOCOL_VERSION,
        "event_id": event_id or f"evt-{uuid4().hex}",
        "session_id": session_id,
        "sequence": sequence,
        "timestamp": timestamp or _utc_now(),
        "kind": kind,
        "stage": stage.strip(),
        "state_revision": state_revision,
        "requirements_revision": requirements_revision,
        "details": payload_details,
    }


def analyze_requirement_ambiguities(
    request: str,
    *,
    context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Derive material clarifying questions dynamically from request ambiguity or contradictions."""
    text = (request or "").strip()
    if not text:
        return []
    lower = text.lower()
    ctx = dict(context or {})
    digest = hashlib.sha256(lower.encode("utf-8")).hexdigest()[:8]
    questions: list[dict[str, Any]] = []

    tokens = set(re.findall(r"[a-z0-9_-]+", lower))
    if ("stateless" in tokens and ("persist" in tokens or "history" in tokens or "archive" in tokens)):
        questions.append({
            "question_id": f"q-scope-{digest}",
            "prompt": (
                f"The request specifies stateless behavior alongside history/persistence terms ({text}). "
                "Which behavior should take precedence for this build?"
            ),
            "blocking": True,
            "reason": "Contradictory statefulness and retention requirements in request.",
        })

    if "external" in tokens and not any(k in ctx for k in ("integration_contract", "endpoint_spec")):
        questions.append({
            "question_id": f"q-ext-{digest}",
            "prompt": (
                f"The request references an external dependency without an explicit integration boundary ({text}). "
                "Should this build use a local mock/adapter interface or a specific target contract?"
            ),
            "blocking": True,
            "reason": "Unspecified external integration boundary in request.",
        })

    return questions


def _project_session_state(session_id: str, records: list[dict[str, Any]]) -> dict[str, Any] | None:
    session_recs: list[dict[str, Any]] = []
    max_seq_across_session = 0
    for rec in records:
        if rec.get("source") == BuildSessionStore.SOURCE and rec.get("category") == BuildSessionStore.CATEGORY:
            val = rec.get("value")
            if isinstance(val, dict) and val.get("session_id") == session_id:
                session_recs.append(rec)
                seq = val.get("sequence")
                if isinstance(seq, int) and seq > max_seq_across_session:
                    max_seq_across_session = seq

    if not session_recs:
        return None

    state: dict[str, Any] = {
        "session_id": session_id,
        "request": "",
        "status": "running",
        "stage": "requirements",
        "state_revision": 0,
        "requirements_revision": 1,
        "active_runner_id": None,
        "completed_steps": [],
        "last_checkpoint": None,
        "pending_question": None,
        "answered_questions": [],
        "queued_feedback": [],
        "applied_feedback": [],
        "feedback_by_operation_id": {},
        "source_hashes": {},
        "last_error": None,
        "recovery_verified": False,
        "last_sequence": max_seq_across_session,
    }

    for rec in session_recs:
        dtype = rec.get("data_type")
        val = dict(rec.get("value") or {})
        if dtype == "session_init":
            state["request"] = val.get("request", state["request"])
            state["stage"] = val.get("stage", state["stage"])
            state["status"] = val.get("status", "running")
            state["state_revision"] = int(val.get("state_revision", state["state_revision"]))
            state["requirements_revision"] = int(val.get("requirements_revision", state["requirements_revision"]))
            state["source_hashes"] = dict(val.get("source_hashes") or state["source_hashes"])
        elif dtype == "session_checkpoint":
            state["last_checkpoint"] = val
            state["stage"] = val.get("stage", state["stage"])
            state["state_revision"] = int(val.get("state_revision", state["state_revision"]))
            state["requirements_revision"] = int(val.get("requirements_revision", state["requirements_revision"]))
            if "source_hashes" in val and isinstance(val["source_hashes"], dict):
                state["source_hashes"] = dict(val["source_hashes"])
            if "completed_steps" in val and isinstance(val["completed_steps"], list):
                state["completed_steps"] = list(val["completed_steps"])
            if "awaiting_question" in val:
                if val["awaiting_question"]:
                    state["pending_question"] = val["awaiting_question"]
                    state["status"] = "awaiting_input"
                else:
                    state["pending_question"] = None
            if val.get("status") in VALID_SESSION_STATES:
                state["status"] = val["status"]
        elif dtype == "runner_claim":
            if val.get("active"):
                state["active_runner_id"] = val.get("runner_id")
                state["status"] = "running"
                state["state_revision"] = int(val.get("state_revision", state["state_revision"]))
            else:
                if state["active_runner_id"] == val.get("runner_id") or val.get("clear_all"):
                    state["active_runner_id"] = None
                if val.get("next_status") in VALID_SESSION_STATES:
                    state["status"] = val["next_status"]
                if "state_revision" in val:
                    state["state_revision"] = int(val["state_revision"])
        elif dtype == "feedback_entry":
            op_id = val.get("operation_id")
            if op_id:
                state["feedback_by_operation_id"][op_id] = val
            state["queued_feedback"].append(val)
            if state["status"] == "awaiting_input":
                state["status"] = "resume_ready"
        elif dtype == "feedback_applied_record":
            op_id = val.get("operation_id")
            state["applied_feedback"].append(val)
            state["queued_feedback"] = [
                item for item in state["queued_feedback"] if item.get("operation_id") != op_id
            ]
            if "requirements_revision" in val:
                state["requirements_revision"] = int(val["requirements_revision"])
            if "updated_request" in val and isinstance(val["updated_request"], str):
                state["request"] = val["updated_request"]
            qid = val.get("question_id")
            if qid:
                already_ans = {a.get("question_id") for a in state["answered_questions"]}
                if qid not in already_ans:
                    state["answered_questions"].append({
                        "question_id": qid,
                        "operation_id": op_id,
                        "feedback": val.get("feedback"),
                        "applied_at": val.get("applied_at", _utc_now()),
                    })
                if isinstance(state["pending_question"], dict) and state["pending_question"].get("question_id") == qid:
                    state["pending_question"] = None
        elif dtype == "session_recovery":
            state["recovery_verified"] = bool(val.get("recovery_verified"))
            if val.get("status") in VALID_SESSION_STATES:
                state["status"] = val["status"]
            if "state_revision" in val:
                state["state_revision"] = int(val["state_revision"])
        elif dtype == "session_status":
            if val.get("status") in VALID_SESSION_STATES:
                state["status"] = val["status"]
            if "stage" in val:
                state["stage"] = val["stage"]
            if "state_revision" in val:
                state["state_revision"] = int(val["state_revision"])
            if "requirements_revision" in val:
                state["requirements_revision"] = int(val["requirements_revision"])
            if "last_error" in val:
                state["last_error"] = val["last_error"]
            if val.get("status") in {"completed", "interrupted", "awaiting_input"}:
                state["active_runner_id"] = None

    return state


class BuildSessionStore:
    """Transactional Data Engine-backed session state, checkpoints, and feedback store."""

    SOURCE = "application_engineering"
    CATEGORY = "build_session"
    UNIT = "record"

    def __init__(self, data_engine_path: str | Path) -> None:
        self.data_engine_path = Path(data_engine_path)
        self.data_engine_path.parent.mkdir(parents=True, exist_ok=True)
        self.backend = LocalJsonStorageBackend(str(self.data_engine_path))
        self.query = QueryService(self.backend)
        self.writer = DataEngineRecordWriter(query_service=self.query)

    @staticmethod
    def _next_record_id(records: list[dict[str, Any]], allocated: set[int]) -> int:
        max_id = 0
        for rec in records:
            rid = rec.get("id")
            if type(rid) is int and rid > max_id:
                max_id = rid
        for aid in allocated:
            if aid > max_id:
                max_id = aid
        candidate = max_id + 1
        while candidate in allocated:
            candidate += 1
        allocated.add(candidate)
        return candidate

    def _make_canonical_record(
        self,
        records: list[dict[str, Any]],
        allocated_ids: set[int],
        data_type: str,
        value: dict[str, Any],
    ) -> dict[str, Any]:
        rec_id = self._next_record_id(records, allocated_ids)
        return DataRecord.create(
            id=rec_id,
            source=self.SOURCE,
            category=self.CATEGORY,
            data_type=data_type,
            value=value,
            unit=self.UNIT,
        ).to_dict()

    def _make_event_record(
        self,
        records: list[dict[str, Any]],
        allocated_ids: set[int],
        seq_counter: list[int],
        *,
        session_id: str,
        kind: str,
        stage: str,
        state_revision: int,
        requirements_revision: int,
        details: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        seq_counter[0] += 1
        envelope = build_event_envelope(
            session_id=session_id,
            sequence=seq_counter[0],
            kind=kind,
            stage=stage,
            state_revision=state_revision,
            requirements_revision=requirements_revision,
            details=details,
            event_id=event_id,
        )
        rec = self._make_canonical_record(records, allocated_ids, "session_event", envelope)
        return rec, envelope

    def get_session_state(self, session_id: str) -> dict[str, Any] | None:
        _validate_id(session_id, "session_id")
        self.query.rebuild_indexes()
        return _project_session_state(session_id, self.query.get_all_records())

    def create_or_load_session(
        self,
        *,
        session_id: str,
        request: str,
        stage: str = "requirements",
        source_hashes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        if not isinstance(request, str) or not request.strip():
            raise ValueError("request must be a non-empty string.")

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            existing = _project_session_state(session_id, records)
            if existing is not None:
                initial = [
                    record["value"]
                    for record in records
                    if record.get("source") == self.SOURCE
                    and record.get("category") == self.CATEGORY
                    and record.get("data_type") == "session_init"
                    and isinstance(record.get("value"), dict)
                    and record["value"].get("session_id") == session_id
                ]

                if (
                    len(initial) != 1
                    or initial[0].get("request") != request.strip()
                ):
                    raise BuildSessionError(
                        "Session ID does not match its original request "
                        "or its initialization evidence is invalid."
                    )

                return existing
            allocated: set[int] = set()
            payload = {
                "session_id": session_id,
                "sequence": 1,
                "request": request.strip(),
                "stage": stage,
                "status": "running",
                "state_revision": 1,
                "requirements_revision": 1,
                "source_hashes": dict(source_hashes or {}),
                "created_at": _utc_now(),
            }
            records.append(self._make_canonical_record(records, allocated, "session_init", payload))
            projected = _project_session_state(session_id, records)
            assert projected is not None
            return projected

        result = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return result

    def emit_session_event(
        self,
        *,
        session_id: str,
        kind: str,
        stage: str,
        state_revision: int,
        requirements_revision: int,
        details: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")
            allocated: set[int] = set()
            seq_counter = [int(state.get("last_sequence", 0))]
            rec, envelope = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind=kind,
                stage=stage,
                state_revision=state_revision,
                requirements_revision=requirements_revision,
                details=details,
                event_id=event_id,
            )
            records.append(rec)
            return envelope

        envelope = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return envelope

    def recover_interrupted_session(
        self,
        *,
        session_id: str,
        recovery_evidence_id: str,
        verified_hashes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")

        # Fail closed until a trusted verifier checks the
        # checkpoint, actual workspace hashes and execution
        # evidence before permitting interrupted-session recovery.
        raise BuildSessionError(
            "Interrupted-session recovery requires independent "
            "checkpoint and execution-evidence verification."
        )

    def claim_runner(
        self,
        *,
        session_id: str,
        runner_id: str,
        expected_state_revision: int | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        _validate_id(runner_id, "runner_id")

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")

            if state["active_runner_id"] is not None:
                raise BuildSessionError(
                    f"Session {session_id} already has an active runner ({state['active_runner_id']})."
                )

            status = state["status"]
            if status == "running":
                if state["state_revision"] != 1:
                    raise BuildSessionError(
                        "An existing running session cannot be reclaimed."
                    )
            elif status == "resume_ready":
                if not state["queued_feedback"]:
                    raise BuildSessionError(
                        "Resume requires recorded feedback."
                    )
            else:
                raise BuildSessionError(
                    f"Session status {status!r} cannot be claimed."
                )

            current_rev = int(state["state_revision"])
            if expected_state_revision is not None and int(expected_state_revision) != current_rev:
                raise BuildSessionError(
                    f"Stale state_revision: expected {expected_state_revision}, current is {current_rev}."
                )

            allocated: set[int] = set()
            seq_counter = [int(state.get("last_sequence", 0))]
            next_rev = current_rev + 1
            claim_payload = {
                "session_id": session_id,
                "runner_id": runner_id,
                "active": True,
                "status": "running",
                "stage": state["stage"],
                "state_revision": next_rev,
                "requirements_revision": state["requirements_revision"],
                "claimed_at": _utc_now(),
            }
            records.append(self._make_canonical_record(records, allocated, "runner_claim", claim_payload))
            ev_rec, resumed_event = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="build_resumed",
                stage=state["stage"],
                state_revision=next_rev,
                requirements_revision=state["requirements_revision"],
                details={
                    "runner_id": runner_id,
                    "previous_status": status,
                    "completed_steps": list(state["completed_steps"]),
                    "source_hashes": dict(state["source_hashes"]),
                    "pending_feedback_count": len(state["queued_feedback"]),
                },
            )
            records.append(ev_rec)
            projected = _project_session_state(session_id, records)
            assert projected is not None
            return {"state": projected, "event": resumed_event}

        out = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return out

    def release_runner(
        self,
        *,
        session_id: str,
        runner_id: str,
        next_status: str,
        stage: str | None = None,
        last_error: str | None = None,
        completion_verified: bool = False,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        _validate_id(runner_id, "runner_id")
        if next_status == "completed":
            raise BuildSessionError(
                "Completion requires independent Builder evidence "
                "verification; a caller Boolean is insufficient."
            )

        if next_status != "interrupted":
            raise BuildSessionError(
                "Only interrupted release is supported until "
                "the remaining transitions are verified."
            )

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")
            if state["active_runner_id"] != runner_id:
                raise BuildSessionError(
                    f"Runner {runner_id!r} does not own active session {session_id} "
                    f"(active runner: {state['active_runner_id']!r})."
                )
            if next_status == "completed":
                if state["queued_feedback"]:
                    raise BuildSessionError(
                        f"Cannot mark session {session_id} completed while feedback is still queued."
                    )
                if not completion_verified:
                    raise BuildSessionError(
                        f"Cannot mark session {session_id} completed without verified completion evidence."
                    )

            allocated: set[int] = set()
            next_rev = int(state["state_revision"]) + 1
            active_stage = stage or state["stage"]
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "runner_claim",
                    {
                        "session_id": session_id,
                        "runner_id": runner_id,
                        "active": False,
                        "next_status": next_status,
                        "stage": active_stage,
                        "state_revision": next_rev,
                        "requirements_revision": state["requirements_revision"],
                        "released_at": _utc_now(),
                    },
                )
            )
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "session_status",
                    {
                        "session_id": session_id,
                        "status": next_status,
                        "stage": active_stage,
                        "state_revision": next_rev,
                        "requirements_revision": state["requirements_revision"],
                        "last_error": last_error,
                        "completion_verified": bool(completion_verified) if next_status == "completed" else False,
                        "updated_at": _utc_now(),
                    },
                )
            )
            projected = _project_session_state(session_id, records)
            assert projected is not None
            return projected

        out = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return out

    def pause_for_question(
        self,
        *,
        session_id: str,
        runner_id: str,
        stage: str,
        question: dict[str, Any],
        completed_steps: list[str] | None = None,
        source_hashes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        _validate_id(runner_id, "runner_id")

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")
            if state["active_runner_id"] != runner_id:
                raise BuildSessionError(
                    f"Runner {runner_id!r} is not the active runner for session {session_id} "
                    f"(active runner: {state['active_runner_id']!r})."
                )

            allocated: set[int] = set()
            seq_counter = [int(state.get("last_sequence", 0))]
            rev = int(state["state_revision"]) + 1
            req_rev = int(state["requirements_revision"])
            q_details = {
                "question_id": question["question_id"],
                "prompt": question["prompt"],
                "blocking": bool(question.get("blocking", True)),
                "reason": question.get("reason", "Unresolved implementation decision"),
            }

            q_rec, q_event = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="question_required",
                stage=stage,
                state_revision=rev,
                requirements_revision=req_rev,
                details=q_details,
            )
            records.append(q_rec)

            checkpoint_payload = {
                "session_id": session_id,
                "stage": stage,
                "status": "awaiting_input",
                "state_revision": rev + 1,
                "requirements_revision": req_rev,
                "completed_steps": list(completed_steps if completed_steps is not None else state["completed_steps"]),
                "source_hashes": dict(source_hashes if source_hashes is not None else state["source_hashes"]),
                "awaiting_question": q_details,
                "checkpointed_at": _utc_now(),
            }
            records.append(self._make_canonical_record(records, allocated, "session_checkpoint", checkpoint_payload))

            ckpt_rec, ckpt_event = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="build_checkpointed",
                stage=stage,
                state_revision=rev + 1,
                requirements_revision=req_rev,
                details={
                    "question_id": q_details["question_id"],
                    "completed_steps": checkpoint_payload["completed_steps"],
                    "source_hashes": checkpoint_payload["source_hashes"],
                },
            )
            records.append(ckpt_rec)

            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "runner_claim",
                    {
                        "session_id": session_id,
                        "runner_id": runner_id,
                        "active": False,
                        "next_status": "awaiting_input",
                        "stage": stage,
                        "state_revision": rev + 2,
                        "requirements_revision": req_rev,
                        "released_at": _utc_now(),
                    },
                )
            )
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "session_status",
                    {
                        "session_id": session_id,
                        "status": "awaiting_input",
                        "stage": stage,
                        "state_revision": rev + 2,
                        "requirements_revision": req_rev,
                        "updated_at": _utc_now(),
                    },
                )
            )
            awaiting_rec, awaiting_event = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="build_awaiting_input",
                stage=stage,
                state_revision=rev + 2,
                requirements_revision=req_rev,
                details={
                    "question_id": q_details["question_id"],
                    "prompt": q_details["prompt"],
                    "blocking": q_details["blocking"],
                },
            )
            records.append(awaiting_rec)

            projected = _project_session_state(session_id, records)
            assert projected is not None
            return {
                "status": "awaiting_input",
                "session_id": session_id,
                "question": q_details,
                "state": projected,
                "events": [q_event, ckpt_event, awaiting_event],
            }

        out = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return out

    def submit_feedback(
        self,
        *,
        session_id: str,
        operation_id: str,
        feedback: str,
        question_id: str | None = None,
        base_requirements_revision: int | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        _validate_id(operation_id, "operation_id")
        if not isinstance(feedback, str) or not feedback.strip():
            raise ValueError("feedback must be a non-empty string.")
        normalized_feedback = feedback.strip()

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")

            existing_op = state["feedback_by_operation_id"].get(operation_id)
            if existing_op is not None:
                if existing_op.get("feedback") == normalized_feedback and existing_op.get("question_id") == question_id:
                    return {
                        "idempotent_replay": True,
                        "operation_id": operation_id,
                        "session_id": session_id,
                        "recorded_entry": existing_op,
                        "state": state,
                    }
                raise BuildSessionError(
                    f"Operation ID {operation_id!r} was already used with different feedback content."
                )

            if state["status"] not in (
                "running",
                "awaiting_input",
            ):
                raise BuildSessionError(
                    f"Feedback is not accepted in session "
                    f"state {state['status']!r}."
                )

            if state["status"] == "running":
                if not state["active_runner_id"]:
                    raise BuildSessionError(
                        "No active runner can accept feedback."
                    )
                if question_id is not None:
                    raise BuildSessionError(
                        "No blocking question is awaiting an answer."
                    )
            elif question_id is None:
                raise BuildSessionError(
                    "An answer must identify the pending question."
                )

            pending_q = state.get("pending_question")
            if isinstance(pending_q, dict) and pending_q.get("question_id"):
                expected_qid = pending_q["question_id"]
                if question_id != expected_qid:
                    raise BuildSessionError(
                        f"Feedback question_id {question_id!r} does not match pending question {expected_qid!r}."
                    )

            if question_id:
                answered_ids = {a.get("question_id") for a in state["answered_questions"]}
                if question_id in answered_ids:
                    raise BuildSessionError(
                        f"Question {question_id!r} has already been answered."
                    )
                if state["status"] == "resume_ready" and any(
                    item.get("question_id") == question_id for item in state["queued_feedback"]
                ):
                    raise BuildSessionError(
                        f"Question {question_id!r} already has a queued answer and session is resume_ready."
                    )

            current_req_rev = int(state["requirements_revision"])
            if base_requirements_revision is not None and int(base_requirements_revision) != current_req_rev:
                raise BuildSessionError(
                    f"Requirements revision mismatch: expected {current_req_rev}, got {base_requirements_revision}."
                )

            allocated: set[int] = set()
            seq_counter = [int(state.get("last_sequence", 0))]
            next_rev = int(state["state_revision"]) + 1
            entry = {
                "operation_id": operation_id,
                "session_id": session_id,
                "question_id": question_id,
                "feedback": normalized_feedback,
                "requirements_revision_at_submit": current_req_rev,
                "state_revision": next_rev,
                "recorded_at": _utc_now(),
            }
            records.append(self._make_canonical_record(records, allocated, "feedback_entry", entry))

            next_status = "resume_ready" if state["status"] == "awaiting_input" else state["status"]
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "session_status",
                    {
                        "session_id": session_id,
                        "status": next_status,
                        "stage": state["stage"],
                        "state_revision": next_rev,
                        "requirements_revision": current_req_rev,
                        "updated_at": _utc_now(),
                    },
                )
            )
            ev_rec, recorded_event = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="feedback_recorded",
                stage=state["stage"],
                state_revision=next_rev,
                requirements_revision=current_req_rev,
                details={
                    "operation_id": operation_id,
                    "question_id": question_id,
                    "applied": False,
                    "session_status": next_status,
                },
            )
            records.append(ev_rec)
            projected = _project_session_state(session_id, records)
            assert projected is not None
            return {
                "idempotent_replay": False,
                "operation_id": operation_id,
                "session_id": session_id,
                "recorded_entry": entry,
                "event": recorded_event,
                "state": projected,
            }

        out = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return out

    def apply_queued_feedback_at_boundary(
        self,
        *,
        session_id: str,
        runner_id: str,
        boundary_stage: str,
        expected_state_revision: int | None = None,
    ) -> dict[str, Any]:
        _validate_id(session_id, "session_id")
        _validate_id(runner_id, "runner_id")

        def _op(records: list[dict[str, Any]]) -> dict[str, Any]:
            # 1. Reload latest state
            state = _project_session_state(session_id, records)
            if state is None:
                raise BuildSessionError(f"Unknown build session: {session_id}")

            # 2. Verify status == "running"
            if state["status"] != "running":
                raise BuildSessionError(
                    f"Cannot apply feedback unless session status is 'running' (current: {state['status']})."
                )

            # 3. Verify active_runner_id == runner_id
            if state["active_runner_id"] != runner_id:
                raise BuildSessionError(
                    f"Runner {runner_id!r} does not own active session {session_id} "
                    f"(active runner: {state['active_runner_id']!r})."
                )

            # 4. Verify expected_state_revision
            current_state_rev = int(state["state_revision"])
            if expected_state_revision is not None and int(expected_state_revision) != current_state_rev:
                raise BuildSessionError(
                    f"Stale state_revision: expected {expected_state_revision}, current is {current_state_rev}."
                )

            queued = list(state["queued_feedback"])
            original_req_rev = int(state["requirements_revision"])
            updated_request = str(state["request"] or "")
            if not queued:
                return {
                    "applied_count": 0,
                    "updated_request": updated_request,
                    "requirements_revision": original_req_rev,
                    "state": state,
                    "events": [],
                }

            # 5. Validate every pending feedback entry against the ORIGINAL requirements_revision
            seen_qids_in_batch: set[str] = set()
            answered_qids = {a.get("question_id") for a in state["answered_questions"] if a.get("question_id")}
            for item in queued:
                submit_req_rev = int(item.get("requirements_revision_at_submit", original_req_rev))
                if submit_req_rev != original_req_rev:
                    raise BuildSessionError(
                        f"Feedback {item.get('operation_id')} targeted requirements_revision "
                        f"{submit_req_rev}, expected original {original_req_rev}."
                    )
                qid = item.get("question_id")
                if qid:
                    if qid in answered_qids or qid in seen_qids_in_batch:
                        raise BuildSessionError(
                            f"Duplicate answer for question_id {qid!r} in feedback batch."
                        )
                    seen_qids_in_batch.add(qid)

            # 6. Apply all eligible feedback to requirements & 7. Increment requirements_revision once
            next_req_rev = original_req_rev + 1
            for item in queued:
                fb_text = str(item["feedback"])
                updated_request = f"{updated_request}\n\nUser feedback ({boundary_stage}): {fb_text}".strip()

            # 8. Append applied-feedback evidence, checkpoint, status, and feedback_applied event atomically
            allocated: set[int] = set()
            seq_counter = [int(state.get("last_sequence", 0))]
            working_state_rev = current_state_rev
            applied_events: list[dict[str, Any]] = []

            for item in queued:
                working_state_rev += 1
                applied_record = {
                    "operation_id": item["operation_id"],
                    "session_id": session_id,
                    "question_id": item.get("question_id"),
                    "feedback": str(item["feedback"]),
                    "boundary_stage": boundary_stage,
                    "original_requirements_revision": original_req_rev,
                    "requirements_revision": next_req_rev,
                    "updated_request": updated_request,
                    "state_revision": working_state_rev,
                    "applied_at": _utc_now(),
                }
                records.append(self._make_canonical_record(records, allocated, "feedback_applied_record", applied_record))

            working_state_rev += 1
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "session_checkpoint",
                    {
                        "session_id": session_id,
                        "stage": boundary_stage,
                        "status": "running",
                        "state_revision": working_state_rev,
                        "requirements_revision": next_req_rev,
                        "completed_steps": list(state["completed_steps"]),
                        "source_hashes": dict(state["source_hashes"]),
                        "awaiting_question": None,
                        "checkpointed_at": _utc_now(),
                    },
                )
            )
            records.append(
                self._make_canonical_record(
                    records,
                    allocated,
                    "session_status",
                    {
                        "session_id": session_id,
                        "status": "running",
                        "stage": boundary_stage,
                        "state_revision": working_state_rev,
                        "requirements_revision": next_req_rev,
                        "updated_at": _utc_now(),
                    },
                )
            )
            ev_rec, ev = self._make_event_record(
                records,
                allocated,
                seq_counter,
                session_id=session_id,
                kind="feedback_applied",
                stage=boundary_stage,
                state_revision=working_state_rev,
                requirements_revision=next_req_rev,
                details={
                    "operation_ids": [item["operation_id"] for item in queued],
                    "applied_count": len(queued),
                    "boundary_stage": boundary_stage,
                    "original_requirements_revision": original_req_rev,
                    "requirements_revision": next_req_rev,
                },
            )
            records.append(ev_rec)
            applied_events.append(ev)

            # 9. Return committed state
            projected = _project_session_state(session_id, records)
            assert projected is not None
            return {
                "applied_count": len(queued),
                "updated_request": updated_request,
                "requirements_revision": next_req_rev,
                "state": projected,
                "events": applied_events,
            }

        out = self.backend.transact_records(_op)
        self.query.rebuild_indexes()
        return out
