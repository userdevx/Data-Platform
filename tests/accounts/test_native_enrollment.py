"""Real transactional verification and enrollment tests."""

import os
import secrets

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from multiprocessing import get_context
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
    CredentialUnavailableError,
)
from engine.accounts.models import (
    AccountRole,
    AccountStatus,
)
from engine.accounts.native_authentication import (
    AuthenticationRejectedError,
    NativeAuthenticationService,
)
from engine.accounts.native_enrollment import (
    EnrollmentRejectedError,
    NativeEnrollmentService,
)
from engine.accounts.one_time_code import (
    CodePolicy,
    CodePurpose,
    OneTimeCodeService,
    VerificationOutcome,
)
from engine.accounts.one_time_code_repository import (
    OneTimeCodeRepository,
)
from engine.accounts.password_hasher import PasswordHasher
from engine.accounts.password_policy import (
    PasswordPolicy,
    PasswordRules,
)
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService
from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend
from engine.storage.restricted_integrity import (
    INTEGRITY_KEY,
    IntegrityProtectedRestrictedBackend,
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


PURPOSE = CodePurpose.EMAIL_VERIFICATION
PASSWORD = "Synthetic-Enrollment-Password-42!"
REPLACEMENT = "Synthetic-Replacement-Password-43!"


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def verification(tmp_path):
    path = tmp_path / "profiles.json"

    backend = LocalJsonStorageBackend(str(path))

    policy = CodePolicy(
        ttl=timedelta(minutes=10),
        resend_after=timedelta(seconds=60),
        digits=6,
        max_attempts=3,
    )

    secret = secrets.token_bytes(32)
    clock = Clock()

    codes = OneTimeCodeService(secret, policy, clock)

    repository = OneTimeCodeRepository.from_backend(
        backend
    )

    accounts = AccountService(
        repository=AccountRepository(
            query_service=QueryService(backend)
        )
    )

    return SimpleNamespace(
        path=path,
        backend=backend,
        policy=policy,
        secret=secret,
        clock=clock,
        codes=codes,
        repository=repository,
        accounts=accounts,
    )


def issue(env, user_id, purpose=PURPOSE):
    plain, record = env.codes.issue(
        user_id,
        purpose,
    )

    env.repository.save(record)

    return plain, record


def verify(env, user_id, candidate):
    return env.repository.verify_latest(
        user_id=user_id,
        purpose=PURPOSE,
        candidate=candidate,
        codes=env.codes,
    )


def wrong(code):
    return f"{(int(code) + 1) % 1000000:06d}"


def test_missing_verification(verification):
    assert verify(
        verification,
        "user_missing",
        "123456",
    ) is None


def test_atomic_single_use(verification):
    env = verification
    code, _ = issue(env, "user_1")

    assert verify(
        env,
        "user_1",
        code,
    )[0] is VerificationOutcome.VERIFIED

    reopened = OneTimeCodeRepository.from_backend(
        LocalJsonStorageBackend(str(env.path))
    )

    assert reopened.verify_latest(
        user_id="user_1",
        purpose=PURPOSE,
        candidate=code,
        codes=env.codes,
    )[0] is VerificationOutcome.USED


def test_persisted_attempt_limit(verification):
    env = verification
    code, _ = issue(env, "user_1")

    for _ in range(3):
        verify(env, "user_1", wrong(code))

    assert verify(
        env,
        "user_1",
        code,
    )[0] is VerificationOutcome.LOCKED

    assert env.repository.latest(
        "user_1",
        PURPOSE,
    ).attempts == 3


def test_expired_verification(verification):
    env = verification
    code, _ = issue(env, "user_1")

    env.clock.now += timedelta(minutes=10)

    assert verify(
        env,
        "user_1",
        code,
    )[0] is VerificationOutcome.EXPIRED


@pytest.mark.parametrize("terminal", ["used", "revoked"])
def test_stale_version_cannot_restore_code(
    verification,
    terminal,
):
    env = verification
    code, original = issue(env, "user_1")

    if terminal == "used":
        verify(env, "user_1", code)
        expected = VerificationOutcome.USED
    else:
        env.repository.save(
            env.codes.revoke(original)
        )
        expected = VerificationOutcome.REVOKED

    env.repository.save(
        replace(original, attempts=1)
    )

    assert verify(
        env,
        "user_1",
        code,
    )[0] is expected


def test_other_account_cannot_consume_code(verification):
    env = verification
    code, _ = issue(env, "user_1")

    assert verify(env, "user_2", code) is None

    assert verify(
        env,
        "user_1",
        code,
    )[0] is VerificationOutcome.VERIFIED


def test_password_reset_code_not_used_for_signup(
    verification,
):
    env = verification

    code, _ = issue(
        env,
        "user_1",
        CodePurpose.PASSWORD_RESET,
    )

    assert verify(
        env,
        "user_1",
        code,
    ) is None


def verify_worker(
    path,
    secret,
    policy,
    moment,
    user_id,
    candidate,
    barrier,
    results,
):
    service = OneTimeCodeService(
        secret,
        policy,
        lambda: moment,
    )

    repository = OneTimeCodeRepository.from_backend(
        LocalJsonStorageBackend(path)
    )

    barrier.wait(timeout=20)

    outcome, _ = repository.verify_latest(
        user_id=user_id,
        purpose=PURPOSE,
        candidate=candidate,
        codes=service,
    )

    results.put(outcome.value)


def concurrent_verify(env, user_id, candidate):
    context = get_context("spawn")

    barrier = context.Barrier(4)
    results = context.Queue()

    workers = [
        context.Process(
            target=verify_worker,
            args=(
                str(env.path),
                env.secret,
                env.policy,
                env.clock.now,
                user_id,
                candidate,
                barrier,
                results,
            ),
        )
        for _ in range(3)
    ]

    try:
        for worker in workers:
            worker.start()

        barrier.wait(timeout=20)

        outcomes = [
            results.get(timeout=20)
            for _ in workers
        ]

        for worker in workers:
            worker.join(timeout=15)

            assert not worker.is_alive()
            assert worker.exitcode == 0

        return outcomes

    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()

        results.close()


def test_concurrent_single_use(verification):
    env = verification
    code, _ = issue(env, "user_1")

    outcomes = concurrent_verify(
        env,
        "user_1",
        code,
    )

    assert outcomes.count(
        VerificationOutcome.VERIFIED.value
    ) == 1

    assert outcomes.count(
        VerificationOutcome.USED.value
    ) == 2


def test_concurrent_attempt_limit(verification):
    env = verification
    code, _ = issue(env, "user_1")

    outcomes = concurrent_verify(
        env,
        "user_1",
        wrong(code),
    )

    assert outcomes.count(
        VerificationOutcome.INCORRECT.value
    ) == 2

    assert outcomes.count(
        VerificationOutcome.LOCKED.value
    ) == 1

    assert verify(
        env,
        "user_1",
        code,
    )[0] is VerificationOutcome.LOCKED


@pytest.fixture
def native(verification, tmp_path):
    if os.environ.get(
        "DATAWORC_TEST_REAL_KEYRING"
    ) != "1":
        pytest.skip("Requires real keyring")

    env = verification

    name = "qualification-" + uuid4().hex

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({
            KEY,
            INTEGRITY_KEY,
            VERSIONED_KEY,
        }),
    )

    try:
        RestrictedKeyManager(name).provision()

        protected = (
            IntegrityProtectedRestrictedBackend.provision(
                tmp_path / "restricted",
                account=name,
            )
        )

        manager = VersionedRestrictedKeyManager(name)
        manager.initialize()

        env.credentials = (
            CredentialRepository.from_versioned_key_manager(
                protected,
                manager,
            )
        )

        env.rules = PasswordRules(
            PasswordPolicy(
                min_length=15,
                max_length=128,
                generated_length=24,
                blocklist=frozenset(),
            )
        )

        env.enrollment = NativeEnrollmentService(
            profile_backend=env.backend,
            credential_backend=protected,
            codes=env.codes,
            password_rules=env.rules,
        )

        env.authentication = NativeAuthenticationService(
            accounts=env.accounts,
            backend=protected,
            password_rules=env.rules,
        )

        yield env

    finally:
        for key in (
            VERSIONED_KEY,
            INTEGRITY_KEY,
            KEY,
        ):
            store.delete(account=name, key=key)

            with pytest.raises(
                CredentialNotFoundError
            ):
                store.get(account=name, key=key)

        lock = (
            Path(f"/run/user/{os.geteuid()}")
            / f"dataworc-restricted-key-{name}.lock"
        )

        lock.unlink(missing_ok=True)


