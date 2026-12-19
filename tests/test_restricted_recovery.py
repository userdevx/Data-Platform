"""Real process termination and restricted storage recovery."""

import json
import os
import signal
import uuid

from multiprocessing import get_context
from pathlib import Path

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
)

from engine.accounts.password_hasher import PasswordHasher

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
    RestrictedIntegrityError,
    RestrictedSnapshotCheckpoint,
    INTEGRITY_KEY,
    SERVICE,
)

from engine.storage.restricted_keys import (
    RestrictedKeyManager,
    KEY,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real SecretService integration",
)


USER = "user_" + "a" * 32

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"


class InterruptedBackend(
    IntegrityProtectedRestrictedBackend
):
    """Terminate a real process at a transaction boundary."""

    def __init__(self, directory, account, boundary):
        self.boundary = boundary

        super().__init__(
            directory,
            account=account,
        )

    @staticmethod
    def terminate():
        os.kill(os.getpid(), signal.SIGKILL)

    def _write_pending(self, records):
        if self.boundary == "partial_pending":
            fd = os.open(
                self._pending_path,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW,
                0o600,
            )

            try:
                os.write(fd, b'[{"incomplete":')
                os.fsync(fd)
            finally:
                os.close(fd)

            self._sync_directory(self.directory)
            self.terminate()

        super()._write_pending(records)

        if self.boundary == "before_checkpoint":
            self.terminate()

    def _promote_pending(self):
        if self.boundary == "after_checkpoint":
            self.terminate()

        result = super()._promote_pending()

        if self.boundary == "after_promotion":
            self.terminate()

        return result


def interrupted_worker(
    directory,
    account,
    boundary,
):
    backend = InterruptedBackend(
        directory,
        account,
        boundary,
    )

    repository = CredentialRepository.from_key_manager(
        backend,
        RestrictedKeyManager(account),
    )

    repository.replace(
        USER,
        NEW,
        expected_revision=1,
    )

    raise AssertionError(
        "Expected process interruption did not occur"
    )


@pytest.fixture
def qualification(tmp_path):
    account = "qualification-" + uuid.uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({KEY, INTEGRITY_KEY}),
    )

    lock = (
        Path(f"/run/user/{os.geteuid()}")
        / f"dataworc-restricted-key-{account}.lock"
    )

    try:
        manager = RestrictedKeyManager(account)
        manager.provision()

        backend = (
            IntegrityProtectedRestrictedBackend.provision(
                tmp_path / "restricted",
                account=account,
            )
        )

        repository = CredentialRepository.from_key_manager(
            backend,
            manager,
        )

        repository.enroll(USER, OLD)

        yield account, backend, repository

    finally:
        for key in (INTEGRITY_KEY, KEY):
            store.delete(
                account=account,
                key=key,
            )

            with pytest.raises(CredentialNotFoundError):
                store.get(
                    account=account,
                    key=key,
                )

        lock.unlink(missing_ok=True)


def interrupt(account, backend, boundary):
    context = get_context("spawn")

    process = context.Process(
        target=interrupted_worker,
        args=(
            str(backend.directory),
            account,
            boundary,
        ),
    )

    try:
        process.start()
        process.join(timeout=45)

        assert not process.is_alive()

        assert process.exitcode == -signal.SIGKILL

    finally:
        if process.is_alive():
            process.kill()
            process.join()


def reopen(account, backend):
    return CredentialRepository.from_key_manager(
        IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=account,
        ),
        RestrictedKeyManager(account),
    )


def checkpoint(account, backend):
    return RestrictedSnapshotCheckpoint(
        backend.directory,
        account,
    ).load()


@pytest.mark.parametrize(
    "boundary,revision,password",
    [
        ("partial_pending", 1, OLD),
        ("before_checkpoint", 1, OLD),
        ("after_checkpoint", 2, NEW),
        ("after_promotion", 2, NEW),
    ],
)
def test_interrupted_transaction(
    qualification,
    boundary,
    revision,
    password,
):
    account, backend, _ = qualification

    interrupt(
        account,
        backend,
        boundary,
    )

    before = checkpoint(account, backend)

    recovered = reopen(account, backend)

    credential = recovered.get(USER)

    assert credential.revision == revision

    hasher = PasswordHasher()

    assert hasher.verify_password(
        password,
        credential.verifier,
    )

    rejected = NEW if password == OLD else OLD

    assert not hasher.verify_password(
        rejected,
        credential.verifier,
    )

    assert checkpoint(account, backend) == before

    assert before["generation"] == revision

    assert not (
        backend.directory / "records.pending.json"
    ).exists()

    # Reopening again must produce the same result.
    assert reopen(
        account,
        backend,
    ).get(USER).revision == revision


def test_missing_pending_fails_closed(qualification):
    account, backend, _ = qualification

    interrupt(
        account,
        backend,
        "after_checkpoint",
    )

    pending = (
        backend.directory / "records.pending.json"
    )

    assert pending.exists()

    pending.unlink()

    before = checkpoint(account, backend)

    with pytest.raises(RestrictedIntegrityError):
        reopen(account, backend)

    assert checkpoint(account, backend) == before


def test_modified_pending_fails_closed(qualification):
    account, backend, _ = qualification

    interrupt(
        account,
        backend,
        "after_checkpoint",
    )

    pending = (
        backend.directory / "records.pending.json"
    )

    records = json.loads(pending.read_bytes())

    records[-1]["source"] = (
        "user_" + "b" * 32
    )

    pending.write_text(json.dumps(records))

    before = checkpoint(account, backend)

    with pytest.raises(RestrictedIntegrityError):
        reopen(account, backend)

    assert checkpoint(account, backend) == before


def test_recovery_never_reconstructs_checkpoint(
    qualification,
):
    account, backend, _ = qualification

    interrupt(
        account,
        backend,
        "after_checkpoint",
    )

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({INTEGRITY_KEY}),
    )

    store.delete(
        account=account,
        key=INTEGRITY_KEY,
    )

    with pytest.raises(RestrictedIntegrityError):
        reopen(account, backend)

    with pytest.raises(CredentialNotFoundError):
        store.get(
            account=account,
            key=INTEGRITY_KEY,
        )


def test_symlink_pending_fails_closed(
    qualification,
    tmp_path,
):
    account, backend, _ = qualification

    interrupt(
        account,
        backend,
        "after_checkpoint",
    )

    pending = (
        backend.directory / "records.pending.json"
    )

    target = tmp_path / "external-records.json"

    target.write_bytes(pending.read_bytes())
    target.chmod(0o600)

    original = target.read_bytes()

    pending.unlink()
    pending.symlink_to(target)

    with pytest.raises(RestrictedIntegrityError):
        reopen(account, backend)

    assert target.read_bytes() == original


def test_normal_commit_removes_pending(
    qualification,
):
    account, backend, repository = qualification

    assert repository.replace(
        USER,
        NEW,
        expected_revision=1,
    ) == 2

    assert not (
        backend.directory / "records.pending.json"
    ).exists()

    assert checkpoint(
        account,
        backend,
    )["generation"] == 2

    assert reopen(
        account,
        backend,
    ).get(USER).revision == 2
