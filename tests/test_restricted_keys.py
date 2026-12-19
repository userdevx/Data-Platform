"""Real keyring integration with isolated synthetic test entries."""

import json
import os
import secrets
import subprocess
import sys
import uuid

import pytest

from engine.accounts.code_secret import (
    SERVICE as ACCOUNT_SERVICE,
    ACCOUNT as PRODUCTION_ACCOUNT,
    KEY as OTP_KEY,
)

from engine.communication.credential_store import (
    CredentialNotFoundError,
    KeyringCredentialStore,
)

from engine.storage.restricted_keys import (
    SERVICE,
    ACCOUNT,
    KEY,
    RestrictedKeyError,
    RestrictedKeyManager,
)


real_keyring = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires explicit real keyring verification",
)


CONTEXT = {
    "source": "qualification-user",
    "category": "account",
    "data_type": "password_credential",
    "unit": "record",
}


@pytest.fixture
def key_account():
    account = "qualification-" + uuid.uuid4().hex

    assert account != PRODUCTION_ACCOUNT

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset({KEY, OTP_KEY}),
    )

    manager = RestrictedKeyManager(account)

    try:
        yield account, store, manager
    finally:
        for key in (KEY, OTP_KEY):
            store.delete(account=account, key=key)

            with pytest.raises(CredentialNotFoundError):
                store.get(account=account, key=key)


def test_existing_namespace_reused():
    assert SERVICE == ACCOUNT_SERVICE
    assert ACCOUNT == PRODUCTION_ACCOUNT
    assert KEY != OTP_KEY


def test_default_production_identity():
    manager = RestrictedKeyManager()

    assert manager._account == PRODUCTION_ACCOUNT


@pytest.mark.parametrize(
    "account",
    ["", None, "../credentials", "a/b", "a" * 65],
)
def test_invalid_account(account):
    with pytest.raises(RestrictedKeyError):
        RestrictedKeyManager(account)


@real_keyring
def test_missing_key_rejected(key_account):
    account, store, manager = key_account

    with pytest.raises(RestrictedKeyError):
        manager.load()

    with pytest.raises(CredentialNotFoundError):
        store.get(account=account, key=KEY)


@real_keyring
def test_key_provisioning(key_account):
    _, _, manager = key_account

    manager.provision()

    assert len(manager.load()) == 32


@real_keyring
def test_existing_key_preserved(key_account):
    _, _, manager = key_account

    manager.provision()
    original = manager.load()

    with pytest.raises(RestrictedKeyError):
        manager.provision()

    assert secrets.compare_digest(
        original,
        manager.load(),
    )


@real_keyring
def test_key_reopening(key_account):
    account, _, manager = key_account

    manager.provision()

    reopened = RestrictedKeyManager(account)

    assert secrets.compare_digest(
        manager.load(),
        reopened.load(),
    )


@real_keyring
def test_otp_secret_preserved(key_account):
    account, store, manager = key_account

    synthetic_otp = secrets.token_hex(32)

    store.set(
        account=account,
        key=OTP_KEY,
        secret=synthetic_otp,
    )

    manager.provision()

    assert secrets.compare_digest(
        store.get(account=account, key=OTP_KEY),
        synthetic_otp,
    )

    assert not secrets.compare_digest(
        manager.load(),
        bytes.fromhex(synthetic_otp),
    )


@real_keyring
@pytest.mark.parametrize(
    "invalid",
    [
        "invalid",
        "00" * 16,
        "00" * 33,
        "zz" * 32,
        "AA" * 32,
    ],
)
def test_invalid_stored_key(key_account, invalid):
    account, store, manager = key_account

    store.set(
        account=account,
        key=KEY,
        secret=invalid,
    )

    with pytest.raises(RestrictedKeyError):
        manager.load()

    assert store.get(
        account=account,
        key=KEY,
    ) == invalid


@real_keyring
def test_encryption_with_persistent_key(key_account):
    account, _, manager = key_account

    manager.provision()

    value = {
        "revision": 1,
        "credential": "synthetic",
    }

    envelope = manager.encryption().encrypt(
        value,
        context=CONTEXT,
    )

    reopened = RestrictedKeyManager(account)

    assert reopened.encryption().decrypt(
        envelope,
        context=CONTEXT,
    ) == value


@real_keyring
def test_cross_process_key_access(key_account):
    account, _, manager = key_account

    manager.provision()

    envelope = manager.encryption().encrypt(
        {"qualification": "cross-process"},
        context=CONTEXT,
    )

    program = """
import json
import sys

from engine.storage.restricted_keys import RestrictedKeyManager

payload = json.load(sys.stdin)

result = RestrictedKeyManager(
    payload["account"]
).encryption().decrypt(
    payload["envelope"],
    context=payload["context"],
)

assert result == {"qualification": "cross-process"}

print("Independent keyring access: PASS")
"""

    result = subprocess.run(
        [sys.executable, "-c", program],
        input=json.dumps({
            "account": account,
            "envelope": envelope,
            "context": CONTEXT,
        }),
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )

    assert (
        "Independent keyring access: PASS"
        in result.stdout
    )
