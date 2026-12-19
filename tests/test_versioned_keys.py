"""Persistent versioned keys verified against the real keyring."""

import json
import multiprocessing
import os

from pathlib import Path
from uuid import uuid4

import pytest

from engine.accounts.code_secret import (
    KEY as OTP_KEY,
)

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.record_encryption import (
    RecordEncryption,
)

from engine.storage.restricted_keys import (
    KEY,
    SERVICE,
    RestrictedKeyError,
    RestrictedKeyManager,
)

from engine.storage.versioned_keys import (
    VERSIONED_KEY,
    VersionedKeyError,
    VersionedRestrictedKeyManager,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Explicit real keyring verification required",
)

CONTEXT = {
    "source": "user_" + "a" * 32,
    "category": "account",
    "data_type": "password_credential",
    "unit": "record",
}

VALUE = {
    "revision": 1,
    "value": "synthetic-qualification-value",
}


@pytest.fixture
def account():
    name = "qualification-" + uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({
            KEY,
            VERSIONED_KEY,
            OTP_KEY,
        }),
    )

    yield name, store

    for key in (VERSIONED_KEY, KEY, OTP_KEY):
        store.delete(account=name, key=key)

        with pytest.raises(CredentialNotFoundError):
            store.get(account=name, key=key)

    lock = Path(
        f"/run/user/{os.geteuid()}"
    ) / f"dataworc-restricted-key-{name}.lock"

    lock.unlink(missing_ok=True)


@pytest.fixture
def initialized(account):
    name, store = account

    legacy = RestrictedKeyManager(name)
    legacy.provision()

    manager = VersionedRestrictedKeyManager(name)
    manager.initialize()

    return name, store, legacy, manager


def read_collection(name, store):
    return json.loads(
        store.get(
            account=name,
            key=VERSIONED_KEY,
        )
    )


def write_collection(name, store, value):
    store.set(
        account=name,
        key=VERSIONED_KEY,
        secret=json.dumps(value),
    )


def test_missing_collection_never_created(account):
    name, store = account

    manager = VersionedRestrictedKeyManager(name)

    with pytest.raises(VersionedKeyError):
        manager.encryption()

    with pytest.raises(CredentialNotFoundError):
        store.get(account=name, key=VERSIONED_KEY)


def test_missing_legacy_key_never_created(account):
    name, store = account

    manager = VersionedRestrictedKeyManager(name)

    with pytest.raises(RestrictedKeyError):
        manager.initialize()

    for key in (KEY, VERSIONED_KEY):
        with pytest.raises(CredentialNotFoundError):
            store.get(account=name, key=key)


def test_initialize_preserves_legacy_key(account):
    name, store = account

    legacy = RestrictedKeyManager(name)
    legacy.provision()

    original = legacy.load()

    manager = VersionedRestrictedKeyManager(name)
    manager.initialize()

    status = manager.status()

    assert status["generation"] == 0
    assert status["key_count"] == 1

    assert (
        status["active_key_id"]
        == status["legacy_key_id"]
    )

    assert legacy.load() == original

    value = read_collection(name, store)

    assert (
        bytes.fromhex(
            value["keys"][status["legacy_key_id"]]
        )
        == original
    )


def test_existing_collection_not_overwritten(initialized):
    name, store, legacy, manager = initialized

    before = store.get(
        account=name,
        key=VERSIONED_KEY,
    )

    with pytest.raises(VersionedKeyError):
        manager.initialize()

    assert store.get(
        account=name,
        key=VERSIONED_KEY,
    ) == before


def test_status_excludes_key_material(initialized):
    name, store, legacy, manager = initialized

    status = manager.status()

    assert "keys" not in status
    assert legacy.load().hex() not in json.dumps(status)


def test_legacy_cipher_compatibility(initialized):
    name, store, legacy, manager = initialized

    envelope = legacy.encryption().encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert envelope["version"] == 1

    assert manager.encryption().decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE


def test_versioned_encryption_persistence(initialized):
    name, store, legacy, manager = initialized

    envelope = manager.encryption().encrypt(
        VALUE,
        context=CONTEXT,
    )

    assert envelope["version"] == 2

    reopened = VersionedRestrictedKeyManager(name)

    assert reopened.encryption().decrypt(
        envelope,
        context=CONTEXT,
    ) == VALUE


