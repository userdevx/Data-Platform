"""Validated DKIM authentication evidence.

Only results produced by the native verification engine
are accepted as trusted authentication evidence.
"""

from __future__ import annotations

from engine.communication.email.native_dkim import (
    DKIMEvaluation,
    MAX_HEADER_BYTES,
    MAX_SIGNATURES,
    NativeDKIMError,
    _dns_name,
)


DKIM_EVIDENCE_TYPE = "native_email_dkim_evidence"

SIGNATURE_STATUSES = frozenset({
    "pass",
    "fail",
    "permerror",
    "temperror",
    "policy",
    "neutral",
})

STATUS_ORDER = (
    "pass",
    "temperror",
    "fail",
    "permerror",
    "policy",
    "neutral",
)

MESSAGE_ERRORS = frozenset({
    "invalid_message",
    "invalid_from_header_count",
})

SIGNATURE_REASONS = frozenset({
    "signature_verified",
    "signature_size_limit",
    "malformed_signature",
    "deprecated_algorithm",
    "unsupported_algorithm",
    "partial_body_signature",
    "unsigned_from_header",
    "invalid_dns_query",
    "unexpected_dns_query",
    "evaluation_timeout",
    "ambiguous_key_records",
    "key_record_size_limit",
    "invalid_or_revoked_key",
    "key_not_found",
    "dns_failure",
    "resolver_error",
    "verification_error",
    "signature_validation_failed",
})


class DKIMEvidenceError(ValueError):
    """Invalid authentication evidence."""


def _algorithm(value):

    if (
        type(value) is str
        and 1 <= len(value) <= 64
        and value.isascii()
        and all(
            char.isalnum() or char in "-_"
            for char in value
        )
    ):
        return value

    return None


def _valid_name(value, *, domain=False):

    if value is None:
        return True

    try:

        return _dns_name(
            value,
            domain=domain,
        ) == value

    except NativeDKIMError:

        return False


def validate_evidence(value):

    if (
        type(value) is not dict
        or set(value) != {
            "version",
            "status",
            "signature_count",
            "truncated",
            "message_error",
            "passing_domains",
            "signatures",
            "evaluated_at",
        }
    ):
        raise DKIMEvidenceError(
            "Invalid DKIM evidence schema"
        )

    count = value["signature_count"]

    if (
        type(value["version"]) is not int
        or value["version"] != 1
        or type(count) is not int
        or not 0 <= count <= MAX_HEADER_BYTES
        or type(value["truncated"]) is not bool
        or type(value["evaluated_at"]) is not int
        or value["evaluated_at"] <= 0
        or type(value["signatures"]) is not list
        or type(value["passing_domains"]) is not list
    ):
        raise DKIMEvidenceError(
            "Invalid DKIM evidence metadata"
        )

    signatures = value["signatures"]

    message_error = value["message_error"]

    if message_error is not None:

        if (
            type(message_error) is not str
            or message_error not in MESSAGE_ERRORS
            or signatures
            or value["passing_domains"]
            or value["truncated"]
            or value["status"] != "permerror"
        ):
            raise DKIMEvidenceError(
                "Invalid message error evidence"
            )

        return

    if (
        len(signatures) != min(
            count,
            MAX_SIGNATURES,
        )
        or value["truncated"] != (
            count > MAX_SIGNATURES
        )
    ):
        raise DKIMEvidenceError(
            "Invalid signature count"
        )

    passing = set()
    statuses = set()

    for index, signature in enumerate(signatures):

        if (
            type(signature) is not dict
            or set(signature) != {
                "index",
                "status",
                "reason",
                "domain",
                "selector",
                "algorithm",
            }
        ):
            raise DKIMEvidenceError(
                "Invalid signature evidence schema"
            )

        status = signature["status"]
        reason = signature["reason"]

        if (
            type(signature["index"]) is not int
            or signature["index"] != index
            or type(status) is not str
            or status not in SIGNATURE_STATUSES
            or type(reason) is not str
            or reason not in SIGNATURE_REASONS
            or not _valid_name(
                signature["domain"],
                domain=True,
            )
            or not _valid_name(
                signature["selector"]
            )
            or (
                signature["algorithm"] is not None
                and _algorithm(
                    signature["algorithm"]
                ) is None
            )
        ):
            raise DKIMEvidenceError(
                "Invalid signature evidence"
            )

        if status == "pass":

            if (
                reason != "signature_verified"
                or signature["domain"] is None
                or signature["selector"] is None
                or signature["algorithm"] not in (
                    "rsa-sha256",
                    "ed25519-sha256",
                )
            ):
                raise DKIMEvidenceError(
                    "Invalid successful signature evidence"
                )

            passing.add(signature["domain"])

        elif reason == "signature_verified":

            raise DKIMEvidenceError(
                "Conflicting signature result"
            )

        statuses.add(status)

    expected_status = next(
        (
            item
            for item in STATUS_ORDER
            if item in statuses
        ),
        "none",
    )

    if (
        value["status"] != expected_status
        or value["passing_domains"] != sorted(passing)
    ):
        raise DKIMEvidenceError(
            "Conflicting DKIM evaluation evidence"
        )


def make_evidence(
    evaluation: DKIMEvaluation,
    *,
    evaluated_at: int,
) -> dict:

    if not isinstance(
        evaluation,
        DKIMEvaluation,
    ):
        raise DKIMEvidenceError(
            "Native DKIM evaluation required"
        )

    value = {
        "version": 1,
        "status": evaluation.status,
        "signature_count": evaluation.signature_count,
        "truncated": evaluation.truncated,
        "message_error": evaluation.message_error,
        "passing_domains": list(
            evaluation.passing_domains
        ),
        "evaluated_at": evaluated_at,
        "signatures": [
            {
                "index": item.index,
                "status": item.status,
                "reason": item.reason,
                "domain": item.domain,
                "selector": item.selector,
                "algorithm": _algorithm(
                    item.algorithm
                ),
            }
            for item in evaluation.signatures
        ],
    }

    validate_evidence(value)

    return value
