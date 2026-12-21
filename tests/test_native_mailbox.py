"""Native email storage using real accounts and protected storage."""

import os

from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from engine.accounts.credential_repository import (
    CredentialRepository,
)
from engine.accounts.models import AccountStatus
from engine.accounts.native_sessions import (
    NativeSessionService,
    SessionRejectedError,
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
from engine.communication.email.native_mailbox import (
    NativeMailboxService,
)
from engine.communication.email.native_mailbox_repository import (
    CHUNK_BYTES,
    MAX_MESSAGE_BYTES,
    MailboxConflictError,
    MailboxQuotaError,
    MailboxRejectedError,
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

PASSWORD = "Synthetic-Mailbox-Password-42!"

RAW = (
    b"From: sender@example.test\r\n"
    b"To: qualification@dataworc.com\r\n"
    b"Subject: DataWorc native message\r\n"
    b"\r\n"
    b"Confidential native mailbox content.\r\n"
)


def delivery_id():
    return "delivery_" + uuid4().hex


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

        protected = (
            IntegrityProtectedRestrictedBackend.provision(
                tmp_path / "restricted",
                account=name,
            )
        )

        manager = VersionedRestrictedKeyManager(name)
        manager.initialize()

        credentials = (
            CredentialRepository.from_versioned_key_manager(
                protected,
                manager,
            )
        )

        profiles = LocalJsonStorageBackend(
            str(tmp_path / "profiles.json")
        )

        accounts = AccountService(
            repository=AccountRepository(
                query_service=QueryService(profiles)
            )
        )

        rules = PasswordRules(
            PasswordPolicy(
                min_length=15,
                max_length=128,
                generated_length=24,
                blocklist=frozenset(),
            )
        )

        sessions = NativeSessionService(
            profile_backend=profiles,
            credential_backend=protected,
            password_rules=rules,
        )

        mailbox = NativeMailboxService(
            profile_backend=profiles,
            credential_backend=protected,
            password_rules=rules,
            domain="dataworc.com",
        )

        env = SimpleNamespace(
            profiles=profiles,
            accounts=accounts,
            credentials=credentials,
            protected=protected,
            manager=manager,
            rules=rules,
            sessions=sessions,
            mailbox=mailbox,
        )

        account, token, address = create_account(
            env,
            "qualification",
        )

        env.account = account
        env.token = token
        env.address = address

        yield env

    finally:
        for key in (
            VERSIONED_KEY,
            INTEGRITY_KEY,
            KEY,
        ):
            store.delete(account=name, key=key)

            with pytest.raises(
                CredentialNotFoundError
            ):
                store.get(account=name, key=key)

        lock = (
            Path(f"/run/user/{os.geteuid()}")
            / f"dataworc-restricted-key-{name}.lock"
        )

        lock.unlink(missing_ok=True)


def create_account(env, username):
    # Trusted provisioning of isolated qualification accounts.
    account = env.accounts.create_account(
        username=username,
        email=f"{username}@example.test",
        status=AccountStatus.ACTIVE,
    )

    env.credentials.enroll(
        account.user_id,
        PASSWORD,
    )

    token = env.sessions.issue(
        account.email,
        PASSWORD,
    ).token

    address = env.mailbox.ensure_mailbox(token)

    return account, token, address


def deliver(env, raw=RAW, identifier=None):
    return env.mailbox.deliver_local(
        env.address,
        raw,
        delivery_id=identifier or delivery_id(),
    )


def test_primary_address_and_idempotent_creation(
    environment,
):
    env = environment

    assert env.address == "qualification@dataworc.com"
    assert env.address != env.account.email

    assert env.mailbox.ensure_mailbox(
        env.token
    ) == env.address


def test_local_delivery_and_exact_retrieval(environment):
    env = environment

    result = deliver(env)

    assert result.folder == "inbox"
    assert result.subject == "DataWorc native message"
    assert result.read is False
    assert result.recipient == env.address

    listed = env.mailbox.list_messages(env.token)

    assert listed == [result]

    content = env.mailbox.retrieve(
        env.token,
        result.message_id,
    )

    assert content.raw == RAW
    assert content.summary == result


def test_chunked_mime_attachment_roundtrip(environment):
    env = environment

    attachment = bytes(range(256)) * 400

    message = EmailMessage()

    message["From"] = "sender@example.test"
    message["To"] = env.address
    message["Subject"] = "Native attachment"

    message.set_content("Attachment verification")

    message.add_attachment(
        attachment,
        maintype="application",
        subtype="octet-stream",
        filename="qualification.bin",
    )

    raw = message.as_bytes(policy=policy.SMTP)

    assert len(raw) > CHUNK_BYTES

    stored = deliver(env, raw)

    retrieved = env.mailbox.retrieve(
        env.token,
        stored.message_id,
    )

    assert retrieved.raw == raw

    restored = BytesParser(
        policy=policy.default
    ).parsebytes(retrieved.raw)

    received = list(restored.iter_attachments())

    assert len(received) == 1
    assert received[0].get_payload(decode=True) == attachment


def test_delivery_retry_and_conflict(environment):
    env = environment
    identifier = delivery_id()

    first = deliver(env, identifier=identifier)
    second = deliver(env, identifier=identifier)

    assert first.message_id == second.message_id

    assert len(
        env.mailbox.list_messages(env.token)
    ) == 1

    with pytest.raises(MailboxConflictError):
        deliver(
            env,
            RAW + b"Changed content",
            identifier,
        )


def test_concurrent_delivery_retry(environment):
    env = environment
    identifier = delivery_id()

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(
                deliver,
                env,
                RAW,
                identifier,
            )
            for _ in range(3)
        ]

        results = [
            future.result(timeout=30)
            for future in futures
        ]

    assert len({
        result.message_id
        for result in results
    }) == 1

    assert len(
        env.mailbox.list_messages(env.token)
    ) == 1


def test_folder_flags_and_revision_conflict(environment):
    env = environment
    message = deliver(env)

    moved = env.mailbox.update(
        env.token,
        message.message_id,
        expected_revision=1,
        folder="archive",
        read=True,
        starred=True,
    )

    assert moved.revision == 2
    assert moved.folder == "archive"
    assert moved.read
    assert moved.starred

    assert env.mailbox.list_messages(
        env.token,
        "inbox",
    ) == []

    assert env.mailbox.list_messages(
        env.token,
        "archive",
    ) == [moved]

    with pytest.raises(MailboxConflictError):
        env.mailbox.update(
            env.token,
            message.message_id,
            expected_revision=1,
            folder="trash",
        )


def test_authenticated_draft_import(environment):
    env = environment

    draft = env.mailbox.import_message(
        env.token,
        RAW,
        folder="drafts",
    )

    assert draft.folder == "drafts"

    assert env.mailbox.list_messages(
        env.token,
        "drafts",
    ) == [draft]


def test_account_isolation(environment):
    env = environment

    message = deliver(env)

    _, other_token, _ = create_account(
        env,
        "otheruser",
    )

    assert env.mailbox.list_messages(
        other_token
    ) == []

    with pytest.raises(MailboxRejectedError):
        env.mailbox.retrieve(
            other_token,
            message.message_id,
        )

    with pytest.raises(MailboxRejectedError):
        env.mailbox.update(
            other_token,
            message.message_id,
            expected_revision=1,
            folder="trash",
        )


def test_revoked_session_denied(environment):
    env = environment

    message = deliver(env)

    assert env.sessions.revoke(env.token)

    with pytest.raises(SessionRejectedError):
        env.mailbox.retrieve(
            env.token,
            message.message_id,
        )


def test_invalid_recipient(environment):
    env = environment

    for recipient in (
        "unknown@dataworc.com",
        "external@example.test",
    ):
        with pytest.raises(MailboxRejectedError):
            env.mailbox.deliver_local(
                recipient,
                RAW,
                delivery_id=delivery_id(),
            )


def test_message_bounds(environment):
    env = environment

    for raw in (
        b"",
        b"No header boundary",
        b"x" * (MAX_MESSAGE_BYTES + 1),
    ):
        with pytest.raises(MailboxRejectedError):
            deliver(env, raw)

    assert env.mailbox.list_messages(env.token) == []


def test_persistent_reopen(environment):
    env = environment

    message = deliver(env)

    reopened = (
        IntegrityProtectedRestrictedBackend(
            env.protected.directory,
            account=env.protected.account,
        )
    )

    service = NativeMailboxService(
        profile_backend=env.profiles,
        credential_backend=reopened,
        password_rules=env.rules,
        domain="dataworc.com",
    )

    assert service.retrieve(
        env.token,
        message.message_id,
    ).raw == RAW


def test_rotation_preserves_mail(environment):
    env = environment

    first = deliver(env)

    previous = env.manager.status()

    env.manager.rotate(
        env.protected,
        expected_generation=previous["generation"],
        expected_active_key_id=previous["active_key_id"],
    )

    second = deliver(env)

    for message in (first, second):
        assert env.mailbox.retrieve(
            env.token,
            message.message_id,
        ).raw == RAW


def test_message_content_encrypted(environment):
    env = environment

    deliver(env)

    persisted = (
        env.protected.directory / "records.json"
    ).read_text()

    assert "DataWorc native message" not in persisted
    assert "Confidential native mailbox content" not in persisted
    assert "sender@example.test" not in persisted


def test_quota_enforced(environment):
    env = environment

    service = NativeMailboxService(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
        quota_bytes=len(RAW),
    )

    service.deliver_local(
        env.address,
        RAW,
        delivery_id=delivery_id(),
    )

    with pytest.raises(MailboxQuotaError):
        service.deliver_local(
            env.address,
            RAW,
            delivery_id=delivery_id(),
        )

    assert len(
        service.list_messages(env.token)
    ) == 1


def test_disabled_recipient(environment):
    env = environment

    env.accounts.rebuild_indexes()

    env.accounts.set_status(
        env.account.user_id,
        AccountStatus.DISABLED,
    )

    with pytest.raises(MailboxRejectedError):
        deliver(env)


import time

from engine.communication.email.native_submission import (
    Attachment,
    DELIVERED,
    FAILED,
    MAX_ATTEMPTS,
    PENDING,
    RETRY,
    NativeMailSubmissionService,
)


class QueueClock:
    def __init__(self):
        self.now = int(time.time())

    def __call__(self):
        return self.now


def request_id():
    return "submission_" + uuid4().hex


def open_submission(
    env,
    *,
    clock=None,
    backend=None,
    quota_bytes=None,
):
    options = {}

    if quota_bytes is not None:
        options["quota_bytes"] = quota_bytes

    return NativeMailSubmissionService(
        profile_backend=env.profiles,
        credential_backend=(
            env.protected
            if backend is None
            else backend
        ),
        password_rules=env.rules,
        domain="dataworc.com",
        clock=clock or QueueClock(),
        **options,
    )


def submit_message(
    service,
    env,
    recipient,
    identifier=None,
    **overrides,
):
    options = {
        "request_id": identifier or request_id(),
        "recipients": [recipient],
        "subject": "DataWorc local submission",
        "text": "Native email delivery verification.",
    }

    options.update(overrides)

    return service.submit(
        env.token,
        **options,
    )


def test_native_composition_and_local_sending(environment):
    env = environment

    _, recipient_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    assert receipt.deliveries[0].status == PENDING

    assert env.mailbox.list_messages(
        recipient_token
    ) == []

    assert len(
        env.mailbox.list_messages(
            env.token,
            "sent",
        )
    ) == 1

    assert service.process_due() == 1

    inbox = env.mailbox.list_messages(
        recipient_token
    )

    assert len(inbox) == 1

    incoming = env.mailbox.retrieve(
        recipient_token,
        inbox[0].message_id,
    )

    sent = env.mailbox.retrieve(
        env.token,
        receipt.sent_message_id,
    )

    assert incoming.raw == sent.raw

    parsed = BytesParser(
        policy=policy.default
    ).parsebytes(incoming.raw)

    assert str(parsed["From"]) == env.address
    assert str(parsed["To"]) == recipient

    assert service.status(
        env.token,
        receipt.request_id,
    ).deliveries[0].status == DELIVERED


def test_submission_idempotency(environment):
    env = environment

    _, _, recipient = create_account(
        env,
        "recipient",
    )

    clock = QueueClock()

    service = open_submission(
        env,
        clock=clock,
    )

    identifier = request_id()

    first = submit_message(
        service,
        env,
        recipient,
        identifier,
    )

    clock.now += 10

    second = submit_message(
        service,
        env,
        recipient,
        identifier,
    )

    assert first == second

    assert len(
        env.mailbox.list_messages(
            env.token,
            "sent",
        )
    ) == 1

    with pytest.raises(MailboxConflictError):
        submit_message(
            service,
            env,
            recipient,
            identifier,
            text="Changed message",
        )

    assert service.process_due() == 1

    assert submit_message(
        service,
        env,
        recipient,
        identifier,
    ).deliveries[0].status == DELIVERED

    assert service.process_due() == 0


def test_multiple_local_recipients(environment):
    env = environment

    _, other_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
        recipients=[
            recipient,
            env.address,
        ],
    )

    assert len(receipt.deliveries) == 2

    assert service.process_due() == 2

    assert len(
        env.mailbox.list_messages(other_token)
    ) == 1

    assert len(
        env.mailbox.list_messages(env.token)
    ) == 1

    result = service.status(
        env.token,
        receipt.request_id,
    )

    assert all(
        item.status == DELIVERED
        for item in result.deliveries
    )


