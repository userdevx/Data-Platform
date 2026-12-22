"""Resolve external SMTP destinations without sending email."""

from __future__ import annotations

import ipaddress
import random
import time

from dataclasses import dataclass

import dns.exception
import dns.name
import dns.resolver

from engine.communication.email.native_mailbox_repository import (
    normalize_domain,
)

from engine.communication.email.native_outbound_transport import (
    SMTPDestination,
)


MAX_MX_HOSTS = 16
MAX_ROUTES = 32


class MXResolutionError(RuntimeError):

    def __init__(self, reason, *, permanent=False):
        super().__init__(reason)
        self.reason = reason
        self.permanent = permanent


@dataclass(frozen=True)
class MXRoute:
    preference: int
    destination: SMTPDestination


def _public_address(value):

    address = ipaddress.ip_address(value)

    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
    ):
        return None

    if isinstance(address, ipaddress.IPv6Address):
        if (
            address.ipv4_mapped is not None
            or address.is_site_local
        ):
            return None

    return str(address)


class NativeMXResolver:

    def __init__(
        self,
        *,
        resolver=None,
        lifetime=15,
        loopback_only=False,
        smtp_port=25,
    ):

        if (
            type(lifetime) not in (int, float)
            or not 1 <= lifetime <= 60
        ):
            raise ValueError("Invalid DNS lifetime")

        self._resolver = (
            resolver
            if resolver is not None
            else dns.resolver.Resolver()
        )

        if type(loopback_only) is not bool:
            raise ValueError("Invalid resolver mode")

        if (
            type(smtp_port) is not int
            or not 1 <= smtp_port <= 65535
            or (not loopback_only and smtp_port != 25)
        ):
            raise ValueError("Invalid resolved SMTP port")

        self._loopback_only = loopback_only
        self._smtp_port = smtp_port
        self._lifetime = lifetime

    def _query(self, name, record_type, deadline):

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise MXResolutionError(
                "dns_deadline_exceeded"
            )

        return self._resolver.resolve(
            name,
            record_type,
            search=False,
            lifetime=remaining,
            raise_on_no_answer=False,
        )

    def resolve(self, domain):

        domain = normalize_domain(domain)

        name = dns.name.from_text(domain + ".")

        deadline = (
            time.monotonic() + self._lifetime
        )

        try:
            answer = self._query(
                name, "MX", deadline
            )

        except dns.resolver.NXDOMAIN:
            raise MXResolutionError(
                "domain_not_found",
                permanent=True,
            ) from None

        except dns.exception.DNSException:
            raise MXResolutionError(
                "dns_temporary_failure"
            ) from None

        if answer.rrset is None:

            # Implicit MX applies only when MX is absent.
            hosts = [
                (0, answer.canonical_name)
            ]

        else:
            records = list(answer)

            if any(
                item.exchange == dns.name.root
                for item in records
            ):
                if (
                    len(records) == 1
                    and records[0].preference == 0
                ):
                    raise MXResolutionError(
                        "domain_accepts_no_mail",
                        permanent=True,
                    )

                raise MXResolutionError(
                    "invalid_null_mx_configuration"
                )

            hosts = [
                (item.preference, item.exchange)
                for item in records
            ]

        if len(hosts) > MAX_MX_HOSTS:
            raise MXResolutionError(
                "mx_capacity_exceeded"
            )

        # Distribute equal-preference destinations,
        # but preserve MX preference ordering.
        random.SystemRandom().shuffle(hosts)

        hosts.sort(
            key=lambda item: item[0]
        )

        routes = []
        seen = set()
        transient_failure = False

        for preference, exchange in hosts:

            hostname = normalize_domain(
                exchange.to_text(
                    omit_final_dot=True
                )
            )

            for record_type in ("A", "AAAA"):

                try:
                    result = self._query(
                        exchange,
                        record_type,
                        deadline,
                    )

                except dns.resolver.NXDOMAIN:
                    continue

                except dns.exception.DNSException:
                    transient_failure = True
                    continue

                if result.rrset is None:
                    continue

                for item in result:

                    if self._loopback_only:
                        candidate = ipaddress.ip_address(
                            item.address
                        )

                        address = (
                            str(candidate)
                            if candidate.is_loopback
                            else None
                        )
                    else:
                        address = _public_address(
                            item.address
                        )

                    if address is None:
                        continue

                    identity = (hostname, address)

                    if identity in seen:
                        continue

                    seen.add(identity)

                    routes.append(
                        MXRoute(
                            preference=preference,
                            destination=SMTPDestination(
                                hostname=hostname,
                                address=address,
                                port=self._smtp_port,
                            ),
                        )
                    )

                    if len(routes) >= MAX_ROUTES:
                        return tuple(routes)

        if routes:
            return tuple(routes)

        if transient_failure:
            raise MXResolutionError(
                "dns_temporary_failure"
            )

        raise MXResolutionError(
            "no_permitted_smtp_destination"
        )
