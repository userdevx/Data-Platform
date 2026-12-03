"""Multi-component architecture contract for generated applications.

A generated application is a modular project: backend/ (REST API with
authentication), frontend/ (separate ES modules), persistence/ (the
Data Engine as the only store) and tests/ (integration tests run in
gVisor). This module only reads files; it never executes generated code.

The Data Engine storage code is installed into each application by
DataWorc (install_data_engine), byte-for-byte from this platform and
pinned by hash. The coding agent may not edit it or the test harness.
"""

from __future__ import annotations

import ast
import hashlib
import re
import shutil
import sys
from pathlib import Path
from typing import Any

REFERENCE_ARCHITECTURE = Path(__file__).resolve().parent / "architectures" / "fullstack-dataengine"
REQUIRED_LAYERS = ("backend/", "frontend/", "persistence/", "tests/")
VENDOR_ROOT = "persistence/vendor"
HARNESS = "_dataworc_tests.py"
DATA_ENGINE_MANIFEST = f"{VENDOR_ROOT}/DATA_ENGINE.sha256"

# Platform Data Engine files copied into every application (stdlib only).
DATA_ENGINE_FILES = (
    "engine/exceptions.py",
    "engine/models.py",
    "engine/validation.py",
    "engine/storage/__init__.py",
    "engine/storage/base.py",
    "engine/storage/json_backend.py",
)

ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE) (/api/[A-Za-z0-9_./{}-]*)$")
NAME = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
BROWSER_DATABASES = re.compile(r"\blocalStorage\b|\bindexedDB\b|\bIDBDatabase\b|\bopenDatabase\b")
OTHER_DATABASES = re.compile(
    r"\bsqlite3?\b|CREATE\s+TABLE|\bpsycopg2?\b|\bsqlalchemy\b|\bpymongo\b|\bredis\b|\bshelve\b|\bdbm\b|\bpickle\b|\bmysql\b|\bduckdb\b",
    re.I,
)
DATABASE_FILE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".mdb", ".duckdb"}
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)
MAX_INLINE_SCRIPT_LINES = 5
LOCAL_PACKAGES = {"backend", "persistence", "engine", "tests"}

AGENT_CONSTRAINTS = (
    "Architecture rules (strict):\n"
    "- Build a modular multi-file project, never a single index.html or one-file script.\n"
    "- backend/: Python standard-library HTTP server with REST endpoints under /api and "
    "token authentication (backend/auth.py). It also serves the frontend.\n"
    "- persistence/: ALL application state is stored in the Data Engine through "
    "persistence/store.py (append, current, delete). Every record has source, category, "
    "data_type, value and unit. Do not use SQLite, any other database, pickle, shelve or "
    "plain JSON files for application data.\n"
    "- frontend/: separate ES module files (components, router, typed API client in "
    "frontend/src/api.js). Never use localStorage or IndexedDB for application data; the "
    "browser keeps only the session token in sessionStorage.\n"
    "- Uploaded files are stored by the backend in managed storage with their metadata "
    "as Data Engine records.\n"
    "- tests/: unittest integration tests that start backend/server.py, call the API, "
    "restart the server and prove the data persisted.\n"
    "- Python standard library only; no package installs, no network services.\n"
    f"- Never edit {VENDOR_ROOT}/ or {HARNESS}; they belong to DataWorc.\n"
    "- Only files listed in the approved plan may be created or changed.\n"
)


def _protected(path: str) -> bool:
    return path == HARNESS or path.startswith(VENDOR_ROOT + "/") or path == VENDOR_ROOT


