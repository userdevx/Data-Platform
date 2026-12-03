"""Deterministic checks of file plan state in the Data Engine.

Evidence records here are built with the real file_verification code but
without a model or sandbox run; they exercise the plan rules only. The real
Aider run is verified separately, and real gVisor evidence in part 4."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
from pathlib import Path

import pytest

from engine.application_engineering import file_plan_state as rules
from engine.application_engineering.atomic_append import AtomicAppendUnavailable
from engine.application_engineering.file_plan import FilePlan
from engine.application_engineering.file_plan_settings import SETTINGS_PATH, FilePlanError, load_settings
from engine.application_engineering.file_verification import build_value, write_record
from engine.application_engineering.file_verification_settings import load_settings as load_fv
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend
from engine.application_engineering.stage_evidence import index_runs, run_reasons
from tests.application_engineering.acceptance_evidence import passing_evidence, write_runs

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = load_settings(ROOT)
FV = load_fv(ROOT)
AFTER_SHA = hashlib.sha256(b"code").hexdigest()
TASKS = [
    {"task_id": "t1", "file": "app/a.py", "task": "Write a.", "read_files": ["app/contract.py"],
     "acceptance_cases": [{"case_id": "a1", "function": "a", "args": [1], "kwargs": {}, "expected": 2}]},
    {"task_id": "t2", "file": "app/b.py", "task": "Write b.", "read_files": ["app/a.py"],
     "acceptance_cases": [{"case_id": "b1", "function": "b", "args": [], "kwargs": {"n": 2}, "expected": [2]}]},
]
PLANNED = {t["task_id"]: (t["file"], t["acceptance_cases"]) for t in TASKS}
ONE_CASE = [{"case_id": "c", "function": "f", "expected": 1}]


def open_store(path):
    query = QueryService(LocalJsonStorageBackend(str(path)))
    return query, DataEngineRecordWriter(query_service=query)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "evidence.json"


@pytest.fixture
def store(path):
    return open_store(path)


@pytest.fixture
def plan(store):
    return FilePlan.create(ROOT, store[0], "plan-1", TASKS)


def sandbox_proof(task_id="t1", file=None, cases=None):
    """Evidence of the task's cases passing, in the shape the sandbox run records, for AFTER_SHA."""
    planned_file, planned_cases = PLANNED.get(task_id, PLANNED["t1"])
    return passing_evidence(FV, file or planned_file, AFTER_SHA, planned_cases if cases is None else cases)


def evidence(store, task_id, file, outcome, cases=None):
    """A file_verification record with the given outcome, built by the real record code."""
    audit = {"passed": outcome != "rejected", "before_sha256": None, "after_sha256": AFTER_SHA}
    verification = sandbox_proof(task_id, file, cases) if outcome == "verified" else None
    value = build_value(task_id=task_id, file=file, agent_result={}, diff_audit=audit,
                        settings=FV, verification=verification)
    assert value["outcome"] == outcome
    return record(store, value)


def record(store, value, runs=True):
    """Write a file_verification record, after the runtime's stage records for its runs."""
    if runs:
        write_runs(store[1], value.get("verification"))
    return write_record(store[1], value, FV)


def forged(store, value, identity=None):
    """Write a record directly, bypassing the plan, as a corrupt or hostile writer would."""
    identity = identity or SETTINGS.transition_record
    return store[1].write(source=identity["source"], category=identity["category"],
                          data_type=identity["data_type"], unit=identity["unit"], value=value)


def transitions(store):
    return [r for r in store[0].get_all_records() if r["data_type"] == SETTINGS.transition_record["data_type"]]


def statuses(plan):
    return [t.status for t in plan.state().tasks]


def test_record_identities_come_from_configuration():
    config = json.loads((ROOT / SETTINGS_PATH).read_text())
    assert SETTINGS.plan_record == config["plan_record"]
    assert SETTINGS.transition_record == config["transition_record"]


@pytest.mark.parametrize("change", [
    lambda d: d.update(schema_version=2), lambda d: d.update(max_attempts_per_task=0),
    lambda d: d.pop("plan_record"), lambda d: d.update(transition_record=d["plan_record"]),
])
def test_invalid_configuration_fails_closed(tmp_path, change):
    document = json.loads((ROOT / SETTINGS_PATH).read_text())
    change(document)
    (tmp_path / SETTINGS_PATH).parent.mkdir(parents=True)
    (tmp_path / SETTINGS_PATH).write_text(json.dumps(document))
    with pytest.raises(FilePlanError):
        load_settings(tmp_path)


