"""Encrypted native email persistence within the Data Engine."""

from __future__ import annotations


from engine.communication.email.native_dkim_evidence import (
    DKIM_EVIDENCE_TYPE,
    DKIMEvidenceError,
    validate_evidence,
)

import base64
import binascii
import hashlib
import ipaddress
import re

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.parser import BytesHeaderParser
from uuid import uuid4

from engine.models import DataRecord
from engine.storage.restricted_integrity import (
    IntegrityProtectedRestrictedBackend,
)
from engine.storage.versioned_keys import (
    VersionedRestrictedKeyManager,
)


CATEGORY = "communication"
MAILBOX_TYPE = "native_email_mailbox"
MESSAGE_TYPE = "native_email_message"
CHUNK_TYPE = "native_email_chunk"
SPF_EVIDENCE_TYPE = "native_email_spf_evidence"

FOLDERS = frozenset({
    "inbox",
    "sent",
    "drafts",
    "spam",
    "trash",
    "archive",
})

MAX_MESSAGE_BYTES = 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_MAILBOX_BYTES = 16 * 1024 * 1024
MAX_MAILBOX_MESSAGES = 500
CHUNK_BYTES = 24 * 1024

USER_PATTERN = re.compile(r"user_[0-9a-f]{32}", re.ASCII)
MESSAGE_PATTERN = re.compile(r"mail_[0-9a-f]{32}", re.ASCII)
DELIVERY_PATTERN = re.compile(r"delivery_[0-9a-f]{32}", re.ASCII)
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}", re.ASCII)


class MailboxRejectedError(RuntimeError):
    """Invalid or unavailable mailbox operation."""


class MailboxQuotaError(MailboxRejectedError):
    """Mailbox storage capacity exceeded."""


class MailboxConflictError(MailboxRejectedError):
    """Conflicting delivery or message revision."""


@dataclass(frozen=True)
class MailboxMessage:
    message_id: str
    recipient: str
    sender: str
    subject: str
    folder: str
    read: bool
    starred: bool
    size: int
    received_at: str
    revision: int


@dataclass(frozen=True)
class MessageContent:
    summary: MailboxMessage
    raw: bytes = field(repr=False)


def normalize_domain(value):
    if type(value) is not str:
        raise MailboxRejectedError("Invalid email domain")

    domain = value.strip().lower()

    if (
        len(domain) > 253
        or "." not in domain
        or any(
            re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                label,
                re.ASCII,
            ) is None
            for label in domain.split(".")
        )
    ):
        raise MailboxRejectedError("Invalid email domain")

    return domain


def normalize_address(value):
    if type(value) is not str or len(value) > 254:
        raise MailboxRejectedError("Invalid email address")

    local, separator, domain = (
        value.strip().lower().partition("@")
    )

    if (
        separator != "@"
        or re.fullmatch(
            r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?",
            local,
            re.ASCII,
        ) is None
        or ".." in local
    ):
        raise MailboxRejectedError("Invalid email address")

    return f"{local}@{normalize_domain(domain)}"


def _require_owner(owner):
    if (
        type(owner) is not str
        or USER_PATTERN.fullmatch(owner) is None
    ):
        raise MailboxRejectedError("Invalid mailbox owner")


def _require_message_id(message_id):
    if (
        type(message_id) is not str
        or MESSAGE_PATTERN.fullmatch(message_id) is None
    ):
        raise MailboxRejectedError("Invalid message identifier")


def _require_folder(folder):
    if type(folder) is not str or folder not in FOLDERS:
        raise MailboxRejectedError("Invalid mailbox folder")


def _display_header(value):
    return "".join(
        character if character.isprintable() else " "
        for character in str(value)
    )[:512]


def _parse_message(raw):
    if (
        type(raw) is not bytes
        or not raw
        or len(raw) > MAX_MESSAGE_BYTES
    ):
        raise MailboxRejectedError(
            "Invalid message or message size exceeded"
        )

    boundary = raw.find(b"\r\n\r\n")

    if boundary < 0:
        boundary = raw.find(b"\n\n")

    if not 0 < boundary <= MAX_HEADER_BYTES:
        raise MailboxRejectedError(
            "Invalid message header boundary"
        )

    try:
        message = BytesHeaderParser(
            policy=policy.default
        ).parsebytes(
            raw[:boundary] + b"\r\n\r\n"
        )

        if message.defects:
            raise ValueError("Malformed email headers")

        return {
            "sender": _display_header(
                message.get("From", "")
            ),
            "subject": _display_header(
                message.get("Subject", "")
            ),
        }

    except (ValueError, TypeError, UnicodeError):
        raise MailboxRejectedError(
            "Invalid message headers"
        ) from None


