"""DataWorc native DKIM authentication.

Uses qualified cryptographic libraries and DNS resolution.
Preserves original message bytes and exposes structured
authentication results without persisting private keys.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import time

from dataclasses import dataclass
from email import policy
from email.parser import BytesHeaderParser

import dkim

import dns.exception
import dns.resolver

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa


MAX_MESSAGE_BYTES = 32 * 1024 * 1024
MAX_HEADER_BYTES = 128 * 1024
MAX_SIGNATURE_BYTES = 16 * 1024
MAX_SIGNATURES = 8
MAX_DNS_RECORD_BYTES = 8192

MIN_VERIFY_KEY_BITS = 1024
MIN_SIGN_KEY_BITS = 2048
MAX_KEY_BITS = 4096

DNS_TIMEOUT = 2.0
EVALUATION_TIMEOUT = 12.0

LABEL = re.compile(
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
)

LOGGER = logging.getLogger(
    "dataworc.native_dkim.crypto"
)

LOGGER.addHandler(logging.NullHandler())
LOGGER.propagate = False
LOGGER.setLevel(logging.CRITICAL + 1)


class NativeDKIMError(ValueError):
    """Invalid DKIM input or signing operation."""


@dataclass(frozen=True)
class DKIMSignatureResult:
    index: int
    status: str
    reason: str
    domain: str | None = None
    selector: str | None = None
    algorithm: str | None = None


@dataclass(frozen=True)
class DKIMEvaluation:
    signatures: tuple[DKIMSignatureResult, ...]
    signature_count: int
    truncated: bool = False
    message_error: str | None = None

    @property
    def status(self) -> str:

        if self.message_error is not None:
            return "permerror"

        statuses = {
            item.status
            for item in self.signatures
        }

        for status in (
            "pass",
            "temperror",
            "fail",
            "permerror",
            "policy",
            "neutral",
        ):
            if status in statuses:
                return status

        return "none"

    @property
    def passing_domains(self) -> tuple[str, ...]:

        return tuple(sorted({
            item.domain
            for item in self.signatures
            if item.status == "pass"
            and item.domain is not None
        }))


def _dns_name(value: str, *, domain=False) -> str:

    if type(value) is not str:
        raise NativeDKIMError("Invalid DNS name")

    if not value or len(value) > 253:
        raise NativeDKIMError("Invalid DNS name")

    labels = value.split(".")

    if domain and len(labels) < 2:
        raise NativeDKIMError("Invalid signing domain")

    if any(
        LABEL.fullmatch(label) is None
        for label in labels
    ):
        raise NativeDKIMError("Invalid DNS label")

    return value.lower()


def _parse_message(raw: bytes):

    if type(raw) is not bytes:
        raise NativeDKIMError("Message must contain raw bytes")

    if not raw or len(raw) > MAX_MESSAGE_BYTES:
        raise NativeDKIMError("Message exceeds size policy")

    headers, separator, _ = raw.partition(
        b"\r\n\r\n"
    )

    if not separator or len(headers) > MAX_HEADER_BYTES:
        raise NativeDKIMError("Invalid message headers")

    try:

        parsed, _ = dkim.rfc822_parse(raw)

    except Exception:

        raise NativeDKIMError(
            "Malformed message"
        ) from None

    return parsed


def _public_key(record: bytes, algorithm="rsa-sha256"):

    tags = dkim.parse_tag_value(record)

    expected = {
        "rsa-sha256": b"rsa",
        "ed25519-sha256": b"ed25519",
    }.get(algorithm)

    if expected is None or tags.get(b"k", b"rsa") != expected:
        raise NativeDKIMError("DKIM key algorithm mismatch")

    encoded = tags.get(b"p")

    if encoded is None:
        raise NativeDKIMError("Missing public key")

    encoded = b"".join(encoded.split())

    if not encoded:
        raise NativeDKIMError("Revoked public key")

    material = base64.b64decode(
        encoded,
        validate=True,
    )

    if expected == b"ed25519":
        if len(material) != 32:
            raise NativeDKIMError("Invalid Ed25519 public key length")

        return ed25519.Ed25519PublicKey.from_public_bytes(
            material
        )

    public = serialization.load_der_public_key(material)

    if not isinstance(public, rsa.RSAPublicKey):
        raise NativeDKIMError("Invalid RSA public key")

    if not (
        MIN_VERIFY_KEY_BITS
        <= public.key_size
        <= MAX_KEY_BITS
    ):
        raise NativeDKIMError("Unsupported RSA key size")

    exponent = public.public_numbers().e

    if exponent < 3 or exponent.bit_length() > 32:
        raise NativeDKIMError("Unsupported RSA exponent")

    return public


class NativeDKIMVerifier:

    def __init__(
        self,
        resolver: dns.resolver.Resolver | None = None,
    ):

        self._resolver = (
            resolver
            if resolver is not None
            else dns.resolver.Resolver()
        )

    def evaluate(
        self,
        raw: bytes,
    ) -> DKIMEvaluation:

        try:

            headers = _parse_message(raw)

        except NativeDKIMError:

            return DKIMEvaluation(
                (),
                0,
                message_error="invalid_message",
            )

        values = [
            value
            for name, value in headers
            if name.lower() == b"dkim-signature"
        ]

        from_count = sum(
            name.lower() == b"from"
            for name, _ in headers
        )

        if from_count != 1:

            return DKIMEvaluation(
                (),
                len(values),
                message_error="invalid_from_header_count",
            )

        deadline = (
            time.monotonic() + EVALUATION_TIMEOUT
        )

        results = []

        for index, value in enumerate(
            values[:MAX_SIGNATURES]
        ):

            results.append(
                self._verify_signature(
                    raw,
                    index,
                    value,
                    deadline,
                )
            )

        return DKIMEvaluation(
            tuple(results),
            len(values),
            truncated=len(values) > MAX_SIGNATURES,
        )

    def _verify_signature(
        self,
        raw,
        index,
        value,
        deadline,
    ):

        domain = None
        selector = None
        algorithm = None

        def result(status, reason):

            return DKIMSignatureResult(
                index,
                status,
                reason,
                domain,
                selector,
                algorithm,
            )

        if len(value) > MAX_SIGNATURE_BYTES:

            return result(
                "policy",
                "signature_size_limit",
            )

        try:

            tags = dkim.parse_tag_value(value)

            domain = _dns_name(
                tags[b"d"].decode("ascii"),
                domain=True,
            )

            selector = _dns_name(
                tags[b"s"].decode("ascii")
            )

            algorithm = tags[b"a"].decode("ascii")

        except Exception:

            return result(
                "permerror",
                "malformed_signature",
            )

        if algorithm == "rsa-sha1":

            return result(
                "permerror",
                "deprecated_algorithm",
            )

        if algorithm not in {"rsa-sha256", "ed25519-sha256"}:

            return result(
                "neutral",
                "unsupported_algorithm",
            )

        # Reject partial-body signatures under local policy.
        if b"l" in tags:

            return result(
                "policy",
                "partial_body_signature",
            )

        signed_headers = [
            item.strip().lower()
            for item in tags.get(
                b"h", b""
            ).split(b":")
        ]

        if b"from" not in signed_headers:

            return result(
                "permerror",
                "unsigned_from_header",
            )

        query = (
            f"{selector}._domainkey.{domain}."
        )

        if len(query) > 254:

            return result(
                "permerror",
                "invalid_dns_query",
            )

        outcome = None
        resolved = False
        cached = None

        def lookup(name, timeout=5):

            nonlocal outcome, resolved, cached

            try:

                if isinstance(name, bytes):
                    name = name.decode("ascii")

                if name.lower() != query:

                    outcome = (
                        "permerror",
                        "unexpected_dns_query",
                    )

                    return None

                if resolved:
                    return cached

                resolved = True

                remaining = (
                    deadline - time.monotonic()
                )

                if remaining <= 0:

                    outcome = (
                        "temperror",
                        "evaluation_timeout",
                    )

                    return None

                answer = self._resolver.resolve(
                    query,
                    "TXT",
                    search=False,
                    lifetime=min(
                        DNS_TIMEOUT,
                        remaining,
                    ),
                )

                if len(answer) != 1:

                    outcome = (
                        "permerror",
                        "ambiguous_key_records",
                    )

                    return None

                key_record = b"".join(
                    answer[0].strings
                )

                if len(
                    key_record
                ) > MAX_DNS_RECORD_BYTES:

                    outcome = (
                        "policy",
                        "key_record_size_limit",
                    )

                    return None

                try:

                    _public_key(key_record, algorithm)

                except Exception:

                    outcome = (
                        "permerror",
                        "invalid_or_revoked_key",
                    )

                    return None

                cached = key_record

                return cached

            except (
                dns.resolver.NXDOMAIN,
                dns.resolver.NoAnswer,
            ):

                outcome = (
                    "permerror",
                    "key_not_found",
                )

            except dns.exception.DNSException:

                outcome = (
                    "temperror",
                    "dns_failure",
                )

            except Exception:

                outcome = (
                    "temperror",
                    "resolver_error",
                )

            return None

        if time.monotonic() >= deadline:

            return result(
                "temperror",
                "evaluation_timeout",
            )

        try:

            verified = dkim.DKIM(
                raw,
                logger=LOGGER,
                minkey=MIN_VERIFY_KEY_BITS,
                debug_content=False,
                timeout=DNS_TIMEOUT,
            ).verify(
                idx=index,
                dnsfunc=lookup,
            )

        except dkim.DKIMException:

            verified = False

        except Exception:

            return result(
                "temperror",
                "verification_error",
            )

        if outcome is not None:

            return result(*outcome)

        if verified and cached is not None:

            return result(
                "pass",
                "signature_verified",
            )

        return result(
            "fail",
            "signature_validation_failed",
        )


class NativeDKIMSigner:
    """RSA and Ed25519 signing for trusted internal callers."""

    @staticmethod
    def public_dns_record(
        key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey,
    ) -> str:

        NativeDKIMSigner._validate_key(key)

        if isinstance(key, ed25519.Ed25519PrivateKey):
            public = key.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )

            return (
                "v=DKIM1; k=ed25519; p="
                + base64.b64encode(public).decode("ascii")
            )

        public = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

        return (
            "v=DKIM1; k=rsa; p="
            + base64.b64encode(public).decode("ascii")
        )

    @staticmethod
    def _validate_key(key):

        if isinstance(key, ed25519.Ed25519PrivateKey):
            return

        if not isinstance(
            key,
            rsa.RSAPrivateKey,
        ):
            raise NativeDKIMError(
                "RSA private key required"
            )

        if not (
            MIN_SIGN_KEY_BITS
            <= key.key_size
            <= MAX_KEY_BITS
        ):
            raise NativeDKIMError(
                "Unsupported signing key size"
            )

        if key.public_key().public_numbers().e != 65537:

            raise NativeDKIMError(
                "Unsupported signing key exponent"
            )

    def sign(
        self,
        raw: bytes,
        *,
        domain: str,
        selector: str,
        key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey,
    ) -> bytes:

        domain = _dns_name(
            domain,
            domain=True,
        )

        selector = _dns_name(selector)

        if len(
            f"{selector}._domainkey.{domain}."
        ) > 254:

            raise NativeDKIMError(
                "Invalid signing DNS name"
            )

        self._validate_key(key)

        headers = _parse_message(raw)

        if re.search(
            rb"(?<!\r)\n|\r(?!\n)",
            raw,
        ):

            raise NativeDKIMError(
                "Signing requires CRLF message bytes"
            )

        names = [
            name.lower()
            for name, _ in headers
        ]

        if names.count(b"from") != 1:

            raise NativeDKIMError(
                "Exactly one From header required"
            )

        if b"bcc" in names:

            raise NativeDKIMError(
                "Remove Bcc before signing"
            )

        header_block = raw.partition(
            b"\r\n\r\n"
        )[0]

        parsed = BytesHeaderParser(
            policy=policy.default
        ).parsebytes(
            header_block + b"\r\n\r\n"
        )

        sender = parsed["From"]

        if (
            sender is None
            or sender.defects
            or len(sender.addresses) != 1
            or sender.addresses[0].domain.lower() != domain
        ):

            raise NativeDKIMError(
                "From domain does not match signing domain"
            )

        protected = (
            b"from",
            b"to",
            b"cc",
            b"subject",
            b"date",
            b"message-id",
            b"reply-to",
            b"sender",
            b"mime-version",
            b"content-type",
            b"content-transfer-encoding",
        )

        include_headers = []

        for name in protected:

            include_headers.extend(
                [name] * names.count(name)
            )

        # Oversign sensitive headers to detect additions.
        include_headers.extend([
            b"from",
            b"subject",
            b"reply-to",
        ])

        if isinstance(key, ed25519.Ed25519PrivateKey):
            algorithm = b"ed25519-sha256"

            private = base64.b64encode(
                key.private_bytes(
                    serialization.Encoding.Raw,
                    serialization.PrivateFormat.Raw,
                    serialization.NoEncryption(),
                )
            )

        else:
            algorithm = b"rsa-sha256"

            private = key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )

        try:

            signature = dkim.sign(
                raw,
                selector=selector.encode("ascii"),
                domain=domain.encode("ascii"),
                privkey=private,
                signature_algorithm=algorithm,
                canonicalize=(
                    b"relaxed",
                    b"relaxed",
                ),
                include_headers=include_headers,
                length=False,
                logger=LOGGER,
            )

        except Exception:

            raise NativeDKIMError(
                "DKIM signing failed"
            ) from None

        if (
            not signature.startswith(
                b"DKIM-Signature:"
            )
            or not signature.endswith(b"\r\n")
        ):

            raise NativeDKIMError(
                "Invalid generated signature"
            )

        return signature + raw
