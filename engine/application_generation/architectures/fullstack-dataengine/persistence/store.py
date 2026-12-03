"""Data Engine persistence for this application.

Every piece of application state - accounts, sessions, domain records
and file metadata - is a Data Engine record with the fields
source, category, data_type, value and unit. Records are written through
the Data Engine's own storage code (persistence/vendor/engine, installed
and hash-pinned by DataWorc). No other database is used.

Records are append-only. The current state of an entity is its latest
record; a record whose value has "deleted": true removes the entity.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

_VENDOR = Path(__file__).resolve().with_name("vendor")
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

from engine.models import DataRecord  # noqa: E402  (vendored Data Engine)
from engine.storage.json_backend import LocalJsonStorageBackend  # noqa: E402

NAME = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
_lock = threading.Lock()
_backend: LocalJsonStorageBackend | None = None


def data_dir() -> Path:
    path = Path(os.environ.get("APP_DATA_DIR", "data")).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def store_path() -> Path:
    return data_dir() / "records.json"


def source() -> str:
    return os.environ.get("APP_ID", "application")


def backend() -> LocalJsonStorageBackend:
    global _backend
    with _lock:
        if _backend is None:
            _backend = LocalJsonStorageBackend(str(store_path()))
        return _backend


def new_id() -> str:
    return uuid4().hex


def require_name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not NAME.match(value):
        raise ValueError(f"{field} must be lowercase letters, digits or '_' (max 48).")
    return value


def _make(records: list[dict], category: str, data_type: str, value: dict, unit: str) -> dict:
    next_id = max((r["id"] for r in records if type(r.get("id")) is int), default=0) + 1
    return DataRecord.create(
        id=next_id,
        source=source(),
        category=category,
        data_type=data_type,
        value=value,
        unit=unit,
    ).to_dict()


def append(
    category: str,
    data_type: str,
    value: dict,
    unit: str = "record",
    *,
    guard: Callable[[list[dict]], None] | None = None,
) -> dict:
    """Append one record atomically. guard may raise to refuse the write."""
    require_name(category, "category")
    require_name(data_type, "data_type")
    if not isinstance(value, dict) or not str(value.get("entity_id", "")).strip():
        raise ValueError("value must be an object with an entity_id.")
    if not isinstance(unit, str) or not unit.strip() or len(unit) > 32:
        raise ValueError("unit must be 1-32 characters.")

    def operation(records: list[dict]) -> dict:
        if guard is not None:
            guard([r for r in records if r.get("source") == source()])
        record = _make(records, category, data_type, value, unit.strip())
        records.append(record)
        return record

    return backend().transact_records(operation)


def records(category: str | None = None, data_type: str | None = None) -> list[dict]:
    return [
        r
        for r in backend().get_all_records()
        if r.get("source") == source()
        and (category is None or r.get("category") == category)
        and (data_type is None or r.get("data_type") == data_type)
    ]


def current(category: str | None = None, data_type: str | None = None, rows: list[dict] | None = None) -> dict[str, dict]:
    """Latest state of each entity, keyed by entity_id."""
    state: dict[str, dict] = {}
    for record in rows if rows is not None else records(category, data_type):
        if rows is not None and (
            (category is not None and record.get("category") != category)
            or (data_type is not None and record.get("data_type") != data_type)
        ):
            continue
        value = record.get("value")
        if not isinstance(value, dict) or not value.get("entity_id"):
            continue
        if value.get("deleted"):
            state.pop(value["entity_id"], None)
            continue
        state[value["entity_id"]] = {
            **value,
            "category": record["category"],
            "data_type": record["data_type"],
            "unit": record["unit"],
            "record_id": record["id"],
            "updated_at": record["updated_at"],
        }
    return state


def delete(entity: dict) -> dict:
    return append(
        entity["category"],
        entity["data_type"],
        {"entity_id": entity["entity_id"], "deleted": True},
        entity["unit"],
    )
