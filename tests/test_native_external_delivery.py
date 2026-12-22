"""Real DNS, TLS, SMTP and persistent delivery integration."""

import asyncio
import os
import socketserver
import threading

from concurrent.futures import ThreadPoolExecutor

import dns.resolver
import dns.rdatatype
import pytest

from aiosmtpd.smtp import SMTP

from test_native_mailbox import (
    environment,
    QueueClock,
    request_id,
)

from test_native_mx_resolver import DNSHandler

from test_native_outbound_transport import (
    certificates,
    ReceivingHandler,
)

from engine.communication.email.native_submission import (
    NativeMailSubmissionService,
    DELIVERED,
    FAILED,
    RETRY,
    CLAIMED,
    UNCERTAIN,
    EXTERNAL_RETRY_BASE_SECONDS,
)

from engine.communication.email.native_external_delivery import (
    NativeExternalDelivery,
)

from engine.communication.email.native_mx_resolver import (
    NativeMXResolver,
)

from engine.communication.email.native_outbound_transport import (
    NativeOutboundTransport,
    SMTPDeliveryResult,
    ACCEPTED,
)

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)


RECIPIENT = "receiver@example.test"


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real keyring integration",
)


def open_service(env, delivery, clock, backend=None):

    return NativeMailSubmissionService(
        profile_backend=env.profiles,
        credential_backend=(
            env.protected
            if backend is None
            else backend
        ),
        password_rules=env.rules,
        domain="dataworc.com",
        clock=clock,
        external_delivery=delivery,
    )


def submit(service, env):

    return service.submit(
        env.token,
        request_id=request_id(),
        recipients=[RECIPIENT],
        subject="Native external email",
        text="DataWorc delivery verification.",
    )


