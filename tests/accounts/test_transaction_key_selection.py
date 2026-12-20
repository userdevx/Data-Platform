"""Verify transaction-scoped encryption using the real keyring."""

import json
import os

from pathlib import Path
from uuid import uuid4

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
    CredentialUnavailableError,
)

from engine.accounts.password_hasher import PasswordHasher

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.record_encryption import RecordEncryption

from engine.storage.restricted import RestrictedJsonStorageBackend

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
    INTEGRITY_KEY,
)

from engine.storage.restricted_keys import (
    KEY,
    SERVICE,
    RestrictedKeyManager,
)

from engine.storage.versioned_keys import (
    VERSIONED_KEY,
    VersionedRestrictedKeyManager,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real keyring integration",
)

USER = "user_" + "a" * 32
OTHER = "user_" + "b" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"


@pytest.fixture
def environment(tmp_path):
    account = "qualification-" + uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({
            KEY,
            INTEGRITY_KEY,
            VERSIONED_KEY,
        }),
    )

    try:
        legacy = RestrictedKeyManager(account)
        legacy.provision()

        backend = IntegrityProtectedRestrictedBackend.provision(
            tmp_path / "restricted",
            account=account,
        )

        manager = VersionedRestrictedKeyManager(account)
        manager.initialize()

        yield account, store, legacy, backend, manager

    finally:
        for key in (VERSIONED_KEY, INTEGRITY_KEY, KEY):
            store.delete(account=account, key=key)

            with pytest.raises(CredentialNotFoundError):
                store.get(account=account, key=key)

        lock = (
            Path(f"/run/user/{os.geteuid()}")
            / f"dataworc-restricted-key-{account}.lock"
        )
        lock.unlink(missing_ok=True)


def records(backend):
    return json.loads(
        (backend.directory / "records.json").read_bytes()
    )


def repository(backend, manager):
    return CredentialRepository.from_versioned_key_manager(
        backend,
        manager,
    )


def test_persistent_enrollment(environment):
    _, _, _, backend, manager = environment

    repo = repository(backend, manager)

    assert repo.enroll(USER, OLD) == 1

    envelope = records(backend)[0]["value"]

    assert envelope["version"] == 2
    assert (
        envelope["key_id"]
        == manager.status()["active_key_id"]
    )

    assert PasswordHasher().verify_password(
        OLD,
        repo.get(USER).verifier,
    )


def test_existing_legacy_credentials(environment):
    _, _, legacy, backend, manager = environment

    old_repository = CredentialRepository.from_key_manager(
        backend,
        legacy,
    )

    old_repository.enroll(USER, OLD)

    original = records(backend)[0]

    assert original["value"]["version"] == 1

    repo = repository(backend, manager)

    assert repo.get(USER).revision == 1

    assert repo.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    updated = records(backend)

    assert updated[0] == original
    assert updated[1]["value"]["version"] == 2

    assert PasswordHasher().verify_password(
        NEW,
        repo.get(USER).verifier,
    )


def test_long_lived_repository_refreshes_keys(environment):
    account, store, legacy, backend, manager = environment

    repo = repository(backend, manager)

    repo.enroll(USER, OLD)

    original = records(backend)[0]

    previous_id = manager.status()["active_key_id"]
    next_id = "key_" + uuid4().hex

    # Synthetic key transition for this disposable test only.
    # The production rotation operation is not implemented here.
    with backend._exclusive_lock():
        backend._load_records_unlocked()

        with legacy._provisioning_lock():
            collection = json.loads(
                store.get(
                    account=account,
                    key=VERSIONED_KEY,
                )
            )

            collection["keys"][next_id] = (
                RecordEncryption.generate_key().hex()
            )

            collection["active_key_id"] = next_id
            collection["generation"] += 1

            manager._persist(collection)

    assert repo.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    updated = records(backend)

    assert updated[0] == original
    assert updated[0]["value"]["key_id"] == previous_id
    assert updated[1]["value"]["key_id"] == next_id

    assert PasswordHasher().verify_password(
        NEW,
        repo.get(USER).verifier,
    )

    assert repo.revoke(
        USER,
        expected_revision=2,
    ) == 3

    assert records(backend)[2]["value"]["key_id"] == next_id

    with pytest.raises(CredentialUnavailableError):
        repo.get(USER)