def test_external_relay_and_invalid_headers_rejected(
    environment,
):
    env = environment

    service = open_submission(env)

    attempts = [
        {
            "recipients": [
                "external@example.test"
            ],
        },
        {
            "recipients": [
                "unknown@dataworc.com"
            ],
        },
        {
            "subject": (
                "Subject\r\nBcc: external@example.test"
            ),
        },
        {
            "recipients": [
                env.address,
                env.address.upper(),
            ],
        },
    ]

    for overrides in attempts:
        with pytest.raises(MailboxRejectedError):
            submit_message(
                service,
                env,
                env.address,
                **overrides,
            )

    assert env.mailbox.list_messages(
        env.token,
        "sent",
    ) == []

    assert service.process_due() == 0


def test_delivery_queue_survives_reopen_and_rotation(
    environment,
):
    env = environment

    _, recipient_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    before = env.manager.status()

    env.manager.rotate(
        env.protected,
        expected_generation=before["generation"],
        expected_active_key_id=before["active_key_id"],
    )

    reopened = (
        IntegrityProtectedRestrictedBackend(
            env.protected.directory,
            account=env.protected.account,
        )
    )

    recovered = open_submission(
        env,
        backend=reopened,
    )

    assert recovered.process_due() == 1

    assert recovered.status(
        env.token,
        receipt.request_id,
    ).deliveries[0].status == DELIVERED

    assert len(
        env.mailbox.list_messages(
            recipient_token
        )
    ) == 1


