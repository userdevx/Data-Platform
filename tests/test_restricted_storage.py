import os
import stat

from multiprocessing import get_context

import pytest

from engine.models import DataRecord
from engine.query import QueryService

from engine.storage.restricted import (
    RestrictedJsonStorageBackend,
    RestrictedStorageError,
)


def append_record(backend):
    def operation(records):
        identifier = max(
            (record["id"] for record in records),
            default=0,
        ) + 1

        records.append(
            DataRecord.create(
                id=identifier,
                source="qualification",
                category="restricted",
                data_type="storage_test",
                value={"sequence": identifier},
                unit="record",
            ).to_dict()
        )

        return identifier

    return backend.transact_records(operation)


def read_records(backend):
    return backend.transact_records(
        lambda records: records
    )


def worker(directory, count):
    backend = RestrictedJsonStorageBackend(directory)

    for _ in range(count):
        append_record(backend)


@pytest.fixture
def backend(tmp_path):
    return RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )


def test_explicit_provisioning(tmp_path):
    path = tmp_path / "restricted"

    backend = RestrictedJsonStorageBackend.provision(path)

    assert read_records(backend) == []

    with pytest.raises(FileExistsError):
        RestrictedJsonStorageBackend.provision(path)


def test_secure_permissions(backend):
    append_record(backend)

    assert stat.S_IMODE(
        backend.directory.stat().st_mode
    ) == 0o700

    for path in backend.directory.iterdir():
        assert stat.S_IMODE(
            path.stat().st_mode
        ) == 0o600

        assert path.stat().st_uid == os.geteuid()


def test_restart_persistence(backend):
    append_record(backend)

    reopened = RestrictedJsonStorageBackend(
        backend.directory
    )

    assert read_records(reopened)[0]["id"] == 1


def test_general_query_rejected(backend):
    append_record(backend)

    with pytest.raises(RestrictedStorageError):
        QueryService(backend)


@pytest.mark.parametrize(
    "method",
    [
        "load_records",
        "save_records",
        "read_records",
        "write_records",
        "get_all_records",
        "get_record_by_id",
        "insert_record",
        "update_record",
        "delete_record",
    ],
)
def test_general_access_rejected(backend, method):
    with pytest.raises(RestrictedStorageError):
        getattr(backend, method)()


def test_missing_store_not_recreated(backend):
    path = backend.directory / "records.json"
    path.unlink()

    with pytest.raises(RestrictedStorageError):
        RestrictedJsonStorageBackend(
            backend.directory
        )

    assert not path.exists()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{invalid",
        "{}",
        "[null]",
        '[{"id": 1}]',
    ],
)
def test_corruption_fails_closed(backend, content):
    path = backend.directory / "records.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(RestrictedStorageError):
        read_records(backend)

    assert path.read_text(encoding="utf-8") == content


def test_no_automatic_backup_restore(backend):
    append_record(backend)

    path = backend.directory / "records.json"
    backup = backend.directory / "records.json.backup"

    backup.write_text("[]", encoding="utf-8")
    backup.chmod(0o600)

    path.write_text("corrupted", encoding="utf-8")

    with pytest.raises(RestrictedStorageError):
        read_records(backend)

    assert path.read_text() == "corrupted"
    assert backup.read_text() == "[]"


def test_insecure_file_rejected(backend):
    path = backend.directory / "records.json"
    path.chmod(0o644)

    with pytest.raises(RestrictedStorageError):
        read_records(backend)


def test_insecure_directory_rejected(backend):
    backend.directory.chmod(0o755)

    with pytest.raises(RestrictedStorageError):
        read_records(backend)


def test_symlink_rejected(backend, tmp_path):
    target = tmp_path / "external.json"
    target.write_text("[]", encoding="utf-8")
    target.chmod(0o600)

    path = backend.directory / "records.json"
    path.unlink()
    path.symlink_to(target)

    with pytest.raises(RestrictedStorageError):
        read_records(backend)


def test_hardlink_rejected(backend, tmp_path):
    path = backend.directory / "records.json"

    os.link(path, tmp_path / "external.json")

    with pytest.raises(RestrictedStorageError):
        read_records(backend)


def test_transaction_rollback(backend):
    append_record(backend)

    path = backend.directory / "records.json"
    before = path.read_bytes()

    def reject(records):
        records.clear()
        raise RuntimeError("rejected")

    with pytest.raises(RuntimeError):
        backend.transact_records(reject)

    assert path.read_bytes() == before


def test_existing_records_immutable(backend):
    append_record(backend)

    with pytest.raises(ValueError, match="immutable"):
        backend.transact_records(
            lambda records: records.clear()
        )

    assert len(read_records(backend)) == 1


def test_cross_process_transactions(backend):
    context = get_context("spawn")

    processes = [
        context.Process(
            target=worker,
            args=(str(backend.directory), 8),
        )
        for _ in range(3)
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=30)

            assert not process.is_alive()
            assert process.exitcode == 0

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

    records = read_records(backend)

    assert len(records) == 24

    assert sorted(
        record["id"] for record in records
    ) == list(range(1, 25))

    assert not list(
        backend.directory.glob("*.tmp")
    )


def test_general_partition_unchanged(backend, tmp_path):
    from engine.storage.json_backend import (
        LocalJsonStorageBackend,
    )

    general = LocalJsonStorageBackend(
        str(tmp_path / "general.json")
    )

    append_record(backend)

    assert general.get_all_records() == []
    assert len(read_records(backend)) == 1
