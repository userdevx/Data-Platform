"""DataWorc native SMTP transport.

The protocol library handles SMTP framing and negotiation.
DataWorc owns identity, authorization, persistence and delivery.

This listener is restricted to loopback evaluation.
"""

from __future__ import annotations


from engine.communication.email.native_dkim import (
    NativeDKIMVerifier,
)

from engine.communication.email.native_dkim_evidence import (
    make_evidence,
)

import asyncio
import hashlib
import logging
import ssl
import time

from dataclasses import dataclass, field
from email import policy
from email.parser import BytesHeaderParser
from uuid import uuid4

from aiosmtpd.smtp import (
    SMTP,
    AuthResult,
    LoginPassword,
)

from engine.accounts.models import AccountStatus
from engine.accounts.native_sessions import NativeSessionService
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService

from engine.communication.email.native_mailbox_repository import (
    MAX_MESSAGE_BYTES,
    MailboxQuotaError,
    MailboxRejectedError,
    NativeMailboxRepository,
    normalize_address,
    normalize_domain,
)

from engine.communication.email.native_submission import (
    MAX_RECIPIENTS,
    NativeDeliveryQueue,
    NativeMailSubmissionService,
)

from engine.communication.email.native_spf import (
    NativeSPFEvaluator,
)

from engine.query import QueryService


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SMTPIdentity:
    token: str = field(repr=False)