def with_cases(task):
    """A task given a valid acceptance case, so it is refused only for the fault under test."""
    return {"acceptance_cases": ONE_CASE, **task} if isinstance(task, dict) else task


@pytest.mark.parametrize("tasks", [
    [], [{"task_id": "t", "file": "a.py", "task": " "}],
    [{"task_id": "t", "file": "../a.py", "task": "x"}], [{"task_id": "t", "file": "/a.py", "task": "x"}],
    [{"task_id": "t", "file": "a.py", "task": "x"}, {"task_id": "t", "file": "b.py", "task": "x"}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": ["a.py"]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": "abc"}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": ["b.py", "b.py"]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": ["../b.py"]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": [3]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "read_files": {"b.py": 1}}],
    [{"task_id": "t", "file": "app/a.py", "task": "x", "read_files": ["app/./a.py"]}],
    [{"task_id": "t", "file": "app/a.py", "task": "x", "read_files": ["./app/a.py"]}],
    [{"task_id": "t", "file": "app//a.py", "task": "x"}],
    [{"task_id": "t", "file": "app/a.py/", "task": "x"}],
    [{"task_id": "t", "file": " app/a.py", "task": "x"}],
    [{"task_id": "t", "file": ".", "task": "x"}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": []}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": None}],
    [{"task_id": "t", "file": "page.html", "task": "x"}],
    [{"task_id": "t", "file": "app/my-page.py", "task": "x"}],
    [{"task_id": "t", "file": "json.py", "task": "x"}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{"case_id": "c", "function": "f"}]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{"case_id": "c", "function": "f()", "expected": 1}]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{"case_id": " ", "function": "f", "expected": 1}]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": ONE_CASE + ONE_CASE}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{**ONE_CASE[0], "args": "x"}]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{**ONE_CASE[0], "expected": float("nan")}]}],
    [{"task_id": "t", "file": "a.py", "task": "x", "acceptance_cases": [{**ONE_CASE[0], "extra": 1}]}],
])
def test_invalid_plans_are_refused(store, tasks):
    with pytest.raises(FilePlanError):
        FilePlan.create(ROOT, store[0], "plan-x", [with_cases(t) for t in tasks])
    assert store[0].get_all_records() == []


def test_new_plan_is_stored_once_with_all_tasks_pending(store, plan):
    (record,) = [r for r in store[0].get_all_records() if r["data_type"] == "file_plan"]
    assert {k: record[k] for k in SETTINGS.plan_record} == SETTINGS.plan_record
    assert "sensor_type" not in json.dumps(record)
    assert statuses(plan) == ["pending", "pending"] and plan.state().status == "in_progress"
    with pytest.raises(FilePlanError):
        FilePlan.create(ROOT, store[0], "plan-1", TASKS)


def test_store_without_atomic_append_is_refused():
    class Plain:
        backend = object()
    with pytest.raises(AtomicAppendUnavailable):
        FilePlan.create(ROOT, Plain(), "plan-1", TASKS)


def test_tasks_start_one_at_a_time_in_plan_order(plan):
    assert plan.start_next().task_id == "t1"
    with pytest.raises(rules.PlanTransitionError):
        plan.start_next()


def test_no_evidence_does_not_advance(store, plan):
    plan.start_next()
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"] and len(transitions(store)) == 1


def test_awaiting_verification_does_not_advance(store, plan):
    plan.start_next()
    evidence(store, "t1", "app/a.py", "awaiting_verification")
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"] and len(transitions(store)) == 1


def test_verified_evidence_advances_to_the_next_file(store, plan):
    plan.start_next()
    evidence(store, "t1", "app/a.py", "verified")
    assert statuses(plan) == ["current", "pending"]
    plan.conclude_current()
    assert statuses(plan) == ["verified", "pending"]
    assert plan.start_next().task_id == "t2"


