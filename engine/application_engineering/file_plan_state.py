"""The file plan state machine. Pure functions: no storage, no model.

A plan is an ordered list of file tasks. State is never stored directly;
it is replayed from transition records in Data Engine id order, and replay
enforces every rule again, so a history that breaks a rule is refused
rather than trusted. Rules:
  * one task is current at a time, and tasks start in plan order;
  * a task becomes verified only from a file_verification record whose
    outcome is "verified" and follows from its own evidence (a passing
    change audit and verification meeting the verification contract),
    recorded after the task became current and before the transition that
    uses it, and never used before;
  * each task holds its acceptance cases; a verified record counts only
    if it judged exactly those cases, for the task's own file, and only if
    every run it reports is one the runtime itself recorded;
  * file paths must be canonical relative paths, so one file has one name;
  * "awaiting_verification" never moves the plan;
  * "rejected" keeps the task current until the attempt limit; then the
    task fails, the plan stops, and nothing is discarded;
  * a failed task can be recovered only by an explicit, attributed
    recovery, which makes the same task current again;
  * a verified task can be reopened, with a reason, for integration repair.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable, Optional

from engine.application_engineering.acceptance_cases import CASE_FIELDS, AcceptanceCaseError, validate_cases
from engine.application_engineering.file_plan_settings import FilePlanError
from engine.application_engineering.file_verification import OUTCOME_REJECTED, OUTCOME_VERIFIED

# Version 2: tasks carry acceptance cases. Earlier plan records are refused, never reinterpreted.
PLAN_SCHEMA_VERSION = 2
PENDING, CURRENT, VERIFIED, FAILED = "pending", "current", "verified", "failed"
DECISIVE_OUTCOMES = (OUTCOME_VERIFIED, OUTCOME_REJECTED)
PLAN_IN_PROGRESS, PLAN_COMPLETE, PLAN_FAILED = "in_progress", "complete", "failed"
START, REOPEN, RECOVER = "start", "reopen", "recover"
ACCEPT, RETRY, FAIL = "verified", "rejected", "failed"
# The only transitions that exist: action -> (from, to, needs evidence).
ALLOWED = {
    START: (PENDING, CURRENT, False),
    REOPEN: (VERIFIED, CURRENT, False),
    RECOVER: (FAILED, CURRENT, False),
    ACCEPT: (CURRENT, VERIFIED, True),
    RETRY: (CURRENT, CURRENT, True),
    FAIL: (CURRENT, FAILED, True),
}
EVIDENCE_OUTCOME = {ACCEPT: OUTCOME_VERIFIED, RETRY: OUTCOME_REJECTED, FAIL: OUTCOME_REJECTED}
MAKES_CURRENT = (START, REOPEN, RECOVER)


class PlanTransitionError(FilePlanError):
    pass


@dataclass
class TaskState:
    task_id: str
    file: str
    task: str
    read_files: list[str]
    acceptance_cases: list[dict[str, Any]]
    status: str = PENDING
    attempts: int = 0
    current_since: Optional[int] = None


@dataclass
class PlanState:
    plan_id: str
    tasks: list[TaskState]
    consumed_evidence: set[int] = field(default_factory=set)

    def task(self, task_id: Any) -> TaskState:
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        raise PlanTransitionError(f"Unknown task: {task_id}")

    def current(self) -> Optional[TaskState]:
        return next((t for t in self.tasks if t.status == CURRENT), None)

    @property
    def status(self) -> str:
        if any(t.status == FAILED for t in self.tasks):
            return PLAN_FAILED
        if all(t.status == VERIFIED for t in self.tasks):
            return PLAN_COMPLETE
        return PLAN_IN_PROGRESS


def _safe_file(name: Any) -> bool:
    """A canonical relative path: exactly how PurePosixPath writes it, so
    "app/./a.py", "./app/a.py" and "app//a.py" are refused, not aliased."""
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        return False
    path = PurePosixPath(name)
    return (str(path) == name and name != "." and not path.is_absolute()
            and ".." not in path.parts and "\\" not in name)


def _read_files(task_id: str, file: str, reads: Any) -> list[str]:
    if reads is None:
        return []
    if not isinstance(reads, list) or not all(_safe_file(r) for r in reads):
        raise FilePlanError(f"Task {task_id}: read_files must be a list of safe relative file paths.")
    if file in reads or len(set(reads)) != len(reads):
        raise FilePlanError(f"Task {task_id}: read_files must be unique and must not include the task's file.")
    return list(reads)


def validate_tasks(tasks: Any) -> list[dict[str, Any]]:
    if not isinstance(tasks, list) or not tasks:
        raise FilePlanError("A plan needs at least one file task.")
    seen, clean = set(), []
    for task in tasks:
        if not isinstance(task, dict):
            raise FilePlanError("Each file task must be an object.")
        task_id, file, text = task.get("task_id"), task.get("file"), task.get("task")
        if not isinstance(task_id, str) or not task_id.strip() or task_id in seen:
            raise FilePlanError(f"Task ids must be non-empty and unique: {task_id!r}")
        if not _safe_file(file):
            raise FilePlanError(f"Unsafe file path in task {task_id}")
        if not isinstance(text, str) or not text.strip():
            raise FilePlanError(f"Task {task_id} has no task text.")
        reads = _read_files(task_id, file, task.get("read_files"))
        try:
            cases = validate_cases(file, task.get("acceptance_cases"))
        except AcceptanceCaseError as exc:
            raise FilePlanError(f"Task {task_id}: {exc}") from exc
        seen.add(task_id)
        clean.append({"task_id": task_id, "file": file, "task": text.strip(), "read_files": reads,
                      "acceptance_cases": cases})
    return clean


def initial_state(plan: dict[str, Any]) -> PlanState:
    if plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        raise FilePlanError(f"Plan record version {plan.get('schema_version')!r} is not supported; "
                            f"expected {PLAN_SCHEMA_VERSION}.")
    return PlanState(plan_id=plan["plan_id"], tasks=[TaskState(**t) for t in validate_tasks(plan["tasks"])])


def _next_unverified(state: PlanState) -> Optional[TaskState]:
    return next((t for t in state.tasks if t.status != VERIFIED), None)


def _breaks_rules(state: PlanState, task: TaskState, event_id: int, event: dict[str, Any]) -> bool:
    action, evidence = event.get("action"), event.get("evidence_record_id")
    rule = ALLOWED.get(action)
    if rule is None or event.get("from") != task.status or rule[:2] != (event.get("from"), event.get("to")):
        return True
    if event.get("file") != task.file:
        return True
    if rule[2]:
        # Evidence must be recorded after the task became current and before this transition.
        if (type(evidence) is not int or evidence in state.consumed_evidence or task.current_since is None
                or not task.current_since < evidence < event_id):
            return True
    elif evidence is not None:
        return True
    if action in MAKES_CURRENT and state.current() is not None:
        return True
    if action == START and task is not _next_unverified(state):
        return True
    if action in (REOPEN, RECOVER) and not _text(event.get("reason")):
        return True
    return action == RECOVER and not _text(event.get("authorized_by"))


def apply(state: PlanState, event_id: int, event: dict[str, Any]) -> None:
    """Apply one stored transition; refuse a history that breaks the rules."""
    task = state.task(event.get("task_id"))
    if _breaks_rules(state, task, event_id, event):
        raise PlanTransitionError(f"Inconsistent history at record {event_id} for {task.task_id}")
    if event.get("evidence_record_id") is not None:
        state.consumed_evidence.add(event["evidence_record_id"])
    task.status = event["to"]
    if event["action"] in MAKES_CURRENT:
        task.current_since, task.attempts = event_id, 0
    elif event["action"] in (RETRY, FAIL):
        task.attempts += 1


EvidenceCheck = Callable[[dict[str, Any]], list[str]]


def binding_reasons(task: TaskState, evidence: dict[str, Any]) -> list[str]:
    """A verified record counts for this task only if it judged exactly the task's
    own acceptance cases for the task's file. A rejection never advances the plan."""
    if evidence.get("outcome") != OUTCOME_VERIFIED:
        return []
    verification = evidence.get("verification")
    if not isinstance(verification, dict) or verification.get("file") != task.file:
        return ["verification_not_for_this_file"]
    cases = verification.get("cases")
    judged = [{k: c.get(k) for k in CASE_FIELDS} for c in cases if isinstance(c, dict)] if isinstance(cases, list) else None
    if judged != task.acceptance_cases:
        return ["cases_not_planned"]
    return []


