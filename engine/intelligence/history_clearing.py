"""Count and remove intelligence history that a user is allowed to clear."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.intelligence.history import IntelligenceHistoryWriter
from engine.query import QueryService

Record = dict[str, Any]
Matcher = Callable[[Record], bool]

RANGES: dict[str, timedelta | None] = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(days=7),
    "month": timedelta(days=30),
    "all": None,
}
OWNER_FIELDS = ("user_id", "owner_id", "account_id")
DATE_FIELDS = ("created_at", "timestamp")
REPLACE_ATTEMPTS = 5


class HistoryChangedError(RuntimeError):
    """The history no longer matches the count the user confirmed."""


class HistoryNotClearedError(RuntimeError):
    """Some of the confirmed history is still stored."""


class HistoryStore(Protocol):
    def entries(self) -> list[Record]: ...
    def remove(self, matches: Matcher) -> int: ...


def _sections(record: Record) -> list[Record]:
    """The value, its record, and any metadata attached to either.

    The value comes first because it holds the date of the chat itself. The
    record's own date only says when it was stored.
    """
    found = [record.get("value"), record]
    found += [part.get("metadata") for part in found if isinstance(part, dict)]
    return [part for part in found if isinstance(part, dict)]


def owners_of(record: Record) -> set[str]:
    return {
        str(section[field])
        for section in _sections(record)
        for field in OWNER_FIELDS
        if section.get(field)
    }


def _moment(value: Any) -> datetime | None:
    """A date written as text, or as seconds since 1970 by the desktop app."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc)
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def created_at(record: Record) -> datetime | None:
    for section in _sections(record):
        for field in DATE_FIELDS:
            moment = _moment(section.get(field))
            if moment is not None:
                return moment
    return None


@dataclass(frozen=True)
class HistoryScope:
    """What one confirmed request may remove."""

    user_id: str
    include_unlinked: bool
    since: datetime | None
    until: datetime

    def permits(self, record: Record) -> bool:
        owners = owners_of(record)
        return owners == {self.user_id} or (self.include_unlinked and not owners)

    def in_range(self, record: Record) -> bool:
        moment = created_at(record)
        if moment is None:
            return self.since is None
        return moment <= self.until and (self.since is None or moment >= self.since)

    def matches(self, record: Record) -> bool:
        return self.permits(record) and self.in_range(record)


class DataEngineHistoryStore:
    """Conversation records in the Data Engine."""

    TYPES = frozenset(
        {
            IntelligenceHistoryWriter.USER_INQUIRY,
            IntelligenceHistoryWriter.INTELLIGENCE_RESPONSE,
        }
    )

    def __init__(self, query_service: QueryService) -> None:
        self._query_service = query_service

    def _is_history(self, record: Any) -> bool:
        return (
            isinstance(record, dict)
            and record.get("category") == IntelligenceHistoryWriter.CATEGORY
            and record.get("data_type") in self.TYPES
        )

    def entries(self) -> list[Record]:
        records = self._query_service.get_all_records()
        return [record for record in records if self._is_history(record)]

    def remove(self, matches: Matcher) -> int:
        return self._query_service.delete_records_atomic(
            lambda record: self._is_history(record) and matches(record)
        )


def is_old_chat(record: Record) -> bool:
    return record.get("category") == "intelligence_history"


