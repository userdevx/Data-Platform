"""Persistent one-time verification codes in the Data Engine."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Iterable, Protocol

from engine.accounts.one_time_code import (
    CodePurpose,
    IssuedCode,
    OneTimeCodeService,
    VerificationOutcome,
)
from engine.models import DataRecord


CODE_CATEGORY = "account"
CODE_DATA_TYPE = "one_time_code"


class RecordWriter(Protocol):
    def write(
        self,
        *,
        source: str,
        category: str,
        data_type: str,
        value: Any,
        unit: str,
    ) -> Any: ...


class RecordReader(Protocol):
    def get_all_records(self) -> Iterable[Any]: ...


def _identity(code: IssuedCode) -> IssuedCode:
    return replace(
        code,
        attempts=0,
        used_at=None,
        revoked_at=None,
    )


def _earliest(first, second):
    values = [
        value
        for value in (first, second)
        if value is not None
    ]

    return min(values) if values else None


def _merge(
    current: IssuedCode,
    incoming: IssuedCode,
) -> IssuedCode:
    """Preserve monotonic attempts and terminal verification states."""

    if _identity(current) != _identity(incoming):
        raise ValueError("Conflicting verification code identity")

    return replace(
        current,
        attempts=max(
            current.attempts,
            incoming.attempts,
        ),
        used_at=_earliest(
            current.used_at,
            incoming.used_at,
        ),
        revoked_at=_earliest(
            current.revoked_at,
            incoming.revoked_at,
        ),
    )


class OneTimeCodeRepository:
    def __init__(
        self,
        *,
        writer: RecordWriter,
        reader: RecordReader,
        backend=None,
    ) -> None:
        self._writer = writer
        self._reader = reader
        self._backend = backend

    @classmethod
    def from_backend(cls, backend):
        from engine.data_engine.record_writer import (
            DataEngineRecordWriter,
        )
        from engine.query import QueryService

        query = QueryService(backend)

        return cls(
            writer=DataEngineRecordWriter(
                query_service=query
            ),
            reader=query,
            backend=backend,
        )

    @classmethod
    def from_data_engine(cls):
        from engine.backend import get_backend

        return cls.from_backend(get_backend())

    def save(self, code: IssuedCode) -> IssuedCode:
        self._writer.write(
            source=code.user_id,
            category=CODE_CATEGORY,
            data_type=CODE_DATA_TYPE,
            value=code.to_engine_value(),
            unit="record",
        )

        return code

    def latest(
        self,
        user_id: str,
        purpose: CodePurpose,
    ) -> IssuedCode | None:
        codes = self._current(user_id, purpose)

        return max(
            codes,
            key=lambda code: (
                code.issued_at,
                code.code_id,
            ),
            default=None,
        )

    def issued_since(
        self,
        user_id: str,
        purpose: CodePurpose,
        since: datetime,
    ) -> int:
        return sum(
            1
            for code in self._current(user_id, purpose)
            if code.issued_at >= since
        )

    def _current(
        self,
        user_id: str,
        purpose: CodePurpose,
    ) -> list[IssuedCode]:
        return self._collect(
            self._reader.get_all_records(),
            user_id,
            purpose,
        )

    @staticmethod
    def _collect(
        records,
        user_id,
        purpose,
        *,
        strict=False,
    ):
        versions = {}

        for record in records:
            if not isinstance(record, dict):
                continue

            if (
                record.get("source") != user_id
                or record.get("category") != CODE_CATEGORY
                or record.get("data_type") != CODE_DATA_TYPE
            ):
                continue

            try:
                code = IssuedCode.from_engine_value(
                    record.get("value")
                )
            except ValueError:
                if strict:
                    raise ValueError(
                        "Invalid verification record"
                    ) from None
                continue

            if code.user_id != user_id:
                if strict:
                    raise ValueError(
                        "Verification account mismatch"
                    )
                continue

            if code.purpose is not purpose:
                continue

            current = versions.get(code.code_id)

            versions[code.code_id] = (
                code
                if current is None
                else _merge(current, code)
            )

        return list(versions.values())

    def verify_latest(
        self,
        *,
        user_id: str,
        purpose: CodePurpose,
        candidate: str,
        codes: OneTimeCodeService,
    ) -> tuple[VerificationOutcome, IssuedCode] | None:
        """Verify and persist the outcome under one storage lock."""

        transact = getattr(
            self._backend,
            "transact_records",
            None,
        )

        if not callable(transact):
            raise RuntimeError(
                "Transactional Data Engine storage required"
            )

        if not isinstance(codes, OneTimeCodeService):
            raise TypeError(
                "One-time code service required"
            )

        if (
            not isinstance(user_id, str)
            or not user_id
            or not isinstance(purpose, CodePurpose)
        ):
            raise ValueError(
                "Invalid verification identity"
            )

        if (
            not isinstance(candidate, str)
            or len(candidate) > 64
        ):
            candidate = ""

        def transaction(records):
            available = self._collect(
                records,
                user_id,
                purpose,
                strict=True,
            )

            if not available:
                return None

            current = max(
                available,
                key=lambda code: code.issued_at,
            )

            if sum(
                code.issued_at == current.issued_at
                for code in available
            ) != 1:
                raise ValueError(
                    "Ambiguous verification code"
                )

            outcome, updated = codes.verify(
                current,
                candidate,
                purpose,
            )

            if updated != current:
                record_id = max(
                    (
                        record["id"]
                        for record in records
                        if type(record.get("id")) is int
                    ),
                    default=0,
                ) + 1

                records.append(
                    DataRecord.create(
                        id=record_id,
                        source=updated.user_id,
                        category=CODE_CATEGORY,
                        data_type=CODE_DATA_TYPE,
                        value=updated.to_engine_value(),
                        unit="record",
                    ).to_dict()
                )

            return outcome, updated

        return transact(transaction)
