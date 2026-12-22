import asyncio
import ssl
import subprocess

import pytest

from aiosmtpd.smtp import SMTP

from engine.communication.email.native_outbound_transport import (
    ACCEPTED,
    TEMPORARY_FAILURE,
    PERMANENT_FAILURE,
    UNCERTAIN,
    NativeOutboundTransport,
    SMTPDestination,
)


HOSTNAME = "mx.example.test"

SENDER = "sender@dataworc.com"
RECIPIENT = "receiver@example.test"

RAW = (
    b"From: sender@dataworc.com\r\n"
    b"To: receiver@example.test\r\n"
    b"Subject: Native outbound verification\r\n"
    b"\r\n"
    b"DataWorc independent SMTP transport\r\n"
    b".SMTP transparency verification\r\n"
)


@pytest.fixture
def certificates(tmp_path):

    certificate = tmp_path / "certificate.pem"
    key = tmp_path / "key.pem"

    subprocess.run(
        [
            "openssl", "req",
            "-x509",
            "-newkey", "rsa:2048",
            "-nodes",
            "-sha256",
            "-days", "1",
            "-subj", f"/CN={HOSTNAME}",
            "-addext", f"subjectAltName=DNS:{HOSTNAME}",
            "-keyout", str(key),
            "-out", str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    context = ssl.SSLContext(
        ssl.PROTOCOL_TLS_SERVER
    )

    context.minimum_version = (
        ssl.TLSVersion.TLSv1_2
    )

    context.load_cert_chain(
        certificate,
        key,
    )

    return context, certificate


class ReceivingHandler:

    def __init__(
        self,
        *,
        recipient_response="250 OK",
        data_response="250 Accepted",
        disconnect=False,
    ):
        self.recipient_response = recipient_response
        self.data_response = data_response
        self.disconnect = disconnect
        self.received = []

    async def handle_RCPT(
        self,
        server,
        session,
        envelope,
        address,
        options,
    ):
        if self.recipient_response.startswith("250"):
            envelope.rcpt_tos.append(address)

        return self.recipient_response

    async def handle_DATA(
        self,
        server,
        session,
        envelope,
    ):
        self.received.append(
            (
                envelope.mail_from,
                tuple(envelope.rcpt_tos),
                envelope.original_content,
                bool(session.ssl),
            )
        )

        if self.disconnect:
            server.transport.close()

        return self.data_response


def run_delivery(
    certificates,
    handler,
    *,
    hostname=HOSTNAME,
    provide_tls=True,
    trust_certificate=True,
):
    context, certificate = certificates

    async def scenario():

        loop = asyncio.get_running_loop()

        server = await loop.create_server(
            lambda: SMTP(
                handler,
                tls_context=context if provide_tls else None,
                require_starttls=provide_tls,
                decode_data=False,
            ),
            host="127.0.0.1",
            port=0,
        )

        try:
            port = server.sockets[0].getsockname()[1]

            transport = NativeOutboundTransport(
                local_hostname="mail.dataworc.com",
                timeout=5,
                cafile=(
                    certificate
                    if trust_certificate else None
                ),
                loopback_only=True,
            )

            return await asyncio.to_thread(
                transport.deliver,
                destination=SMTPDestination(
                    hostname,
                    "127.0.0.1",
                    port,
                ),
                sender=SENDER,
                recipient=RECIPIENT,
                raw=RAW,
            )

        finally:
            server.close()
            await server.wait_closed()

    return asyncio.run(scenario())


def test_real_tls_delivery(certificates):

    handler = ReceivingHandler()

    result = run_delivery(certificates, handler)

    assert result.status == ACCEPTED
    assert result.code == 250

    assert handler.received == [
        (SENDER, (RECIPIENT,), RAW, True)
    ]


@pytest.mark.parametrize(
    "response,expected,code",
    [
        ("451 Temporary failure", TEMPORARY_FAILURE, 451),
        ("550 Recipient unavailable", PERMANENT_FAILURE, 550),
    ],
)
def test_recipient_failure(
    certificates,
    response,
    expected,
    code,
):
    handler = ReceivingHandler(
        recipient_response=response
    )

    result = run_delivery(certificates, handler)

    assert result.status == expected
    assert result.stage == "recipient"
    assert result.code == code
    assert handler.received == []


@pytest.mark.parametrize(
    "response,expected,code",
    [
        ("451 Temporary failure", TEMPORARY_FAILURE, 451),
        ("554 Message rejected", PERMANENT_FAILURE, 554),
    ],
)
def test_data_failure(
    certificates,
    response,
    expected,
    code,
):
    handler = ReceivingHandler(
        data_response=response
    )

    result = run_delivery(certificates, handler)

    assert result.status == expected
    assert result.stage == "data"
    assert result.code == code


def test_uncertain_remote_acceptance(certificates):

    handler = ReceivingHandler(
        disconnect=True
    )

    result = run_delivery(certificates, handler)

    assert result.status == UNCERTAIN
    assert result.stage == "data"
    assert len(handler.received) == 1


def test_plaintext_delivery_blocked(certificates):

    handler = ReceivingHandler()

    result = run_delivery(
        certificates,
        handler,
        provide_tls=False,
    )

    assert result.status == TEMPORARY_FAILURE
    assert result.reason == "tls_required"
    assert handler.received == []


def test_wrong_tls_hostname(certificates):

    handler = ReceivingHandler()

    result = run_delivery(
        certificates,
        handler,
        hostname="wrong.example.test",
    )

    assert result.status == TEMPORARY_FAILURE
    assert result.reason == "certificate_verification_failed"
    assert handler.received == []


def test_untrusted_certificate(certificates):

    handler = ReceivingHandler()

    result = run_delivery(
        certificates,
        handler,
        trust_certificate=False,
    )

    assert result.status == TEMPORARY_FAILURE
    assert result.reason == "certificate_verification_failed"
    assert handler.received == []


@pytest.mark.parametrize(
    "address,port",
    [
        ("127.0.0.1", 25),
        ("::1", 25),
        ("10.0.0.1", 25),
        ("169.254.169.254", 25),
        ("192.168.1.1", 25),
        ("224.0.0.1", 25),
        ("8.8.8.8", 443),
    ],
)
def test_prohibited_destinations(address, port):

    transport = NativeOutboundTransport(
        local_hostname="mail.dataworc.com"
    )

    with pytest.raises(ValueError):
        transport.deliver(
            destination=SMTPDestination(
                HOSTNAME,
                address,
                port,
            ),
            sender=SENDER,
            recipient=RECIPIENT,
            raw=RAW,
        )