def prepare_quota_retry(env):
    _, recipient_token, recipient = create_account(
        env,
        "recipient",
    )

    clock = QueueClock()

    service = open_submission(
        env,
        clock=clock,
    )

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    env.mailbox.deliver_local(
        recipient,
        RAW,
        delivery_id=delivery_id(),
    )

    sent = env.mailbox.retrieve(
        env.token,
        receipt.sent_message_id,
    )

    limited = open_submission(
        env,
        clock=clock,
        quota_bytes=len(sent.raw),
    )

    return (
        clock,
        service,
        limited,
        receipt,
        recipient_token,
    )


def test_delivery_retry_and_recovery(environment):
    env = environment

    (
        clock,
        service,
        limited,
        receipt,
        recipient_token,
    ) = prepare_quota_retry(env)

    assert limited.process_due() == 1

    status = limited.status(
        env.token,
        receipt.request_id,
    ).deliveries[0]

    assert status.status == RETRY
    assert status.attempts == 1
    assert status.last_error == "mailbox_quota"

    assert limited.process_due() == 0

    clock.now = status.next_attempt_at

    # The larger configured mailbox quota permits
    # the persisted delivery to succeed on retry.
    assert service.process_due() == 1

    recovered = service.status(
        env.token,
        receipt.request_id,
    ).deliveries[0]

    assert recovered.status == DELIVERED
    assert recovered.attempts == 2

    assert len(
        env.mailbox.list_messages(
            recipient_token
        )
    ) == 2


