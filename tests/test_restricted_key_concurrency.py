import hashlib
import os
import stat
import uuid

from pathlib import Path
from multiprocessing import get_context

import pytest

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted_keys import (
    RestrictedKeyManager,
    RestrictedKeyError,
    SERVICE,
    KEY,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real SecretService integration",
)


@pytest.fixture
def qualification():
    account = "qualification-" + uuid.uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({KEY}),
    )

    lock = (
        Path(f"/run/user/{os.geteuid()}")
        / f"dataworc-restricted-key-{account}.lock"
    )

    try:
        yield account, store, lock

    finally:
        store.delete(account=account, key=KEY)

        with pytest.raises(CredentialNotFoundError):
            store.get(account=account, key=KEY)

        # All child processes must have exited before
        # removing this disposable qualification lock.
        lock.unlink(missing_ok=True)


def provision_worker(account, barrier, results):
    manager = RestrictedKeyManager(account)

    barrier.wait(timeout=30)

    try:
        manager.provision()

    except RestrictedKeyError as error:
        if str(error) != (
            "Restricted encryption key already exists"
        ):
            raise

        outcome = "existing"

    else:
        outcome = "created"

    fingerprint = hashlib.sha256(
        manager.load()
    ).hexdigest()

    results.put((outcome, fingerprint))


def test_concurrent_key_provisioning(qualification):
    account, _, lock = qualification

    context = get_context("spawn")
    results = context.Queue()
    barrier = context.Barrier(4)

    processes = [
        context.Process(
            target=provision_worker,
            args=(account, barrier, results),
        )
        for _ in range(4)
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=45)

            assert not process.is_alive()
            assert process.exitcode == 0

        outcomes = [
            results.get(timeout=5)
            for _ in processes
        ]

        assert sorted(
            outcome for outcome, _ in outcomes
        ) == [
            "created",
            "existing",
            "existing",
            "existing",
        ]

        fingerprints = {
            fingerprint
            for _, fingerprint in outcomes
        }

        assert len(fingerprints) == 1

        manager = RestrictedKeyManager(account)

        assert hashlib.sha256(
            manager.load()
        ).hexdigest() in fingerprints

        assert stat.S_IMODE(
            lock.stat().st_mode
        ) == 0o600

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()

        results.close()
        results.join_thread()


def test_existing_key_preserved(qualification):
    account, _, _ = qualification

    manager = RestrictedKeyManager(account)
    manager.provision()

    original = manager.load()

    with pytest.raises(RestrictedKeyError):
        manager.provision()

    assert manager.load() == original


def test_insecure_lock_rejected(qualification):
    account, store, lock = qualification

    lock.touch(mode=0o600)
    lock.chmod(0o644)

    with pytest.raises(RestrictedKeyError):
        RestrictedKeyManager(account).provision()

    with pytest.raises(CredentialNotFoundError):
        store.get(account=account, key=KEY)


def test_symlink_lock_rejected(
    qualification,
    tmp_path,
):
    account, store, lock = qualification

    target = tmp_path / "target"
    target.write_text("qualification")

    lock.symlink_to(target)

    with pytest.raises(RestrictedKeyError):
        RestrictedKeyManager(account).provision()

    assert target.read_text() == "qualification"

    with pytest.raises(CredentialNotFoundError):
        store.get(account=account, key=KEY)


def test_hardlink_lock_rejected(qualification):
    account, store, lock = qualification

    target = lock.with_suffix(".target")

    try:
        target.touch(mode=0o600)
        os.link(target, lock)

        with pytest.raises(RestrictedKeyError):
            RestrictedKeyManager(account).provision()

        with pytest.raises(CredentialNotFoundError):
            store.get(account=account, key=KEY)

    finally:
        target.unlink(missing_ok=True)


def test_missing_key_never_created_by_load(qualification):
    account, store, lock = qualification

    with pytest.raises(RestrictedKeyError):
        RestrictedKeyManager(account).load()

    assert not lock.exists()

    with pytest.raises(CredentialNotFoundError):
        store.get(account=account, key=KEY)
