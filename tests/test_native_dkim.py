import socketserver
import threading

import dkim
import dns.flags
import dns.message
import dns.rcode
import dns.resolver
import dns.rrset
import pytest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from engine.communication.email.native_dkim import (
    NativeDKIMError,
    NativeDKIMSigner,
    NativeDKIMVerifier,
)


DOMAIN = "sender.example.test"
SELECTOR = "qualification"

QUERY = (
    f"{SELECTOR}._domainkey.{DOMAIN}."
)

MESSAGE = (
    b"From: Alice <alice@sender.example.test>\r\n"
    b"To: Bob <bob@receiver.example.test>\r\n"
    b"Subject: Native DKIM integration\r\n"
    b"Date: Tue, 22 Dec 2026 12:00:00 +0000\r\n"
    b"Message-ID: <native-dkim@example.test>\r\n"
    b"\r\n"
    b"Synthetic message body.\r\n"
)


def new_key(bits=2048):

    return rsa.generate_private_key(
        public_exponent=65537,
        key_size=bits,
    )


def txt(value):

    return " ".join(
        '"' + value[index:index + 200] + '"'
        for index in range(
            0, len(value), 200
        )
    )


@pytest.fixture(scope="module")
def key():

    return new_key()


@pytest.fixture
def environment(key):

    records = {
        QUERY: [
            txt(
                NativeDKIMSigner.public_dns_record(key)
            )
        ]
    }

    queries = []

    class Handler(socketserver.BaseRequestHandler):

        def handle(self):

            raw, sock = self.request

            question = dns.message.from_wire(raw)

            name = (
                question.question[0]
                .name.to_text().lower()
            )

            queries.append(name)

            response = dns.message.make_response(
                question
            )

            response.flags |= dns.flags.RA

            value = records.get(name)

            if value is None:

                response.set_rcode(
                    dns.rcode.NXDOMAIN
                )

            elif isinstance(value, int):

                response.set_rcode(value)

            else:

                response.answer.append(
                    dns.rrset.from_text(
                        question.question[0].name,
                        30,
                        "IN",
                        "TXT",
                        *value,
                    )
                )

            sock.sendto(
                response.to_wire(max_size=1232),
                self.client_address,
            )

    server = socketserver.UDPServer(
        ("127.0.0.1", 0),
        Handler,
    )

    thread = threading.Thread(
        target=server.serve_forever,
        daemon=True,
    )

    thread.start()

    resolver = dns.resolver.Resolver(
        configure=False
    )

    resolver.nameservers = ["127.0.0.1"]
    resolver.port = server.server_address[1]
    resolver.timeout = 0.5
    resolver.lifetime = 2

    resolver.use_edns(
        edns=0,
        payload=1232,
    )

    try:

        yield records, queries, NativeDKIMVerifier(
            resolver
        )

    finally:

        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def sign(key, raw=MESSAGE, selector=SELECTOR):

    return NativeDKIMSigner().sign(
        raw,
        domain=DOMAIN,
        selector=selector,
        key=key,
    )


def test_native_sign_and_verify(key, environment):

    _, queries, verifier = environment

    signed = sign(key)

    assert signed.endswith(MESSAGE)

    result = verifier.evaluate(signed)

    assert result.status == "pass"
    assert result.passing_domains == (DOMAIN,)
    assert result.signature_count == 1
    assert QUERY in queries


def test_unsigned_message(environment):

    _, queries, verifier = environment

    result = verifier.evaluate(MESSAGE)

    assert result.status == "none"
    assert not queries


@pytest.mark.parametrize(
    "old,new",
    [
        (
            b"Synthetic message body.",
            b"Modified message body.",
        ),
        (
            b"Native DKIM integration",
            b"Changed email subject",
        ),
        (
            b"alice@sender.example.test",
            b"mallory@sender.example.test",
        ),
    ],
)
def test_tampered_message(
    key,
    environment,
    old,
    new,
):

    _, _, verifier = environment

    result = verifier.evaluate(
        sign(key).replace(old, new)
    )

    assert result.status != "pass"
    assert not result.passing_domains


