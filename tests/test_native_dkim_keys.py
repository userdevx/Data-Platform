import json
import os
import subprocess
import sys

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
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

from engine.storage.restricted_keys import (
    KEY,
    SERVICE,
    RestrictedKeyManager,
)

from engine.communication.email.native_dkim import (
    NativeDKIMError,
)

from engine.communication.email.native_dkim_keys import (
    DKIMKeyAlreadyExistsError,
    DKIMKeyNotFoundError,
    NativeDKIMKeyError,
    NativeDKIMKeyManager,
)

from test_native_dkim import (
    DOMAIN,
    SELECTOR,
    QUERY,
    MESSAGE,
    environment,
    key,
    txt,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Real keyring verification required",
)


@pytest.fixture
def protected_account():

    account = "qualification-" + uuid4().hex

    manager = NativeDKIMKeyManager(account)

    names = {
        manager.credential_name(
            DOMAIN,
            SELECTOR,
        ),
        manager.credential_name(
            DOMAIN,
            "secondary",
        ),
        KEY,
        OTP_KEY,
    }

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset(names),
    )

    try:

        yield account, manager, store

    finally:

        for name in names:

            store.delete(
                account=account,
                key=name,
            )

            with pytest.raises(
                CredentialNotFoundError
            ):

                store.get(
                    account=account,
                    key=name,
                )

        lock = Path(
            f"/run/user/{os.geteuid()}"
        ) / f"dataworc-restricted-key-{account}.lock"

        lock.unlink(missing_ok=True)


def test_provision_and_readback(protected_account):

    account, manager, _ = protected_account

    info = manager.provision(
        DOMAIN,
        SELECTOR,
    )

    reopened = NativeDKIMKeyManager(account)

    assert reopened.describe(
        DOMAIN,
        SELECTOR,
    ) == info

    assert info.key_bits == 2048
    assert info.dns_name == QUERY
    assert len(info.fingerprint) == 64
    assert info.dns_record.startswith(
        "v=DKIM1; k=rsa; p="
    )

    assert "private_key" not in asdict(info)


def test_existing_selector_never_overwritten(
    protected_account,
):

    _, manager, _ = protected_account

    before = manager.provision(
        DOMAIN,
        SELECTOR,
    )

    with pytest.raises(
        DKIMKeyAlreadyExistsError
    ):

        manager.provision(
            DOMAIN.upper(),
            SELECTOR.upper(),
        )

    assert manager.describe(
        DOMAIN,
        SELECTOR,
    ) == before


def test_missing_key_never_generated(
    protected_account,
):

    account, manager, store = protected_account

    with pytest.raises(
        DKIMKeyNotFoundError
    ):

        manager.sign(
            MESSAGE,
            domain=DOMAIN,
            selector=SELECTOR,
        )

    with pytest.raises(
        CredentialNotFoundError
    ):

        store.get(
            account=account,
            key=manager.credential_name(
                DOMAIN,
                SELECTOR,
            ),
        )


def test_real_keyring_signing_and_dns(
    protected_account,
    environment,
):

    _, manager, _ = protected_account

    records, queries, verifier = environment

    info = manager.provision(
        DOMAIN,
        SELECTOR,
    )

    records[QUERY] = [
        txt(info.dns_record)
    ]

    signed = manager.sign(
        MESSAGE,
        domain=DOMAIN,
        selector=SELECTOR,
    )

    assert signed.endswith(MESSAGE)

    result = verifier.evaluate(signed)

    assert result.status == "pass"
    assert result.passing_domains == (DOMAIN,)
    assert QUERY in queries


def test_new_selector_preserves_previous_key(
    protected_account,
    environment,
):

    _, manager, _ = protected_account

    records, _, verifier = environment

    old = manager.provision(
        DOMAIN,
        SELECTOR,
    )

    old_message = manager.sign(
        MESSAGE,
        domain=DOMAIN,
        selector=SELECTOR,
    )

    new = manager.provision(
        DOMAIN,
        "secondary",
    )

    assert old.fingerprint != new.fingerprint

    assert manager.describe(
        DOMAIN,
        SELECTOR,
    ) == old

    records[old.dns_name] = [
        txt(old.dns_record)
    ]

    records[new.dns_name] = [
        txt(new.dns_record)
    ]

    new_message = manager.sign(
        MESSAGE,
        domain=DOMAIN,
        selector="secondary",
    )

    assert verifier.evaluate(
        old_message
    ).status == "pass"

    assert verifier.evaluate(
        new_message
    ).status == "pass"


