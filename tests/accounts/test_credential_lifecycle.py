import json
from multiprocessing import get_context

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
    CredentialAlreadyExistsError,
    CredentialUnavailableError,
    CredentialConflictError,
)
from engine.accounts.password_hasher import PasswordHasher
from engine.models import DataRecord
from engine.storage.restricted import RestrictedJsonStorageBackend
from engine.storage.record_encryption import RecordEncryption


USER = "user_" + "a" * 32
OTHER = "user_" + "b" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"
THIRD = "Synthetic-Third-Password-44!"


@pytest.fixture
def environment(tmp_path):
    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )

    key = RecordEncryption.generate_key()

    repository = CredentialRepository(
        backend,
        RecordEncryption(key),
    )

    repository.enroll(USER, OLD)

    return backend, key, repository


def records(backend):
    return json.loads(
        (backend.directory / "records.json").read_text()
    )


def write_records(backend, values):
    # Deliberately bypass the repository to simulate disk tampering.
    (backend.directory / "records.json").write_text(
        json.dumps(values)
    )


def test_replace_password(environment):
    backend, _, repository = environment
    original = records(backend)

    assert repository.replace(
        USER, NEW, expected_revision=1
    ) == 2

    credential = repository.get(USER)

    assert credential.revision == 2

    hasher = PasswordHasher()

    assert hasher.verify_password(
        NEW, credential.verifier
    )

    assert not hasher.verify_password(
        OLD, credential.verifier
    )

    assert records(backend)[:1] == original


def test_multiple_revisions(environment):
    _, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)
    repository.replace(USER, THIRD, expected_revision=2)

    credential = repository.get(USER)

    assert credential.revision == 3

    assert PasswordHasher().verify_password(
        THIRD, credential.verifier
    )


def test_stale_replacement(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    before = records(backend)

    with pytest.raises(CredentialConflictError):
        repository.replace(
            USER, THIRD, expected_revision=1
        )

    assert records(backend) == before


def test_stale_revocation(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    before = records(backend)

    with pytest.raises(CredentialConflictError):
        repository.revoke(USER, expected_revision=1)

    assert records(backend) == before


def test_revocation(environment):
    backend, key, repository = environment

    assert repository.revoke(
        USER, expected_revision=1
    ) == 2

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER)

    latest = records(backend)[-1]

    payload = RecordEncryption(key).decrypt(
        latest["value"],
        context={
            "source": USER,
            "category": "account",
            "data_type": "password_credential",
            "unit": "record",
        },
    )

    assert payload["status"] == "revoked"
    assert payload["verifier"] is None


def test_revoked_cannot_replace(environment):
    _, _, repository = environment

    repository.revoke(USER, expected_revision=1)

    with pytest.raises(CredentialUnavailableError):
        repository.replace(
            USER, NEW, expected_revision=2
        )


def test_revoked_cannot_reenroll(environment):
    _, _, repository = environment

    repository.revoke(USER, expected_revision=1)

    with pytest.raises(CredentialAlreadyExistsError):
        repository.enroll(USER, NEW)


def test_duplicate_revocation(environment):
    _, _, repository = environment

    repository.revoke(USER, expected_revision=1)

    with pytest.raises(CredentialUnavailableError):
        repository.revoke(USER, expected_revision=2)


@pytest.mark.parametrize(
    "revision",
    [None, True, False, 0, -1, "1", 1.0],
)
def test_invalid_revision(environment, revision):
    _, _, repository = environment

    with pytest.raises(CredentialRepositoryError):
        repository.replace(
            USER, NEW, expected_revision=revision
        )

    with pytest.raises(CredentialRepositoryError):
        repository.revoke(
            USER, expected_revision=revision
        )


def test_missing_intermediate_revision(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)
    repository.replace(USER, THIRD, expected_revision=2)

    values = records(backend)
    del values[1]

    write_records(backend, values)

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER)


def test_missing_initial_revision(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    write_records(backend, records(backend)[1:])

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER)


def test_reordered_history(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    write_records(backend, records(backend)[::-1])

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER)


def test_predecessor_tampering(environment):
    backend, _, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    values = records(backend)
    values[0]["updated_at"] = "2020-01-01T00:00:00Z"

    write_records(backend, values)

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER)


def test_reopen_latest_revision(environment):
    backend, key, repository = environment

    repository.replace(USER, NEW, expected_revision=1)

    reopened = CredentialRepository(
        RestrictedJsonStorageBackend(backend.directory),
        RecordEncryption(key),
    )

    assert reopened.get(USER).revision == 2

    assert PasswordHasher().verify_password(
        NEW, reopened.get(USER).verifier
    )


def test_account_isolation(environment):
    _, _, repository = environment

    repository.enroll(OTHER, THIRD)
    repository.replace(USER, NEW, expected_revision=1)
    repository.revoke(USER, expected_revision=2)

    assert repository.get(OTHER).revision == 1

    assert PasswordHasher().verify_password(
        THIRD, repository.get(OTHER).verifier
    )


def test_no_plaintext_or_verifiers_on_disk(environment):
    backend, _, repository = environment

    old_verifier = repository.get(USER).verifier

    repository.replace(USER, NEW, expected_revision=1)

    new_verifier = repository.get(USER).verifier

    raw = (backend.directory / "records.json").read_text()

    for secret in (OLD, NEW, old_verifier, new_verifier):
        assert secret not in raw

    assert "$argon2id$" not in raw


def test_legacy_schema_compatibility(tmp_path):
    backend = RestrictedJsonStorageBackend.provision(
        tmp_path / "restricted"
    )

    encryption = RecordEncryption(
        RecordEncryption.generate_key()
    )

    context = {
        "source": USER,
        "category": "account",
        "data_type": "password_credential",
        "unit": "record",
    }

    verifier = PasswordHasher().hash_password(OLD)

    legacy = DataRecord.create(
        id=1,
        value=encryption.encrypt(
            {
                "schema_version": 1,
                "revision": 1,
                "record_id": 1,
                "verifier": verifier,
            },
            context=context,
        ),
        **context,
    ).to_dict()

    backend.transact_records(
        lambda values: values.append(legacy)
    )

    repository = CredentialRepository(
        backend, encryption
    )

    assert repository.get(USER).revision == 1

    assert repository.replace(
        USER, NEW, expected_revision=1
    ) == 2

    assert records(backend)[0] == legacy

    assert PasswordHasher().verify_password(
        NEW, repository.get(USER).verifier
    )


def replacement_worker(directory, key, password, results):
    repository = CredentialRepository(
        RestrictedJsonStorageBackend(directory),
        RecordEncryption(key),
    )

    try:
        repository.replace(
            USER, password, expected_revision=1
        )
    except CredentialConflictError:
        results.put("conflict")
    else:
        results.put("replaced")


def test_concurrent_replacement(environment):
    backend, key, repository = environment

    context = get_context("spawn")
    results = context.Queue()

    processes = [
        context.Process(
            target=replacement_worker,
            args=(
                str(backend.directory),
                key,
                password,
                results,
            ),
        )
        for password in (NEW, THIRD)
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

        assert outcomes == ["conflict", "replaced"]
        assert repository.get(USER).revision == 2
        assert len(records(backend)) == 2

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

        results.close()
        results.join_thread()
