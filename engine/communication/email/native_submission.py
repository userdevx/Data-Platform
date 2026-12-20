"""Native message composition and transactional local delivery.

Submission, sent-message persistence and queue creation are atomic.
Local inbox delivery and queue completion are also atomic.

No external SMTP transport is enabled.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

from engine.accounts.models import AccountStatus
from engine.accounts.native_sessions import NativeSessionService
from engine.accounts.repository import AccountRepository
from engine.communication.email.native_mailbox_repository import (
    DIGEST_PATTERN,
    MAX_MAILBOX_BYTES,
    MAX_MESSAGE_BYTES,
    MailboxConflictError,
    MailboxQuotaError,
    MailboxRejectedError,
    NativeMailboxRepository,
    _require_message_id,
    _require_owner,
    normalize_address,
    normalize_domain,
)
from engine.query import QueryService


QUEUE_TYPE = "native_email_submission"

REQUEST_PATTERN = re.compile(
    r"submission_[0-9a-f]{32}",
    re.ASCII,
)

MAX_RECIPIENTS = 10
MAX_ATTACHMENTS = 8
MAX_COMPOSITION_BYTES = 512 * 1024

MAX_ATTEMPTS = 5
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 600

PENDING = "pending"
RETRY = "retry"
DELIVERED = "delivered"
FAILED = "failed"

TERMINAL = frozenset({DELIVERED, FAILED})

QUEUE_FIELDS = {
    "request_id",
    "fingerprint",
    "sender",
    "sent_message_id",
    "created_at",
    "revision",
    "deliveries",
}

DELIVERY_FIELDS = {
    "recipient",
    "status",
    "attempts",
    "next_attempt_at",
    "last_error",
}

ERROR_REASONS = {
    "mailbox_quota",
    "sender_unavailable",
    "recipient_unavailable",
}


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class DeliveryStatus:
    recipient: str
    status: str
    attempts: int
    next_attempt_at: int | None
    last_error: str | None


@dataclass(frozen=True)
class SubmissionReceipt:
    request_id: str
    sent_message_id: str
    deliveries: tuple[DeliveryStatus, ...]


def _require_request_id(value):
    if (
        type(value) is not str
        or REQUEST_PATTERN.fullmatch(value) is None
    ):
        raise MailboxRejectedError(
            "Invalid submission identifier"
        )


def _delivery_id(owner, request_id, recipient):
    encoded = json.dumps(
        [owner, request_id, recipient],
        separators=(",", ":"),
    ).encode("utf-8")

    return (
        "delivery_"
        + hashlib.sha256(encoded).hexdigest()[:32]
    )


def _retry_delay(attempt):
    return min(
        RETRY_MAX_SECONDS,
        RETRY_BASE_SECONDS * 2 ** (attempt - 1),
    )


class NativeDeliveryQueue:
    """Encrypted delivery records in the existing Data Engine."""

    def __init__(self, mailbox_repository):
        if not isinstance(
            mailbox_repository,
            NativeMailboxRepository,
        ):
            raise TypeError("Native mailbox repository required")

        self._mailbox = mailbox_repository

    @staticmethod
    def _reject():
        raise MailboxRejectedError(
            "Invalid delivery queue state"
        )

    def _validate(self, owner, value):
        _require_owner(owner)

        if (
            type(value) is not dict
            or set(value) != QUEUE_FIELDS
        ):
            self._reject()

        _require_request_id(value["request_id"])
        _require_message_id(value["sent_message_id"])

        if (
            type(value["fingerprint"]) is not str
            or DIGEST_PATTERN.fullmatch(
                value["fingerprint"]
            ) is None
            or normalize_address(value["sender"])
            != value["sender"]
            or type(value["created_at"]) is not int
            or value["created_at"] < 0
            or type(value["revision"]) is not int
            or value["revision"] < 1
            or type(value["deliveries"]) is not list
            or not 1 <= len(
                value["deliveries"]
            ) <= MAX_RECIPIENTS
        ):
            self._reject()

        recipients = set()

        for delivery in value["deliveries"]:
            if (
                type(delivery) is not dict
                or set(delivery) != DELIVERY_FIELDS
            ):
                self._reject()

            address = delivery["recipient"]

            if (
                normalize_address(address) != address
                or address in recipients
            ):
                self._reject()

            recipients.add(address)

            status = delivery["status"]
            attempts = delivery["attempts"]
            due = delivery["next_attempt_at"]
            error = delivery["last_error"]

            if (
                type(attempts) is not int
                or not 0 <= attempts <= MAX_ATTEMPTS
                or status not in {
                    PENDING,
                    RETRY,
                    DELIVERED,
                    FAILED,
                }
            ):
                self._reject()

            if status in {PENDING, RETRY}:
                if (
                    type(due) is not int
                    or due < value["created_at"]
                ):
                    self._reject()
            elif due is not None:
                self._reject()

            if status == PENDING and (
                attempts != 0
                or error is not None
                or due != value["created_at"]
            ):
                self._reject()

            if status == RETRY and (
                not 1 <= attempts < MAX_ATTEMPTS
                or error != "mailbox_quota"
            ):
                self._reject()

            if status == DELIVERED and (
                attempts < 1
                or error is not None
            ):
                self._reject()

            if status == FAILED and (
                attempts < 1
                or error not in ERROR_REASONS
            ):
                self._reject()

    def _validate_transition(self, previous, current):
        mutable = {"revision", "deliveries"}

        if (
            current["revision"]
            != previous["revision"] + 1
            or any(
                current[key] != previous[key]
                for key in current
                if key not in mutable
            )
            or len(current["deliveries"])
            != len(previous["deliveries"])
        ):
            self._reject()

        changes = 0

        for old, new in zip(
            previous["deliveries"],
            current["deliveries"],
            strict=True,
        ):
            if old == new:
                continue

            changes += 1

            if (
                old["recipient"] != new["recipient"]
                or old["status"] in TERMINAL
                or new["status"] == PENDING
                or new["attempts"]
                != old["attempts"] + 1
            ):
                self._reject()

            if (
                new["status"] == RETRY
                and new["next_attempt_at"]
                <= old["next_attempt_at"]
            ):
                self._reject()

        if changes != 1:
            self._reject()

    def _collect(self, records, cipher, owner=None):
        result = {}

        for source, value in self._mailbox._read_records(
            records,
            cipher,
            QUEUE_TYPE,
            owner,
        ):
            self._validate(source, value)

            identity = (
                source,
                value["request_id"],
            )

            previous = result.get(identity)

            if previous is None:
                if (
                    value["revision"] != 1
                    or any(
                        delivery["status"] != PENDING
                        for delivery in value["deliveries"]
                    )
                ):
                    self._reject()
            else:
                self._validate_transition(
                    previous,
                    value,
                )

            result[identity] = value

        return result

    @staticmethod
    def _receipt(value):
        return SubmissionReceipt(
            request_id=value["request_id"],
            sent_message_id=value["sent_message_id"],
            deliveries=tuple(
                DeliveryStatus(**delivery)
                for delivery in value["deliveries"]
            ),
        )

    def enqueue(
        self,
        *,
        owner,
        sender,
        request_id,
        fingerprint,
        recipients,
        raw,
        now,
    ):
        _require_owner(owner)
        _require_request_id(request_id)

        def transaction(records, cipher):
            existing = self._collect(
                records,
                cipher,
                owner,
            ).get((owner, request_id))

            if existing is not None:
                if (
                    existing["fingerprint"]
                    != fingerprint
                ):
                    raise MailboxConflictError(
                        "Conflicting submission identifier"
                    )

                return self._receipt(existing)

            mailboxes = self._mailbox._mailboxes(
                records,
                cipher,
            )

            if mailboxes.get(owner) != sender:
                raise MailboxRejectedError(
                    "Sender mailbox unavailable"
                )

            if any(
                recipient not in mailboxes.values()
                for recipient in recipients
            ):
                raise MailboxRejectedError(
                    "Local recipient unavailable"
                )

            # Write the sent copy and queue record within
            # one existing Data Engine transaction.
            sent = self._mailbox._store_in_transaction(
                records,
                cipher,
                owner=owner,
                recipient=sender,
                raw=raw,
                folder="sent",
            )

            value = {
                "request_id": request_id,
                "fingerprint": fingerprint,
                "sender": sender,
                "sent_message_id": sent.message_id,
                "created_at": now,
                "revision": 1,
                "deliveries": [
                    {
                        "recipient": recipient,
                        "status": PENDING,
                        "attempts": 0,
                        "next_attempt_at": now,
                        "last_error": None,
                    }
                    for recipient in recipients
                ],
            }

            self._validate(owner, value)

            self._mailbox._append(
                records,
                cipher,
                owner,
                QUEUE_TYPE,
                value,
            )

            return self._receipt(value)

        return self._mailbox._transact(transaction)

    def status(self, owner, request_id):
        _require_owner(owner)
        _require_request_id(request_id)

        def transaction(records, cipher):
            value = self._collect(
                records,
                cipher,
                owner,
            ).get((owner, request_id))

            if value is None:
                raise MailboxRejectedError(
                    "Submission unavailable"
                )

            return self._receipt(value)

        return self._mailbox._transact(transaction)

    def process_one(self, *, active_users, now):
        """Process one due local delivery atomically."""

        def transaction(records, cipher):
            submissions = self._collect(
                records,
                cipher,
            )

            due = []

            for identity, value in submissions.items():
                for index, delivery in enumerate(
                    value["deliveries"]
                ):
                    if (
                        delivery["status"] in {
                            PENDING,
                            RETRY,
                        }
                        and delivery["next_attempt_at"]
                        <= now
                    ):
                        due.append(
                            (
                                delivery["next_attempt_at"],
                                value["created_at"],
                                identity,
                                index,
                            )
                        )

            if not due:
                return False

            _, _, identity, index = min(due)

            owner, request_id = identity

            current = submissions[identity]
            updated = deepcopy(current)

            delivery = updated["deliveries"][index]
            delivery["attempts"] += 1

            mailboxes = self._mailbox._mailboxes(
                records,
                cipher,
            )

            recipients = {
                address: user_id
                for user_id, address in mailboxes.items()
            }

            recipient = delivery["recipient"]
            destination = recipients.get(recipient)

            error = None

            if (
                owner not in active_users
                or mailboxes.get(owner)
                != current["sender"]
            ):
                error = "sender_unavailable"

            elif (
                destination is None
                or destination not in active_users
            ):
                error = "recipient_unavailable"

            else:
                content = (
                    self._mailbox._retrieve_in_transaction(
                        records,
                        cipher,
                        owner,
                        current["sent_message_id"],
                    )
                )

                try:
                    self._mailbox._store_in_transaction(
                        records,
                        cipher,
                        owner=destination,
                        recipient=recipient,
                        raw=content.raw,
                        folder="inbox",
                        delivery_id=_delivery_id(
                            owner,
                            request_id,
                            recipient,
                        ),
                    )

                except MailboxQuotaError:
                    error = "mailbox_quota"

            if error is None:
                delivery["status"] = DELIVERED
                delivery["next_attempt_at"] = None

            elif (
                error == "mailbox_quota"
                and delivery["attempts"] < MAX_ATTEMPTS
            ):
                delivery["status"] = RETRY

                delivery["next_attempt_at"] = (
                    now
                    + _retry_delay(
                        delivery["attempts"]
                    )
                )

            else:
                delivery["status"] = FAILED
                delivery["next_attempt_at"] = None

            delivery["last_error"] = error

            updated["revision"] += 1

            self._validate(owner, updated)

            self._validate_transition(
                current,
                updated,
            )

            # Local delivery and queue advancement share
            # the same commit. Unexpected storage failures
            # propagate rather than reporting delivery.
            self._mailbox._append(
                records,
                cipher,
                owner,
                QUEUE_TYPE,
                updated,
            )

            return True

        return self._mailbox._transact(transaction)


class NativeMailSubmissionService:
    def __init__(
        self,
        *,
        profile_backend,
        credential_backend,
        password_rules,
        domain,
        quota_bytes=MAX_MAILBOX_BYTES,
        clock=time.time,
    ):
        self._domain = normalize_domain(domain)
        self._clock = clock

        self._accounts = AccountRepository(
            query_service=QueryService(
                profile_backend
            )
        )

        self._sessions = NativeSessionService(
            profile_backend=profile_backend,
            credential_backend=credential_backend,
            password_rules=password_rules,
        )

        self._mailbox = NativeMailboxRepository(
            credential_backend,
            quota_bytes=quota_bytes,
        )

        self._queue = NativeDeliveryQueue(
            self._mailbox
        )

    def _recipients(self, values):
        if (
            type(values) not in (list, tuple)
            or not 1 <= len(values) <= MAX_RECIPIENTS
        ):
            raise MailboxRejectedError(
                "Invalid recipient list"
            )

        addresses = [
            normalize_address(value)
            for value in values
        ]

        if (
            len(set(addresses)) != len(addresses)
            or any(
                address.partition("@")[2]
                != self._domain
                for address in addresses
            )
        ):
            raise MailboxRejectedError(
                "Invalid or nonlocal recipients"
            )

        return addresses

    @staticmethod
    def _validate_content(subject, text, attachments):
        if (
            type(subject) is not str
            or len(subject) > 512
            or any(
                not character.isprintable()
                for character in subject
            )
            or type(text) is not str
            or len(text) > MAX_COMPOSITION_BYTES
            or "\x00" in text
            or type(attachments) not in (tuple, list)
            or len(attachments) > MAX_ATTACHMENTS
        ):
            raise MailboxRejectedError(
                "Invalid message composition"
            )

        try:
            size = len(text.encode("utf-8"))

            subject.encode("utf-8")

        except UnicodeError:
            raise MailboxRejectedError(
                "Invalid message text encoding"
            ) from None

        for attachment in attachments:
            if (
                not isinstance(attachment, Attachment)
                or type(attachment.filename) is not str
                or not 1 <= len(
                    attachment.filename
                ) <= 128
                or attachment.filename in {".", ".."}
                or "/" in attachment.filename
                or "\\" in attachment.filename
                or not attachment.filename.isprintable()
                or type(attachment.content) is not bytes
            ):
                raise MailboxRejectedError(
                    "Invalid attachment"
                )

            size += len(attachment.content)

        if size > MAX_COMPOSITION_BYTES:
            raise MailboxRejectedError(
                "Message composition exceeds size limit"
            )

    def submit(
        self,
        token,
        *,
        request_id,
        recipients,
        subject,
        text,
        attachments=(),
    ):
        principal = self._sessions.validate(token)

        _require_request_id(request_id)

        recipients = self._recipients(recipients)

        self._validate_content(
            subject,
            text,
            attachments,
        )

        sender = self._mailbox.mailbox_address(
            principal.user_id
        )

        if sender.partition("@")[2] != self._domain:
            raise MailboxRejectedError(
                "Sender domain mismatch"
            )

        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "sender": sender,
                    "recipients": recipients,
                    "subject": subject,
                    "text": text,
                    "attachments": [
                        {
                            "filename": attachment.filename,
                            "digest": hashlib.sha256(
                                attachment.content
                            ).hexdigest(),
                        }
                        for attachment in attachments
                    ],
                },
                sort_keys=True,
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("ascii")
        ).hexdigest()

        now = int(self._clock())

        identifier = hashlib.sha256(
            (
                principal.user_id
                + ":"
                + request_id
            ).encode("ascii")
        ).hexdigest()

        message = EmailMessage(
            policy=policy.SMTP
        )

        message["From"] = sender
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject

        message["Date"] = format_datetime(
            datetime.fromtimestamp(
                now,
                timezone.utc,
            )
        )

        message["Message-ID"] = (
            f"<{identifier}@{self._domain}>"
        )

        message.set_content(
            text,
            subtype="plain",
            charset="utf-8",
        )

        for attachment in attachments:
            message.add_attachment(
                attachment.content,
                maintype="application",
                subtype="octet-stream",
                filename=attachment.filename,
            )

        raw = message.as_bytes(
            policy=policy.SMTP
        )

        if len(raw) > MAX_MESSAGE_BYTES:
            raise MailboxRejectedError(
                "Encoded message exceeds size limit"
            )

        return self._queue.enqueue(
            owner=principal.user_id,
            sender=sender,
            request_id=request_id,
            fingerprint=fingerprint,
            recipients=recipients,
            raw=raw,
            now=now,
        )

    def status(self, token, request_id):
        principal = self._sessions.validate(token)

        return self._queue.status(
            principal.user_id,
            request_id,
        )

    def process_due(self, *, limit=50):
        """Trusted internal worker entry point."""

        if (
            type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise ValueError(
                "Invalid delivery processing limit"
            )

        processed = 0

        for _ in range(limit):
            active_users = frozenset(
                account.user_id
                for account in self._accounts.list_accounts()
                if account.status == AccountStatus.ACTIVE
            )

            if not self._queue.process_one(
                active_users=active_users,
                now=int(self._clock()),
            ):
                break

            processed += 1

        return processed
