"""Native SMTP SPF reception and transactional evidence tests."""

import os
import smtplib

import dns.rcode
import dns.rdatatype
import pytest

from test_native_mailbox import (
    environment,
    tls_contexts,
    create_account,
    make_transport,
    run_smtp,
    secure_client,
    PASSWORD,
    RAW,
)

from test_native_spf import (
    environment as dns_environment,
    txt,
)

from engine.communication.email.native_mailbox import (
    NativeMailboxService,
)

from engine.communication.email.native_mailbox_repository import (
    MailboxRejectedError,
    NativeMailboxRepository,
    SPF_EVIDENCE_TYPE,
)

from engine.communication.email.native_smtp import (
    NativeSMTPTransport,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real restricted storage and keyring",
)

DOMAIN = "sender.example.test."
HELO = "mx.sender.example.test"
SENDER = "spf-audit-envelope@sender.example.test"
TXT = dns.rdatatype.TXT


def inbound_transport(env, evaluator):
    return NativeSMTPTransport(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
        submission=False,
        spf_evaluator=evaluator,
    )


def receive(
    transport,
    contexts,
    sender,
    recipients,
    raw=RAW,
):
    def operation(port, context):
        with secure_client(port, context) as client:
            assert client.ehlo(HELO)[0] == 250

            assert client.sendmail(
                sender, recipients, raw
            ) == {}

    return run_smtp(
        transport, contexts, operation
    )


@pytest.mark.parametrize(
    "policy,expected",
    [
        ("v=spf1 ip4:127.0.0.1 -all", "pass"),
        ("v=spf1 -all", "fail"),
        ("v=spf1 ~all", "softfail"),
        ("v=spf1 ?all", "neutral"),
        (None, "none"),
        (dns.rcode.SERVFAIL, "temperror"),
        ("v=spf1 invalidmechanism -all", "permerror"),
    ],
)
def test_incoming_spf_evidence(
    environment,
    tls_contexts,
    dns_environment,
    policy,
    expected,
):
    env = environment
    evaluator, records, queries = dns_environment

    if isinstance(policy, str):
        records[(DOMAIN, TXT)] = [txt(policy)]
    elif policy is not None:
        records[(DOMAIN, TXT)] = policy

    transport = inbound_transport(env, evaluator)

    # A sender-supplied header must not influence SPF.
    raw = (
        b"Authentication-Results: mail.dataworc.com; "
        b"spf=pass smtp.mailfrom=forged.example.test\r\n"
        b"Received-SPF: pass\r\n"
        + RAW
    )

    receive(
        transport,
        tls_contexts,
        SENDER,
        [env.address],
        raw,
    )

    inbox = env.mailbox.list_messages(env.token)
    assert len(inbox) == 1

    message_id = inbox[0].message_id

    evidence = env.mailbox.get_spf_evidence(
        env.token,
        message_id,
    )

    assert evidence["status"] == expected
    assert evidence["client_ip"] == "127.0.0.1"
    assert evidence["envelope_from"] == SENDER
    assert evidence["helo"] == HELO
    assert evidence["identity"] == "mailfrom"
    assert evidence["domain"] == DOMAIN.rstrip(".")
    assert evidence["dns_queries"] >= 1

    assert (DOMAIN, TXT) in queries

    assert env.mailbox.retrieve(
        env.token, message_id
    ).raw == raw

    persisted = (
        env.protected.directory / "records.json"
    ).read_text()

    assert SENDER not in persisted

    reopened = NativeMailboxService(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
    )

    assert reopened.get_spf_evidence(
        env.token, message_id
    ) == evidence


def test_null_reverse_path(
    environment,
    tls_contexts,
    dns_environment,
):
    env = environment
    evaluator, records, queries = dns_environment

    records[(HELO + ".", TXT)] = [
        txt("v=spf1 ip4:127.0.0.1 -all")
    ]

    receive(
        inbound_transport(env, evaluator),
        tls_contexts,
        "",
        [env.address],
    )

    message = env.mailbox.list_messages(env.token)[0]

    evidence = env.mailbox.get_spf_evidence(
        env.token, message.message_id
    )

    assert evidence["status"] == "pass"
    assert evidence["identity"] == "helo"
    assert evidence["domain"] == HELO
    assert evidence["envelope_from"] == ""
    assert (HELO + ".", TXT) in queries


