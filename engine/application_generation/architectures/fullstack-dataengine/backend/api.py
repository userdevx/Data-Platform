"""REST endpoints. Each functional requirement maps to routes here.

Domain data is stored as Data Engine records:
  source    = this application (APP_ID)
  category  = what the record is about (e.g. "fitness", "message")
  data_type = the kind of measurement or entity (e.g. "distance")
  value     = {"entity_id", "owner_id", "content": <user value>}
  unit      = the unit of the value (e.g. "mi", "kcal", "record")
"""

from __future__ import annotations

import hashlib
import re

from backend import auth
from backend.router import Router
from persistence import store

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
RESERVED_CATEGORIES = {"account", "file"}
router = Router()


def _owned(user_id: str, category: str | None = None) -> dict[str, dict]:
    return {
        key: entity
        for key, entity in store.current(category).items()
        if entity.get("owner_id") == user_id and entity["category"] not in RESERVED_CATEGORIES
    }


def health(request):
    return 200, {"status": "ok"}


def register(request):
    body = request.json()
    return 201, {"user_id": auth.register(str(body.get("username", "")), str(body.get("password", "")))}


def login(request):
    body = request.json()
    return 200, {"token": auth.login(str(body.get("username", "")), str(body.get("password", "")))}


def logout(request):
    auth.logout(request.token)
    return 200, {"signed_out": True}


def list_records(request):
    category = request.query.get("category")
    if category is not None:
        store.require_name(category, "category")
    rows = sorted(_owned(request.user_id, category).values(), key=lambda e: e["record_id"])
    return 200, [
        {k: e[k] for k in ("entity_id", "category", "data_type", "content", "unit", "updated_at")}
        for e in rows
    ]


def create_record(request):
    body = request.json()
    category = store.require_name(body.get("category"), "category")
    if category in RESERVED_CATEGORIES:
        raise ValueError(f"Category '{category}' is reserved.")
    data_type = store.require_name(body.get("data_type"), "data_type")
    if "value" not in body or body["value"] is None or body["value"] == "":
        raise ValueError("value is required.")
    entity_id = store.new_id()
    store.append(
        category,
        data_type,
        {"entity_id": entity_id, "owner_id": request.user_id, "content": body["value"]},
        str(body.get("unit") or "record"),
    )
    return 201, {"entity_id": entity_id}


def delete_record(request, entity_id):
    entity = _owned(request.user_id).get(entity_id)
    if entity is None:
        return 404, {"error": "Record not found."}
    store.delete(entity)
    return 200, {"deleted": entity_id}


def upload_file(request, name):
    if not SAFE_NAME.match(name):
        raise ValueError("File name may use letters, digits, '.', '_' and '-'.")
    data = request.body()
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Upload must be between 1 byte and 10 MB.")
    digest = hashlib.sha256(data).hexdigest()
    storage = store.data_dir() / "uploads"
    storage.mkdir(exist_ok=True)
    (storage / digest).write_bytes(data)
    entity_id = store.new_id()
    store.append(
        "file",
        "upload",
        {"entity_id": entity_id, "owner_id": request.user_id, "name": name, "sha256": digest, "size": len(data)},
        "bytes",
    )
    return 201, {"entity_id": entity_id, "sha256": digest, "size": len(data)}


def _files(user_id: str) -> dict[str, dict]:
    return {k: f for k, f in store.current("file", "upload").items() if f["owner_id"] == user_id}


def list_files(request):
    rows = sorted(_files(request.user_id).values(), key=lambda f: f["record_id"])
    return 200, [{k: f[k] for k in ("entity_id", "name", "sha256", "size", "updated_at")} for f in rows]


def download_file(request, entity_id):
    entry = _files(request.user_id).get(entity_id)
    if entry is None:
        return 404, {"error": "File not found."}
    data = (store.data_dir() / "uploads" / entry["sha256"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise RuntimeError("Stored file failed its integrity check.")
    return 200, (data, "application/octet-stream")


router.add("GET", "/api/health", health, auth=False)
router.add("POST", "/api/auth/register", register, auth=False)
router.add("POST", "/api/auth/login", login, auth=False)
router.add("POST", "/api/auth/logout", logout)
router.add("GET", "/api/records", list_records)
router.add("POST", "/api/records", create_record)
router.add("DELETE", "/api/records/{entity_id}", delete_record)
router.add("PUT", "/api/files/{name}", upload_file)
router.add("GET", "/api/files", list_files)
router.add("GET", "/api/files/{entity_id}", download_file)
