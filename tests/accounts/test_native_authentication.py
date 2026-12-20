"""Verify native authentication using real persisted accounts."""

import os

from pathlib import Path
from uuid import uuid4

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
)
from engine.accounts.models import (
    AccountRole,
    AccountStatus,
)
from engine.accounts.native_authentication import (
    AuthenticationRejectedError,
    NativeAuthenticationService,
    PasswordRejectedError,
)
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


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real keyring integration",
)

OLD = "Synthetic-Original-Password-42!"
NEW = "Synthetic-Replacement-Password-43!"


def open_accounts(path):
    return AccountService(
        repository=AccountRepository(
            query_service=QueryService(
                LocalJsonStorageBackend(str(path))
            )
        )
    )


@pytest.fixture
def environment(tmp_path):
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

        backend = (
            IntegrityProtectedRestrictedBackend.provision(
                tmp_path / "restricted",
                account=name,
            )
        )

        manager = VersionedRestrictedKeyManager(name)
        manager.initialize()

        credentials = (
            CredentialRepository.from_versioned_key_manager(
                backend,
                manager,
            )
        )

        profiles = tmp_path / "accounts.json"

        accounts = open_accounts(profiles)

        rules = PasswordRules(
            PasswordPolicy(
                min_length=15,
                max_length=128,
                generated_length=24,
                blocklist=frozenset(),
            )
        )

        authentication = NativeAuthenticationService(
            accounts=accounts,
            backend=backend,
            password_rules=rules,
        )

        yield (
            accounts,
            credentials,
            authentication,
            backend,
            manager,
            rules,
            profiles,
            store,
        )

    finally:
        for key in (VERSIONED_KEY, INTEGRITY_KEY, KEY):
            store.delete(account=name, key=key)

            with pytest.raises(CredentialNotFoundError):
                store.get(account=name, key=key)

        lock = (
            Path(f"/run/user/{os.geteuid()}")
            / f"dataworc-restricted-key-{name}.lock"
        )

        lock.unlink(missing_ok=True)


def create_account(
    environment,
    *,
    username="nativeuser",
    status=AccountStatus.ACTIVE,
    enroll=True,
):
    accounts, credentials, *_ = environment

    account = accounts.create_account(
        username=username,
        email=f"{username}@example.test",
        role=AccountRole.USER,
        status=status,
    )

    if enroll:
        credentials.enroll(account.user_id, OLD)

    return account


def test_username_authentication(environment):
    account = create_account(environment)
    _, _, authentication, *_ = environment

    principal = authentication.authenticate(
        account.username,
        OLD,
    )

    assert principal.user_id == account.user_id
    assert principal.role == AccountRole.USER


def test_email_authentication(environment):
    account = create_account(environment)
    _, _, authentication, *_ = environment

    result = authentication.authenticate(
        account.email,
        OLD,
    )

    assert result.user_id == account.user_id


@pytest.mark.parametrize(
    "identifier,password",
    [
        ("unknown", OLD),
        ("nativeuser", "incorrect"),
        ("nativeuser", ""),
        (None, OLD),
        ("nativeuser", None),
        ("nativeuser", "x" * 129),
    ],
)
def test_invalid_credentials_rejected(
    environment,
    identifier,
    password,
):
    create_account(environment)

    _, _, authentication, *_ = environment

    with pytest.raises(
        AuthenticationRejectedError,
        match="Invalid account credentials",
    ):
        authentication.authenticate(identifier, password)


@pytest.mark.parametrize(
    "status",
    [
        AccountStatus.PENDING,
        AccountStatus.DISABLED,
        AccountStatus.PROVISIONING,
        AccountStatus.PROVISIONING_FAILED,
        AccountStatus.BINDING_FAILED,
    ],
)
def test_inactive_accounts_rejected(environment, status):
    account = create_account(
        environment,
        status=status,
    )

    _, _, authentication, *_ = environment

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )


def test_missing_credential_rejected(environment):
    account = create_account(
        environment,
        enroll=False,
    )

    _, _, authentication, *_ = environment

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )


def test_revoked_credential_rejected(environment):
    account = create_account(environment)

    _, credentials, authentication, *_ = environment

    credentials.revoke(
        account.user_id,
        expected_revision=1,
    )

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )


def test_live_account_status_refresh(environment):
    account = create_account(environment)

    _, _, authentication, _, _, _, profiles, _ = environment

    independent = open_accounts(profiles)

    independent.set_status(
        account.user_id,
        AccountStatus.DISABLED,
    )

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )


def test_authorized_password_change(environment):
    account = create_account(environment)

    _, _, authentication, *_ = environment

    assert authentication.change_password(
        account.username,
        OLD,
        NEW,
    ) == 2

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )

    assert authentication.authenticate(
        account.username,
        NEW,
    ).user_id == account.user_id


def test_unauthorized_password_change(environment):
    account = create_account(environment)

    _, credentials, authentication, *_ = environment

    with pytest.raises(AuthenticationRejectedError):
        authentication.change_password(
            account.username,
            "wrong-password",
            NEW,
        )

    assert credentials.get(account.user_id).revision == 1


def test_weak_password_change_rejected(environment):
    account = create_account(environment)

    _, credentials, authentication, *_ = environment

    with pytest.raises(PasswordRejectedError):
        authentication.change_password(
            account.username,
            OLD,
            "weak",
        )

    assert credentials.get(account.user_id).revision == 1


def test_persistent_authentication_after_rotation(environment):
    account = create_account(environment)

    (
        _,
        _,
        authentication,
        backend,
        manager,
        rules,
        profiles,
        _,
    ) = environment

    before = manager.status()

    manager.rotate(
        backend,
        expected_generation=before["generation"],
        expected_active_key_id=before["active_key_id"],
    )

    assert authentication.change_password(
        account.username,
        OLD,
        NEW,
    ) == 2

    reopened = NativeAuthenticationService(
        accounts=open_accounts(profiles),
        backend=IntegrityProtectedRestrictedBackend(
            backend.directory,
            account=manager.account,
        ),
        password_rules=rules,
    )

    assert reopened.authenticate(
        account.email,
        NEW,
    ).user_id == account.user_id


def test_unavailable_key_collection_rejects_authentication(
    environment,
):
    account = create_account(environment)

    (
        _,
        _,
        authentication,
        _,
        manager,
        _,
        _,
        store,
    ) = environment

    store.delete(
        account=manager.account,
        key=VERSIONED_KEY,
    )

    with pytest.raises(AuthenticationRejectedError):
        authentication.authenticate(
            account.username,
            OLD,
        )


def test_passwords_never_enter_profile_storage(environment):
    account = create_account(environment)

    (
        _,
        credentials,
        authentication,
        backend,
        _,
        _,
        profiles,
        _,
    ) = environment

    authentication.change_password(
        account.username,
        OLD,
        NEW,
    )

    verifier = credentials.get(
        account.user_id
    ).verifier

    for path in (
        profiles,
        backend.directory / "records.json",
    ):
        content = path.read_text()

        assert OLD not in content
        assert NEW not in content
        assert verifier not in content