def check_evidence(event: dict[str, Any], evidence: Optional[dict[str, Any]], contract: EvidenceCheck,
                   task: TaskState) -> None:
    """A stored transition must point at the file_verification record that justifies it,
    and that record's outcome must follow from its own evidence."""
    expected = EVIDENCE_OUTCOME.get(event.get("action"))
    if expected is None:
        return
    if (not isinstance(evidence, dict) or evidence.get("task_id") != event.get("task_id")
            or evidence.get("file") != event.get("file") or evidence.get("outcome") != expected
            or event.get("outcome") != expected):
        raise PlanTransitionError(
            f"Transition for {event.get('task_id')} is not backed by its file_verification record.")
    reasons = contract(evidence) + binding_reasons(task, evidence)
    if reasons:
        raise PlanTransitionError(
            f"Evidence for {event.get('task_id')} does not support its outcome: {', '.join(reasons)}")


def replay(plan: dict[str, Any], events: list[tuple[int, dict[str, Any]]]) -> PlanState:
    state = initial_state(plan)
    for event_id, event in sorted(events, key=lambda item: item[0]):
        apply(state, event_id, event)
    return state


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _event(state: PlanState, task: TaskState, action: str, to: str, **extra: Any) -> dict[str, Any]:
    return {"plan_id": state.plan_id, "task_id": task.task_id, "file": task.file,
            "action": action, "from": task.status, "to": to, "evidence_record_id": None,
            "outcome": None, "attempt": task.attempts, "reason": None, "authorized_by": None, **extra}