def test_missing_collection_fails_closed(environment):
    account, store, _, backend, manager = environment

    repo = repository(backend, manager)
    repo.enroll(USER, OLD)

    before = records(backend)

    store.delete(
        account=account,
        key=VERSIONED_KEY,
    )

    with pytest.raises(CredentialUnavailableError):
        repo.get(USER)

    with pytest.raises(CredentialUnavailableError):
        repo.enroll(OTHER, NEW)

    with pytest.raises(CredentialUnavailableError):
        repo.replace(
            USER,
            NEW,
            expected_revision=1,
        )

    with pytest.raises(CredentialUnavailableError):
        repo.revoke(
            USER,
            expected_revision=1,
        )

    assert records(backend) == before


def test_account_mismatch_rejected(environment):
    _, _, _, backend, _ = environment

    other = VersionedRestrictedKeyManager(
        "qualification-" + uuid4().hex
    )

    with pytest.raises(CredentialRepositoryError):
        repository(backend, other)


def test_unprotected_storage_rejected(environment, tmp_path):
    _, _, _, _, manager = environment

    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "unprotected"
    )

    with pytest.raises(CredentialRepositoryError):
        repository(backend, manager)


def test_reopened_repository(environment):
    account, _, _, backend, manager = environment

    repo = repository(backend, manager)
    repo.enroll(USER, OLD)

    reopened = repository(
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        ),
        VersionedRestrictedKeyManager(account),
    )

    assert reopened.get(USER).revision == 1

    assert PasswordHasher().verify_password(
        OLD,
        reopened.get(USER).verifier,
    )


from multiprocessing import get_context

from engine.storage.restricted_integrity import (
    RestrictedIntegrityError,
)

from engine.storage.versioned_keys import (
    VersionedKeyError,
    VersionedKeyConflictError,
)


def rotate_current(backend, manager):
    status = manager.status()

    return manager.rotate(
        backend,
        expected_generation=status["generation"],
        expected_active_key_id=status["active_key_id"],
    )


def test_rotation_preserves_credential_history(environment):
    account, store, legacy, backend, manager = environment

    old_repository = CredentialRepository.from_key_manager(
        backend,
        legacy,
    )

    old_repository.enroll(USER, OLD)

    repo = repository(backend, manager)

    assert repo.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    original_records = records(backend)

    original_collection = json.loads(
        store.get(
            account=account,
            key=VERSIONED_KEY,
        )
    )

    original_legacy = legacy.load()

    result = rotate_current(backend, manager)

    assert result["generation"] == 1
    assert result["key_count"] == 2

    assert (
        result["active_key_id"]
        != original_collection["active_key_id"]
    )

    assert records(backend) == original_records
    assert legacy.load() == original_legacy

    updated_collection = json.loads(
        store.get(
            account=account,
            key=VERSIONED_KEY,
        )
    )

    for identifier, material in original_collection["keys"].items():
        assert updated_collection["keys"][identifier] == material

    assert PasswordHasher().verify_password(
        NEW,
        repo.get(USER).verifier,
    )

    assert repo.replace(
        USER,
        OLD,
        expected_revision=2,
    ) == 3

    updated_records = records(backend)

    assert updated_records[:2] == original_records

    assert (
        updated_records[2]["value"]["key_id"]
        == result["active_key_id"]
    )

    reopened = repository(
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        ),
        VersionedRestrictedKeyManager(account),
    )

    assert PasswordHasher().verify_password(
        OLD,
        reopened.get(USER).verifier,
    )


def test_stale_rotation_request_rejected(environment):
    _, _, _, backend, manager = environment

    previous = manager.status()

    rotate_current(backend, manager)

    current = manager.status()

    with pytest.raises(VersionedKeyConflictError):
        manager.rotate(
            backend,
            expected_generation=previous["generation"],
            expected_active_key_id=previous["active_key_id"],
        )

    assert manager.status() == current