class JsonlHistoryStore:
    """One kind of entry in a file that holds one JSON entry per line."""

    def __init__(
        self, path: Path, belongs: Matcher = is_old_chat, *, strict: bool = False
    ) -> None:
        self._path = path
        self._belongs = belongs
        self._strict = strict

    def _history_entry(self, line: bytes) -> Record | None:
        try:
            record = json.loads(line)
        except ValueError:
            # A damaged line may name an owner, so a strict file is left alone.
            if self._strict and line.strip():
                raise
            return None
        return record if isinstance(record, dict) and self._belongs(record) else None

    def _lines(self) -> list[bytes]:
        if not self._path.is_file():
            return []
        return self._path.read_bytes().splitlines(keepends=True)

    def entries(self) -> list[Record]:
        found = (self._history_entry(line) for line in self._lines())
        return [record for record in found if record is not None]

    def remove(self, matches: Matcher) -> int:
        for _ in range(REPLACE_ATTEMPTS):
            lines = self._lines()
            kept = []
            for line in lines:
                record = self._history_entry(line)
                if record is None or not matches(record):
                    kept.append(line)
            if len(kept) == len(lines):
                return 0
            if self._replace(kept, expected_size=sum(map(len, lines))):
                return len(lines) - len(kept)
        raise HistoryNotClearedError(f"{self._path.name} is being written")

    def _replace(self, lines: Sequence[bytes], *, expected_size: int) -> bool:
        """Swap in the new contents unless something was appended meanwhile."""
        temporary = self._path.with_name(self._path.name + ".clearing")
        try:
            with temporary.open("wb") as file:
                file.writelines(lines)
                file.flush()
                os.fsync(file.fileno())
            shutil.copymode(self._path, temporary)
            if self._path.stat().st_size != expected_size:
                return False
            os.replace(temporary, self._path)
            return True
        finally:
            temporary.unlink(missing_ok=True)


def _identity(record: Record) -> str:
    text = json.dumps(record, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _token(scope: HistoryScope, records: Sequence[Record]) -> str:
    """Identifies these records, so others can't be cleared in their place."""
    parts = [scope.user_id, str(scope.since), str(scope.until)]
    parts += sorted(map(_identity, records))
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class HistoryClearingService:
    def __init__(
        self,
        *,
        stores: Sequence[HistoryStore],
        writer: DataEngineRecordWriter,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        audit_type: str = "history_cleared",
    ) -> None:
        self._stores = stores
        self._writer = writer
        self._now = now
        self._audit_type = audit_type

    def _entries(self) -> list[Record]:
        return [record for store in self._stores for record in store.entries()]

    def _matching(self, scope: HistoryScope) -> list[Record]:
        return [record for record in self._entries() if scope.matches(record)]

    def preview(self, user_id: str, range_name: str) -> dict[str, Any]:
        until = self._now()
        length = RANGES[range_name]
        since = None if length is None else until - length
        scope = HistoryScope(user_id, True, since, until)

        entries = [record for record in self._entries() if scope.permits(record)]
        matching = [record for record in entries if scope.in_range(record)]
        linked = [record for record in matching if owners_of(record)]
        undated = sum(1 for record in entries if created_at(record) is None)
        return {
            "since": since.isoformat() if since else None,
            "until": until.isoformat(),
            "linked": len(linked),
            "unlinked": len(matching) - len(linked),
            "token": _token(scope, linked),
            "token_with_unlinked": _token(scope, matching),
            "undated_kept": 0 if since is None else undated,
        }

    def confirm(self, scope: HistoryScope, *, expected: int, token: str) -> frozenset[str]:
        """Check that these are still the very items the user was shown."""
        matching = self._matching(scope)
        if len(matching) != expected or _token(scope, matching) != token:
            raise HistoryChangedError
        return frozenset(map(_identity, matching))

    def remove(self, scope: HistoryScope, confirmed: frozenset[str]) -> int:
        """Remove what was confirmed, then prove that it is gone.

        Each item is checked again as it is removed, so anything that was added
        or changed after the confirmation stays.
        """

        def matches(record: Record) -> bool:
            return scope.matches(record) and _identity(record) in confirmed

        removed = sum(store.remove(matches) for store in self._stores)
        if any(map(matches, self._entries())):
            raise HistoryNotClearedError("History is still stored")
        self._writer.write(
            source=scope.user_id,
            category="data_management",
            data_type=self._audit_type,
            value={
                "user_id": scope.user_id,
                "removed": removed,
                "included_unlinked": scope.include_unlinked,
                "since": scope.since.isoformat() if scope.since else None,
                "until": scope.until.isoformat(),
            },
            unit="record",
        )
        return removed