class NativeMailboxRepository:
    def __init__(
        self,
        backend,
        *,
        quota_bytes=MAX_MAILBOX_BYTES,
    ):
        if not isinstance(
            backend,
            IntegrityProtectedRestrictedBackend,
        ):
            raise TypeError(
                "Integrity-protected Data Engine required"
            )

        if (
            type(quota_bytes) is not int
            or not 1 <= quota_bytes <= MAX_MAILBOX_BYTES
        ):
            raise ValueError("Invalid mailbox quota")

        self._backend = backend
        self._quota_bytes = quota_bytes

        self._keys = VersionedRestrictedKeyManager(
            backend.account
        )

    def _transact(self, operation):
        def transaction(records):
            # Resolve current keys while holding the
            # existing protected storage transaction lock.
            cipher = self._keys.encryption()

            return operation(records, cipher)

        return self._backend.transact_records(transaction)

    @staticmethod
    def _context(source, data_type):
        return {
            "source": source,
            "category": CATEGORY,
            "data_type": data_type,
            "unit": "record",
        }

    def _append(
        self,
        records,
        cipher,
        source,
        data_type,
        value,
    ):
        identifier = max(
            (
                record["id"]
                for record in records
                if type(record.get("id")) is int
            ),
            default=0,
        ) + 1

        context = self._context(source, data_type)

        encrypted = cipher.encrypt(
            {
                "version": 1,
                "record_id": identifier,
                "source": source,
                "body": value,
            },
            context=context,
        )

        records.append(
            DataRecord.create(
                id=identifier,
                value=encrypted,
                **context,
            ).to_dict()
        )

    def _read_records(
        self,
        records,
        cipher,
        data_type,
        source=None,
    ):
        for record in records:
            if (
                record.get("category") != CATEGORY
                or record.get("data_type") != data_type
                or (
                    source is not None
                    and record.get("source") != source
                )
            ):
                continue

            if record.get("unit") != "record":
                raise MailboxRejectedError(
                    "Invalid mailbox record context"
                )

            value = cipher.decrypt(
                record["value"],
                context=self._context(
                    record["source"],
                    data_type,
                ),
            )

            if (
                type(value) is not dict
                or set(value) != {
                    "version",
                    "record_id",
                    "source",
                    "body",
                }
                or type(value["version"]) is not int
                or value["version"] != 1
                or value["record_id"] != record["id"]
                or value["source"] != record["source"]
                or type(value["body"]) is not dict
            ):
                raise MailboxRejectedError(
                    "Invalid encrypted mailbox record"
                )

            yield record["source"], value["body"]

    def _mailboxes(self, records, cipher):
        result = {}

        for owner, value in self._read_records(
            records,
            cipher,
            MAILBOX_TYPE,
        ):
            _require_owner(owner)

            if (
                set(value) != {"address"}
                or normalize_address(value["address"])
                != value["address"]
                or owner in result
                or value["address"] in result.values()
            ):
                raise MailboxRejectedError(
                    "Conflicting mailbox identity"
                )

            result[owner] = value["address"]

        return result

    def ensure_mailbox(self, owner, address):
        _require_owner(owner)
        address = normalize_address(address)

        def transaction(records, cipher):
            mailboxes = self._mailboxes(
                records,
                cipher,
            )

            if owner in mailboxes:
                return mailboxes[owner]

            if address in mailboxes.values():
                raise MailboxConflictError(
                    "Mailbox address unavailable"
                )

            self._append(
                records,
                cipher,
                owner,
                MAILBOX_TYPE,
                {"address": address},
            )

            return address

        return self._transact(transaction)

    def mailbox_address(self, owner):
        _require_owner(owner)

        def transaction(records, cipher):
            address = self._mailboxes(
                records,
                cipher,
            ).get(owner)

            if address is None:
                raise MailboxRejectedError(
                    "Mailbox unavailable"
                )

            return address

        return self._transact(transaction)

    def resolve_recipient(self, address):
        address = normalize_address(address)

        def transaction(records, cipher):
            for owner, assigned in self._mailboxes(
                records,
                cipher,
            ).items():
                if assigned == address:
                    return owner

            raise MailboxRejectedError(
                "Recipient unavailable"
            )

        return self._transact(transaction)

    @staticmethod
    def _validate_message(value):
        fields = {
            "message_id",
            "delivery_id",
            "recipient",
            "sender",
            "subject",
            "folder",
            "read",
            "starred",
            "size",
            "digest",
            "chunks",
            "received_at",
            "revision",
        }

        if set(value) != fields:
            raise MailboxRejectedError(
                "Invalid message record schema"
            )

        _require_message_id(value["message_id"])
        _require_folder(value["folder"])

        delivery = value["delivery_id"]

        if delivery is not None and (
            type(delivery) is not str
            or DELIVERY_PATTERN.fullmatch(delivery) is None
        ):
            raise MailboxRejectedError("Invalid delivery record")

        if (
            normalize_address(value["recipient"])
            != value["recipient"]
            or type(value["sender"]) is not str
            or len(value["sender"]) > 512
            or type(value["subject"]) is not str
            or len(value["subject"]) > 512
            or type(value["read"]) is not bool
            or type(value["starred"]) is not bool
            or type(value["size"]) is not int
            or not 1 <= value["size"] <= MAX_MESSAGE_BYTES
            or type(value["digest"]) is not str
            or DIGEST_PATTERN.fullmatch(
                value["digest"]
            ) is None
            or type(value["chunks"]) is not int
            or value["chunks"] != (
                value["size"] + CHUNK_BYTES - 1
            ) // CHUNK_BYTES
            or type(value["revision"]) is not int
            or value["revision"] < 1
            or type(value["received_at"]) is not str
            or not value["received_at"]
        ):
            raise MailboxRejectedError(
                "Invalid message record"
            )

    def _messages(self, records, cipher, owner):
        result = {}

        mutable = {
            "folder",
            "read",
            "starred",
            "revision",
        }

        for _, value in self._read_records(
            records,
            cipher,
            MESSAGE_TYPE,
            owner,
        ):
            self._validate_message(value)

            identifier = value["message_id"]
            previous = result.get(identifier)

            if previous is None:
                if value["revision"] != 1:
                    raise MailboxRejectedError(
                        "Invalid initial message revision"
                    )
            else:
                if (
                    value["revision"]
                    != previous["revision"] + 1
                    or any(
                        value[key] != previous[key]
                        for key in value
                        if key not in mutable
                    )
                ):
                    raise MailboxRejectedError(
                        "Conflicting message history"
                    )

            result[identifier] = value

        return result

    @staticmethod
    def _summary(value):
        return MailboxMessage(
            message_id=value["message_id"],
            recipient=value["recipient"],
            sender=value["sender"],
            subject=value["subject"],
            folder=value["folder"],
            read=value["read"],
            starred=value["starred"],
            size=value["size"],
            received_at=value["received_at"],
            revision=value["revision"],
        )

    def store(
        self,
        *,
        owner,
        recipient,
        raw,
        folder="inbox",
        delivery_id=None,
    ):
        return self._transact(
            lambda records, cipher: self._store_in_transaction(
                records,
                cipher,
                owner=owner,
                recipient=recipient,
                raw=raw,
                folder=folder,
                delivery_id=delivery_id,
            )
        )

    def _store_in_transaction(
        self,
        records,
        cipher,
        *,
        owner,
        recipient,
        raw,
        folder="inbox",
        delivery_id=None,
    ):
        _require_owner(owner)
        _require_folder(folder)

        recipient = normalize_address(recipient)
        headers = _parse_message(raw)

        if delivery_id is not None and (
            type(delivery_id) is not str
            or DELIVERY_PATTERN.fullmatch(
                delivery_id
            ) is None
        ):
            raise MailboxRejectedError(
                "Invalid delivery identifier"
            )

        digest = hashlib.sha256(raw).hexdigest()

        if self._mailboxes(
            records,
            cipher,
        ).get(owner) != recipient:
            raise MailboxRejectedError(
                "Mailbox ownership mismatch"
            )

        messages = self._messages(
            records,
            cipher,
            owner,
        )

        if delivery_id is not None:
            matches = [
                value
                for value in messages.values()
                if value["delivery_id"] == delivery_id
            ]

            if matches:
                if (
                    len(matches) != 1
                    or matches[0]["digest"] != digest
                    or matches[0]["recipient"] != recipient
                ):
                    raise MailboxConflictError(
                        "Conflicting delivery identifier"
                    )

                return self._summary(matches[0])

        used = sum(
            value["size"]
            for value in messages.values()
        )

        if (
            used + len(raw) > self._quota_bytes
            or len(messages) >= MAX_MAILBOX_MESSAGES
        ):
            raise MailboxQuotaError(
                "Mailbox quota exceeded"
            )

        message_id = "mail_" + uuid4().hex

        if any(
            record.get("source") == message_id
            for record in records
        ):
            raise MailboxConflictError(
                "Message identifier conflict"
            )

        chunks = [
            raw[index:index + CHUNK_BYTES]
            for index in range(
                0,
                len(raw),
                CHUNK_BYTES,
            )
        ]

        metadata = {
            "message_id": message_id,
            "delivery_id": delivery_id,
            "recipient": recipient,
            **headers,
            "folder": folder,
            "read": False,
            "starred": False,
            "size": len(raw),
            "digest": digest,
            "chunks": len(chunks),
            "received_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "revision": 1,
        }

        self._append(
            records,
            cipher,
            owner,
            MESSAGE_TYPE,
            metadata,
        )

        for index, chunk in enumerate(chunks):
            self._append(
                records,
                cipher,
                message_id,
                CHUNK_TYPE,
                {
                    "owner": owner,
                    "index": index,
                    "content": base64.b64encode(
                        chunk
                    ).decode("ascii"),
                },
            )

        return self._summary(metadata)

    @staticmethod
    def _validate_spf_evidence(value):
        fields = {
            "status",
            "identity",
            "domain",
            "client_ip",
            "envelope_from",
            "helo",
            "dns_queries",
            "evaluated_at",
        }

        if type(value) is not dict or set(value) != fields:
            raise MailboxRejectedError("Invalid SPF evidence")

        if (
            type(value["status"]) is not str
            or value["status"] not in {
                "pass", "fail", "softfail", "neutral",
                "none", "temperror", "permerror",
            }
            or type(value["dns_queries"]) is not int
            or not 0 <= value["dns_queries"] <= 128
            or type(value["evaluated_at"]) is not int
            or value["evaluated_at"] < 0
        ):
            raise MailboxRejectedError("Invalid SPF result")

        for key, minimum, maximum in (
            ("client_ip", 1, 45),
            ("envelope_from", 0, 254),
            ("helo", 1, 255),
        ):
            item = value[key]

            if (
                type(item) is not str
                or not minimum <= len(item) <= maximum
                or not item.isascii()
                or (item and not item.isprintable())
            ):
                raise MailboxRejectedError(
                    "Invalid SPF transaction identity"
                )

        try:
            if "%" in value["client_ip"]:
                raise ValueError

            ipaddress.ip_address(value["client_ip"])

        except ValueError:
            raise MailboxRejectedError(
                "Invalid SPF peer address"
            ) from None

        expected = (
            "mailfrom"
            if value["envelope_from"]
            else "helo"
        )

        if value["identity"] != expected:
            raise MailboxRejectedError("Invalid SPF identity")

        domain = value["domain"]

        if domain is not None:
            identity_domain = (
                value["envelope_from"].rpartition("@")[2]
                if expected == "mailfrom"
                else value["helo"]
            )

            if (
                normalize_domain(domain) != domain
                or normalize_domain(
                    identity_domain.removesuffix(".")
                ) != domain
            ):
                raise MailboxRejectedError(
                    "Invalid SPF domain binding"
                )

        elif value["status"] == "pass":
            raise MailboxRejectedError(
                "SPF pass requires an authenticated domain"
            )

    def _store_inbound_in_transaction(
        self,
        records,
        cipher,
        *,
        owner,
        recipient,
        raw,
        delivery_id,
        spf_evidence,
    ):
        """Store incoming mail and SPF evidence atomically."""

        self._validate_spf_evidence(spf_evidence)

        message = self._store_in_transaction(
            records,
            cipher,
            owner=owner,
            recipient=recipient,
            raw=raw,
            folder="inbox",
            delivery_id=delivery_id,
        )

        existing = list(self._read_records(
            records,
            cipher,
            SPF_EVIDENCE_TYPE,
            message.message_id,
        ))

        if existing:
            raise MailboxConflictError(
                "Conflicting SPF evidence"
            )

        self._append(
            records,
            cipher,
            message.message_id,
            SPF_EVIDENCE_TYPE,
            {
                "owner": owner,
                "spf": dict(spf_evidence),
            },
        )

        return message

    def get_spf_evidence(self, owner, message_id):
        _require_owner(owner)
        _require_message_id(message_id)

        def transaction(records, cipher):
            if message_id not in self._messages(
                records, cipher, owner
            ):
                raise MailboxRejectedError(
                    "Message unavailable"
                )

            results = list(self._read_records(
                records,
                cipher,
                SPF_EVIDENCE_TYPE,
                message_id,
            ))

            if not results:
                # Legacy and local messages have no SMTP SPF evidence.
                return None

            if len(results) != 1:
                raise MailboxRejectedError(
                    "Conflicting SPF evidence"
                )

            _, value = results[0]

            if (
                set(value) != {"owner", "spf"}
                or value["owner"] != owner
            ):
                raise MailboxRejectedError(
                    "Invalid SPF evidence ownership"
                )

            self._validate_spf_evidence(value["spf"])

            return dict(value["spf"])

        return self._transact(transaction)

    def list_messages(
        self,
        owner,
        folder,
        *,
        offset=0,
        limit=50,
    ):
        _require_owner(owner)
        _require_folder(folder)

        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise MailboxRejectedError(
                "Invalid mailbox pagination"
            )

        def transaction(records, cipher):
            if owner not in self._mailboxes(
                records,
                cipher,
            ):
                raise MailboxRejectedError(
                    "Mailbox unavailable"
                )

            values = [
                value
                for value in self._messages(
                    records,
                    cipher,
                    owner,
                ).values()
                if value["folder"] == folder
            ]

            values.sort(
                key=lambda value: (
                    value["received_at"],
                    value["message_id"],
                ),
                reverse=True,
            )

            return [
                self._summary(value)
                for value in values[offset:offset + limit]
            ]

        return self._transact(transaction)

    def retrieve(self, owner, message_id):
        return self._transact(
            lambda records, cipher: self._retrieve_in_transaction(
                records,
                cipher,
                owner,
                message_id,
            )
        )

    def _retrieve_in_transaction(
        self,
        records,
        cipher,
        owner,
        message_id,
    ):
        _require_owner(owner)
        _require_message_id(message_id)

        metadata = self._messages(
            records,
            cipher,
            owner,
        ).get(message_id)

        if metadata is None:
            raise MailboxRejectedError(
                "Message unavailable"
            )

        chunks = {}

        for _, value in self._read_records(
            records,
            cipher,
            CHUNK_TYPE,
            message_id,
        ):
            if (
                set(value) != {
                    "owner",
                    "index",
                    "content",
                }
                or value["owner"] != owner
                or type(value["index"]) is not int
                or not 0 <= value["index"] < metadata["chunks"]
                or value["index"] in chunks
                or type(value["content"]) is not str
            ):
                raise MailboxRejectedError(
                    "Invalid message chunk"
                )

            try:
                chunk = base64.b64decode(
                    value["content"],
                    validate=True,
                )
            except (
                ValueError,
                binascii.Error,
            ):
                raise MailboxRejectedError(
                    "Invalid message encoding"
                ) from None

            if not 0 < len(chunk) <= CHUNK_BYTES:
                raise MailboxRejectedError(
                    "Invalid message chunk size"
                )

            chunks[value["index"]] = chunk

        if len(chunks) != metadata["chunks"]:
            raise MailboxRejectedError(
                "Incomplete message content"
            )

        raw = b"".join(
            chunks[index]
            for index in range(metadata["chunks"])
        )

        if (
            len(raw) != metadata["size"]
            or hashlib.sha256(raw).hexdigest()
            != metadata["digest"]
        ):
            raise MailboxRejectedError(
                "Message integrity verification failed"
            )

        return MessageContent(
            summary=self._summary(metadata),
            raw=raw,
        )

    def update(
        self,
        owner,
        message_id,
        *,
        expected_revision,
        folder=None,
        read=None,
        starred=None,
    ):
        _require_owner(owner)
        _require_message_id(message_id)

        if (
            type(expected_revision) is not int
            or expected_revision < 1
        ):
            raise MailboxRejectedError(
                "Invalid message revision"
            )

        if folder is not None:
            _require_folder(folder)

        if read is not None and type(read) is not bool:
            raise MailboxRejectedError("Invalid read state")

        if starred is not None and type(starred) is not bool:
            raise MailboxRejectedError("Invalid starred state")

        def transaction(records, cipher):
            current = self._messages(
                records,
                cipher,
                owner,
            ).get(message_id)

            if current is None:
                raise MailboxRejectedError(
                    "Message unavailable"
                )

            if current["revision"] != expected_revision:
                raise MailboxConflictError(
                    "Message revision changed"
                )

            updated = dict(current)

            for key, value in {
                "folder": folder,
                "read": read,
                "starred": starred,
            }.items():
                if value is not None:
                    updated[key] = value

            if updated == current:
                return self._summary(current)

            updated["revision"] += 1

            self._append(
                records,
                cipher,
                owner,
                MESSAGE_TYPE,
                updated,
            )

            return self._summary(updated)

        return self._transact(transaction)


    def _read_dkim_evidence(
        self,
        records,
        cipher,
        owner,
        message_id,
        metadata,
    ):

        matches = list(
            self._read_records(
                records,
                cipher,
                DKIM_EVIDENCE_TYPE,
                message_id,
            )
        )

        if not matches:
            return None

        if len(matches) != 1:

            raise MailboxRejectedError(
                "Conflicting DKIM evidence records"
            )

        _, value = matches[0]

        if (
            type(value) is not dict
            or set(value) != {
                "owner",
                "message_id",
                "digest",
                "evidence",
            }
            or value["owner"] != owner
            or value["message_id"] != message_id
            or value["digest"] != metadata["digest"]
        ):

            raise MailboxRejectedError(
                "Invalid DKIM evidence context"
            )

        try:

            validate_evidence(value["evidence"])

        except DKIMEvidenceError:

            raise MailboxRejectedError(
                "Invalid stored DKIM evidence"
            ) from None

        return value["evidence"]

    def _store_dkim_evidence_in_transaction(
        self,
        records,
        cipher,
        *,
        owner,
        message_id,
        digest,
        evidence,
    ):

        _require_owner(owner)
        _require_message_id(message_id)

        metadata = self._messages(
            records,
            cipher,
            owner,
        ).get(message_id)

        if (
            metadata is None
            or metadata["digest"] != digest
        ):

            raise MailboxRejectedError(
                "DKIM evidence message mismatch"
            )

        try:

            validate_evidence(evidence)

        except DKIMEvidenceError:

            raise MailboxRejectedError(
                "Invalid DKIM evidence"
            ) from None

        existing = self._read_dkim_evidence(
            records,
            cipher,
            owner,
            message_id,
            metadata,
        )

        if existing is not None:

            if existing != evidence:

                raise MailboxConflictError(
                    "Conflicting DKIM evidence"
                )

            return

        self._append(
            records,
            cipher,
            message_id,
            DKIM_EVIDENCE_TYPE,
            {
                "owner": owner,
                "message_id": message_id,
                "digest": digest,
                "evidence": evidence,
            },
        )

    def get_dkim_evidence(self, owner, message_id):

        _require_owner(owner)
        _require_message_id(message_id)

        def transaction(records, cipher):

            metadata = self._messages(
                records,
                cipher,
                owner,
            ).get(message_id)

            if metadata is None:

                raise MailboxRejectedError(
                    "Message unavailable"
                )

            return self._read_dkim_evidence(
                records,
                cipher,
                owner,
                message_id,
                metadata,
            )

        return self._transact(transaction)