@pytest.mark.parametrize(
    "generation",
    [-1, True, None, "0"],
)
def test_invalid_rotation_generation(environment, generation):
    _, _, _, backend, manager = environment

    previous = manager.status()

    with pytest.raises(VersionedKeyError):
        manager.rotate(
            backend,
            expected_generation=generation,
            expected_active_key_id=previous["active_key_id"],
        )

    assert manager.status() == previous


def test_rotation_requires_matching_account(environment):
    _, _, _, backend, manager = environment

    previous = manager.status()

    other = VersionedRestrictedKeyManager(
        "qualification-" + uuid4().hex
    )

    with pytest.raises(VersionedKeyError):
        other.rotate(
            backend,
            expected_generation=previous["generation"],
            expected_active_key_id=previous["active_key_id"],
        )

    assert manager.status() == previous


def test_rotation_requires_protected_store(environment, tmp_path):
    _, _, _, _, manager = environment

    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "unprotected-rotation"
    )

    previous = manager.status()

    with pytest.raises(VersionedKeyError):
        manager.rotate(
            backend,
            expected_generation=previous["generation"],
            expected_active_key_id=previous["active_key_id"],
        )

    assert manager.status() == previous


def test_rotation_rejects_missing_collection(environment):
    account, store, _, backend, manager = environment

    previous = manager.status()

    store.delete(
        account=account,
        key=VERSIONED_KEY,
    )

    with pytest.raises(VersionedKeyError):
        manager.rotate(
            backend,
            expected_generation=previous["generation"],
            expected_active_key_id=previous["active_key_id"],
        )

    with pytest.raises(CredentialNotFoundError):
        store.get(
            account=account,
            key=VERSIONED_KEY,
        )


def test_rotation_rejects_corrupted_storage(environment):
    _, _, _, backend, manager = environment

    repo = repository(backend, manager)
    repo.enroll(USER, OLD)

    previous = manager.status()

    path = backend.directory / "records.json"

    changed = records(backend)

    changed[0]["value"]["key_id"] = "key_" + uuid4().hex

    path.write_text(json.dumps(changed))

    with pytest.raises(RestrictedIntegrityError):
        manager.rotate(
            backend,
            expected_generation=previous["generation"],
            expected_active_key_id=previous["active_key_id"],
        )

    assert manager.status() == previous


def test_rotation_capacity_preserves_existing_keys(environment):
    _, _, legacy, backend, manager = environment

    # Populate a disposable real keyring collection to capacity.
    with legacy._provisioning_lock():
        with backend._exclusive_lock():
            backend._load_records_unlocked()

            collection = manager._load()

            while len(collection["keys"]) < manager.MAX_KEYS:
                identifier = "key_" + uuid4().hex

                collection["keys"][identifier] = (
                    RecordEncryption.generate_key().hex()
                )

                collection["active_key_id"] = identifier
                collection["generation"] += 1

            manager._persist(collection)

    previous = manager._load()

    with pytest.raises(VersionedKeyError):
        rotate_current(backend, manager)

    assert manager._load() == previous


def rotation_worker(
    directory,
    account,
    generation,
    active_key_id,
    results,
    started=None,
    finished=None,
):
    backend = IntegrityProtectedRestrictedBackend(
        directory,
        account=account,
    )

    manager = VersionedRestrictedKeyManager(account)

    if started is not None:
        started.set()

    try:
        manager.rotate(
            backend,
            expected_generation=generation,
            expected_active_key_id=active_key_id,
        )
    except VersionedKeyConflictError:
        results.put("conflict")
    else:
        results.put("rotated")
    finally:
        if finished is not None:
            finished.set()


