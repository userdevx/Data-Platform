"""File plans stored in the Data Engine.

DataWorc owns the plan: the plan record and every transition are Data
Engine records, and the current state is replayed from them each time, so
a restarted coordinator reconstructs the same state. Every change is
decided and appended inside one store transaction (atomic_append), from
the records as they are at that moment. Evidence for a transition is read
from the Data Engine, never taken from the caller."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from engine.application_engineering import file_plan_state as rules
from engine.application_engineering.atomic_append import atomic_append
from engine.application_engineering.file_plan_settings import FilePlanError, load_settings
from engine.application_engineering.file_verification import evidence_reasons, matching
from engine.application_engineering.file_verification_settings import load_settings as load_verification_settings
from engine.application_engineering.stage_evidence import index_runs, run_reasons


def _is(stored: dict[str, Any], identity: dict[str, str]) -> bool:
    return all(stored.get(k) == v for k, v in identity.items()) and isinstance(stored.get("value"), dict)


class FilePlan:
    def __init__(self, project_root: Path, query: Any, plan_id: str) -> None:
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise FilePlanError("A plan id is required.")
        self.settings = load_settings(project_root)
        self.verification = load_verification_settings(project_root)
        self.query, self.plan_id = query, plan_id

    @classmethod
    def create(cls, project_root: Path, query: Any, plan_id: str, tasks: list[dict]) -> "FilePlan":
        plan = cls(project_root, query, plan_id)
        clean = rules.validate_tasks(tasks)

        def decide(records: list[dict[str, Any]]) -> list:
            plans = [r for r in records if _is(r, plan.settings.plan_record)]
            if any(r["value"].get("plan_id") == plan_id for r in plans):
                raise FilePlanError(f"Plan already exists: {plan_id}")
            # file_verification records are found by task id, so task ids are unique across plans.
            taken = {t.get("task_id") for r in plans for t in r["value"].get("tasks") or [] if isinstance(t, dict)}
            reused = sorted(t["task_id"] for t in clean if t["task_id"] in taken)
            if reused:
                raise FilePlanError(f"Task ids already used in this store: {reused}")
            return [(plan.settings.plan_record,
                     {"schema_version": rules.PLAN_SCHEMA_VERSION, "plan_id": plan_id, "tasks": clean})]

        atomic_append(query, decide)
        return plan

    def _contract(self, evidence: dict[str, Any]) -> list[str]:
        return evidence_reasons(evidence, self.verification)

    def _backed_contract(self, evidence_id: Any, runs: dict) -> Callable[[dict[str, Any]], list[str]]:
        """The contract for one stored record: its evidence must support its outcome,
        and a verified record's runs must be the runtime's own recorded runs."""
        return lambda evidence: self._contract(evidence) + run_reasons(evidence, evidence_id, runs)

    def _mine(self, records: list[dict[str, Any]], identity: dict[str, str]) -> list[dict[str, Any]]:
        return [r for r in records if _is(r, identity) and r["value"].get("plan_id") == self.plan_id]

    def _state_from(self, records: list[dict[str, Any]]) -> rules.PlanState:
        plans = self._mine(records, self.settings.plan_record)
        if len(plans) != 1:
            raise FilePlanError(f"Expected one plan record for {self.plan_id}, found {len(plans)}.")
        by_id = {r.get("id"): r for r in records}
        runs = index_runs(records)
        planned = rules.initial_state(plans[0]["value"])
        events = [(r["id"], r["value"]) for r in self._mine(records, self.settings.transition_record)]
        for _, event in events:
            stored = by_id.get(event.get("evidence_record_id"))
            evidence = stored.get("value") if isinstance(stored, dict) and _is(stored, self.verification.record) else None
            rules.check_evidence(event, evidence, self._backed_contract(event.get("evidence_record_id"), runs),
                                 planned.task(event.get("task_id")))
        return rules.replay(plans[0]["value"], events)

    def state(self) -> rules.PlanState:
        """Replay the plan from its Data Engine records, checking each transition's evidence."""
        return self._state_from(self.query.get_all_records())

    def _transition(self, decide: Callable[[rules.PlanState, list], dict[str, Any]]) -> rules.PlanState:
        """Decide one transition from the current records and append it, atomically."""
        def operation(records: list[dict[str, Any]]) -> list:
            return [(self.settings.transition_record, decide(self._state_from(records), records))]

        atomic_append(self.query, operation)
        return self.state()

    def start_next(self) -> rules.TaskState:
        return self._transition(lambda state, records: rules.start_next(state)).current()

    def conclude_current(self) -> rules.PlanState:
        """Move the current task using its one new verified or rejected file_verification record."""
        def decide(state: rules.PlanState, records: list) -> dict[str, Any]:
            task = state.current()
            if task is None:
                raise rules.PlanTransitionError("No task is current.")
            # A verified record for other cases or another file, or for runs the runtime
            # never recorded, is not evidence for this task.
            runs = index_runs(records)
            fresh = [r for r in matching(records, task.task_id, self.verification)
                     if r["id"] > (task.current_since or 0) and r["id"] not in state.consumed_evidence
                     and r["value"].get("outcome") in rules.DECISIVE_OUTCOMES
                     and not rules.binding_reasons(task, r["value"])
                     and not run_reasons(r["value"], r["id"], runs)]
            if not fresh:
                raise rules.PlanTransitionError(
                    f"No verified or rejected file_verification record for {task.task_id}; the plan does not advance.")
            if len(fresh) != 1:
                raise rules.PlanTransitionError(
                    f"Expected one decisive file_verification record for {task.task_id}, found {len(fresh)}.")
            return rules.conclude(state, fresh[0]["id"], fresh[0]["value"], self.settings.max_attempts_per_task,
                                  self._backed_contract(fresh[0]["id"], runs))

        return self._transition(decide)

    def reopen(self, task_id: str, reason: str) -> rules.TaskState:
        return self._transition(lambda state, records: rules.reopen(state, task_id, reason)).current()

    def recover(self, task_id: str, reason: str, authorized_by: str) -> rules.TaskState:
        return self._transition(lambda state, records: rules.recover(state, task_id, reason, authorized_by)).current()
