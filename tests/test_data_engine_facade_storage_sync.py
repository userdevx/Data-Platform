"""Real filesystem tests for shared Data Engine storage."""

import json
import subprocess
import sys

from pathlib import Path

import pytest

from engine.data_engine.facade import DataEngineFacade
from engine.memory.models import MemoryRecord
from engine.storage.json_backend import LocalJsonStorageBackend


WORKER = '''
import sys

from pathlib import Path

from engine.data_engine.facade import DataEngineFacade
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.memory.models import MemoryRecord
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend

root = Path(sys.argv[1])
mode = sys.argv[2]

if mode == "memory":

    facade = DataEngineFacade(root=root).connect()

    for number in range(20):

        memory = MemoryRecord(
            user_id="integration-user",
            intelligence_id="integration-intelligence",
            subject="user",
            predicate="integration_test",
            value=f"memory-{number}",
            canonical_text=f"memory-{number}",
        )

        facade.store(memory.to_engine_record())

else:

    backend = LocalJsonStorageBackend(
        str(root / "data" / "records.json")
    )

    writer = DataEngineRecordWriter(
        query_service=QueryService(backend)
    )

    for number in range(20):

        writer.write(
            source="integration_test",
            category="storage_test",
            data_type="integration_record",
            value={"number": number},
            unit="record",
        )
'''


def test_concurrent_real_storage_writers(tmp_path):

    DataEngineFacade(
        root=tmp_path
    ).connect()

    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                WORKER,
                str(tmp_path),
                mode,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for mode in ("memory", "records")
    ]

    try:

        for worker in workers:

            stdout, stderr = worker.communicate(
                timeout=120
            )

            assert worker.returncode == 0, (
                stdout + stderr
            )

    finally:

        for worker in workers:

            if worker.poll() is None:
                worker.kill()

            worker.communicate()

    backend = LocalJsonStorageBackend(
        str(tmp_path / "data" / "records.json")
    )

    records = backend.load_records()

    memories = [
        record
        for record in records
        if record.get("category") == "memory"
    ]

    other_records = [
        record
        for record in records
        if record.get("category") == "storage_test"
    ]

    assert len(memories) == 20
    assert len(other_records) == 20
    assert len(records) == 40


def test_removed_memory_cannot_be_recreated_by_stale_replace(
    tmp_path,
):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    memory = MemoryRecord(
        user_id="integration-user",
        intelligence_id="integration-intelligence",
        subject="user",
        predicate="integration_test",
        value="test-memory",
        canonical_text="test-memory",
    )

    record = memory.to_engine_record()

    facade.store(record)

    memory_id = str(memory.memory_id)

    facade.delete(memory_id)

    with pytest.raises(KeyError):

        facade.replace(memory_id, record)

    assert facade.get(memory_id) is None


def test_memory_index_matches_current_storage(tmp_path):

    facade = DataEngineFacade(
        root=tmp_path
    ).connect()

    first = MemoryRecord(
        user_id="integration-user-one",
        intelligence_id="integration-intelligence",
        subject="user",
        predicate="integration_test",
        value="first-memory",
        canonical_text="first-memory",
    )

    second = MemoryRecord(
        user_id="integration-user-two",
        intelligence_id="integration-intelligence",
        subject="user",
        predicate="integration_test",
        value="second-memory",
        canonical_text="second-memory",
    )

    facade.store(first.to_engine_record())
    facade.store(second.to_engine_record())

    facade.rebuild_index("memory")

    index_path = (
        tmp_path
        / "data"
        / "indexes"
        / "memory_index.json"
    )

    index = json.loads(
        index_path.read_text(encoding="utf-8")
    )

    assert index["record_count"] == 2

    facade.delete(str(first.memory_id))

    facade.rebuild_index("memory")

    index = json.loads(
        index_path.read_text(encoding="utf-8")
    )

    assert index["record_count"] == 1

    assert [
        record["record_id"]
        for record in index["records"]
    ] == [str(second.memory_id)]

    assert "first-memory" not in (
        index_path.read_text(encoding="utf-8")
    )
