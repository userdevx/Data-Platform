"""Where each section of Manage Data is stored.

Saved memories have their own service. Accounts, passwords, keys, logins, built
applications and generated images belong to no section, so clearing can never
reach them.
"""

from __future__ import annotations

from pathlib import Path

from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.data_management.file_stores import (
    ConnectedFiles,
    Databases,
    SpareDetails,
)
from engine.intelligence.history_clearing import (
    DataEngineHistoryStore,
    HistoryClearingService,
    HistoryStore,
    JsonlHistoryStore,
    Matcher,
    Record,
)
from engine.query import QueryService

LAYERS = ("raw", "bronze", "silver", "gold")


def _in_category(category: str) -> Matcher:
    return lambda record: record.get("category") == category


def _everything(_: Record) -> bool:
    return True


def _stores(root: Path, query_service: QueryService) -> dict[str, list[HistoryStore]]:
    data = root / "data"
    records = data / "records.jsonl"
    connections = JsonlHistoryStore(records, _in_category("data_connection"))
    creations = JsonlHistoryStore(records, _in_category("database"))
    layers = [
        JsonlHistoryStore(data / "data_lake" / name / "records.jsonl", _everything)
        for name in LAYERS
    ]
    registry = data / "sources.jsonl"
    files = ConnectedFiles(
        root=root,
        registry=registry,
        records=[connections, *layers],
    )
    databases = Databases(root=root, registry=registry, records=creations)
    details = [SpareDetails(about=files, records=store) for store in (connections, *layers)]

    return {
        "History": [
            DataEngineHistoryStore(query_service),
            JsonlHistoryStore(data / "intelligence" / "history.jsonl"),
            JsonlHistoryStore(data / "intelligence" / "errors.jsonl"),
            JsonlHistoryStore(records, _in_category("intelligence")),
            JsonlHistoryStore(data / "paige" / "responses.jsonl", _everything),
            JsonlHistoryStore(data / "paige" / "tasks.jsonl", _everything),
            JsonlHistoryStore(data / "memory" / "memory.jsonl", _everything),
        ],
        "Connected Files": [files],
        "Stored Data": [
            databases,
            JsonlHistoryStore(records, _in_category("internet_data")),
            JsonlHistoryStore(data / "pages" / "crawled_pages.jsonl", _everything),
            JsonlHistoryStore(data / "sensor_records.jsonl", _everything),
        ],
        "Metadata": [*details, SpareDetails(about=databases, records=creations)],
    }


def build_sections(
    root: Path, query_service: QueryService
) -> dict[str, HistoryClearingService]:
    writer = DataEngineRecordWriter(query_service=query_service)
    return {
        name: HistoryClearingService(
            stores=stores,
            writer=writer,
            audit_type=f"{name.lower().replace(' ', '_')}_cleared",
        )
        for name, stores in _stores(root, query_service).items()
    }