def start_next(state: PlanState) -> dict[str, Any]:
    if state.status != PLAN_IN_PROGRESS:
        raise PlanTransitionError(f"Plan is {state.status}; nothing can start.")
    if state.current() is not None:
        raise PlanTransitionError(f"Task {state.current().task_id} is still current.")
    return _event(state, _next_unverified(state), START, CURRENT)


def conclude(state: PlanState, evidence_id: int, evidence: dict[str, Any], max_attempts: int,
             contract: EvidenceCheck) -> dict[str, Any]:
    """Decide the transition for the current task from one file_verification record."""
    task = state.current()
    if task is None:
        raise PlanTransitionError("No task is current.")
    if evidence.get("task_id") != task.task_id or evidence.get("file") != task.file:
        raise PlanTransitionError("Evidence belongs to a different task or file.")
    if evidence_id in state.consumed_evidence or task.current_since is None or evidence_id <= task.current_since:
        raise PlanTransitionError("Evidence is older than the current attempt or was already used.")
    outcome = evidence.get("outcome")
    reasons = contract(evidence) + binding_reasons(task, evidence)
    if reasons:
        raise PlanTransitionError(f"Evidence does not support its outcome: {', '.join(reasons)}")
    common = {"evidence_record_id": evidence_id, "outcome": outcome}
    if outcome == OUTCOME_VERIFIED:
        return _event(state, task, ACCEPT, VERIFIED, **common)
    if outcome == OUTCOME_REJECTED:
        if task.attempts + 1 >= max_attempts:
            return _event(state, task, FAIL, FAILED, **common)
        return _event(state, task, RETRY, CURRENT, **common)
    raise PlanTransitionError(f"Outcome {outcome!r} does not move the plan.")


def reopen(state: PlanState, task_id: str, reason: str) -> dict[str, Any]:
    if not _text(reason):
        raise PlanTransitionError("Reopening a task needs a reason.")
    if state.status == PLAN_FAILED or state.current() is not None:
        raise PlanTransitionError("A task can be reopened only when no task is current and the plan has not failed.")
    task = state.task(task_id)
    if task.status != VERIFIED:
        raise PlanTransitionError("Only a verified task can be reopened.")
    return _event(state, task, REOPEN, CURRENT, reason=_text(reason))


def recover(state: PlanState, task_id: str, reason: str, authorized_by: str) -> dict[str, Any]:
    """Make a failed task current again. Requires a reason and who authorized it."""
    if not _text(reason) or not _text(authorized_by):
        raise PlanTransitionError("Recovering a failed task needs a reason and who authorized it.")
    task = state.task(task_id)
    if task.status != FAILED:
        raise PlanTransitionError("Only a failed task can be recovered.")
    if state.current() is not None:
        raise PlanTransitionError("Another task is current.")
    return _event(state, task, RECOVER, CURRENT, reason=_text(reason), authorized_by=_text(authorized_by))