def test_delivery_retry_exhaustion(environment):
    env = environment

    (
        clock,
        _,
        limited,
        receipt,
        recipient_token,
    ) = prepare_quota_retry(env)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert limited.process_due() == 1

        status = limited.status(
            env.token,
            receipt.request_id,
        ).deliveries[0]

        assert status.attempts == attempt

        if attempt < MAX_ATTEMPTS:
            assert status.status == RETRY

            clock.now = status.next_attempt_at

        else:
            assert status.status == FAILED
            assert status.next_attempt_at is None

    assert limited.process_due() == 0

    assert len(
        env.mailbox.list_messages(
            recipient_token
        )
    ) == 1


def test_disabled_recipient_fails_queued_delivery(
    environment,
):
    env = environment

    recipient_account, _, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    env.accounts.rebuild_indexes()

    env.accounts.set_status(
        recipient_account.user_id,
        AccountStatus.DISABLED,
    )

    assert service.process_due() == 1

    result = service.status(
        env.token,
        receipt.request_id,
    ).deliveries[0]

    assert result.status == FAILED
    assert result.last_error == "recipient_unavailable"

    assert env.mailbox._repository.list_messages(
        recipient_account.user_id,
        "inbox",
    ) == []


def test_revoked_session_cannot_submit(environment):
    env = environment

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        env.address,
    )

    assert env.sessions.revoke(env.token)

    with pytest.raises(SessionRejectedError):
        submit_message(
            service,
            env,
            env.address,
        )

    with pytest.raises(SessionRejectedError):
        service.status(
            env.token,
            receipt.request_id,
        )