def create_pending(
    env,
    *,
    status=AccountStatus.PENDING,
    role=AccountRole.USER,
):
    account = env.accounts.create_account(
        username="nativeuser",
        email="nativeuser@example.test",
        role=role,
        status=status,
    )

    code, _ = issue(env, account.user_id)

    return account, code


def enroll(env, account, code, password=PASSWORD):
    return env.enrollment.enroll(
        email=account.email,
        code=code,
        password=password,
    )


def test_verified_credential_enrollment(native):
    account, code = create_pending(native)

    result = enroll(native, account, code)

    assert result.user_id == account.user_id
    assert result.revision == 1

    credential = native.credentials.get(
        account.user_id
    )

    assert PasswordHasher().verify_password(
        PASSWORD,
        credential.verifier,
    )

    native.accounts.rebuild_indexes()

    assert native.accounts.get_account(
        account.user_id
    ).status == AccountStatus.PENDING

    assert PASSWORD not in native.path.read_text()

    assert credential.verifier not in (
        native.path.read_text()
    )


def test_login_requires_account_activation(native):
    account, code = create_pending(native)

    enroll(native, account, code)

    with pytest.raises(
        AuthenticationRejectedError
    ):
        native.authentication.authenticate(
            account.email,
            PASSWORD,
        )

    # Explicit trusted activation by the existing
    # Account Engine in this isolated test only.
    native.accounts.set_status(
        account.user_id,
        AccountStatus.ACTIVE,
    )

    principal = native.authentication.authenticate(
        account.email,
        PASSWORD,
    )

    assert principal.user_id == account.user_id


