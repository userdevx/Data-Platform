"""Native MX-to-SMTP delivery orchestration.

The Data Engine queue owns persistence and retry scheduling.
"""

from engine.communication.email.native_mx_resolver import (
    MXResolutionError,
    NativeMXResolver,
)

from engine.communication.email.native_outbound_transport import (
    NativeOutboundTransport,
    SMTPDeliveryResult,
    TEMPORARY_FAILURE,
    PERMANENT_FAILURE,
)


class NativeExternalDelivery:

    def __init__(self, resolver, transport):

        if not isinstance(resolver, NativeMXResolver):
            raise TypeError("Native MX resolver required")

        if not isinstance(
            transport,
            NativeOutboundTransport,
        ):
            raise TypeError("Native SMTP transport required")

        self._resolver = resolver
        self._transport = transport

    def deliver(
        self,
        *,
        sender,
        recipient,
        raw,
        attempt,
    ):

        if type(attempt) is not int or attempt < 1:
            raise ValueError("Invalid delivery attempt")

        domain = recipient.partition("@")[2]

        try:
            routes = self._resolver.resolve(domain)

        except MXResolutionError as error:
            return SMTPDeliveryResult(
                PERMANENT_FAILURE
                if error.permanent
                else TEMPORARY_FAILURE,
                "dns",
                None,
                error.reason,
            )

        # Each durable claim permits one SMTP transaction.
        # Subsequent retry claims rotate through available MX routes.
        route = routes[
            (attempt - 1) % len(routes)
        ]

        result = self._transport.deliver(
            destination=route.destination,
            sender=sender,
            recipient=recipient,
            raw=raw,
        )

        if (
            result.status == PERMANENT_FAILURE
            and result.stage not in {
                "mail", "recipient", "data"
            }
        ):
            return SMTPDeliveryResult(
                TEMPORARY_FAILURE,
                result.stage,
                result.code,
                "destination_unavailable",
            )

        return result