def test_existing_otp_secret_preserved(account):
    name, store = account

    otp = os.urandom(32).hex()

    store.set(
        account=name,
        key=OTP_KEY,
        secret=otp,
    )

    RestrictedKeyManager(name).provision()

    manager = VersionedRestrictedKeyManager(name)
    manager.initialize()

    assert store.get(
        account=name,
        key=OTP_KEY,
    ) == otp


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", 2),
        ("version", True),
        ("generation", -1),
        ("generation", True),
        ("generation", 1),
        ("account", "another-account"),
        ("active_key_id", "invalid"),
        ("legacy_key_id", "invalid"),
        ("keys", {}),
        ("keys", []),
    ],
)
def test_invalid_metadata_rejected(
    initialized,
    field,
    value,
):
    name, store, legacy, manager = initialized

    collection = read_collection(name, store)
    collection[field] = value

    write_collection(name, store, collection)

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_missing_active_key(initialized):
    name, store, legacy, manager = initialized

    value = read_collection(name, store)
    value["active_key_id"] = "key_" + uuid4().hex

    write_collection(name, store, value)

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_invalid_key_material(initialized):
    name, store, legacy, manager = initialized

    value = read_collection(name, store)

    value["keys"][value["legacy_key_id"]] = "invalid"

    write_collection(name, store, value)

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_legacy_key_mismatch(initialized):
    name, store, legacy, manager = initialized

    value = read_collection(name, store)

    value["keys"][value["legacy_key_id"]] = (
        RecordEncryption.generate_key().hex()
    )

    write_collection(name, store, value)

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_missing_original_key(initialized):
    name, store, legacy, manager = initialized

    store.delete(account=name, key=KEY)

    with pytest.raises(RestrictedKeyError):
        manager.encryption()


def test_duplicate_json_fields_rejected(initialized):
    name, store, legacy, manager = initialized

    raw = store.get(
        account=name,
        key=VERSIONED_KEY,
    )

    duplicate = raw[:-1] + ',"version":1}'

    store.set(
        account=name,
        key=VERSIONED_KEY,
        secret=duplicate,
    )

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_malformed_collection_not_overwritten(initialized):
    name, store, legacy, manager = initialized

    store.set(
        account=name,
        key=VERSIONED_KEY,
        secret="invalid-json",
    )

    with pytest.raises(VersionedKeyError):
        manager.initialize()

    assert store.get(
        account=name,
        key=VERSIONED_KEY,
    ) == "invalid-json"


def test_oversized_collection_rejected(initialized):
    name, store, legacy, manager = initialized

    store.set(
        account=name,
        key=VERSIONED_KEY,
        secret="x" * 16385,
    )

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_duplicate_key_material_rejected(initialized):
    name, store, legacy, manager = initialized

    value = read_collection(name, store)

    identifier = "key_" + uuid4().hex

    value["keys"][identifier] = (
        value["keys"][value["legacy_key_id"]]
    )

    value["generation"] = 1
    value["active_key_id"] = identifier

    write_collection(name, store, value)

    with pytest.raises(VersionedKeyError):
        manager.encryption()


def test_historical_key_collection_readback(initialized):
    name, store, legacy, manager = initialized

    original = manager.encryption().encrypt(
        VALUE,
        context=CONTEXT,
    )

    value = read_collection(name, store)

    identifier = "key_" + uuid4().hex

    value["keys"][identifier] = (
        RecordEncryption.generate_key().hex()
    )

    value["generation"] = 1
    value["active_key_id"] = identifier

    # Synthetic persisted collection qualification only.
    # This is not the production rotation operation.
    write_collection(name, store, value)

    reopened = VersionedRestrictedKeyManager(name)
    cipher = reopened.encryption()

    assert cipher.active_key_id == identifier

    assert cipher.decrypt(
        original,
        context=CONTEXT,
    ) == VALUE

    assert cipher.encrypt(
        VALUE,
        context=CONTEXT,
    )["key_id"] == identifier


def _initialize_process(account, barrier, queue):
    try:
        manager = VersionedRestrictedKeyManager(account)

        barrier.wait(timeout=30)

        try:
            manager.initialize()
            result = "created"

        except VersionedKeyError:
            result = "existing"

        status = manager.status()

        queue.put((
            result,
            status["active_key_id"],
        ))

    except Exception as error:
        queue.put((
            "error",
            type(error).__name__,
        ))


def test_concurrent_initialization(account):
    name, store = account

    RestrictedKeyManager(name).provision()

    ctx = multiprocessing.get_context("spawn")

    barrier = ctx.Barrier(3)
    queue = ctx.Queue()

    processes = [
        ctx.Process(
            target=_initialize_process,
            args=(name, barrier, queue),
        )
        for _ in range(3)
    ]

    try:
        for process in processes:
            process.start()

        results = [
            queue.get(timeout=45)
            for _ in processes
        ]

        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0

        assert sorted(
            item[0] for item in results
        ) == ["created", "existing", "existing"]

        assert len({
            item[1] for item in results
        }) == 1

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)

        queue.close()
        queue.join_thread()


def _decrypt_process(account, envelope, queue):
    try:
        manager = VersionedRestrictedKeyManager(account)

        result = manager.encryption().decrypt(
            envelope,
            context=CONTEXT,
        )

        queue.put(result == VALUE)

    except Exception:
        queue.put(False)


def test_independent_process_decryption(initialized):
    name, store, legacy, manager = initialized

    envelope = manager.encryption().encrypt(
        VALUE,
        context=CONTEXT,
    )

    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()

    process = ctx.Process(
        target=_decrypt_process,
        args=(name, envelope, queue),
    )

    try:
        process.start()

        assert queue.get(timeout=30) is True

        process.join(timeout=15)

        assert process.exitcode == 0

    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)

        queue.close()
        queue.join_thread()