class NativeSMTPTransport:

    def __init__(
        self,
        *,
        profile_backend,
        credential_backend,
        password_rules,
        domain,
        submission,
        dkim_verifier=None,
        spf_evaluator=None,
    ):
        if type(submission) is not bool:
            raise ValueError("Invalid SMTP service mode")

        self.domain = normalize_domain(domain)
        self.submission = submission


        if (
            dkim_verifier is not None
            and not isinstance(
                dkim_verifier,
                NativeDKIMVerifier,
            )
        ):
            raise TypeError(
                "Native DKIM verifier required"
            )

        self._dkim = (
            None
            if self.submission
            else (
                dkim_verifier
                if dkim_verifier is not None
                else NativeDKIMVerifier()
            )
        )

        if spf_evaluator is not None and (
            submission
            or not isinstance(
                spf_evaluator, NativeSPFEvaluator
            )
        ):
            raise ValueError("Invalid SPF evaluator")

        self._spf = (
            None
            if submission
            else (
                spf_evaluator
                if spf_evaluator is not None
                else NativeSPFEvaluator(
                    receiver=f"mail.{self.domain}"
                )
            )
        )

        self.accounts = AccountService(
            repository=AccountRepository(
                query_service=QueryService(
                    profile_backend
                )
            )
        )

        self.sessions = NativeSessionService(
            profile_backend=profile_backend,
            credential_backend=credential_backend,
            password_rules=password_rules,
            ttl_seconds=300,
        )

        self.mailbox = NativeMailboxRepository(
            credential_backend
        )

        self.queue = NativeDeliveryQueue(
            self.mailbox
        )

        self.delivery = NativeMailSubmissionService(
            profile_backend=profile_backend,
            credential_backend=credential_backend,
            password_rules=password_rules,
            domain=self.domain,
        )

    def _local_address(self, address):
        address = normalize_address(address)

        if address.partition("@")[2] != self.domain:
            raise MailboxRejectedError(
                "Nonlocal destination"
            )

        return address

    def _account(self, owner):
        self.accounts.rebuild_indexes()

        account = self.accounts.get_account(
            owner
        )

        if (
            account is None
            or account.status != AccountStatus.ACTIVE
        ):
            raise MailboxRejectedError(
                "Account unavailable"
            )

        return account

    def _recipient(self, address):
        address = self._local_address(address)

        owner = self.mailbox.resolve_recipient(
            address
        )

        self._account(owner)

        return address, owner

    def _authenticate(
        self,
        server,
        session,
        envelope,
        mechanism,
        auth_data,
    ):
        if (
            not self.submission
            or not isinstance(
                auth_data, LoginPassword
            )
        ):
            return AuthResult(
                success=False,
                handled=False,
            )

        try:
            login = auth_data.login.decode("utf-8")
            password = auth_data.password.decode("utf-8")

            if (
                "@" in login
                and login.partition("@")[2].lower()
                == self.domain
            ):
                _, owner = self._recipient(login)

                login = self._account(owner).username

            grant = self.sessions.issue(
                login,
                password,
            )

            try:
                principal = self.sessions.validate(
                    grant.token
                )

                address = self.mailbox.mailbox_address(
                    principal.user_id
                )

                self._local_address(address)

            except Exception:
                self.sessions.revoke(grant.token)
                raise

            return AuthResult(
                success=True,
                auth_data=SMTPIdentity(grant.token),
            )

        except Exception:
            return AuthResult(
                success=False,
                handled=False,
            )

    def _principal(self, session):
        identity = session.auth_data

        if not isinstance(identity, SMTPIdentity):
            raise MailboxRejectedError(
                "Authentication required"
            )

        return self.sessions.validate(
            identity.token
        )

    def _authorized_sender(self, session, address):
        principal = self._principal(session)

        sender = self._local_address(address)

        assigned = self.mailbox.mailbox_address(
            principal.user_id
        )

        if sender != assigned:
            raise MailboxRejectedError(
                "Unauthorized sender"
            )

        return principal.user_id, sender

    async def handle_MAIL(
        self,
        server,
        session,
        envelope,
        address,
        mail_options,
    ):
        if self.submission:
            try:
                _, address = await asyncio.to_thread(
                    self._authorized_sender,
                    session,
                    address,
                )
            except Exception:
                return "553 5.7.1 Sender rejected"

        envelope.mail_from = address

        envelope.mail_options.extend(
            mail_options
        )

        return "250 2.1.0 Sender accepted"

    async def handle_RCPT(
        self,
        server,
        session,
        envelope,
        address,
        rcpt_options,
    ):
        try:
            address, _ = await asyncio.to_thread(
                self._recipient,
                address,
            )

            if address in envelope.rcpt_tos:
                return "250 2.1.5 Recipient accepted"

            if len(envelope.rcpt_tos) >= MAX_RECIPIENTS:
                return "452 4.5.3 Recipient limit exceeded"

            envelope.rcpt_tos.append(address)

            envelope.rcpt_options.extend(
                rcpt_options
            )

            return "250 2.1.5 Recipient accepted"

        except MailboxRejectedError:
            return "550 5.1.1 Recipient unavailable"

        except Exception as error:
            LOGGER.error(
                "SMTP recipient check failed: %s",
                type(error).__name__,
            )

            return "451 4.3.0 Temporary failure"

    @staticmethod
    def _validate_from(raw, sender):
        message = BytesHeaderParser(
            policy=policy.default
        ).parsebytes(raw)

        headers = message.get_all("From", [])

        if (
            message.defects
            or len(headers) != 1
            or headers[0].defects
            or len(headers[0].addresses) != 1
        ):
            raise MailboxRejectedError(
                "Invalid From header"
            )

        address = normalize_address(
            headers[0].addresses[0].addr_spec
        )

        if address != sender:
            raise MailboxRejectedError(
                "Unauthorized From header"
            )

        if any(
            name.lower() in {"sender", "bcc"}
            or name.lower().startswith("resent-")
            for name in message.keys()
        ):
            raise MailboxRejectedError(
                "Unsupported submission headers"
            )

    def _submit(self, session, envelope):
        owner, sender = self._authorized_sender(
            session,
            envelope.mail_from,
        )

        raw = envelope.original_content

        self._validate_from(raw, sender)

        recipients = [
            self._recipient(address)[0]
            for address in envelope.rcpt_tos
        ]

        return self.queue.enqueue(
            owner=owner,
            sender=sender,
            request_id="submission_" + uuid4().hex,
            fingerprint=hashlib.sha256(raw).hexdigest(),
            recipients=recipients,
            raw=raw,
            now=int(time.time()),
        )

    def _receive(self, session, envelope):
        raw = envelope.original_content

        recipients = [
            self._recipient(address)
            for address in envelope.rcpt_tos
        ]

        # Use transport-established identities, never message headers.
        peer = session.peer

        if (
            self._spf is None
            or not isinstance(peer, tuple)
            or not peer
            or type(peer[0]) is not str
        ):
            raise MailboxRejectedError(
                "SMTP connection identity unavailable"
            )

        # aiosmtpd represents SMTP MAIL FROM:<> as "<>".
        # Normalize only the exact null reverse-path marker.
        # Keep the underlying SMTP envelope unchanged.
        mail_from = (
            ""
            if envelope.mail_from == "<>"
            else envelope.mail_from
        )

        result = self._spf.evaluate(
            client_ip=peer[0],
            mail_from=mail_from,
            helo=session.host_name,
        )

        evidence = {
            "status": result.status,
            "identity": result.identity,
            "domain": result.domain,
            "client_ip": peer[0],
            "envelope_from": mail_from,
            "helo": session.host_name,
            "dns_queries": result.dns_queries,
            "evaluated_at": int(time.time()),
        }

        # DNS completes before the encrypted storage transaction.
        # SPF results are evidence only at this integration stage.

        if self._dkim is None:

            raise RuntimeError(
                "Inbound DKIM verifier unavailable"
            )

        # Perform DNS and cryptographic work before
        # acquiring the protected Data Engine lock.
        dkim_evidence = make_evidence(
            self._dkim.evaluate(raw),
            evaluated_at=int(time.time()),
        )

        digest = hashlib.sha256(raw).hexdigest()

        def transaction(records, cipher):
            results = []

            for address, owner in recipients:
                message = (
                    self.mailbox._store_inbound_in_transaction(
                        records,
                        cipher,
                        owner=owner,
                        recipient=address,
                        raw=raw,
                        spf_evidence=evidence,
                        delivery_id=(
                            "delivery_" + uuid4().hex
                        ),
                    )
                )

                self.mailbox._store_dkim_evidence_in_transaction(
                    records,
                    cipher,
                    owner=owner,
                    message_id=message.message_id,
                    digest=digest,
                    evidence=dkim_evidence,
                )

                results.append(message)

            return results

        return self.mailbox._transact(
            transaction
        )

    async def handle_DATA(
        self,
        server,
        session,
        envelope,
    ):
        raw = envelope.original_content

        if (
            type(raw) is not bytes
            or not raw
            or len(raw) > MAX_MESSAGE_BYTES
            or not envelope.rcpt_tos
        ):
            return "552 5.3.4 Message rejected"

        try:
            if self.submission:
                await asyncio.to_thread(
                    self._submit,
                    session,
                    envelope,
                )
            else:
                await asyncio.to_thread(
                    self._receive,
                    session,
                    envelope,
                )

            return "250 2.0.0 Message accepted"

        except MailboxQuotaError:
            return "452 4.2.2 Mailbox quota exceeded"

        except MailboxRejectedError:
            return "554 5.7.1 Message rejected"

        except Exception as error:
            LOGGER.error(
                "SMTP persistence failed: %s",
                type(error).__name__,
            )

            return "451 4.3.0 Temporary failure"

    async def handle_QUIT(
        self,
        server,
        session,
        envelope,
    ):
        identity = session.auth_data

        if isinstance(identity, SMTPIdentity):
            try:
                await asyncio.to_thread(
                    self.sessions.revoke,
                    identity.token,
                )
            except Exception as error:
                LOGGER.error(
                    "SMTP session revocation failed: %s",
                    type(error).__name__,
                )

        return "221 2.0.0 Goodbye"

    async def start(self, *, tls_context, port=0):
        if not isinstance(
            tls_context,
            ssl.SSLContext,
        ):
            raise ValueError("TLS context required")

        if (
            tls_context.minimum_version
            < ssl.TLSVersion.TLSv1_2
        ):
            raise ValueError("TLS 1.2 minimum required")

        if (
            type(port) is not int
            or not 0 <= port <= 65535
            or 0 < port < 1024
        ):
            raise ValueError("Invalid evaluation port")

        loop = asyncio.get_running_loop()

        return await loop.create_server(
            lambda: SMTP(
                self,
                hostname=f"mail.{self.domain}",
                tls_context=tls_context,
                require_starttls=True,
                auth_required=self.submission,
                auth_require_tls=True,
                authenticator=self._authenticate,
                auth_exclude_mechanism=(
                    []
                    if self.submission
                    else ["LOGIN", "PLAIN"]
                ),
                enable_SMTPUTF8=False,
                decode_data=False,
                data_size_limit=MAX_MESSAGE_BYTES,
                command_call_limit=30,
                timeout=60,
            ),
            host="127.0.0.1",
            port=port,
        )