def test_unverified_password_not_persisted(native):
    account, code = create_pending(native)

    with pytest.raises(EnrollmentRejectedError):
        enroll(native, account, wrong(code))

    with pytest.raises(CredentialUnavailableError):
        native.credentials.get(account.user_id)


def test_weak_password_preserves_code(native):
    account, code = create_pending(native)

    with pytest.raises(EnrollmentRejectedError):
        enroll(
            native,
            account,
            code,
            password="weak",
        )

    assert enroll(
        native,
        account,
        code,
    ).revision == 1


def test_duplicate_enrollment_does_not_replace_password(
    native,
):
    account, code = create_pending(native)

    enroll(native, account, code)

    native.clock.now += timedelta(minutes=1)

    fresh, _ = issue(native, account.user_id)

    with pytest.raises(EnrollmentRejectedError):
        enroll(
            native,
            account,
            fresh,
            password=REPLACEMENT,
        )

    existing = native.credentials.get(account.user_id)

    assert existing.revision == 1

    assert PasswordHasher().verify_password(
        PASSWORD,
        existing.verifier,
    )


@pytest.mark.parametrize(
    "status",
    [
        AccountStatus.ACTIVE,
        AccountStatus.DISABLED,
        AccountStatus.PROVISIONING,
        AccountStatus.BINDING_FAILED,
    ],
)
def test_disallowed_account_states(native, status):
    account, code = create_pending(
        native,
        status=status,
    )

    with pytest.raises(EnrollmentRejectedError):
        enroll(native, account, code)

    with pytest.raises(CredentialUnavailableError):
        native.credentials.get(account.user_id)


@pytest.mark.parametrize(
    "role",
    [AccountRole.ADMIN, AccountRole.DEVELOPER],
)
def test_privileged_enrollment_rejected(native, role):
    account, code = create_pending(
        native,
        role=role,
    )

    with pytest.raises(EnrollmentRejectedError):
        enroll(native, account, code)


def test_matrix_bound_account_rejected(native):
    account, code = create_pending(native)

    native.accounts.bind_matrix_identity(
        user_id=account.user_id,
        matrix_user_id="@nativeuser:example.test",
    )

    with pytest.raises(EnrollmentRejectedError):
        enroll(native, account, code)