def test_multiple_recipients_and_owner_isolation(
    environment,
    tls_contexts,
    dns_environment,
):
    env = environment
    evaluator, records, queries = dns_environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ip4:127.0.0.1 -all")
    ]

    _, second_token, second_address = create_account(
        env, "spf-second"
    )

    receive(
        inbound_transport(env, evaluator),
        tls_contexts,
        SENDER,
        [env.address, second_address],
    )

    first = env.mailbox.list_messages(env.token)[0]
    second = env.mailbox.list_messages(second_token)[0]

    assert first.message_id != second.message_id

    first_evidence = env.mailbox.get_spf_evidence(
        env.token, first.message_id
    )

    second_evidence = env.mailbox.get_spf_evidence(
        second_token, second.message_id
    )

    assert first_evidence == second_evidence

    # One evaluation for the SMTP transaction.
    assert queries.count((DOMAIN, TXT)) == 1

    with pytest.raises(MailboxRejectedError):
        env.mailbox.get_spf_evidence(
            second_token, first.message_id
        )


def test_spf_evaluated_again_on_next_transaction(
    environment,
    tls_contexts,
    dns_environment,
):
    env = environment
    evaluator, records, _ = dns_environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ip4:127.0.0.1 -all")
    ]

    second_domain = "second.example.test"
    records[(second_domain + ".", TXT)] = [
        txt("v=spf1 -all")
    ]

    transport = inbound_transport(env, evaluator)

    def operation(port, context):
        with secure_client(port, context) as client:
            assert client.ehlo(HELO)[0] == 250

            assert client.sendmail(
                SENDER, [env.address], RAW
            ) == {}

            assert client.sendmail(
                "sender@" + second_domain,
                [env.address],
                RAW,
            ) == {}

    run_smtp(transport, tls_contexts, operation)

    evidence = [
        env.mailbox.get_spf_evidence(
            env.token, message.message_id
        )
        for message in env.mailbox.list_messages(env.token)
    ]

    assert len(evidence) == 2

    assert {
        item["domain"]: item["status"]
        for item in evidence
    } == {
        DOMAIN.rstrip("."): "pass",
        second_domain: "fail",
    }


def test_atomic_rollback_on_recipient_quota_failure(
    environment,
    tls_contexts,
    dns_environment,
):
    env = environment
    evaluator, records, _ = dns_environment

    records[(DOMAIN, TXT)] = [
        txt("v=spf1 ip4:127.0.0.1 -all")
    ]

    _, second_token, second_address = create_account(
        env, "spf-quota"
    )

    existing = env.mailbox.import_message(
        second_token, RAW, folder="inbox"
    )

    transport = inbound_transport(env, evaluator)

    transport.mailbox = NativeMailboxRepository(
        env.protected,
        quota_bytes=len(RAW),
    )

    with pytest.raises(smtplib.SMTPDataError) as error:
        receive(
            transport,
            tls_contexts,
            SENDER,
            [env.address, second_address],
        )

    assert error.value.smtp_code == 452

    assert env.mailbox.list_messages(env.token) == []

    assert len(
        env.mailbox.list_messages(second_token)
    ) == 1

    assert env.mailbox.get_spf_evidence(
        second_token, existing.message_id
    ) is None

    evidence_records = transport.mailbox._transact(
        lambda records, cipher: list(
            transport.mailbox._read_records(
                records, cipher, SPF_EVIDENCE_TYPE
            )
        )
    )

    assert evidence_records == []


def test_local_message_has_no_spf_evidence(environment):
    env = environment

    message = env.mailbox.import_message(
        env.token, RAW, folder="drafts"
    )

    assert env.mailbox.get_spf_evidence(
        env.token, message.message_id
    ) is None


def test_authenticated_submission_has_no_inbound_spf_evidence(
    environment,
    tls_contexts,
):
    env = environment

    _, recipient_token, recipient = create_account(
        env, "spf-submission"
    )

    transport = make_transport(
        env, submission=True
    )

    raw = (
        f"From: {env.address}\r\n"
        f"To: {recipient}\r\n"
        "Subject: Authenticated submission\r\n"
        "\r\n"
        "Native submission regression.\r\n"
    ).encode("ascii")

    def operation(port, context):
        with secure_client(port, context) as client:
            assert client.login(
                env.address, PASSWORD
            )[0] == 235

            assert client.sendmail(
                env.address, [recipient], raw
            ) == {}

    run_smtp(transport, tls_contexts, operation)

    assert transport.delivery.process_due() >= 1

    inbox = env.mailbox.list_messages(recipient_token)
    sent = env.mailbox.list_messages(env.token, "sent")

    assert len(inbox) == 1
    assert len(sent) == 1

    assert env.mailbox.get_spf_evidence(
        recipient_token, inbox[0].message_id
    ) is None

    assert env.mailbox.get_spf_evidence(
        env.token, sent[0].message_id
    ) is None
