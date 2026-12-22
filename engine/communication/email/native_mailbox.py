"""Session-authorized native email operations.

Local delivery is a trusted internal transport operation.
No external SMTP or mailbox listener is exposed by this module.
"""

from __future__ import annotations

from engine.accounts.models import AccountStatus
from engine.accounts.native_sessions import NativeSessionService
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService
from engine.communication.email.native_mailbox_repository import (
    DELIVERY_PATTERN,
    MAX_MAILBOX_BYTES,
    MailboxRejectedError,
    NativeMailboxRepository,
    normalize_address,
    normalize_domain,
)
from engine.query import QueryService


class NativeMailboxService:
    def __init__(
        self,
        *,
        profile_backend,
        credential_backend,
        password_rules,
        domain,
        quota_bytes=MAX_MAILBOX_BYTES,
    ):
        self._domain = normalize_domain(domain)

        self._accounts = AccountService(
            repository=AccountRepository(
                query_service=QueryService(profile_backend)
            )
        )

        self._sessions = NativeSessionService(
            profile_backend=profile_backend,
            credential_backend=credential_backend,
            password_rules=password_rules,
        )

        self._repository = NativeMailboxRepository(
            credential_backend,
            quota_bytes=quota_bytes,
        )

    def ensure_mailbox(self, token):
        principal = self._sessions.validate(token)

        address = normalize_address(
            f"{principal.username}@{self._domain}"
        )

        assigned = self._repository.ensure_mailbox(
            principal.user_id,
            address,
        )

        if assigned.partition("@")[2] != self._domain:
            raise MailboxRejectedError(
                "Mailbox domain does not match configuration"
            )

        return assigned

    def deliver_local(
        self,
        recipient,
        raw,
        *,
        delivery_id,
    ):
        """Trusted local delivery. Not a public client endpoint."""

        recipient = normalize_address(recipient)

        if recipient.partition("@")[2] != self._domain:
            raise MailboxRejectedError(
                "Destination is not local"
            )

        if (
            type(delivery_id) is not str
            or DELIVERY_PATTERN.fullmatch(
                delivery_id
            ) is None
        ):
            raise MailboxRejectedError(
                "Invalid delivery identifier"
            )

        owner = self._repository.resolve_recipient(
            recipient
        )

        self._accounts.rebuild_indexes()

        account = self._accounts.get_account(owner)

        if (
            account is None
            or account.status != AccountStatus.ACTIVE
        ):
            raise MailboxRejectedError(
                "Recipient unavailable"
            )

        return self._repository.store(
            owner=owner,
            recipient=recipient,
            raw=raw,
            delivery_id=delivery_id,
            folder="inbox",
        )

    def import_message(
        self,
        token,
        raw,
        *,
        folder="drafts",
    ):
        principal = self._sessions.validate(token)

        address = self._repository.mailbox_address(
            principal.user_id
        )

        return self._repository.store(
            owner=principal.user_id,
            recipient=address,
            raw=raw,
            folder=folder,
        )

    def list_messages(
        self,
        token,
        folder="inbox",
        *,
        offset=0,
        limit=50,
    ):
        principal = self._sessions.validate(token)

        return self._repository.list_messages(
            principal.user_id,
            folder,
            offset=offset,
            limit=limit,
        )

    def retrieve(self, token, message_id):
        principal = self._sessions.validate(token)

        return self._repository.retrieve(
            principal.user_id,
            message_id,
        )

    def get_spf_evidence(self, token, message_id):
        """Return authentication evidence for an owned message."""

        principal = self._sessions.validate(token)

        return self._repository.get_spf_evidence(
            principal.user_id,
            message_id,
        )

    def update(
        self,
        token,
        message_id,
        *,
        expected_revision,
        folder=None,
        read=None,
        starred=None,
    ):
        principal = self._sessions.validate(token)

        return self._repository.update(
            principal.user_id,
            message_id,
            expected_revision=expected_revision,
            folder=folder,
            read=read,
            starred=starred,
        )


    def get_dkim_evidence(self, token, message_id):

        principal = self._sessions.validate(token)

        return self._repository.get_dkim_evidence(
            principal.user_id,
            message_id,
        )