def test_verified_record_without_sandbox_evidence_cannot_advance(store, plan):
    plan.start_next()
    weak = build_value(task_id="t1", file="app/a.py", agent_result={}, settings=FV,
                       diff_audit={"passed": True, "after_sha256": AFTER_SHA}, verification=sandbox_proof())
    weak["verification"]["cases"][0]["step"]["runtime_kind"] = "podman"
    record(store, weak)  # outcome claims "verified"; the evidence says otherwise
    with pytest.raises(rules.PlanTransitionError, match="does not support its outcome"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"]


def claimed(store, **changes):
    """A record built by the real code as verified, then altered as a corrupt writer would."""
    value = build_value(task_id="t1", file="app/a.py", agent_result={}, settings=FV,
                        diff_audit={"passed": True, "before_sha256": None, "after_sha256": AFTER_SHA},
                        verification=sandbox_proof())
    for key, change in changes.items():
        value[key] = change(value[key])
    return record(store, value)


@pytest.mark.parametrize("changes", [
    {"diff_audit": lambda a: {**a, "passed": False, "reasons": ["unauthorized_changes"]}},
    {"after_sha256": lambda _: "0" * 64},
    {"before_sha256": lambda _: "0" * 64},
])
def test_verified_claim_without_a_passing_change_audit_cannot_advance(store, plan, changes):
    """Reviewer case: a record says verified while its own change audit failed."""
    plan.start_next()
    claimed(store, **changes)
    with pytest.raises(rules.PlanTransitionError, match="does not support its outcome"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"]


def test_replay_refuses_a_transition_backed_by_a_failed_change_audit(store, plan):
    plan.start_next()
    bad = claimed(store, diff_audit=lambda a: {**a, "passed": False, "reasons": ["unauthorized_changes"]})
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                   "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": bad["id"]})
    with pytest.raises(rules.PlanTransitionError, match="does not support its outcome"):
        plan.state()


def test_rejected_claim_must_also_follow_from_its_evidence(store, plan):
    plan.start_next()
    claimed(store, outcome=lambda _: "rejected")  # the evidence says verified
    with pytest.raises(rules.PlanTransitionError, match="does not support its outcome"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"]


def test_stale_evidence_in_a_stored_history_is_refused(store, plan):
    """Reviewer case: verified record 2, start record 3, transition 4 uses record 2."""
    stale = evidence(store, "t1", "app/a.py", "verified")
    plan.start_next()
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                   "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": stale["id"]})
    with pytest.raises(rules.PlanTransitionError, match="Inconsistent history"):
        plan.state()


def test_evidence_recorded_after_its_transition_is_refused(store, plan):
    plan.start_next()
    claim = forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                           "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": 99})
    later = evidence(store, "t1", "app/a.py", "verified")
    assert later["id"] > claim["id"]
    records = store[0].get_all_records()
    for record in records:
        if record["id"] == claim["id"]:
            record["value"]["evidence_record_id"] = later["id"]
    store[0].backend.save_records(records)
    with pytest.raises(rules.PlanTransitionError, match="Inconsistent history"):
        plan.state()


def test_evidence_from_before_the_attempt_is_never_used(store, plan):
    evidence(store, "t1", "app/a.py", "verified")
    plan.start_next()
    with pytest.raises(rules.PlanTransitionError):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"]


def test_used_evidence_cannot_verify_a_reopened_task(store, plan):
    plan.start_next()
    evidence(store, "t1", "app/a.py", "verified")
    plan.conclude_current()
    assert plan.reopen("t1", "integration test failed").task_id == "t1"
    with pytest.raises(rules.PlanTransitionError):
        plan.conclude_current()
    evidence(store, "t1", "app/a.py", "verified")
    plan.conclude_current()
    assert statuses(plan) == ["verified", "pending"]


def test_evidence_for_another_file_is_refused(store, plan):
    plan.start_next()
    evidence(store, "t1", "app/other.py", "verified")
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()
    evidence(store, "t1", "app/other.py", "rejected")
    with pytest.raises(rules.PlanTransitionError, match="different task or file"):
        plan.conclude_current()


def test_two_decisive_records_are_ambiguous(store, plan):
    plan.start_next()
    evidence(store, "t1", "app/a.py", "verified")
    evidence(store, "t1", "app/a.py", "rejected")
    with pytest.raises(rules.PlanTransitionError, match="found 2"):
        plan.conclude_current()


def fail_task(store, plan, task_id="t1", file="app/a.py"):
    for _ in range(SETTINGS.max_attempts_per_task):
        evidence(store, task_id, file, "rejected")
        state = plan.conclude_current()
    return state


def test_rejections_retry_then_stop_the_plan_without_discarding_it(store, plan):
    plan.start_next()
    for attempt in range(1, SETTINGS.max_attempts_per_task):
        evidence(store, "t1", "app/a.py", "rejected")
        state = plan.conclude_current()
        assert state.task("t1").status == "current" and state.task("t1").attempts == attempt
    evidence(store, "t1", "app/a.py", "rejected")
    state = plan.conclude_current()
    assert state.task("t1").status == "failed" and state.status == "failed"
    with pytest.raises(rules.PlanTransitionError):
        plan.start_next()
    assert statuses(plan) == ["failed", "pending"]
    assert len([t for t in transitions(store) if t["value"]["action"] == "rejected"]) == SETTINGS.max_attempts_per_task - 1


