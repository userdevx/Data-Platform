"""Compare-and-append on the existing Data Engine store.

The decision and the append happen inside one exclusive transaction of the
store's own backend (LocalJsonStorageBackend.transact_records: a process
lock plus a cross-process file lock, existing records immutable). A caller
that lost a race sees the winner's records when it decides, so two callers
cannot both make the same transition. No other database is involved."""

from __future__ import annotations

from typing import Any, Callable

from engine.models import DataRecord

Decision = Callable[[list[dict[str, Any]]], list[tuple[dict[str, str], Any]]]


class AtomicAppendUnavailable(RuntimeError):
    pass


def atomic_append(query: Any, decide: Decision) -> list[dict[str, Any]]:
    """Run decide(records) under the store lock and append what it returns.

    decide returns (identity, value) pairs; identity holds source, category,
    data_type and unit. If decide raises, nothing is written."""
    transact = getattr(getattr(query, "backend", None), "transact_records", None)
    if not callable(transact):
        raise AtomicAppendUnavailable("This Data Engine store has no atomic append; refusing to change plan state.")

    def operation(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        additions = decide(list(records))
        next_id = max((r["id"] for r in records if type(r.get("id")) is int), default=0) + 1
        created = []
        for identity, value in additions:
            record = DataRecord.create(id=next_id, source=identity["source"], category=identity["category"],
                                       data_type=identity["data_type"], value=value, unit=identity["unit"])
            created.append(record.to_dict())
            next_id += 1
        records.extend(created)
        return created

    created = transact(operation)
    query.rebuild_indexes()
    return created
