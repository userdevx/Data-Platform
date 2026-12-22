import smtplib

from uuid import uuid4

import dns.rcode
import pytest

from engine.communication.email.native_dkim import (
    NativeDKIMSigner,
)

from engine.communication.email.native_mailbox import (
    NativeMailboxService,
)

from engine.communication.email.native_mailbox_repository import (
    MailboxRejectedError,
)

from engine.communication.email.native_smtp import (
    NativeSMTPTransport,
)

from engine.communication.email.native_spf import (
    NativeSPFEvaluator,
)

from test_native_mailbox import (
    PASSWORD,
    environment,
    create_account,
    make_transport,
    run_smtp,
    secure_client,
    tls_contexts,
)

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


def inbound(env, dns_environment):

    records, _, verifier = dns_environment

    records[DOMAIN + "."] = [
        txt("v=spf1 ip4:127.0.0.1 -all")
    ]

    spf = NativeSPFEvaluator(
        receiver="mail.dataworc.com",
        resolver=verifier._resolver,
        lifetime=3,
    )

    return NativeSMTPTransport(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
        submission=False,
        spf_evaluator=spf,
        dkim_verifier=verifier,
    )


def receive(transport, contexts, raw, recipients):

    def operation(port, context):

        with secure_client(port, context) as client:

            assert client.sendmail(
                f"alice@{DOMAIN}",
                recipients,
                raw,
            ) == {}

    run_smtp(
        transport,
        contexts,
        operation,
    )


def inbox_evidence(env, token):

    messages = env.mailbox.list_messages(
        token,
        "inbox",
    )

    assert len(messages) == 1

    message = messages[0]

    return (
        message,
        env.mailbox.get_dkim_evidence(
            token,
            message.message_id,
        ),
    )


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("valid", "pass"),
        ("tampered", "fail"),
        ("unsigned", "none"),
        ("missing_key", "permerror"),
        ("dns_failure", "temperror"),
    ],
)
def test_real_inbound_dkim(
    environment,
    tls_contexts,
    dns_environment,
    key,
    scenario,
    expected,
):

    env = environment

    records, _, _ = dns_environment

    raw = sign(key)

    if scenario == "tampered":

        raw = raw.replace(
            b"Synthetic message body.",
            b"Tampered message body.",
        )

    elif scenario == "unsigned":

        raw = MESSAGE

    elif scenario == "missing_key":

        del records[QUERY]

    elif scenario == "dns_failure":

        records[QUERY] = dns.rcode.SERVFAIL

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

    assert evidence["status"] == expected

    if expected == "pass":

        assert evidence["passing_domains"] == [
            DOMAIN
        ]

    else:

        assert evidence["passing_domains"] == []

    assert env.mailbox.retrieve(
        env.token,
        message.message_id,
    ).raw == raw

    spf = env.mailbox.get_spf_evidence(
        env.token,
        message.message_id,
    )

    assert spf["status"] == "pass"


