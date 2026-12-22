"""Native direct SMTP delivery to a trusted, resolved destination.

Routing, authorization, persistence and retry scheduling are owned
by their respective DataWorc components.
"""

from __future__ import annotations

import ipaddress
import smtplib
import socket
import ssl

from dataclasses import dataclass

from engine.communication.email.native_mailbox_repository import (
    MAX_HEADER_BYTES,
    MAX_MESSAGE_BYTES,
    normalize_address,
    normalize_domain,
)


ACCEPTED = "accepted"
TEMPORARY_FAILURE = "temporary_failure"
PERMANENT_FAILURE = "permanent_failure"
UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class SMTPDestination:
    hostname: str
    address: str
    port: int = 25


@dataclass(frozen=True)
class SMTPDeliveryResult:
    status: str
    stage: str
    code: int | None
    reason: str


class _PinnedSMTP(smtplib.SMTP):
    """Connect to an approved IP while retaining the TLS hostname."""

    def __init__(self, destination, *, local_hostname, timeout):
        self._destination = destination

        try:
            super().__init__(
                host=destination.hostname,
                port=destination.port,
                local_hostname=local_hostname,
                timeout=timeout,
            )
        except Exception:
            try:
                self.close()
            except OSError:
                pass
            raise

    def _get_socket(self, host, port, timeout):
        return socket.create_connection(
            (self._destination.address, port),
            timeout,
            self.source_address,
        )


class NativeOutboundTransport:

    def __init__(
        self,
        *,
        local_hostname,
        timeout=600,
        cafile=None,
        loopback_only=False,
    ):
        self._local_hostname = normalize_domain(local_hostname)

        if (
            type(timeout) not in (int, float)
            or not 1 <= timeout <= 600
        ):
            raise ValueError("Invalid SMTP timeout")

        if type(loopback_only) is not bool:
            raise ValueError("Invalid transport mode")

        self._timeout = timeout
        self._loopback_only = loopback_only

        self._context = ssl.create_default_context(
            cafile=cafile
        )

        self._context.minimum_version = (
            ssl.TLSVersion.TLSv1_2
        )

    def _validate_destination(self, destination):

        if not isinstance(destination, SMTPDestination):
            raise ValueError("Resolved SMTP destination required")

        hostname = normalize_domain(destination.hostname)

        if (
            type(destination.address) is not str
            or "%" in destination.address
        ):
            raise ValueError("Invalid destination address")

        address = ipaddress.ip_address(destination.address)

        if (
            type(destination.port) is not int
            or not 1 <= destination.port <= 65535
        ):
            raise ValueError("Invalid SMTP port")

        if self._loopback_only:
            if not address.is_loopback:
                raise ValueError("Loopback destination required")

        else:
            if (
                not address.is_global
                or address.is_multicast
                or address.is_reserved
                or address.is_unspecified
                or destination.port != 25
            ):
                raise ValueError(
                    "Prohibited external SMTP destination"
                )

            if isinstance(address, ipaddress.IPv6Address):
                if address.ipv4_mapped is not None:
                    raise ValueError(
                        "IPv4-mapped destination prohibited"
                    )

        return SMTPDestination(
            hostname=hostname,
            address=str(address),
            port=destination.port,
        )

    @staticmethod
    def _validate_message(raw):

        if (
            type(raw) is not bytes
            or not raw
            or len(raw) > MAX_MESSAGE_BYTES
            or b"\x00" in raw
            or not raw.endswith(b"\r\n")
        ):
            raise ValueError("Invalid SMTP message")

        header, boundary, _ = raw.partition(b"\r\n\r\n")

        if (
            not boundary
            or not 0 < len(header) <= MAX_HEADER_BYTES
            or not header.isascii()
        ):
            raise ValueError("Unsupported message headers")

        remainder = raw.replace(b"\r\n", b"")

        if b"\r" in remainder or b"\n" in remainder:
            raise ValueError("Noncanonical SMTP line endings")

        if any(len(line) > 998 for line in raw.split(b"\r\n")):
            raise ValueError("SMTP line length exceeded")

    @staticmethod
    def _response(stage, code):

        if 400 <= code <= 499:
            return SMTPDeliveryResult(
                TEMPORARY_FAILURE,
                stage,
                code,
                "remote_temporary_failure",
            )

        if 500 <= code <= 599:
            return SMTPDeliveryResult(
                PERMANENT_FAILURE,
                stage,
                code,
                "remote_permanent_failure",
            )

        return SMTPDeliveryResult(
            UNCERTAIN if stage == "data"
            else TEMPORARY_FAILURE,
            stage,
            code,
            "unexpected_smtp_response",
        )

    def deliver(
        self,
        *,
        destination,
        sender,
        recipient,
        raw,
    ):

        destination = self._validate_destination(
            destination
        )

        sender = normalize_address(sender)
        recipient = normalize_address(recipient)

        self._validate_message(raw)

        client = None
        stage = "connect"

        try:
            client = _PinnedSMTP(
                destination,
                local_hostname=self._local_hostname,
                timeout=self._timeout,
            )

            stage = "greeting"

            code, _ = client.ehlo()

            if code != 250:
                return self._response(stage, code)

            stage = "tls"

            if not client.has_extn("starttls"):
                return SMTPDeliveryResult(
                    TEMPORARY_FAILURE,
                    stage,
                    None,
                    "tls_required",
                )

            client.starttls(context=self._context)

            stage = "secure_greeting"

            code, _ = client.ehlo()

            if code != 250:
                return self._response(stage, code)

            options = []

            if client.has_extn("size"):
                options.append(f"SIZE={len(raw)}")

            if not raw.isascii():
                if not client.has_extn("8bitmime"):
                    return SMTPDeliveryResult(
                        TEMPORARY_FAILURE,
                        "mail",
                        None,
                        "8bitmime_required",
                    )

                options.append("BODY=8BITMIME")

            stage = "mail"

            code, _ = client.mail(sender, options)

            if code != 250:
                return self._response(stage, code)

            stage = "recipient"

            code, _ = client.rcpt(recipient)

            if code not in (250, 251):
                return self._response(stage, code)

            stage = "data"

            code, _ = client.data(raw)

            if code == 250:
                return SMTPDeliveryResult(
                    ACCEPTED,
                    stage,
                    code,
                    "remote_accepted",
                )

            return self._response(stage, code)

        except ssl.SSLCertVerificationError:
            return SMTPDeliveryResult(
                TEMPORARY_FAILURE,
                stage,
                None,
                "certificate_verification_failed",
            )

        except smtplib.SMTPResponseException as error:
            return self._response(
                stage,
                error.smtp_code,
            )

        except (smtplib.SMTPException, OSError):
            return SMTPDeliveryResult(
                UNCERTAIN if stage == "data"
                else TEMPORARY_FAILURE,
                stage,
                None,
                "connection_interrupted",
            )

        finally:
            if client is not None:
                try:
                    client.close()
                except OSError:
                    pass
