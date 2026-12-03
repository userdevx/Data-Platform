from __future__ import annotations

from engine.application_generation.agent_dispatcher import (
    reconcile_agent_audit,
)


def valid_audit() -> dict:
    return {
        "exit_code": 0,
        "agent_execution_success": True,
        "timed_out": False,
        "config_integrity": True,
        "unexpected_changes": [],
        "edited_target_files": [
            "index.html",
            "app.js",
            "styles.css",
        ],
    }


def test_matching_successful_execution_evidence() -> None:
    result = reconcile_agent_audit(valid_audit(), 0)

    assert result["agent_execution_success"] is True
    assert result["adapter_process_exit_code"] == 0
    assert all(result["execution_integrity_checks"].values())


def test_nonzero_adapter_process_exit_fails_closed() -> None:
    result = reconcile_agent_audit(valid_audit(), 1)

    assert result["agent_execution_success"] is False
    assert result["adapter_process_exit_code"] == 1
    assert result["exit_code"] == 0
    assert result["execution_integrity_checks"]["process_exit_zero"] is False


def test_nonzero_audit_exit_fails_closed() -> None:
    audit = valid_audit()
    audit["exit_code"] = 1

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False
    assert result["execution_integrity_checks"]["audit_exit_zero"] is False


def test_timeout_fails_closed() -> None:
    audit = valid_audit()
    audit["timed_out"] = True

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False


def test_unexpected_file_change_fails_closed() -> None:
    audit = valid_audit()
    audit["unexpected_changes"] = ["unapproved.py"]

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False


def test_missing_execution_evidence_fails_closed() -> None:
    audit = valid_audit()
    del audit["config_integrity"]

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False


def test_missing_authorized_edits_fails_closed() -> None:
    audit = valid_audit()
    audit["edited_target_files"] = []

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False


def test_boolean_exit_code_is_not_accepted() -> None:
    audit = valid_audit()
    audit["exit_code"] = False

    result = reconcile_agent_audit(audit, 0)

    assert result["agent_execution_success"] is False