def validate_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Check an architecture plan: a file tree plus a component manifest that
    maps every requirement to API routes, frontend modules and Data Engine
    record shapes ({category, data_type, unit})."""

    errors: list[str] = []
    tree = plan.get("file_tree")
    components = plan.get("components")

    if not isinstance(tree, list) or not tree or not all(isinstance(p, str) and p.strip() for p in tree):
        raise ValueError("Plan requires file_tree: a list of relative paths.")
    paths = [p.strip() for p in tree]

    for path in paths:
        parts = Path(path).parts
        if Path(path).is_absolute() or ".." in parts or ".git" in parts or "\\" in path:
            errors.append(f"Unsafe path: {path}")
        elif _protected(path):
            errors.append(f"Path is owned by DataWorc: {path}")
        elif Path(path).suffix.lower() in DATABASE_FILE_SUFFIXES:
            errors.append(f"Database files are not permitted: {path}")
    if len(set(paths)) != len(paths):
        errors.append("file_tree lists a path twice.")
    for layer in REQUIRED_LAYERS:
        if not any(p.startswith(layer) for p in paths):
            errors.append(f"No files in required layer {layer}")
    if not any(p.startswith("tests/") and Path(p).name.startswith("test_") and p.endswith(".py") for p in paths):
        errors.append("No integration test file tests/test_*.py")
    if len([p for p in paths if p.startswith("frontend/") and p.endswith(".js")]) < 3:
        errors.append("Frontend needs separate modules (at least api, router and one component).")

    if not isinstance(components, list) or not components:
        errors.append("Plan requires components: one entry per functional requirement.")
        components = []

    all_routes: set[str] = set()
    all_records: set[tuple[str, str, str]] = set()
    for index, component in enumerate(components):
        label = f"components[{index}]"
        if not isinstance(component, dict):
            errors.append(f"{label} must be an object.")
            continue
        if not str(component.get("requirement", "")).strip():
            errors.append(f"{label} needs a requirement.")
        routes = component.get("routes") or []
        modules = component.get("frontend_modules") or []
        shapes = component.get("records") or []
        if not routes:
            errors.append(f"{label} maps to no backend route.")
        for route in routes:
            if not ROUTE.match(str(route)):
                errors.append(f"{label} route must look like 'GET /api/items': {route}")
            all_routes.add(str(route))
        if not modules:
            errors.append(f"{label} maps to no frontend module.")
        for module in modules:
            if module not in paths:
                errors.append(f"{label} frontend module is not in file_tree: {module}")
        if not shapes:
            errors.append(f"{label} maps to no Data Engine record shape.")
        for shape in shapes:
            if (
                not isinstance(shape, dict)
                or not NAME.match(str(shape.get("category", "")))
                or not NAME.match(str(shape.get("data_type", "")))
                or not str(shape.get("unit", "")).strip()
            ):
                errors.append(f"{label} record shape needs category, data_type (lowercase names) and unit: {shape}")
            else:
                all_records.add((shape["category"], shape["data_type"], str(shape["unit"]).strip()))

    if errors:
        raise ValueError("Architecture plan rejected: " + "; ".join(errors))
    return {
        "file_tree": paths,
        "components": components,
        "routes": sorted(all_routes),
        "records": [dict(zip(("category", "data_type", "unit"), r)) for r in sorted(all_records)],
    }


def install_data_engine(project_root: Path, workspace: Path) -> dict[str, str]:
    """Copy the platform's Data Engine storage code into an application,
    byte for byte, and pin it in persistence/vendor/DATA_ENGINE.sha256."""

    project_root = Path(project_root).resolve(strict=True)
    workspace = Path(workspace).resolve(strict=True)
    vendor = workspace / VENDOR_ROOT
    if vendor.exists():
        shutil.rmtree(vendor)
    hashes: dict[str, str] = {}
    for relative in DATA_ENGINE_FILES:
        source = project_root / relative
        if source.is_symlink() or not source.is_file():
            raise FileNotFoundError(f"Data Engine source missing: {relative}")
        target = vendor / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        hashes[f"{VENDOR_ROOT}/{relative}"] = hashlib.sha256(target.read_bytes()).hexdigest()
    package = vendor / "engine" / "__init__.py"
    package.write_text("", encoding="utf-8")
    hashes[f"{VENDOR_ROOT}/engine/__init__.py"] = hashlib.sha256(b"").hexdigest()
    (workspace / DATA_ENGINE_MANIFEST).write_text(
        "".join(f"{digest}  {name}\n" for name, digest in sorted(hashes.items())), encoding="utf-8"
    )
    return hashes


def assemble_reference(project_root: Path, workspace: Path) -> list[str]:
    """Create a complete reference application in an empty workspace."""
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    if any(workspace.iterdir()):
        raise FileExistsError("Workspace must be empty.")
    shutil.copytree(REFERENCE_ARCHITECTURE, workspace, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    install_data_engine(project_root, workspace)
    return sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file())


def _imports(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def check_workspace(workspace: Path, plan: dict[str, Any] | None = None) -> list[str]:
    """Inspect an application's sources. Read only; nothing is executed."""

    root = Path(workspace).resolve()
    problems: list[str] = []
    files = {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts
    }

    for layer in REQUIRED_LAYERS:
        if not any(name.startswith(layer) for name in files):
            problems.append(f"Missing layer {layer}")
    if plan:
        missing = [p for p in plan["file_tree"] if p not in files]
        if missing:
            problems.append("Planned files not created: " + ", ".join(missing))
    if HARNESS not in files:
        problems.append(f"Missing DataWorc harness {HARNESS}")

    manifest = files.get(DATA_ENGINE_MANIFEST)
    if manifest is None:
        problems.append("Data Engine is not installed (persistence/vendor missing)")
    else:
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, name = line.split(None, 1)
            target = files.get(name.strip())
            if target is None or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                problems.append(f"Data Engine file altered or missing: {name.strip()}")

    stdlib = set(sys.stdlib_module_names)
    for name, path in files.items():
        if name.startswith(VENDOR_ROOT + "/"):
            continue
        if path.suffix.lower() in DATABASE_FILE_SUFFIXES:
            problems.append(f"{name} is a database file; the Data Engine is the only store")
            continue
        if path.suffix not in {".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".mjs"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".py":
            if OTHER_DATABASES.search(text):
                problems.append(f"{name} uses a database other than the Data Engine")
            try:
                foreign = sorted(m for m in _imports(text) if m not in stdlib and m not in LOCAL_PACKAGES)
            except SyntaxError as error:
                problems.append(f"{name} does not parse: {error.msg} (line {error.lineno})")
                continue
            if foreign:
                problems.append(f"{name} imports non-standard packages: {', '.join(foreign)}")
        elif name.startswith("frontend/"):
            if BROWSER_DATABASES.search(text):
                problems.append(f"{name} uses browser storage as a database")
            if path.suffix == ".html":
                for script in INLINE_SCRIPT.findall(text):
                    if len([line for line in script.splitlines() if line.strip()]) > MAX_INLINE_SCRIPT_LINES:
                        problems.append(f"{name} puts application code inline instead of in modules")

    persistence = " ".join(
        p.read_text(encoding="utf-8", errors="replace")
        for n, p in files.items()
        if n.startswith("persistence/") and n.endswith(".py") and not n.startswith(VENDOR_ROOT + "/")
    )
    if "transact_records" not in persistence or "engine.storage.json_backend" not in persistence:
        problems.append("persistence/ does not write through the Data Engine")
    backend = " ".join(p.read_text(encoding="utf-8", errors="replace") for n, p in files.items() if n.startswith("backend/"))
    if "/api/" not in backend:
        problems.append("backend/ exposes no /api routes")
    if not any(n.startswith("frontend/") and n.endswith(".js") for n in files):
        problems.append("frontend/ has no JavaScript modules")
    return problems