@pytest.mark.parametrize(
    "response,disconnect,expected",
    [
        ("250 OK", False, DELIVERED),
        ("451 Try again", False, RETRY),
        ("550 Rejected", False, FAILED),
        ("250 OK", True, UNCERTAIN),
    ],
    ids=[
        "accepted",
        "temporary-rejection",
        "permanent-rejection",
        "ambiguous-delivery",
    ],
)
def test_external_delivery_protocol(
    environment,
    certificates,
    response,
    disconnect,
    expected,
):

    env = environment
    clock = QueueClock()

    context, certificate = certificates

    handler = ReceivingHandler(
        recipient_response=response,
        disconnect=disconnect,
    )

    async def scenario():

        smtp_server = await asyncio.get_running_loop().create_server(
            lambda: SMTP(
                handler,
                tls_context=context,
                require_starttls=True,
                decode_data=False,
            ),
            host="127.0.0.1",
            port=0,
        )

        try:
            smtp_port = (
                smtp_server.sockets[0].getsockname()[1]
            )

            with socketserver.UDPServer(
                ("127.0.0.1", 0),
                DNSHandler,
            ) as dns_server:

                dns_server.records = {
                    (
                        "example.test.",
                        dns.rdatatype.MX,
                    ): ["10 mx.example.test."],
                    (
                        "mx.example.test.",
                        dns.rdatatype.A,
                    ): ["127.0.0.1"],
                }

                dns_server.queries = []

                thread = threading.Thread(
                    target=dns_server.serve_forever,
                    daemon=True,
                )

                thread.start()

                try:
                    resolver = dns.resolver.Resolver(
                        configure=False
                    )

                    resolver.nameservers = [
                        "127.0.0.1"
                    ]

                    resolver.port = (
                        dns_server.server_address[1]
                    )

                    delivery = NativeExternalDelivery(
                        NativeMXResolver(
                            resolver=resolver,
                            loopback_only=True,
                            smtp_port=smtp_port,
                        ),
                        NativeOutboundTransport(
                            local_hostname="mail.dataworc.com",
                            cafile=certificate,
                            timeout=5,
                            loopback_only=True,
                        ),
                    )

                    service = open_service(
                        env, delivery, clock
                    )

                    receipt = await asyncio.to_thread(
                        submit, service, env
                    )

                    processed = await asyncio.to_thread(
                        service.process_due,
                        limit=1,
                    )

                    assert processed == 1

                    status = service.status(
                        env.token,
                        receipt.request_id,
                    ).deliveries[0]

                    assert status.status == expected
                    assert status.attempts == 1

                    assert (
                        "example.test.",
                        dns.rdatatype.MX,
                    ) in dns_server.queries

                    if expected in {
                        DELIVERED,
                        UNCERTAIN,
                    }:

                        sent = env.mailbox.retrieve(
                            env.token,
                            receipt.sent_message_id,
                        )

                        assert len(handler.received) == 1

                        sender, recipients, raw, tls = (
                            handler.received[0]
                        )

                        assert sender == env.address
                        assert recipients == (RECIPIENT,)
                        assert raw == sent.raw
                        assert tls is True

                    if expected == RETRY:

                        assert status.next_attempt_at == (
                            clock.now
                            + EXTERNAL_RETRY_BASE_SECONDS
                        )

                        assert (
                            await asyncio.to_thread(
                                service.process_due,
                                limit=1,
                            )
                        ) == 0

                        clock.now = status.next_attempt_at

                        handler.recipient_response = (
                            "250 OK"
                        )

                        assert (
                            await asyncio.to_thread(
                                service.process_due,
                                limit=1,
                            )
                        ) == 1

                        final = service.status(
                            env.token,
                            receipt.request_id,
                        ).deliveries[0]

                        assert final.status == DELIVERED
                        assert final.attempts == 2
                        assert len(handler.received) == 1

                    if expected == FAILED:

                        assert not handler.received

                        clock.now += 86400

                        assert (
                            await asyncio.to_thread(
                                service.process_due,
                                limit=1,
                            )
                        ) == 0

                    if expected == UNCERTAIN:

                        clock.now += 86400

                        assert (
                            await asyncio.to_thread(
                                service.process_due,
                                limit=1,
                            )
                        ) == 0

                        assert len(handler.received) == 1

                finally:
                    dns_server.shutdown()
                    thread.join(timeout=5)

        finally:
            smtp_server.close()
            await smtp_server.wait_closed()

    asyncio.run(scenario())


def test_persistent_claim_and_interrupted_delivery(
    environment,
):

    env = environment
    clock = QueueClock()

    delivery = NativeExternalDelivery(
        NativeMXResolver(
            resolver=dns.resolver.Resolver(
                configure=False
            ),
            loopback_only=True,
        ),
        NativeOutboundTransport(
            local_hostname="mail.dataworc.com",
            loopback_only=True,
        ),
    )

    service = open_service(
        env, delivery, clock
    )

    receipt = submit(service, env)

    def claim():
        return service._queue.claim_external(
            active_users={env.account.user_id},
            now=clock.now,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:

        results = list(
            pool.map(lambda _: claim(), range(2))
        )

    claims = [
        result
        for result in results
        if result is not None
    ]

    assert len(claims) == 1

    original = claims[0]

    status = service.status(
        env.token,
        receipt.request_id,
    ).deliveries[0]

    assert status.status == CLAIMED
    assert status.attempts == 1

    reopened = IntegrityProtectedRestrictedBackend(
        env.protected.directory,
        account=env.protected.account,
    )

    recovered = open_service(
        env,
        delivery,
        clock,
        backend=reopened,
    )

    clock.now = original.expires_at

    assert recovered.process_due(limit=1) == 1

    status = recovered.status(
        env.token,
        receipt.request_id,
    ).deliveries[0]

    assert status.status == UNCERTAIN
    assert status.attempts == 1

    assert recovered.process_due(limit=1) == 0

    assert not recovered._queue.complete_external(
        original,
        SMTPDeliveryResult(
            ACCEPTED,
            "data",
            250,
            "remote_accepted",
        ),
        now=clock.now,
    )
