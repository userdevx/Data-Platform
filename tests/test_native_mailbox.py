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
