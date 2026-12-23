"""Real Ed25519 DKIM integration verification."""

import os

import dns.rcode
import pytest

from cryptography.hazmat.primitives.asymmetric import ed25519

from engine.communication.credential_store import (
    KeyringCredentialStore,
)

from engine.communication.email.native_dkim import (
    NativeDKIMSigner,
)

from engine.communication.email.native_dkim_keys import (
    NativeDKIMKeyManager,
    DKIMKeyAlreadyExistsError,
)

from engine.storage.restricted_keys import SERVICE

from test_native_dkim import (
    DOMAIN,
    SELECTOR,
    QUERY,
    MESSAGE,
    environment as dns_environment,
    key,
    sign,
    txt,
)

from test_native_dkim_keys import protected_account

from test_native_smtp_dkim import (
    inbound,
    receive,
    inbox_evidence,
    tls_contexts,
    environment,
)

from test_native_outbound_transport import certificates

import test_native_outbound_dkim as outbound


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Real keyring integration required",
)


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("valid", "pass"),
        ("tampered", "fail"),
        ("wrong_key", "fail"),
        ("wrong_algorithm", "permerror"),
        ("revoked", "permerror"),
        ("missing", "permerror"),
        ("dns_failure", "temperror"),
    ],
)
def test_ed25519_authentication(
    dns_environment,
    scenario,
    expected,
):
    records, _, verifier = dns_environment

    private = ed25519.Ed25519PrivateKey.generate()

    signer = NativeDKIMSigner()

    records[QUERY] = [
        txt(signer.public_dns_record(private))
    ]

    signed = signer.sign(
        MESSAGE,
        domain=DOMAIN,
        selector=SELECTOR,
        key=private,
    )

    assert signed.endswith(MESSAGE)
    assert b"a=ed25519-sha256" in signed

    if scenario == "tampered":
        signed = signed.replace(
            b"Synthetic message body.",
            b"Modified message body.",
        )

    elif scenario == "wrong_key":
        records[QUERY] = [
            txt(
                signer.public_dns_record(
                    ed25519.Ed25519PrivateKey.generate()
                )
            )
        ]

    elif scenario == "wrong_algorithm":
        records[QUERY] = [
            txt(
                signer.public_dns_record(private).replace(
                    "k=ed25519",
                    "k=rsa",
                )
            )
        ]

    elif scenario == "revoked":
        records[QUERY] = [
            txt("v=DKIM1; k=ed25519; p=")
        ]

    elif scenario == "missing":
        del records[QUERY]

    elif scenario == "dns_failure":
        records[QUERY] = dns.rcode.SERVFAIL

    result = verifier.evaluate(signed)

    assert result.status == expected

    if expected == "pass":
        assert result.passing_domains == (DOMAIN,)
        assert result.signatures[0].algorithm == (
            "ed25519-sha256"
        )


def test_mixed_rsa_ed25519_signatures(
    dns_environment,
    key,
):
    records, _, verifier = dns_environment

    private = ed25519.Ed25519PrivateKey.generate()

    secondary = "ed25519-secondary"

    signer = NativeDKIMSigner()

    records[
        f"{secondary}._domainkey.{DOMAIN}."
    ] = [
        txt(signer.public_dns_record(private))
    ]

    signed = signer.sign(
        sign(key),
        domain=DOMAIN,
        selector=secondary,
        key=private,
    )

    result = verifier.evaluate(signed)

    assert result.signature_count == 2

    assert {
        item.algorithm
        for item in result.signatures
        if item.status == "pass"
    } == {
        "rsa-sha256",
        "ed25519-sha256",
    }


def test_protected_ed25519_selector(
    protected_account,
    dns_environment,
):
    account, manager, _ = protected_account

    records, _, verifier = dns_environment

    info = manager.provision(
        DOMAIN,
        SELECTOR,
        algorithm="ed25519-sha256",
        key_bits=256,
    )

    assert info.algorithm == "ed25519-sha256"
    assert info.key_bits == 256
    assert "k=ed25519" in info.dns_record

    reopened = NativeDKIMKeyManager(account)

    assert reopened.describe(
        DOMAIN,
        SELECTOR,
    ) == info

    records[QUERY] = [
        txt(info.dns_record)
    ]

    signed = reopened.sign(
        MESSAGE,
        domain=DOMAIN,
        selector=SELECTOR,
    )

    assert verifier.evaluate(signed).status == "pass"

    with pytest.raises(DKIMKeyAlreadyExistsError):
        reopened.provision(
            DOMAIN,
            SELECTOR,
        )

    assert reopened.describe(
        DOMAIN,
        SELECTOR,
    ) == info


def test_ed25519_inbound(
    environment,
    tls_contexts,
    dns_environment,
):
    env = environment

    records, _, _ = dns_environment

    private = ed25519.Ed25519PrivateKey.generate()

    signer = NativeDKIMSigner()

    records[QUERY] = [
        txt(signer.public_dns_record(private))
    ]

    raw = signer.sign(
        MESSAGE,
        domain=DOMAIN,
        selector=SELECTOR,
        key=private,
    )

    receive(
        inbound(env, dns_environment),
        tls_contexts,
        raw,
        [env.address],
    )

    message, evidence = inbox_evidence(
        env,
        env.token,
    )

    assert evidence["status"] == "pass"

    assert evidence["passing_domains"] == [
        DOMAIN
    ]

    assert evidence["signatures"][0]["algorithm"] == (
        "ed25519-sha256"
    )

    assert env.mailbox.retrieve(
        env.token,
        message.message_id,
    ).raw == raw


@pytest.fixture
def ed25519_keys(environment):
    account = environment.protected.account

    manager = NativeDKIMKeyManager(account)

    selectors = (
        outbound.SELECTOR,
        outbound.SECONDARY,
    )

    names = {
        manager.credential_name(
            outbound.DOMAIN,
            selector,
        )
        for selector in selectors
    }

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset(names),
    )

    try:
        keys = tuple(
            manager.provision(
                outbound.DOMAIN,
                selector,
                algorithm="ed25519-sha256",
                key_bits=256,
            )
            for selector in selectors
        )

        assert all(
            info.algorithm == "ed25519-sha256"
            for info in keys
        )

        yield keys

    finally:
        for name in names:
            store.delete(
                account=account,
                key=name,
            )


@pytest.mark.parametrize(
    "scenario",
    [
        "valid",
        "unpublished",
        "wrong_dns_key",
        "wrong_fingerprint",
        "rotation",
        "policy_removed",
        "dns_key_removed",
    ],
)
def test_ed25519_outbound(
    environment,
    certificates,
    ed25519_keys,
    scenario,
):
    outbound.test_outbound_dkim_delivery(
        environment,
        certificates,
        ed25519_keys,
        scenario,
    )