def test_corrupted_credential_fails_closed(
    protected_account,
):

    account, manager, store = protected_account

    manager.provision(
        DOMAIN,
        SELECTOR,
    )

    name = manager.credential_name(
        DOMAIN,
        SELECTOR,
    )

    value = json.loads(
        store.get(
            account=account,
            key=name,
        )
    )

    value["domain"] = "invalid.example.test"

    corrupted = json.dumps(value)

    store.set(
        account=account,
        key=name,
        secret=corrupted,
    )

    with pytest.raises(NativeDKIMKeyError):

        manager.describe(
            DOMAIN,
            SELECTOR,
        )

    with pytest.raises(NativeDKIMKeyError):

        manager.sign(
            MESSAGE,
            domain=DOMAIN,
            selector=SELECTOR,
        )

    with pytest.raises(
        DKIMKeyAlreadyExistsError
    ):

        manager.provision(
            DOMAIN,
            SELECTOR,
        )

    assert store.get(
        account=account,
        key=name,
    ) == corrupted


def test_existing_secrets_preserved(
    protected_account,
):

    account, manager, store = protected_account

    legacy = RestrictedKeyManager(account)

    legacy.provision()

    original = legacy.load()

    otp = "synthetic-test-secret"

    store.set(
        account=account,
        key=OTP_KEY,
        secret=otp,
    )

    manager.provision(
        DOMAIN,
        SELECTOR,
    )

    assert legacy.load() == original

    assert store.get(
        account=account,
        key=OTP_KEY,
    ) == otp


def test_concurrent_provisioning_one_winner(
    protected_account,
):

    account, manager, _ = protected_account

    program = """
import sys

from engine.communication.email.native_dkim_keys import (
    DKIMKeyAlreadyExistsError,
    NativeDKIMKeyManager,
)

manager = NativeDKIMKeyManager(sys.argv[1])

try:
    manager.provision(sys.argv[2], sys.argv[3])
except DKIMKeyAlreadyExistsError:
    print("exists")
else:
    print("created")
"""

    def operation():

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                account,
                DOMAIN,
                SELECTOR,
            ],
            capture_output=True,
            text=True,
            timeout=45,
            check=True,
        )

        return result.stdout.strip()

    with ThreadPoolExecutor(
        max_workers=2
    ) as executor:

        futures = [
            executor.submit(operation)
            for _ in range(2)
        ]

        outcomes = sorted(
            future.result()
            for future in futures
        )

    assert outcomes == [
        "created",
        "exists",
    ]

    assert manager.describe(
        DOMAIN,
        SELECTOR,
    ).key_bits == 2048


def test_independent_process_reopens_key(
    protected_account,
):

    account, manager, _ = protected_account

    info = manager.provision(
        DOMAIN,
        SELECTOR,
    )

    program = """
import sys

from engine.communication.email.native_dkim_keys import (
    NativeDKIMKeyManager,
)

info = NativeDKIMKeyManager(sys.argv[1]).describe(
    sys.argv[2],
    sys.argv[3],
)

print(info.fingerprint)
"""

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            account,
            DOMAIN,
            SELECTOR,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert result.stdout.strip() == (
        info.fingerprint
    )


def test_invalid_provisioning_rejected(
    protected_account,
):

    _, manager, _ = protected_account

    for size in (
        512,
        1024,
        2049,
        8192,
        True,
    ):

        with pytest.raises(
            NativeDKIMKeyError
        ):

            manager.provision(
                DOMAIN,
                SELECTOR,
                key_bits=size,
            )

    for domain, selector in (
        ("../example.test", SELECTOR),
        (DOMAIN, "../invalid"),
        ("", SELECTOR),
        (DOMAIN, ""),
    ):

        with pytest.raises(NativeDKIMError):

            manager.provision(
                domain,
                selector,
            )