def test_forged_authentication_header_not_trusted(
    environment,
    tls_contexts,
    dns_environment,
):

    env = environment

    raw = (
        b"Authentication-Results: mail.dataworc.com; "
        b"dkim=pass header.d=sender.example.test\r\n"
        + MESSAGE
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

    assert evidence["status"] == "none"

    assert evidence["passing_domains"] == []

    assert env.mailbox.retrieve(
        env.token,
        message.message_id,
    ).raw == raw


def test_multiple_signatures_one_valid(
    environment,
    tls_contexts,
    dns_environment,
    key,
):

    env = environment

    raw = sign(
        key,
        sign(key),
        selector="secondary",
    )

    receive(
        inbound(env, dns_environment),
        tls_contexts,
        raw,
        [env.address],
    )

    _, evidence = inbox_evidence(
        env,
        env.token,
    )

    assert evidence["signature_count"] == 2

    assert [
        item["status"]
        for item in evidence["signatures"]
    ] == ["permerror", "pass"]

    assert evidence["passing_domains"] == [
        DOMAIN
    ]


def test_encrypted_multi_recipient_evidence(
    environment,
    tls_contexts,
    dns_environment,
    key,
):

    env = environment

    _, second_token, second_address = create_account(
        env,
        "dkim-second",
    )

    raw = sign(key)

    receive(
        inbound(env, dns_environment),
        tls_contexts,
        raw,
        [env.address, second_address],
    )

    first, first_evidence = inbox_evidence(
        env,
        env.token,
    )

    second, second_evidence = inbox_evidence(
        env,
        second_token,
    )

    assert first.message_id != second.message_id

    assert first_evidence == second_evidence

    assert first_evidence["status"] == "pass"

    _, queries, _ = dns_environment

    # Authenticate once per incoming message, not
    # separately for every local recipient.
    assert queries.count(QUERY) == 1

    with pytest.raises(MailboxRejectedError):

        env.mailbox.get_dkim_evidence(
            second_token,
            first.message_id,
        )

    reopened = NativeMailboxService(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
    )

    assert reopened.get_dkim_evidence(
        env.token,
        first.message_id,
    ) == first_evidence

    persisted = (
        env.protected.directory / "records.json"
    ).read_text()

    assert "native_email_dkim_evidence" in persisted
    assert "signature_verified" not in persisted
    assert DOMAIN not in persisted


def test_local_delivery_has_no_inbound_dkim(
    environment,
):

    env = environment

    message = env.mailbox.deliver_local(
        env.address,
        MESSAGE,
        delivery_id="delivery_" + uuid4().hex,
    )

    assert env.mailbox.get_dkim_evidence(
        env.token,
        message.message_id,
    ) is None


def test_authenticated_submission_has_no_inbound_dkim(
    environment,
    tls_contexts,
):

    env = environment

    transport = make_transport(
        env,
        submission=True,
    )

    raw = (
        f"From: {env.address}\r\n"
        f"To: {env.address}\r\n"
        "Subject: Authenticated submission\r\n"
        "\r\n"
        "DataWorc local submission.\r\n"
    ).encode("ascii")

    def operation(port, context):

        with secure_client(port, context) as client:

            client.login(
                env.address,
                PASSWORD,
            )

            assert client.sendmail(
                env.address,
                [env.address],
                raw,
            ) == {}

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )

    assert transport.delivery.process_due() >= 1

    for folder in ("inbox", "sent"):

        messages = env.mailbox.list_messages(
            env.token,
            folder,
        )

        assert messages

        for message in messages:

            assert env.mailbox.get_dkim_evidence(
                env.token,
                message.message_id,
            ) is None


def test_atomic_multi_recipient_quota_failure(
    environment,
    tls_contexts,
    dns_environment,
    key,
):

    env = environment

    _, second_token, second_address = create_account(
        env,
        "dkim-quota-second",
    )

    previous = env.mailbox.deliver_local(
        second_address,
        MESSAGE,
        delivery_id="delivery_" + uuid4().hex,
    )

    raw = sign(key)

    transport = inbound(
        env,
        dns_environment,
    )

    # Configure a deliberately small quota for this
    # isolated real SMTP transaction test.
    transport.mailbox._quota_bytes = len(raw)

    def operation(port, context):

        with secure_client(port, context) as client:

            with pytest.raises(
                smtplib.SMTPDataError
            ) as error:

                client.sendmail(
                    f"alice@{DOMAIN}",
                    [
                        env.address,
                        second_address,
                    ],
                    raw,
                )

            assert error.value.smtp_code == 452

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )

    assert env.mailbox.list_messages(
        env.token,
        "inbox",
    ) == []

    remaining = env.mailbox.list_messages(
        second_token,
        "inbox",
    )

    assert len(remaining) == 1

    assert remaining[0].message_id == previous.message_id

    assert env.mailbox.get_dkim_evidence(
        second_token,
        previous.message_id,
    ) is None