def test_missing_dns_key(key, environment):

    records, _, verifier = environment

    del records[QUERY]

    result = verifier.evaluate(sign(key))

    assert result.status == "permerror"

    assert result.signatures[0].reason == (
        "key_not_found"
    )


def test_dns_temporary_failure(key, environment):

    records, _, verifier = environment

    records[QUERY] = dns.rcode.SERVFAIL

    result = verifier.evaluate(sign(key))

    assert result.status == "temperror"
    assert not result.passing_domains


def test_wrong_key(key, environment):

    records, _, verifier = environment

    records[QUERY] = [
        txt(
            NativeDKIMSigner.public_dns_record(
                new_key()
            )
        )
    ]

    assert verifier.evaluate(
        sign(key)
    ).status == "fail"


def test_revoked_key(key, environment):

    records, _, verifier = environment

    records[QUERY] = [
        txt("v=DKIM1; k=rsa; p=")
    ]

    result = verifier.evaluate(sign(key))

    assert result.status == "permerror"

    assert result.signatures[0].reason == (
        "invalid_or_revoked_key"
    )


def test_conflicting_records(key, environment):

    records, _, verifier = environment

    records[QUERY].append(
        txt(
            NativeDKIMSigner.public_dns_record(
                new_key()
            )
        )
    )

    result = verifier.evaluate(sign(key))

    assert result.status == "permerror"

    assert result.signatures[0].reason == (
        "ambiguous_key_records"
    )


def test_deprecated_algorithm(key, environment):

    _, queries, verifier = environment

    signed = sign(key).replace(
        b"a=rsa-sha256",
        b"a=rsa-sha1",
        1,
    )

    result = verifier.evaluate(signed)

    assert result.status == "permerror"

    assert result.signatures[0].reason == (
        "deprecated_algorithm"
    )

    assert not queries


def test_partial_body_signature(key, environment):

    _, queries, verifier = environment

    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )

    signature = dkim.sign(
        MESSAGE,
        selector=SELECTOR.encode(),
        domain=DOMAIN.encode(),
        privkey=private,
        signature_algorithm=b"rsa-sha256",
        length=True,
    )

    result = verifier.evaluate(
        signature + MESSAGE
    )

    assert result.status == "policy"

    assert result.signatures[0].reason == (
        "partial_body_signature"
    )

    assert not queries


def test_duplicate_from_rejected(
    key,
    environment,
):

    _, _, verifier = environment

    signed = (
        b"From: forged@example.test\r\n"
        + sign(key)
    )

    result = verifier.evaluate(signed)

    assert result.status == "permerror"

    assert result.message_error == (
        "invalid_from_header_count"
    )


def test_signing_domain_mismatch(key):

    with pytest.raises(NativeDKIMError):

        NativeDKIMSigner().sign(
            MESSAGE,
            domain="different.example.test",
            selector=SELECTOR,
            key=key,
        )


def test_weak_signing_key_rejected():

    with pytest.raises(NativeDKIMError):

        sign(new_key(1024))


def test_bcc_rejected(key):

    raw = (
        b"Bcc: private@example.test\r\n"
        + MESSAGE
    )

    with pytest.raises(NativeDKIMError):

        sign(key, raw)


def test_multiple_signatures(key, environment):

    records, _, verifier = environment

    secondary = "secondary"

    secondary_query = (
        f"{secondary}._domainkey.{DOMAIN}."
    )

    records[secondary_query] = [
        txt(
            NativeDKIMSigner.public_dns_record(key)
        )
    ]

    signed = sign(
        key,
        sign(key),
        selector=secondary,
    )

    result = verifier.evaluate(signed)

    assert result.signature_count == 2

    assert [
        item.status
        for item in result.signatures
    ] == ["pass", "pass"]

    del records[secondary_query]

    result = verifier.evaluate(signed)

    assert [
        item.status
        for item in result.signatures
    ] == ["permerror", "pass"]

    assert result.passing_domains == (DOMAIN,)


def test_signature_count_limit(key, environment):

    _, _, verifier = environment

    signed = sign(key)

    header = signed[:-len(MESSAGE)]

    result = verifier.evaluate(
        header * 9 + MESSAGE
    )

    assert result.signature_count == 9
    assert len(result.signatures) == 8
    assert result.truncated
