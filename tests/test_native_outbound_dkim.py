"""Real protected keys, DNS, TLS, SMTP and retry integration."""

import asyncio
import os
import socketserver
import threading

from email import policy
from email.parser import BytesHeaderParser

import dns.resolver
import dns.rdatatype
import pytest

from aiosmtpd.smtp import SMTP

from engine.communication.credential_store import (
    KeyringCredentialStore,
)

from engine.communication.email.native_dkim import (
    NativeDKIMVerifier,
)

from engine.communication.email.native_dkim_keys import (
    NativeDKIMKeyManager,
)

from engine.communication.email.native_external_delivery import (
    NativeExternalDelivery,
)

from engine.communication.email.native_mx_resolver import (
    NativeMXResolver,
)

from engine.communication.email.native_outbound_transport import (
    NativeOutboundTransport,
)

from engine.communication.email.native_submission import (
    NativeMailSubmissionService,
    DELIVERED,
    RETRY,
)

from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)

from engine.storage.restricted_keys import SERVICE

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

from test_native_dkim import txt


DOMAIN = "dataworc.com"
SELECTOR = "qualification-outbound"
SECONDARY = "qualification-secondary"

RECIPIENT = "receiver@example.test"


pytestmark = pytest.mark.skipif(
    os.environ.get(
        "DATAWORC_TEST_REAL_KEYRING"
    ) != "1",
    reason="Real keyring verification required",
)


