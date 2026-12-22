"""Native SPF evaluation with bounded DNS resources."""

from __future__ import annotations

import ipaddress
import logging
import time

from dataclasses import dataclass

import dns.exception
import dns.name
import dns.resolver
import spf

from engine.communication.email.native_mailbox_repository import (
    MailboxRejectedError,
    normalize_domain,
)


LOGGER = logging.getLogger(__name__)

SPF_RESULTS = frozenset({
    "pass", "fail", "softfail", "neutral",
    "none", "temperror", "permerror",
})

ALLOWED_RECORD_TYPES = frozenset({
    "TXT", "A", "AAAA", "MX", "PTR",
})

MAX_DNS_QUERIES = 128
MAX_RECORDS_PER_ANSWER = 128
MAX_VOID_LOOKUPS = 2


@dataclass(frozen=True)
class SPFResult:
    status: str
    identity: str
    domain: str | None
    dns_queries: int


class _ResolverQuery(spf.query):

    def __init__(self, *, resolver, lifetime, **kwargs):

        super().__init__(
            strict=True,
            querytime=lifetime,
            **kwargs,
        )

        self._resolver = resolver
        self._deadline = time.monotonic() + lifetime
        self._answers = {}
        self.dns_queries = 0

    def _remaining(self):

        remaining = self._deadline - time.monotonic()

        if remaining <= 0:
            raise spf.TempError(
                "SPF evaluation deadline exceeded"
            )

        return remaining

    def dns(
        self,
        name,
        qtype,
        cnames=None,
        ignore_void=False,
    ):

        remaining = self._remaining()

        if qtype not in ALLOWED_RECORD_TYPES:
            raise spf.PermError(
                "Unsupported SPF DNS record type"
            )

        try:
            name = dns.name.from_text(
                str(name),
                origin=dns.name.root,
            )

        except (
            dns.exception.DNSException,
            UnicodeError,
            ValueError,
        ):
            raise spf.PermError(
                "Invalid SPF DNS name"
            ) from None

        if name == dns.name.root:
            raise spf.PermError(
                "Invalid SPF root query"
            )

        identity = (name, qtype)

        if identity in self._answers:
            return list(self._answers[identity])

        if self.dns_queries >= MAX_DNS_QUERIES:
            raise spf.PermError(
                "SPF DNS resource limit exceeded"
            )

        self.dns_queries += 1

        try:

            answer = self._resolver.resolve(
                name,
                qtype,
                search=False,
                lifetime=remaining,
                raise_on_no_answer=False,
            )

        except (
            dns.resolver.NXDOMAIN,
            dns.resolver.NoAnswer,
        ):
            answer = None

        except dns.exception.DNSException:
            raise spf.TempError(
                "SPF DNS resolution failed"
            ) from None

        self._remaining()

        values = []

        if answer is not None and answer.rrset is not None:

            if len(answer) > MAX_RECORDS_PER_ANSWER:
                raise spf.PermError(
                    "SPF DNS answer limit exceeded"
                )

            for record in answer:

                if qtype in {"A", "AAAA"}:
                    value = record.address

                elif qtype == "TXT":
                    value = tuple(record.strings)

                elif qtype == "MX":
                    value = (
                        record.preference,
                        record.exchange.to_text(
                            omit_final_dot=True
                        ),
                    )

                else:
                    value = record.target.to_text(
                        omit_final_dot=True
                    )

                values.append(value)

        if not values:

            if not ignore_void:

                self.void_lookups += 1

                if self.void_lookups > MAX_VOID_LOOKUPS:
                    raise spf.PermError(
                        "SPF void lookup limit exceeded"
                    )

            return []

        self._answers[identity] = tuple(values)

        return list(values)


class NativeSPFEvaluator:

    def __init__(
        self,
        *,
        receiver,
        resolver=None,
        lifetime=20,
    ):

        self._receiver = normalize_domain(receiver)

        if (
            type(lifetime) not in (int, float)
            or not 1 <= lifetime <= 60
        ):
            raise ValueError("Invalid SPF lifetime")

        if resolver is not None and not isinstance(
            resolver, dns.resolver.Resolver
        ):
            raise TypeError("DNS resolver required")

        self._resolver = (
            resolver
            if resolver is not None
            else dns.resolver.Resolver()
        )

        self._lifetime = lifetime

    @staticmethod
    def _domain(value):

        if value != value.strip():
            raise MailboxRejectedError(
                "Invalid SPF domain"
            )

        return normalize_domain(
            value.removesuffix(".")
        )

    def evaluate(
        self,
        *,
        client_ip,
        mail_from,
        helo,
    ):

        if (
            type(client_ip) is not str
            or "%" in client_ip
        ):
            raise ValueError(
                "Invalid SMTP peer address"
            )

        address = ipaddress.ip_address(client_ip)

        if (
            isinstance(address, ipaddress.IPv6Address)
            and address.ipv4_mapped is not None
        ):
            address = address.ipv4_mapped

        if (
            type(mail_from) is not str
            or type(helo) is not str
            or len(mail_from) > 254
            or not 1 <= len(helo) <= 255
            or not mail_from.isascii()
            or not helo.isascii()
            or (
                mail_from
                and not mail_from.isprintable()
            )
            or not helo.isprintable()
        ):
            raise ValueError(
                "Invalid SPF envelope identity"
            )

        identity = "mailfrom" if mail_from else "helo"

        if mail_from:

            local, separator, domain = (
                mail_from.rpartition("@")
            )

            if (
                not separator
                or not local
                or "@" in local
                or local != local.strip()
            ):
                return SPFResult(
                    "permerror", identity, None, 0
                )

            try:
                domain = self._domain(domain)

            except MailboxRejectedError:
                return SPFResult(
                    "none", identity, None, 0
                )

            sender = f"{local}@{domain}"

        else:

            try:
                domain = self._domain(helo)

            except MailboxRejectedError:
                return SPFResult(
                    "none", identity, None, 0
                )

            sender = ""
            helo = domain

        query = None

        try:

            query = _ResolverQuery(
                resolver=self._resolver,
                lifetime=self._lifetime,
                i=str(address),
                s=sender,
                h=helo,
                receiver=self._receiver,
            )

            status, _, _ = query.check()

            if status not in SPF_RESULTS:
                status = "temperror"

        except (
            ValueError,
            UnicodeError,
            OverflowError,
        ):
            status = "permerror"

        except Exception as error:

            LOGGER.warning(
                "SPF evaluation failed: %s",
                type(error).__name__,
            )

            status = "temperror"

        return SPFResult(
            status=status,
            identity=identity,
            domain=domain,
            dns_queries=(
                query.dns_queries
                if query is not None
                else 0
            ),
        )
