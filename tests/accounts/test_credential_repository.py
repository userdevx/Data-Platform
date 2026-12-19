import json
import os
import secrets
import subprocess
import sys
import uuid

from multiprocessing import get_context

import pytest

from engine.accounts.password_hasher import PasswordHasher

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialRepositoryError,
    CredentialAlreadyExistsError,
    CredentialUnavailableError,
)

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.json_backend import LocalJsonStorageBackend

from engine.storage.restricted import (
    RestrictedJsonStorageBackend,
)

from engine.storage.record_encryption import RecordEncryption

from engine.storage.restricted_keys import (
    RestrictedKeyManager,
    SERVICE,
    KEY,
)


USER_ID = "user_" + "a" * 32
OTHER_USER = "user_" + "b" * 32

PASSWORD = "Synthetic-Qualification-Password-42!"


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

    return backend, key, repository


def test_initial_enrollment(environment):
    _, _, repository = environment

    assert repository.enroll(USER_ID, PASSWORD) == 1

    credential = repository.get(USER_ID)

    assert credential.user_id == USER_ID
    assert credential.revision == 1

    assert PasswordHasher().verify_password(
        PASSWORD,
        credential.verifier,
    )


def test_wrong_password_rejected(environment):
    _, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    credential = repository.get(USER_ID)

    assert not PasswordHasher().verify_password(
        "incorrect-password",
        credential.verifier,
    )


def test_no_plaintext_or_verifier_on_disk(environment):
    backend, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    credential = repository.get(USER_ID)

    raw = (
        backend.directory / "records.json"
    ).read_text()

    assert PASSWORD not in raw
    assert credential.verifier not in raw
    assert "$argon2id$" not in raw
    assert credential.verifier not in repr(credential)


def test_duplicate_enrollment_rejected(environment):
    backend, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    path = backend.directory / "records.json"
    before = path.read_bytes()

    with pytest.raises(CredentialAlreadyExistsError):
        repository.enroll(
            USER_ID,
            "Another-Synthetic-Password-42!",
        )

    assert path.read_bytes() == before


def test_missing_credential_rejected(environment):
    _, _, repository = environment

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER_ID)


@pytest.mark.parametrize(
    "identifier",
    [
        None,
        "",
        "invalid",
        "../account",
        "user_" + "z" * 32,
    ],
)
def test_invalid_account_identifier(
    environment,
    identifier,
):
    _, _, repository = environment

    with pytest.raises(CredentialRepositoryError):
        repository.get(identifier)


def test_reopen_storage(environment):
    backend, key, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    reopened = CredentialRepository(
        RestrictedJsonStorageBackend(
            backend.directory
        ),
        RecordEncryption(key),
    )

    assert PasswordHasher().verify_password(
        PASSWORD,
        reopened.get(USER_ID).verifier,
    )


def test_wrong_encryption_key(environment):
    backend, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    other = CredentialRepository(
        backend,
        RecordEncryption(
            RecordEncryption.generate_key()
        ),
    )

    with pytest.raises(CredentialUnavailableError):
        other.get(USER_ID)


def test_account_binding(environment):
    backend, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    path = backend.directory / "records.json"

    records = json.loads(path.read_text())

    records[0]["source"] = OTHER_USER

    path.write_text(json.dumps(records))

    with pytest.raises(CredentialUnavailableError):
        repository.get(OTHER_USER)


def test_record_identifier_binding(environment):
    backend, _, repository = environment

    repository.enroll(USER_ID, PASSWORD)

    path = backend.directory / "records.json"

    records = json.loads(path.read_text())

    records[0]["id"] = 100

    path.write_text(json.dumps(records))

    with pytest.raises(CredentialUnavailableError):
        repository.get(USER_ID)


def test_general_storage_rejected(tmp_path):
    backend = LocalJsonStorageBackend(
        str(tmp_path / "general.json")
    )

    with pytest.raises(CredentialRepositoryError):
        CredentialRepository(
            backend,
            RecordEncryption(
                RecordEncryption.generate_key()
            ),
        )


def enrollment_worker(directory, key, results):
    repository = CredentialRepository(
        RestrictedJsonStorageBackend(directory),
        RecordEncryption(key),
    )

    try:
        repository.enroll(USER_ID, PASSWORD)
    except CredentialAlreadyExistsError:
        results.put("duplicate")
    else:
        results.put("created")


def test_concurrent_enrollment(environment):
    backend, key, repository = environment

    context = get_context("spawn")
    results = context.Queue()

    processes = [
        context.Process(
            target=enrollment_worker,
            args=(
                str(backend.directory),
                key,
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
            "created",
            "duplicate",
            "duplicate",
        ]

        assert repository.get(USER_ID).revision == 1

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

        results.close()


@pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real SecretService integration",
)
def test_complete_persistent_credential_workflow(tmp_path):
    account = "qualification-" + uuid.uuid4().hex

    manager = RestrictedKeyManager(account)

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({KEY}),
    )

    try:
        manager.provision()

        directory = tmp_path / "restricted"

        backend = RestrictedJsonStorageBackend.provision(
            directory
        )

        repository = CredentialRepository.from_key_manager(
            backend,
            manager,
        )

        repository.enroll(USER_ID, PASSWORD)

        program = """
import json
import sys

from engine.accounts.password_hasher import PasswordHasher
from engine.accounts.credential_repository import CredentialRepository
from engine.storage.restricted import RestrictedJsonStorageBackend
from engine.storage.restricted_keys import RestrictedKeyManager

payload = json.load(sys.stdin)

repository = CredentialRepository.from_key_manager(
    RestrictedJsonStorageBackend(payload["directory"]),
    RestrictedKeyManager(payload["account"]),
)

credential = repository.get(payload["user_id"])

assert PasswordHasher().verify_password(
    payload["password"],
    credential.verifier,
)

print("Independent credential retrieval: PASS")
"""

        result = subprocess.run(
            [sys.executable, "-c", program],
            input=json.dumps({
                "directory": str(directory),
                "account": account,
                "user_id": USER_ID,
                "password": PASSWORD,
            }),
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )

        assert (
            "Independent credential retrieval: PASS"
            in result.stdout
        )

    finally:
        store.delete(account=account, key=KEY)

        with pytest.raises(CredentialNotFoundError):
            store.get(account=account, key=KEY)