def test_failed_task_is_recovered_only_explicitly(store, plan):
    plan.start_next()
    fail_task(store, plan)
    with pytest.raises(rules.PlanTransitionError):
        plan.recover("t1", "model updated", " ")
    with pytest.raises(rules.PlanTransitionError):
        plan.recover("t2", "wrong task", "operator")
    task = plan.recover("t1", "model updated", "operator")
    assert task.task_id == "t1" and task.attempts == 0 and plan.state().status == "in_progress"
    assert statuses(plan) == ["current", "pending"]
    evidence(store, "t1", "app/a.py", "verified")
    plan.conclude_current()
    assert statuses(plan) == ["verified", "pending"]


def test_reopen_needs_a_reason_and_a_verified_task(store, plan):
    plan.start_next()
    with pytest.raises(rules.PlanTransitionError):
        plan.reopen("t1", "not verified yet")
    evidence(store, "t1", "app/a.py", "verified")
    plan.conclude_current()
    with pytest.raises(rules.PlanTransitionError):
        plan.reopen("t1", " ")


def test_plan_completes_only_when_every_task_is_verified(store, plan):
    for task_id, file in (("t1", "app/a.py"), ("t2", "app/b.py")):
        plan.start_next()
        evidence(store, task_id, file, "verified")
        plan.conclude_current()
    assert plan.state().status == "complete"
    with pytest.raises(rules.PlanTransitionError):
        plan.start_next()


def test_restart_reconstructs_the_same_state(path, store, plan):
    plan.start_next()
    evidence(store, "t1", "app/a.py", "rejected")
    plan.conclude_current()
    before = plan.state()
    reopened = FilePlan(ROOT, open_store(path)[0], "plan-1").state()
    assert [(t.task_id, t.status, t.attempts, t.current_since) for t in reopened.tasks] == \
           [(t.task_id, t.status, t.attempts, t.current_since) for t in before.tasks]
    assert reopened.consumed_evidence == before.consumed_evidence


@pytest.mark.parametrize("event", [
    {"action": "start", "from": "pending", "to": "verified"},
    {"action": "verified", "from": "pending", "to": "verified", "evidence_record_id": 1},
    {"action": "approve", "from": "pending", "to": "current"},
    {"task_id": "t2", "action": "start", "from": "pending", "to": "current"},
    {"action": "start", "from": "pending", "to": "current", "file": "app/other.py"},
    {"action": "recover", "from": "pending", "to": "current", "reason": "r", "authorized_by": "o"},
])
def test_forged_transitions_are_refused(store, plan, event):
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", **event})
    with pytest.raises(rules.PlanTransitionError, match="Inconsistent history|not backed"):
        plan.state()


def test_transition_must_be_backed_by_its_evidence(store, plan):
    plan.start_next()
    rejected = evidence(store, "t1", "app/a.py", "rejected")
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                   "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": rejected["id"]})
    with pytest.raises(rules.PlanTransitionError, match="not backed"):
        plan.state()


def test_task_ids_are_unique_across_plans(store, plan):
    with pytest.raises(FilePlanError, match="already used"):
        FilePlan.create(ROOT, store[0], "plan-2", TASKS)


def test_plans_do_not_see_each_other(store, plan):
    other = FilePlan.create(ROOT, store[0], "plan-2", [dict(t, task_id="p2-" + t["task_id"]) for t in TASKS])
    plan.start_next()
    assert [t.status for t in other.state().tasks] == ["pending", "pending"]
    assert [t.status for t in plan.state().tasks] == ["current", "pending"]


def _race(path, action, barrier, results):
    query, _ = open_store(path)
    plan = FilePlan(ROOT, query, "plan-1")
    barrier.wait()
    try:
        getattr(plan, action)()
        results.put("ok")
    except rules.PlanTransitionError:
        results.put("refused")


