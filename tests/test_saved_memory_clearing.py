"""Real storage tests for permanent saved-memory removal."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import json
import pytest

from engine.data_engine.facade import DataEngineFacade

from engine.memory.models import MemoryRecord

from engine.memory.clearing import (
    SavedMemoryClearingService,
    MemorySelectionChanged,
)


def add_memory(
    facade,
    owner,
    text,
    age=timedelta(minutes=5),
):

    moment = (
        datetime.now(timezone.utc)
        - age
    )

    memory = MemoryRecord(
        user_id=owner,
        intelligence_id="integration",
        subject="user",
        predicate="integration_test",
        value=text,
        canonical_text=text,
        created_at=moment,
        updated_at=moment,
    )

    facade.store(
        memory.to_engine_record()
    )

    return str(memory.memory_id)


def clear_preview(service, user_id, preview):

    since = preview["since"]

    return service.clear(
        user_id=user_id,
        since=(
            datetime.fromisoformat(since)
            if since
            else None
        ),
        until=datetime.fromisoformat(
            preview["until"]
        ),
        expected=preview["linked"],
        token=preview["token"],
    )


def test_permanent_removal_and_account_isolation(
    tmp_path,
):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    add_memory(
        facade,
        "owner-one",
        "remove-private-memory",
    )

    add_memory(
        facade,
        "owner-two",
        "preserve-other-memory",
    )

    add_memory(
        facade,
        "local_user",
        "preserve-unassigned-memory",
    )

    facade.rebuild_index("memory")

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    preview = service.preview(
        "owner-one",
        "all",
    )

    assert preview["linked"] == 1

    assert clear_preview(
        service,
        "owner-one",
        preview,
    ) == 1

    paths = [
        facade.records_path,
        Path(facade._backend.backup_file),
        facade.index_dir / "memory_index.json",
    ]

    for path in paths:

        assert "remove-private-memory" not in (
            path.read_text(encoding="utf-8")
        )

    primary = facade.records_path.read_text(
        encoding="utf-8"
    )

    assert "preserve-other-memory" in primary
    assert "preserve-unassigned-memory" in primary

    assert service.preview(
        "owner-one",
        "all",
    )["linked"] == 0


def test_time_range_preserves_older_memories(
    tmp_path,
):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    add_memory(
        facade,
        "owner-one",
        "recent-memory",
    )

    add_memory(
        facade,
        "owner-one",
        "older-memory",
        age=timedelta(days=2),
    )

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    preview = service.preview(
        "owner-one",
        "hour",
    )

    assert preview["linked"] == 1

    assert clear_preview(
        service,
        "owner-one",
        preview,
    ) == 1

    stored = facade.records_path.read_text(
        encoding="utf-8"
    )

    assert "recent-memory" not in stored
    assert "older-memory" in stored


def test_changed_preview_is_rejected(tmp_path):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    add_memory(
        facade,
        "owner-one",
        "original-memory",
    )

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    preview = service.preview(
        "owner-one",
        "all",
    )

    # Insert a record whose creation time is inside
    # the already previewed time range.
    add_memory(
        facade,
        "owner-one",
        "additional-memory",
    )

    original = facade.records_path.read_bytes()

    with pytest.raises(MemorySelectionChanged):

        clear_preview(
            service,
            "owner-one",
            preview,
        )

    assert facade.records_path.read_bytes() == original


def test_backup_only_memory_is_removed(tmp_path):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    identifier = add_memory(
        facade,
        "owner-one",
        "backup-only-memory",
    )

    facade.delete(identifier)

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    preview = service.preview(
        "owner-one",
        "all",
    )

    assert preview["linked"] == 1

    assert clear_preview(
        service,
        "owner-one",
        preview,
    ) == 1

    backup = Path(
        facade._backend.backup_file
    )

    assert "backup-only-memory" not in (
        backup.read_text(encoding="utf-8")
    )


def test_conflicting_owners_are_protected(tmp_path):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    identifier = add_memory(
        facade,
        "owner-one",
        "conflicting-memory",
    )

    record = facade.get(identifier)

    record["metadata"]["user_id"] = (
        "owner-two"
    )

    facade.replace(
        identifier,
        record,
    )

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    assert service.preview(
        "owner-one",
        "all",
    )["linked"] == 0

    assert service.preview(
        "owner-two",
        "all",
    )["linked"] == 0


def test_corrupt_backup_fails_closed(tmp_path):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    add_memory(
        facade,
        "owner-one",
        "protected-memory",
    )

    service = SavedMemoryClearingService(
        root=tmp_path
    )

    preview = service.preview(
        "owner-one",
        "all",
    )

    original = facade.records_path.read_bytes()

    backup = Path(
        facade._backend.backup_file
    )

    backup.write_text(
        "invalid-json",
        encoding="utf-8",
    )

    with pytest.raises(json.JSONDecodeError):

        clear_preview(
            service,
            "owner-one",
            preview,
        )

    assert facade.records_path.read_bytes() == original