def test_submission_status_account_isolation(environment):
    env = environment

    _, other_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    with pytest.raises(MailboxRejectedError):
        service.status(
            other_token,
            receipt.request_id,
        )


def test_concurrent_delivery_workers(environment):
    env = environment

    _, recipient_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    receipt = submit_message(
        service,
        env,
        recipient,
    )

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(service.process_due)
            for _ in range(3)
        ]

        counts = [
            future.result(timeout=30)
            for future in futures
        ]

    assert sum(counts) == 1

    assert len(
        env.mailbox.list_messages(
            recipient_token
        )
    ) == 1

    assert service.status(
        env.token,
        receipt.request_id,
    ).deliveries[0].attempts == 1


def test_composed_attachment_delivery(environment):
    env = environment

    _, recipient_token, recipient = create_account(
        env,
        "recipient",
    )

    service = open_submission(env)

    binary = bytes(range(256)) * 100

    submit_message(
        service,
        env,
        recipient,
        attachments=[
            Attachment(
                filename="qualification.bin",
                content=binary,
            )
        ],
    )

    assert service.process_due() == 1

    message = env.mailbox.list_messages(
        recipient_token
    )[0]

    content = env.mailbox.retrieve(
        recipient_token,
        message.message_id,
    )

    parsed = BytesParser(
        policy=policy.default
    ).parsebytes(content.raw)

    attachments = list(
        parsed.iter_attachments()
    )

    assert len(attachments) == 1

    assert (
        attachments[0].get_filename()
        == "qualification.bin"
    )

    assert (
        attachments[0].get_payload(decode=True)
        == binary
    )


def test_atomic_submission_on_quota_failure(environment):
    env = environment

    service = open_submission(
        env,
        quota_bytes=1,
    )

    identifier = request_id()

    with pytest.raises(MailboxQuotaError):
        submit_message(
            service,
            env,
            env.address,
            identifier,
        )

    with pytest.raises(MailboxRejectedError):
        service.status(
            env.token,
            identifier,
        )

    assert env.mailbox.list_messages(
        env.token,
        "sent",
    ) == []

    assert service.process_due() == 0


import asyncio
import smtplib
import ssl
import subprocess

import pytest


from engine.communication.email.native_smtp import (
    NativeSMTPTransport,
)


@pytest.fixture
def tls_contexts(tmp_path):
    key = tmp_path / "smtp.key"
    cert = tmp_path / "smtp.crt"

    subprocess.run(
        [
            "openssl", "req",
            "-x509", "-newkey", "rsa:2048",
            "-nodes", "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout", str(key),
            "-out", str(cert),
        ],
        check=True,
        capture_output=True,
    )

    server = ssl.SSLContext(
        ssl.PROTOCOL_TLS_SERVER
    )

    server.minimum_version = (
        ssl.TLSVersion.TLSv1_2
    )

    server.load_cert_chain(cert, key)

    client = ssl.create_default_context(
        cafile=str(cert)
    )

    return server, client


