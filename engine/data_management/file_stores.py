"""Connected files and databases: DataWorc's own copies and their records.

Records also name the user's original file. Nothing here ever opens, changes
or removes it: only paths inside DataWorc's own folders are touched.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from engine.intelligence.history_clearing import (
    HistoryStore,
    JsonlHistoryStore,
    Matcher,
    Record,
    created_at,
    owners_of,
)

PLACEHOLDER = ".gitkeep"
DATABASE_DETAILS = "database.json"


def _own_folder(root: Path, name: str) -> Path:
    """A DataWorc folder. A link that leads anywhere else is refused."""
    folder = root.resolve() / "data" / name
    if folder.resolve() != folder:
        raise RuntimeError(f"data/{name} leads outside DataWorc")
    return folder


@contextmanager
def registry_lock(registry: Path) -> Iterator[None]:
    """The lock that the desktop app holds while it adds a file or database."""
    with registry.with_name(registry.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _metadata(record: Record) -> Record:
    metadata = record.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _state(path: Path) -> list[object]:
    """What changes when the file is replaced or edited."""
    if not os.path.lexists(path):
        return [str(path)]
    status = path.lstat()
    return [str(path), status.st_ino, status.st_size, status.st_mtime_ns]


def _contents(folder: Path) -> list[list[object]]:
    """The state of everything in a folder, without following links."""
    found = [_state(folder)]
    for parent, folders, files in os.walk(folder):
        found += [_state(Path(parent) / name) for name in (*folders, *files)]
    return sorted(found, key=str)


def _summary(records: Iterable[Record], path: Path) -> Record:
    """One item with everyone who is named as its owner, and its date."""
    records = list(records)
    owners = sorted({owner for record in records for owner in owners_of(record)})
    dates = [moment for moment in map(created_at, records) if moment]
    summary: Record = {"item": str(path)}
    if dates:
        summary["timestamp"] = min(dates).timestamp()
    elif path.exists():
        summary["timestamp"] = path.stat().st_mtime
    # An item named by several people belongs to none of them alone.
    if owners:
        summary["user_id"] = "+".join(owners)
    return summary


@dataclass
class _Connection:
    """A connected file: DataWorc's copies of it and the records about it."""

    copies: set[Path] = field(default_factory=set)
    records: list[Record] = field(default_factory=list)

    def summary(self, key: str) -> Record:
        states = [_state(copy) for copy in sorted(self.copies)]
        return {**_summary(self.records, Path(key)), "copies": states}


class ConnectedFiles:
    def __init__(
        self,
        *,
        root: Path,
        registry: Path,
        records: Sequence[HistoryStore],
    ) -> None:
        self._root = root.resolve()
        self._registry = registry
        self._connected = JsonlHistoryStore(registry, lambda _: True, strict=True)
        self._records = [self._connected, *records]

    @property
    def _imports(self) -> Path:
        return _own_folder(self._root, "imports")

    @property
    def _folders(self) -> tuple[Path, Path]:
        return self._imports, _own_folder(self._root, "data_lake/raw")

    def _own_path(self, name: str) -> Path | None:
        """The path, if it is directly inside one of DataWorc's folders."""
        if not name:
            return None
        path = self._root / name
        path = path.parent.resolve() / path.name
        return path if path.parent in self._folders and path.name != ".." else None

    def _key(self, record: Record) -> str:
        """What the records about one connected file have in common."""
        name = _text(_metadata(record).get("stored_path"))
        if not name and record.get("unit") == "file_path":
            name = _text(record.get("value"))
        return str(self._own_path(name) or name)

    def _copies(self, record: Record) -> set[Path]:
        names = (self._key(record), _text(_metadata(record).get("raw_path")))
        return {path for path in map(self._own_path, names) if path is not None}

    def _connections(self) -> dict[str, _Connection]:
        found: dict[str, _Connection] = {}
        for store in self._records:
            for record in store.entries():
                key = self._key(record)
                if key:
                    connection = found.setdefault(key, _Connection())
                    connection.copies |= self._copies(record)
                    connection.records.append(record)

        known = {path for connection in found.values() for path in connection.copies}
        for path in self._imports.iterdir() if self._imports.is_dir() else ():
            if path.is_file() and path.name != PLACEHOLDER and path not in known:
                found[str(path)] = _Connection(copies={path})
        return found

    def entries(self) -> list[Record]:
        return [connection.summary(key) for key, connection in self._connections().items()]

    def only_known_from(self) -> Matcher:
        """Matches records that alone say where a copy is, or whose it is."""
        copies: dict[str, set[Path]] = {}
        owners: dict[str, set[str]] = {}
        for record in self._connected.entries():
            key = self._key(record)
            copies.setdefault(key, set()).update(self._copies(record))
            owners.setdefault(key, set()).update(owners_of(record))

        def matches(record: Record) -> bool:
            key = self._key(record)
            stored = {path for path in self._copies(record) if path.exists()}
            known = stored <= copies.get(key, set())
            return bool(stored) and not (known and owners_of(record) <= owners.get(key, set()))

        return matches

    def remove(self, matches: Matcher) -> int:
        with registry_lock(self._registry):
            return self._remove(matches)

    def _remove(self, matches: Matcher) -> int:
        # The files go first: if this stops early, the records still say whose
        # they were, and clearing again finishes the job.
        connections = self._connections()
        gone = {key for key, found in connections.items() if matches(found.summary(key))}
        # A copy that another connection also uses stays.
        used = {
            path for key, found in connections.items() if key not in gone for path in found.copies
        }
        for key in gone:
            for copy in connections[key].copies - used:
                copy.unlink(missing_ok=True)
        for store in self._records:
            store.remove(lambda record: self._key(record) in gone)
        return len(gone)


