"""Deterministic checks of the architecture contract. No model is used and
no generated or reference application code is executed here; the
reference application's own tests run only inside gVisor."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from engine.application_generation.architecture_contract import (
    AGENT_CONSTRAINTS,
    DATA_ENGINE_FILES,
    VENDOR_ROOT,
    assemble_reference,
    check_workspace,
    validate_plan,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _plan(**overrides):
    plan = {
        "file_tree": [
            "backend/server.py", "backend/api.py", "backend/auth.py", "persistence/store.py",
            "frontend/index.html", "frontend/src/api.js", "frontend/src/router.js",
            "frontend/src/components/WorkoutsView.js", "tests/test_integration.py",
        ],
        "components": [{
            "requirement": "Record miles ran",
            "routes": ["POST /api/records", "GET /api/records"],
            "frontend_modules": ["frontend/src/components/WorkoutsView.js"],
            "records": [{"category": "fitness", "data_type": "distance", "unit": "mi"}],
        }],
    }
    plan.update(overrides)
    return plan


def _component(**changes):
    base = dict(_plan()["components"][0])
    base.update(changes)
    return [base]


@pytest.fixture()
def reference(tmp_path):
    workspace = tmp_path / "app"
    assemble_reference(PROJECT_ROOT, workspace)
    return workspace


def test_valid_plan_is_accepted():
    result = validate_plan(_plan())
    assert result["routes"] == ["GET /api/records", "POST /api/records"]
    assert result["records"] == [{"category": "fitness", "data_type": "distance", "unit": "mi"}]


@pytest.mark.parametrize("change, message", [
    ({"file_tree": ["index.html"]}, "required layer backend/"),
    ({"file_tree": ["frontend/index.html", "backend/a.py", "persistence/store.py", "tests/test_a.py"]}, "separate modules"),
    ({"components": []}, "one entry per functional requirement"),
    ({"components": _component(routes=["fetch stuff"])}, "route must look like"),
    ({"components": _component(frontend_modules=["frontend/src/missing.js"])}, "not in file_tree"),
    ({"components": _component(records=[])}, "no Data Engine record shape"),
    ({"components": _component(records=[{"category": "Fitness", "data_type": "distance", "unit": "mi"}])}, "record shape needs"),
])
def test_invalid_plans_are_rejected(change, message):
    with pytest.raises(ValueError, match=message):
        validate_plan(_plan(**change))


@pytest.mark.parametrize("extra, message", [
    ("../escape.py", "Unsafe path"),
    (f"{VENDOR_ROOT}/engine/models.py", "owned by DataWorc"),
    ("_dataworc_tests.py", "owned by DataWorc"),
    ("persistence/app.sqlite3", "Database files are not permitted"),
])
def test_forbidden_paths_are_rejected(extra, message):
    plan = _plan()
    plan["file_tree"] = plan["file_tree"] + [extra]
    with pytest.raises(ValueError, match=message):
        validate_plan(plan)


def test_reference_architecture_passes_its_own_contract(reference):
    assert check_workspace(reference) == []


def test_reference_uses_the_platform_data_engine_byte_for_byte(reference):
    for relative in DATA_ENGINE_FILES:
        vendored = reference / VENDOR_ROOT / relative
        assert hashlib.sha256(vendored.read_bytes()).digest() == hashlib.sha256((PROJECT_ROOT / relative).read_bytes()).digest()


def test_altered_data_engine_is_detected(reference):
    target = reference / VENDOR_ROOT / "engine/storage/json_backend.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    assert any("Data Engine file altered" in p for p in check_workspace(reference))


@pytest.mark.parametrize("path, content, message", [
    ("persistence/db.py", "import sqlite3\n", "database other than the Data Engine"),
    ("backend/cache.py", "import pickle\n", "database other than the Data Engine"),
    ("backend/extra.py", "import flask\n", "non-standard packages"),
    ("frontend/src/state.js", "localStorage.setItem('records', '[]');\n", "browser storage"),
    ("persistence/app.db", "", "database file"),
])
def test_forbidden_persistence_is_reported(reference, path, content, message):
    (reference / path).write_text(content, encoding="utf-8")
    assert any(message in p for p in check_workspace(reference))


def test_single_file_application_is_reported(tmp_path):
    (tmp_path / "index.html").write_text("<script>\n" + "let x = 1;\n" * 10 + "</script>", encoding="utf-8")
    problems = check_workspace(tmp_path)
    assert any("Missing layer backend/" in p for p in problems)
    assert any("Data Engine is not installed" in p for p in problems)


def test_agent_constraints_replace_single_file_rules():
    assert "never a single index.html" in AGENT_CONSTRAINTS
    assert "Data Engine" in AGENT_CONSTRAINTS and "SQLite" in AGENT_CONSTRAINTS
    assert "client-side state" not in AGENT_CONSTRAINTS