@pytest.mark.parametrize("action", ["start_next", "conclude_current"])
def test_concurrent_processes_make_one_transition(path, store, plan, action):
    if action == "conclude_current":
        plan.start_next()
        evidence(store, "t1", "app/a.py", "verified")
    before = len(transitions(store))
    context = multiprocessing.get_context("fork")
    barrier, results = context.Barrier(4), context.Queue()
    workers = [context.Process(target=_race, args=(path, action, barrier, results)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    outcomes = sorted(results.get(timeout=5) for _ in workers)
    assert outcomes == ["ok", "refused", "refused", "refused"]
    assert len(transitions(store)) == before + 1
    plan.state()  # the stored history is still valid


def test_plan_record_carries_its_schema_version(store, plan):
    (record,) = [r for r in store[0].get_all_records() if r["data_type"] == "file_plan"]
    assert record["value"]["schema_version"] == rules.PLAN_SCHEMA_VERSION
    assert record["value"]["tasks"][0]["acceptance_cases"] == TASKS[0]["acceptance_cases"]


def test_plan_records_of_another_version_are_refused_not_reinterpreted(store):
    forged(store, {"plan_id": "old", "tasks": [{"task_id": "o1", "file": "a.py", "task": "x"}]},
           SETTINGS.plan_record)
    with pytest.raises(FilePlanError, match="version"):
        FilePlan(ROOT, store[0], "old").state()


def test_expected_values_stay_in_the_plan(plan):
    assert plan.state().task("t2").acceptance_cases == [
        {"case_id": "b1", "function": "b", "args": [], "kwargs": {"n": 2}, "expected": [2]}]


@pytest.mark.parametrize("kwargs", [
    {"cases": [{"case_id": "x", "function": "a", "args": [1], "kwargs": {}, "expected": 2}]},
    {"cases": [{"case_id": "a1", "function": "a", "args": [1], "kwargs": {}, "expected": 3}]},
    {"file": "app/b.py"},
])
def test_verified_record_for_other_cases_or_file_cannot_advance(store, plan, kwargs):
    """Passing evidence for anything but the task's own cases on its own file is not evidence."""
    plan.start_next()
    value = build_value(task_id="t1", file="app/a.py", agent_result={}, settings=FV,
                        diff_audit={"passed": True, "before_sha256": None, "after_sha256": AFTER_SHA},
                        verification=sandbox_proof("t1", **kwargs))
    record(store, value)
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()
    with pytest.raises(rules.PlanTransitionError, match="cases_not_planned|not_for_this_file|does not support"):
        rules.conclude(plan.state(), 10**6, value, SETTINGS.max_attempts_per_task, plan._contract)
    evidence(store, "t1", "app/a.py", "verified")
    plan.conclude_current()
    assert statuses(plan) == ["verified", "pending"]


def test_replay_refuses_a_transition_verified_by_other_cases(store, plan):
    plan.start_next()
    other = evidence(store, "t1", "app/a.py", "verified", cases=TASKS[1]["acceptance_cases"])
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                   "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": other["id"]})
    with pytest.raises(rules.PlanTransitionError, match="cases_not_planned"):
        plan.state()


def verified_value(**changes):
    value = build_value(task_id="t1", file="app/a.py", agent_result={}, settings=FV,
                        diff_audit={"passed": True, "before_sha256": None, "after_sha256": AFTER_SHA},
                        verification=sandbox_proof())
    value.update(changes)
    return value


def test_verified_evidence_without_recorded_runs_is_not_evidence(store, plan):
    """A record reporting runs the runtime never recorded cannot advance the plan."""
    plan.start_next()
    record(store, verified_value(), runs=False)
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()
    assert statuses(plan) == ["current", "pending"]


@pytest.mark.parametrize("change", [
    lambda run: run.update(stdout="DATAWORC_ACCEPTANCE_RESULT {\"ok\": true, \"value\": 3}\n"),
    lambda run: run.update(exit_code=1),
    lambda run: run.update(runtime_kind="podman"),
    lambda run: run.update(requirement_id="another-case"),
])
def test_a_recorded_run_must_match_the_reported_run(store, plan, change):
    plan.start_next()
    value = verified_value()
    case = value["verification"]["cases"][0]
    run = {"application_id": "test-app", "requirement_id": case["case_id"], **case["step"]}
    change(run)
    forged(store, run, {"source": "application_engineering", "category": "application_engineering",
                        "data_type": "test_result", "unit": "record"})
    record(store, value, runs=False)
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()


def test_a_run_recorded_after_its_evidence_does_not_back_it(store, plan):
    plan.start_next()
    value = verified_value()
    stored = record(store, value, runs=False)
    write_runs(store[1], value["verification"])
    assert run_reasons(value, stored["id"], index_runs(store[0].get_all_records())) == ["case_a1_run_not_recorded"]
    with pytest.raises(rules.PlanTransitionError, match="does not advance"):
        plan.conclude_current()


def test_replay_refuses_a_transition_backed_by_unrecorded_runs(store, plan):
    plan.start_next()
    unbacked = record(store, verified_value(), runs=False)
    forged(store, {"plan_id": "plan-1", "task_id": "t1", "file": "app/a.py", "action": "verified",
                   "from": "current", "to": "verified", "outcome": "verified", "evidence_record_id": unbacked["id"]})
    with pytest.raises(rules.PlanTransitionError, match="run_not_recorded"):
        plan.state()