class SpareDetails:
    """Records that can go while the files or databases they describe stay.

    The last record that leads to one of them, or to its owner, isn't spare.
    It goes when the file or database itself is cleared.
    """

    def __init__(
        self, *, about: ConnectedFiles | Databases, records: HistoryStore
    ) -> None:
        self._about = about
        self._records = records

    def entries(self) -> list[Record]:
        needed = self._about.only_known_from()
        return [record for record in self._records.entries() if not needed(record)]

    def remove(self, matches: Matcher) -> int:
        needed = self._about.only_known_from()
        return self._records.remove(lambda record: matches(record) and not needed(record))


class Databases:
    """Database folders, with the records of their creation."""

    def __init__(self, *, root: Path, registry: Path, records: HistoryStore) -> None:
        self._root = root
        self._registry = registry
        self._records = records

    @staticmethod
    def _name(record: Record) -> str:
        return _text(_metadata(record).get("database_name")) or _text(record.get("value"))

    def _details(self, path: Path) -> Record:
        try:
            details = json.loads((path / DATABASE_DETAILS).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return details if isinstance(details, dict) else {}

    def _found(self) -> dict[Path, Record]:
        folder = _own_folder(self._root, "databases")
        if not folder.is_dir():
            return {}
        records = self._records.entries()
        found = {}
        for path in folder.iterdir():
            if path.is_dir():
                details = self._details(path)
                about = [record for record in records if self._name(record) == path.name]
                summary = _summary([details, *about] if details else about, path)
                found[path] = {**summary, "contents": _contents(path)}
        return found

    def only_known_from(self) -> Matcher:
        """Matches records that alone say whose a database is."""
        folder = _own_folder(self._root, "databases")

        def matches(record: Record) -> bool:
            name = self._name(record)
            path = folder / name
            if not name or path.parent != folder or not path.is_dir():
                return False
            return not owners_of(record) <= owners_of({"metadata": self._details(path)})

        return matches

    def entries(self) -> list[Record]:
        return list(self._found().values())

    def _delete(self, path: Path) -> None:
        if path.is_symlink():
            path.unlink()
            return
        # The details go last, because they say whose database this is.
        for part in sorted(path.iterdir(), key=lambda part: part.name == DATABASE_DETAILS):
            if part.is_dir() and not part.is_symlink():
                shutil.rmtree(part)
            else:
                part.unlink()
        path.rmdir()

    def remove(self, matches: Matcher) -> int:
        with registry_lock(self._registry):
            return self._remove(matches)

    def _remove(self, matches: Matcher) -> int:
        gone = set()
        for path, item in self._found().items():
            if matches(item):
                self._delete(path)
                gone.add(path.name)
        self._records.remove(lambda record: self._name(record) in gone)
        return len(gone)