@pytest.fixture
def signing_keys(environment):
    account = environment.protected.account

    manager = NativeDKIMKeyManager(account)

    names = {
        manager.credential_name(DOMAIN, SELECTOR),
        manager.credential_name(DOMAIN, SECONDARY),
    }

    store = KeyringCredentialStore(
        service=SERVICE,
        keys=frozenset(names),
    )

    try:
        primary = manager.provision(
            DOMAIN,
            SELECTOR,
        )

        secondary = manager.provision(
            DOMAIN,
            SECONDARY,
        )

        yield primary, secondary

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
def test_outbound_dkim_delivery(
    environment,
    certificates,
    signing_keys,
    scenario,
):
    env = environment

    primary, secondary = signing_keys

    clock = QueueClock()

    context, certificate = certificates

    retry_scenarios = {
        "rotation",
        "policy_removed",
        "dns_key_removed",
    }

    handler = ReceivingHandler(
        data_response=(
            "451 Temporary failure"
            if scenario in retry_scenarios
            else "250 Accepted"
        ),
    )

    async def run():
        smtp_server = (
            await asyncio.get_running_loop().create_server(
                lambda: SMTP(
                    handler,
                    tls_context=context,
                    require_starttls=True,
                    decode_data=False,
                ),
                host="127.0.0.1",
                port=0,
            )
        )

        try:
            smtp_port = smtp_server.sockets[0].getsockname()[1]

            with socketserver.UDPServer(
                ("127.0.0.1", 0),
                DNSHandler,
            ) as dns_server:

                txt_type = dns.rdatatype.TXT

                primary_query = (
                    primary.dns_name,
                    txt_type,
                )

                secondary_query = (
                    secondary.dns_name,
                    txt_type,
                )

                dns_server.records = {
                    (
                        "example.test.",
                        dns.rdatatype.MX,
                    ): ["10 mx.example.test."],

                    (
                        "mx.example.test.",
                        dns.rdatatype.A,
                    ): ["127.0.0.1"],

                    primary_query: [
                        txt(primary.dns_record)
                    ],

                    secondary_query: [
                        txt(secondary.dns_record)
                    ],
                }

                dns_server.queries = []

                if scenario == "unpublished":
                    del dns_server.records[primary_query]

                elif scenario == "wrong_dns_key":
                    dns_server.records[primary_query] = [
                        txt(secondary.dns_record)
                    ]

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

                    resolver.timeout = 0.5
                    resolver.lifetime = 2

                    resolver.use_edns(
                        edns=0,
                        payload=1232,
                    )

                    transport = NativeExternalDelivery(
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

                    def open_service(
                        info,
                        *,
                        wrong_fingerprint=False,
                        reopen=False,
                    ):
                        backend = env.protected

                        if reopen:
                            backend = (
                                IntegrityProtectedRestrictedBackend(
                                    backend.directory,
                                    account=backend.account,
                                )
                            )

                        options = {}

                        if info is not None:
                            options = {
                                "dkim_selector": info.selector,
                                "dkim_fingerprint": (
                                    "0" * 64
                                    if wrong_fingerprint
                                    else info.fingerprint
                                ),
                                "dkim_resolver": resolver,
                            }

                        return NativeMailSubmissionService(
                            profile_backend=env.profiles,
                            credential_backend=backend,
                            password_rules=env.rules,
                            domain=DOMAIN,
                            clock=clock,
                            external_delivery=transport,
                            **options,
                        )

                    service = open_service(
                        primary,
                        wrong_fingerprint=(
                            scenario == "wrong_fingerprint"
                        ),
                    )

                    receipt = await asyncio.to_thread(
                        service.submit,
                        env.token,
                        request_id=request_id(),
                        recipients=[RECIPIENT],
                        subject="Native outbound DKIM",
                        text="DataWorc signed delivery verification.",
                    )

                    original = env.mailbox.retrieve(
                        env.token,
                        receipt.sent_message_id,
                    ).raw

                    verifier = NativeDKIMVerifier(resolver)

                    def status(instance):
                        return instance.status(
                            env.token,
                            receipt.request_id,
                        ).deliveries[0]

                    async def process(instance):
                        assert await asyncio.to_thread(
                            instance.process_due,
                            limit=1,
                        ) == 1

                    def verify_received(item):
                        sender, recipients, raw, tls = item

                        assert sender == env.address
                        assert recipients == (RECIPIENT,)
                        assert tls is True

                        assert raw.endswith(original)
                        assert raw != original

                        result = verifier.evaluate(raw)

                        assert result.status == "pass"

                        assert result.signature_count == 1

                        assert (
                            result.passing_domains
                            == (DOMAIN,)
                        )

                        assert (
                            result.signatures[0].selector
                            == primary.selector
                        )

                        return raw

                    await process(service)

                    result = status(service)

                    if scenario == "valid":
                        assert result.status == DELIVERED
                        assert len(handler.received) == 1

                        verify_received(
                            handler.received[0]
                        )

                    elif scenario in {
                        "unpublished",
                        "wrong_dns_key",
                        "wrong_fingerprint",
                    }:
                        assert result.status == RETRY

                        assert not handler.received

                        assert not any(
                            kind == dns.rdatatype.MX
                            for _, kind in dns_server.queries
                        )

                        dns_server.records[primary_query] = [
                            txt(primary.dns_record)
                        ]

                        clock.now = result.next_attempt_at

                        reopened = open_service(
                            primary,
                            reopen=True,
                        )

                        await process(reopened)

                        assert (
                            status(reopened).status
                            == DELIVERED
                        )

                        assert len(handler.received) == 1

                        verify_received(
                            handler.received[0]
                        )

                    else:
                        assert result.status == RETRY
                        assert len(handler.received) == 1

                        first = verify_received(
                            handler.received[0]
                        )

                        clock.now = result.next_attempt_at

                        handler.data_response = "250 Accepted"

                        if scenario == "rotation":
                            reopened = open_service(
                                secondary,
                                reopen=True,
                            )

                        elif scenario == "policy_removed":
                            reopened = open_service(
                                None,
                                reopen=True,
                            )

                            await process(reopened)

                            assert len(handler.received) == 1

                            retry = status(reopened)

                            assert retry.status == RETRY

                            clock.now = retry.next_attempt_at

                            reopened = open_service(
                                primary,
                                reopen=True,
                            )

                        else:
                            del dns_server.records[
                                primary_query
                            ]

                            reopened = open_service(
                                secondary,
                                reopen=True,
                            )

                            await process(reopened)

                            assert len(handler.received) == 1

                            retry = status(reopened)

                            assert retry.status == RETRY

                            clock.now = retry.next_attempt_at

                            dns_server.records[primary_query] = [
                                txt(primary.dns_record)
                            ]

                        await process(reopened)

                        assert (
                            status(reopened).status
                            == DELIVERED
                        )

                        assert len(handler.received) == 2

                        second = verify_received(
                            handler.received[1]
                        )

                        # The retry must send exactly the
                        # same previously signed bytes.
                        assert first == second

                    sent = env.mailbox.retrieve(
                        env.token,
                        receipt.sent_message_id,
                    ).raw

                    assert sent == original

                    headers = BytesHeaderParser(
                        policy=policy.default
                    ).parsebytes(sent)

                    assert headers["DKIM-Signature"] is None

                finally:
                    dns_server.shutdown()
                    thread.join(timeout=5)

        finally:
            smtp_server.close()
            await smtp_server.wait_closed()

    asyncio.run(run())