def test_concurrent_rotations(environment):
    account, _, _, backend, manager = environment

    previous = manager.status()

    context = get_context("spawn")
    results = context.Queue()

    processes = [
        context.Process(
            target=rotation_worker,
            args=(
                str(backend.directory),
                account,
                previous["generation"],
                previous["active_key_id"],
                results,
            ),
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

        outcomes = sorted(
            results.get(timeout=5)
            for _ in processes
        )

        assert outcomes == [
            "conflict",
            "conflict",
            "rotated",
        ]

        current = manager.status()

        assert current["generation"] == 1
        assert current["key_count"] == 2

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

        results.close()


def paused_enrollment(
    directory,
    account,
    ready,
    resume,
):
    class PausedBackend(IntegrityProtectedRestrictedBackend):
        def transact_records(self, operation):
            def paused(items):
                result = operation(items)

                # The real storage transaction remains locked.
                ready.set()

                if not resume.wait(timeout=25):
                    raise RuntimeError(
                        "Transaction coordination timed out"
                    )

                return result

            return super().transact_records(paused)

    backend = PausedBackend(
        directory,
        account=account,
    )

    repo = repository(
        backend,
        VersionedRestrictedKeyManager(account),
    )

    assert repo.enroll(USER, OLD) == 1


def observed_rotation_worker(
    directory,
    account,
    generation,
    active_key_id,
    results,
    initialized,
    begin,
    attempting,
    acquired,
    finished,
):
    from contextlib import contextmanager

    class ObservedBackend(
        IntegrityProtectedRestrictedBackend
    ):
        observe_rotation = False

        @contextmanager
        def _exclusive_lock(self):
            observing = self.observe_rotation

            if observing:
                attempting.set()

            with super()._exclusive_lock():
                if observing:
                    acquired.set()

                yield

    backend = ObservedBackend(
        directory,
        account=account,
    )

    manager = VersionedRestrictedKeyManager(account)

    initialized.set()

    if not begin.wait(timeout=25):
        raise RuntimeError(
            "Rotation start coordination timed out"
        )

    backend.observe_rotation = True

    try:
        manager.rotate(
            backend,
            expected_generation=generation,
            expected_active_key_id=active_key_id,
        )

        results.put("rotated")

    finally:
        finished.set()


def test_rotation_waits_for_credential_transaction(environment):
    account, _, _, backend, manager = environment

    previous = manager.status()

    context = get_context("spawn")

    initialized = context.Event()
    begin = context.Event()
    ready = context.Event()
    resume = context.Event()

    attempting = context.Event()
    acquired = context.Event()
    finished = context.Event()

    results = context.Queue()

    writer = context.Process(
        target=paused_enrollment,
        args=(
            str(backend.directory),
            account,
            ready,
            resume,
        ),
    )

    rotator = context.Process(
        target=observed_rotation_worker,
        args=(
            str(backend.directory),
            account,
            previous["generation"],
            previous["active_key_id"],
            results,
            initialized,
            begin,
            attempting,
            acquired,
            finished,
        ),
    )

    try:
        # Initialize the rotation backend before any
        # credential transaction holds the storage lock.
        rotator.start()

        assert initialized.wait(timeout=15), (
            "Rotation backend initialization failed"
        )

        writer.start()

        assert ready.wait(timeout=15), (
            "Credential transaction did not acquire storage"
        )

        # Rotation now attempts the real storage lock
        # while the credential transaction holds it.
        begin.set()

        assert attempting.wait(timeout=10), (
            "Rotation did not attempt the storage lock"
        )

        assert not acquired.wait(timeout=0.5), (
            "Rotation acquired storage during credential write"
        )

        assert not finished.is_set()

        assert manager.status() == previous

        resume.set()

        writer.join(timeout=30)
        rotator.join(timeout=30)

        assert not writer.is_alive()
        assert not rotator.is_alive()

        assert writer.exitcode == 0
        assert rotator.exitcode == 0

        assert acquired.is_set()
        assert finished.is_set()

        assert results.get(timeout=5) == "rotated"

        current = manager.status()

        assert current["generation"] == 1

        assert (
            current["active_key_id"]
            != previous["active_key_id"]
        )

        original = records(backend)[0]

        assert (
            original["value"]["key_id"]
            == previous["active_key_id"]
        )

        repo = repository(backend, manager)

        assert repo.replace(
            USER,
            NEW,
            expected_revision=1,
        ) == 2

        updated = records(backend)

        assert updated[0] == original

        assert (
            updated[1]["value"]["key_id"]
            == current["active_key_id"]
        )

        assert PasswordHasher().verify_password(
            NEW,
            repo.get(USER).verifier,
        )

    finally:
        resume.set()
        begin.set()

        for process in (writer, rotator):
            if process.pid is not None:
                process.join(timeout=5)

                if process.is_alive():
                    process.terminate()
                    process.join()

        results.close()