def make_transport(env, *, submission):
    return NativeSMTPTransport(
        profile_backend=env.profiles,
        credential_backend=env.protected,
        password_rules=env.rules,
        domain="dataworc.com",
        submission=submission,
    )


def run_smtp(transport, contexts, operation):
    server_context, client_context = contexts

    async def run():
        server = await transport.start(
            tls_context=server_context
        )

        address, port = (
            server.sockets[0].getsockname()
        )

        assert address == "127.0.0.1"

        async with server:
            return await asyncio.to_thread(
                operation,
                port,
                client_context,
            )

    return asyncio.run(run())


def secure_client(port, context):
    client = smtplib.SMTP(
        "127.0.0.1",
        port,
        timeout=30,
    )

    client.ehlo()
    client.starttls(context=context)
    client.ehlo()

    return client


def test_smtp_requires_tls_and_authentication(
    environment,
    tls_contexts,
):
    transport = make_transport(
        environment,
        submission=True,
    )

    def operation(port, context):
        with smtplib.SMTP(
            "127.0.0.1", port, timeout=30
        ) as client:
            client.ehlo()

            assert not client.has_extn("auth")

            code, _ = client.mail(
                environment.address
            )

            assert 400 <= code < 600

        with secure_client(port, context) as client:
            code, _ = client.mail(
                environment.address
            )

            assert 400 <= code < 600

            with pytest.raises(
                smtplib.SMTPAuthenticationError
            ):
                client.login(
                    environment.address,
                    "incorrect-password",
                )

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )


def test_authenticated_native_submission(
    environment,
    tls_contexts,
):
    env = environment

    _, recipient_token, recipient = create_account(
        env,
        "smtp-recipient",
    )

    transport = make_transport(
        env,
        submission=True,
    )

    raw = (
        f"From: {env.address}\r\n"
        f"To: {recipient}\r\n"
        "Subject: Native SMTP submission\r\n"
        "\r\n"
        "DataWorc native SMTP delivery.\r\n"
    ).encode("ascii")

    def operation(port, context):
        with secure_client(port, context) as client:
            code, _ = client.login(
                env.address,
                PASSWORD,
            )

            assert code == 235

            rejected, _ = client.mail(
                "unauthorized@dataworc.com"
            )

            assert rejected >= 500

            assert client.sendmail(
                env.address,
                [recipient],
                raw,
            ) == {}

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )

    assert transport.delivery.process_due() >= 1

    sent = env.mailbox.list_messages(
        env.token,
        "sent",
    )

    inbox = env.mailbox.list_messages(
        recipient_token,
        "inbox",
    )

    assert len(sent) == 1
    assert len(inbox) == 1

    retrieved = env.mailbox.retrieve(
        recipient_token,
        inbox[0].message_id,
    )

    assert retrieved.raw == raw


def test_submission_rejects_forged_from(
    environment,
    tls_contexts,
):
    env = environment

    transport = make_transport(
        env,
        submission=True,
    )

    def operation(port, context):
        with secure_client(port, context) as client:
            client.login(env.address, PASSWORD)

            with pytest.raises(
                smtplib.SMTPDataError
            ):
                client.sendmail(
                    env.address,
                    [env.address],
                    RAW,
                )

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )

    assert not env.mailbox.list_messages(
        env.token,
        "sent",
    )


def test_inbound_smtp_and_relay_rejection(
    environment,
    tls_contexts,
):
    env = environment

    _, second_token, second_address = create_account(
        env,
        "smtp-second",
    )

    transport = make_transport(
        env,
        submission=False,
    )

    def operation(port, context):
        with secure_client(port, context) as client:
            code, _ = client.mail(
                "sender@example.test"
            )

            assert code == 250

            for invalid in (
                "external@example.test",
                "unknown@dataworc.com",
            ):
                code, _ = client.rcpt(invalid)
                assert code >= 500

            assert client.rset()[0] == 250

            assert client.sendmail(
                "sender@example.test",
                [env.address, second_address],
                RAW,
            ) == {}

    run_smtp(
        transport,
        tls_contexts,
        operation,
    )

    for token in (env.token, second_token):
        inbox = env.mailbox.list_messages(token)

        assert len(inbox) == 1

        message = env.mailbox.retrieve(
            token,
            inbox[0].message_id,
        )

        assert message.raw == RAW
