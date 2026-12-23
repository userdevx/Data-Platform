"""Trusted outbound DKIM preparation and persistent retry evidence.

The existing delivery queue remains authoritative.
Original Sent messages are never rewritten.
Private signing keys remain in the existing keyring.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re

from engine.communication.email.native_dkim import (
    NativeDKIMError,
    NativeDKIMVerifier,
    _dns_name,
)

from engine.communication.email.native_dkim_keys import (
    NativeDKIMKeyError,
    NativeDKIMKeyManager,
)


RECORD_TYPE = "outbound_dkim_preparation"

MAX_HEADER_BYTES = 16384

DIGEST_PATTERN = re.compile(
    r"[0-9a-f]{64}",
    re.ASCII,
)


class DKIMPreparationError(RuntimeError):
    """Outbound DKIM preparation failed closed."""


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _valid_digest(value) -> bool:
    return (
        type(value) is str
        and DIGEST_PATTERN.fullmatch(value) is not None
    )


def _signature_header(header):
    if (
        type(header) is not bytes
        or not header.startswith(b"DKIM-Signature:")
        or not header.endswith(b"\r\n")
        or len(header) > MAX_HEADER_BYTES
        or b"\x00" in header
    ):
        raise DKIMPreparationError(
            "Invalid outbound signature header"
        )

    lines = header[:-2].split(b"\r\n")

    if any(
        not line.startswith((b" ", b"\t"))
        for line in lines[1:]
    ):
        raise DKIMPreparationError(
            "Unexpected additional signature headers"
        )

    if any(
        b"\r" in line or b"\n" in line
        for line in lines
    ):
        raise DKIMPreparationError(
            "Invalid signature header termination"
        )

    return header


class NativeOutboundDKIM:
    """Select an explicitly authorized signing key."""

    def __init__(
        self,
        *,
        account,
        domain,
        selector,
        fingerprint,
        resolver=None,
    ):
        self.domain = _dns_name(
            domain,
            domain=True,
        )

        self.selector = _dns_name(selector)

        if not _valid_digest(fingerprint):
            raise DKIMPreparationError(
                "Invalid signing key fingerprint"
            )

        self.fingerprint = fingerprint

        self._keys = NativeDKIMKeyManager(account)

        self._verifier = NativeDKIMVerifier(
            resolver
        )

    def verify(self, raw, *, domain, selector, algorithm=None):
        if domain != self.domain:
            raise DKIMPreparationError(
                "Unexpected signing domain"
            )

        evaluation = self._verifier.evaluate(raw)

        if (
            evaluation.message_error is not None
            or evaluation.signature_count != 1
            or evaluation.truncated
            or len(evaluation.signatures) != 1
        ):
            raise DKIMPreparationError(
                "Invalid outbound DKIM result"
            )

        result = evaluation.signatures[0]

        if (
            result.status != "pass"
            or result.domain != domain
            or result.selector != selector
            or result.algorithm not in {
                "rsa-sha256",
                "ed25519-sha256",
            }
            or (
                algorithm is not None
                and result.algorithm != algorithm
            )
        ):
            raise DKIMPreparationError(
                "Published DKIM verification failed"
            )

    def prepare(self, raw, *, sender, request_id):
        if (
            type(raw) is not bytes
            or not raw
            or sender.partition("@")[2] != self.domain
        ):
            raise DKIMPreparationError(
                "Invalid outbound signing identity"
            )

        try:
            info = self._keys.describe(
                self.domain,
                self.selector,
            )

            if info.fingerprint != self.fingerprint:
                raise DKIMPreparationError(
                    "Signing key fingerprint mismatch"
                )

            signed = self._keys.sign(
                raw,
                domain=self.domain,
                selector=self.selector,
            )

        except (
            NativeDKIMKeyError,
            NativeDKIMError,
        ):
            raise DKIMPreparationError(
                "Authorized signing key unavailable"
            ) from None

        if (
            type(signed) is not bytes
            or len(signed) <= len(raw)
            or not signed.endswith(raw)
        ):
            raise DKIMPreparationError(
                "Signing modified original message"
            )

        header = _signature_header(
            signed[:-len(raw)]
        )

        # Never deliver under an unpublished, revoked,
        # mismatched or unavailable DNS signing key.
        self.verify(
            signed,
            domain=self.domain,
            selector=self.selector,
            algorithm=info.algorithm,
        )

        return {
            "version": 1,
            "request_id": request_id,
            "sender": sender,
            "domain": self.domain,
            "selector": self.selector,
            "fingerprint": self.fingerprint,
            "original_sha256": _digest(raw),
            "signed_sha256": _digest(signed),
            "header": base64.b64encode(
                header
            ).decode("ascii"),
        }


def _restore(record, claim, policy):
    fields = {
        "version",
        "request_id",
        "sender",
        "domain",
        "selector",
        "fingerprint",
        "original_sha256",
        "signed_sha256",
        "header",
    }

    if (
        type(record) is not dict
        or set(record) != fields
        or type(record["version"]) is not int
        or record["version"] != 1
        or record["request_id"] != claim.request_id
        or record["sender"] != claim.sender
        or record["domain"] != claim.sender.partition("@")[2]
        or not _valid_digest(record["fingerprint"])
        or not _valid_digest(record["original_sha256"])
        or not _valid_digest(record["signed_sha256"])
        or record["original_sha256"] != _digest(claim.raw)
    ):
        raise DKIMPreparationError(
            "Invalid persisted signing evidence"
        )

    try:
        selector = _dns_name(record["selector"])

        if selector != record["selector"]:
            raise ValueError("Invalid persisted selector")

        encoded = record["header"]

        if (
            type(encoded) is not str
            or len(encoded) > (
                4 * ((MAX_HEADER_BYTES + 2) // 3)
            )
        ):
            raise ValueError("Invalid signature encoding")

        header = base64.b64decode(
            encoded,
            validate=True,
        )

        if base64.b64encode(header).decode("ascii") != encoded:
            raise ValueError("Noncanonical signature")

    except (
        NativeDKIMError,
        ValueError,
        TypeError,
        binascii.Error,
    ):
        raise DKIMPreparationError(
            "Persisted signature decoding failed"
        ) from None

    signed = _signature_header(header) + claim.raw

    if _digest(signed) != record["signed_sha256"]:
        raise DKIMPreparationError(
            "Persisted signed message integrity mismatch"
        )

    if policy is None:
        raise DKIMPreparationError(
            "Required outbound signing policy unavailable"
        )

    # Previously prepared mail retains its original selector.
    # Key rotation must not change bytes already transmitted.
    policy.verify(
        signed,
        domain=record["domain"],
        selector=selector,
    )

    return signed


def prepare_external_message(
    queue,
    claim,
    policy,
    clock,
):
    """Prepare a signed message under an active delivery claim."""

    from engine.communication.email.native_submission import (
        CLAIMED,
    )

    if type(claim.raw) is not bytes or not claim.raw:
        raise DKIMPreparationError(
            "Outbound message unavailable"
        )

    mailbox = queue._mailbox

    def validate_claim(records, cipher):
        current = queue._collect(
            records,
            cipher,
            claim.owner,
        ).get(
            (claim.owner, claim.request_id)
        )

        if (
            current is None
            or current["sender"] != claim.sender
            or int(clock()) >= claim.expires_at
        ):
            raise DKIMPreparationError(
                "External delivery claim unavailable"
            )

        matching = [
            item
            for item in current["deliveries"]
            if item["recipient"] == claim.recipient
        ]

        if (
            len(matching) != 1
            or matching[0]["status"] != CLAIMED
            or matching[0]["attempts"] != claim.attempt
            or matching[0]["next_attempt_at"] != claim.expires_at
        ):
            raise DKIMPreparationError(
                "External delivery claim changed"
            )

    def find_record(records, cipher):
        matches = []

        for owner, value in mailbox._read_records(
            records,
            cipher,
            RECORD_TYPE,
            claim.owner,
        ):
            if (
                owner != claim.owner
                or type(value.get("request_id")) is not str
            ):
                raise DKIMPreparationError(
                    "Invalid signing record identity"
                )

            if value["request_id"] == claim.request_id:
                matches.append(value)

        if len(matches) > 1:
            raise DKIMPreparationError(
                "Duplicate signing preparation"
            )

        return matches[0] if matches else None

    def load(records, cipher):
        validate_claim(records, cipher)
        return find_record(records, cipher)

    previous = mailbox._transact(load)

    if previous is not None:
        return _restore(
            previous,
            claim,
            policy,
        )

    if policy is None:
        # Preserve existing isolated evaluation behaviour.
        # Production activation must supply a signing policy.
        return claim.raw

    # Keyring access, cryptography and DNS execute outside
    # the protected Data Engine transaction lock.
    candidate = policy.prepare(
        claim.raw,
        sender=claim.sender,
        request_id=claim.request_id,
    )

    def persist(records, cipher):
        validate_claim(records, cipher)

        previous = find_record(records, cipher)

        if previous is not None:
            return previous

        mailbox._append(
            records,
            cipher,
            claim.owner,
            RECORD_TYPE,
            candidate,
        )

        return candidate

    persisted = mailbox._transact(persist)

    return _restore(
        persisted,
        claim,
        policy,
    )
