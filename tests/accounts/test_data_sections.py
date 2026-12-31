"""Verify every section of Manage Data on real storage and real accounts."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from engine.accounts.models import AccountRole
from engine.accounts.native_data_clearing import CATEGORIES, DataClearing, parse_request
from engine.accounts.native_data_clearing import InvalidRequestError
from engine.data_engine.facade import DataEngineFacade
from engine.data_management.file_stores import registry_lock
from engine.data_management.sections import build_sections
from engine.intelligence.history_clearing import HistoryClearingService
from engine.memory.clearing import SavedMemoryClearingService
from tests.accounts.test_native_data_clearing import NOW, Desk
from tests.accounts.test_native_authentication import environment  # noqa: F401

FILES = "Connected Files"
EARLIER = int(NOW.timestamp()) - 60


class SectionDesk(Desk):
    def __init__(self, environment, root):
        super().__init__(environment, root / "data")
        self.root, self.data = root, root / "data"
        self.old_file.parent.mkdir(parents=True, exist_ok=True)

    def add_line(self, name, **record):
        path = self.data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")

    def add_memory(self, text, owner="local_user"):
        facade = DataEngineFacade(root=self.root).connect()
        facade.store(
            {
                "id": len(self.query.get_all_records()) + 1000,
                "record_id": str(uuid4()),
                "source": "intelligence",
                "category": "memory",
                "data_type": "episodic_memory",
                "value": {"canonical_text": text},
                "unit": "memory",
                "metadata": {"user_id": owner, "created_at": NOW.isoformat()},
            }
        )
        facade.rebuild_index("memory")

    def connect(self, name, owner, when=EARLIER):
        """What the desktop app writes when a file is connected."""
        original = self.root / "home" / name
        original.parent.mkdir(exist_ok=True)
        original.write_text(f"original-{name}")
        stored = self.data / "imports" / name
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_text(f"copy-{name}")

        details = {"user_id": owner, "file_name": name}
        copy = {**details, "stored_path": str(stored)}
        record = {"value": str(stored), "unit": "file_path", "timestamp": when}
        self.add_line(
            "sources.jsonl",
            category="connected_source",
            metadata={**copy, "original_path": str(original)},
            **record,
        )
        self.add_line("records.jsonl", category="data_connection", metadata=copy, **record)
        self.add_line("data_lake/raw/records.jsonl", category="raw", metadata=details, **record)
        return original, stored

    def create_database(self, name, owner=None, source_file=""):
        """What the desktop app writes when a database is created."""
        folder = self.data / "databases" / name
        (folder / "files").mkdir(parents=True)
        (folder / "files" / "table.csv").write_text(f"rows-{name}")
        details = {"database_name": name, "created_at": EARLIER, "source_file": source_file}
        if owner:
            details["user_id"] = owner
        (folder / "database.json").write_text(json.dumps(details))
        self.add_line("records.jsonl", category="database", value=name, metadata=details)
        return folder

    def stored(self):
        """Everything on disk, including backups and indexes."""
        paths = (path for path in self.data.rglob("*") if path.is_file())
        return "".join(path.read_text(encoding="utf-8") for path in paths)

    def _build(self):
        return DataClearing(
            login=self.logins,
            accounts=self.accounts,
            sections=build_sections(self.root, self.query),
            memories=lambda: SavedMemoryClearingService(root=self.root),
        )

    def look(self, user_id, *categories, range_name="all"):
        answer = self.send(
            operation="preview_selection",
            access_token=f"login-of-{user_id}",
            range=range_name,
            categories=list(categories),
        )
        return answer["value"]["categories"]

    def counts(self, user_id, category):
        found = self.look(user_id, category)[category]
        return found["linked"], found["unlinked"]

    def wipe(self, user_id, *categories, unlinked=False, account_id=None, extra=0):
        items = {}
        for category, found in self.look(user_id, *categories).items():
            item = {
                "include_unlinked": unlinked,
                "since": found["since"],
                "until": found["until"],
                "expected": found["linked"] + (found["unlinked"] if unlinked else 0) + extra,
                "token": found["token_with_unlinked" if unlinked else "token"],
            }
            if item["expected"]:
                items[category] = item
        return self.send(
            operation="clear_selection",
            access_token=f"login-of-{user_id}",
            account_id=account_id or user_id,
            items=items,
        )

    def confirm(self, user_id, shown):
        """Confirm an earlier preview of the user's own items."""
        items = {
            category: {
                "include_unlinked": False,
                "since": found["since"],
                "until": found["until"],
                "expected": found["linked"],
                "token": found["token"],
            }
            for category, found in shown.items()
        }
        return self.send(
            operation="clear_selection",
            access_token=f"login-of-{user_id}",
            account_id=user_id,
            items=items,
        )

    def removed(self, *args, **options):
        answer = self.wipe(*args, **options)["value"]
        assert (answer["failed"], answer["not_attempted"]) == ({}, [])
        return answer["removed"]


@pytest.fixture
def desk(environment, tmp_path):  # noqa: F811
    (tmp_path / "data").mkdir()
    return SectionDesk(environment, tmp_path)


def test_a_connected_file_goes_with_its_copy_and_records_but_not_the_original(desk):
    me, other = desk.account("me"), desk.account("other")
    original, stored = desk.connect("mine.csv", me)
    _, theirs = desk.connect("theirs.csv", other)
    database = desk.create_database("kept", me, source_file=str(stored))
    # The registration may already be gone from an earlier, partial clear.
    registry = desk.data / "sources.jsonl"
    registry.write_text(registry.read_text().splitlines(keepends=True)[1])

    assert desk.removed(me, FILES) == {FILES: 1}
    assert original.read_text() == "original-mine.csv"
    assert not stored.exists() and theirs.exists()
    assert "copy-mine.csv" not in desk.stored() and "theirs.csv" in desk.stored()
    assert (database / "files" / "table.csv").read_text() == "rows-kept"
    assert desk.counts(me, FILES) == (0, 0)


def test_a_file_from_before_accounts_is_cleared_with_every_copy(desk):
    me = desk.account("me")
    imported = desk.data / "imports" / "old.py"
    lake = desk.data / "data_lake" / "raw" / "old.py"
    for path in (imported, lake):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old-secret")
    paths = {"original_path": "/home/me/old.py", "stored_path": "data/imports/old.py"}
    desk.add_line("records.jsonl", category="data_connection", timestamp=1, metadata=paths)
    raw = {**paths, "raw_path": str(lake)}
    desk.add_line("data_lake/raw/records.jsonl", category="file", timestamp=1, metadata=raw)
    (imported.parent / "unrecorded.csv").write_text("lost-secret")

    assert desk.counts(me, FILES) == (0, 2)
    assert desk.removed(me, FILES, unlinked=True) == {FILES: 2}
    assert "secret" not in desk.stored() and "old.py" not in desk.stored()


@pytest.mark.parametrize("name", ["home/precious.txt", "data/imports/../../home/precious.txt"])
def test_a_record_can_never_point_clearing_at_another_file(desk, name):
    me = desk.account("me")
    precious = desk.root / "home" / "precious.txt"
    precious.parent.mkdir()
    precious.write_text("precious")
    link = desk.data / "imports" / "link.txt"
    link.parent.mkdir()
    link.symlink_to(precious)
    for path in (name, str(desk.root / name), str(precious), str(link)):
        metadata = {"user_id": me, "stored_path": path, "raw_path": str(precious)}
        desk.add_line("sources.jsonl", category="connected_source", metadata=metadata)

    assert desk.wipe(me, FILES)["ok"]
    assert precious.read_text() == "precious" and not link.is_symlink()
    assert desk.counts(me, FILES) == (0, 0)


def test_a_file_that_two_people_are_named_on_is_kept(desk):
    me, other = desk.account("me"), desk.account("other")
    _, stored = desk.connect("shared.csv", me)
    metadata = {"user_id": other, "stored_path": str(stored)}
    desk.add_line("sources.jsonl", category="connected_source", metadata=metadata)
    assert desk.counts(me, FILES) == (0, 0)


def test_databases_and_saved_records_are_removed(desk):
    me, other = desk.account("me"), desk.account("other")
    mine = desk.create_database("mine", me)
    theirs = desk.create_database("theirs", other)
    old = desk.create_database("old")
    desk.add_line("records.jsonl", category="internet_data", input="looked-up")
    desk.add_line("sensor_records.jsonl", category="motion", value=1)
    desk.add_line("pages/crawled_pages.jsonl", category="crawled_page", value="page")

    assert desk.removed(me, "Stored Data") == {"Stored Data": 1}
    assert not mine.exists() and theirs.exists() and old.exists()
    assert desk.removed(me, "Stored Data", unlinked=True) == {"Stored Data": 4}
    assert not old.exists() and "rows-theirs" in desk.stored()
    assert "looked-up" not in desk.stored()


@pytest.mark.parametrize("section", [FILES, "Stored Data"])
def test_clearing_waits_while_the_desktop_app_adds_data(desk, section):
    me = desk.account("me")
    desk.connect("mine.csv", me)
    desk.create_database("mine", me)
    with ThreadPoolExecutor() as threads:
        with registry_lock(desk.data / "sources.jsonl"):
            clearing = threads.submit(desk.removed, me, section)
            with pytest.raises(TimeoutError):
                clearing.result(timeout=1)
            assert (desk.data / "databases" / "mine").exists()
            assert (desk.data / "imports" / "mine.csv").exists()
        assert clearing.result(timeout=10) == {section: 1}


def test_other_items_are_never_cleared_in_place_of_the_ones_shown(desk):
    me = desk.account("me")
    desk.add_line("paige/tasks.jsonl", user_id=me, question="shown")
    _, stored = desk.connect("mine.csv", me)

    shown = desk.look(me, "History", FILES)
    (desk.data / "paige" / "tasks.jsonl").write_text(
        json.dumps({"user_id": me, "question": "another"}) + "\n"
    )
    assert desk.confirm(me, {"History": shown["History"]})["code"] == "refused"
    stored.write_text("edited")
    assert desk.confirm(me, {FILES: shown[FILES]})["code"] == "refused"
    assert "another" in desk.stored() and stored.read_text() == "edited"


@pytest.mark.parametrize("section", ["History", FILES, "Stored Data"])
def test_what_arrives_after_the_confirmation_stays(desk, monkeypatch, section):
    me = desk.account("me")

    def add(name):
        desk.add_line("paige/tasks.jsonl", user_id=me, question=name)
        desk.connect(f"{name}.csv", me)
        desk.create_database(name, me)

    add("shown")
    confirm = HistoryClearingService.confirm

    def confirm_then_add(service, *args, **options):
        confirmed = confirm(service, *args, **options)
        add("late")
        return confirmed

    monkeypatch.setattr(HistoryClearingService, "confirm", confirm_then_add)
    assert desk.removed(me, section) == {section: 1}
    assert desk.counts(me, section) == (1, 0)
    assert '"late"' in desk.stored() and "copy-late.csv" in desk.stored()
    assert "rows-late" in desk.stored()


def test_a_database_that_changed_after_the_preview_is_kept(desk):
    me = desk.account("me")
    database = desk.create_database("mine", me)
    shown = desk.look(me, "Stored Data")
    (database / "files" / "new.csv").write_text("new")
    assert desk.confirm(me, shown)["code"] == "refused"
    assert (database / "files" / "new.csv").exists()


@pytest.mark.parametrize("folder", ["imports", "databases", "data_lake/raw"])
def test_a_storage_folder_that_leads_elsewhere_is_refused(desk, folder):
    me = desk.account("me")
    outside = desk.root / "home"
    (outside / "folder").mkdir(parents=True)
    precious = (outside / "file.txt", outside / "folder" / "file.txt")
    for path in precious:
        path.write_text("precious")
    link = desk.data / folder
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside)
    desk.add_line(
        "sources.jsonl",
        metadata={"user_id": me, "stored_path": "x", "raw_path": str(link / "file.txt")},
    )

    section = "Stored Data" if folder == "databases" else FILES
    with pytest.raises(RuntimeError, match="leads outside"):
        build_sections(desk.root, desk.query)[section].preview(me, "all")
    assert all(path.read_text() == "precious" for path in precious)


def test_a_copy_that_someone_else_also_uses_stays(desk):
    me, other = desk.account("me"), desk.account("other")
    shared = desk.data / "data_lake" / "raw" / "shared.csv"
    shared.parent.mkdir(parents=True)
    shared.write_text("shared")
    for owner in (me, other):
        stored = f"data/imports/{owner}.csv"
        metadata = {"user_id": owner, "stored_path": stored, "raw_path": str(shared)}
        desk.add_line("sources.jsonl", metadata=metadata)

    assert desk.removed(me, FILES) == {FILES: 1} and shared.exists()
    assert desk.removed(other, FILES) == {FILES: 1} and not shared.exists()


def test_metadata_never_removes_the_last_owner_of_a_database(desk):
    me = desk.account("me")
    database = desk.create_database("mine", me)
    (database / "database.json").write_text("damaged")
    assert desk.counts(me, "Metadata") == (0, 0)
    assert desk.counts(me, "Stored Data") == (1, 0)


def test_an_interruption_is_reported_as_it_happened(desk):
    me = desk.account("me")
    desk.add("my-history", owner=me)
    desk.add_memory("my-memory", me)
    _, stored = desk.connect("mine.csv", me)
    # A real failure: a folder where the copied file should be.
    stored.unlink()
    stored.mkdir()

    answer = desk.wipe(me, "Saved Memories", FILES, "History")["value"]
    assert answer["removed"] == {"Saved Memories": 1}
    assert set(answer["failed"]) == {FILES} and answer["not_attempted"] == ["History"]
    assert "my-memory" not in desk.stored() and "my-history" in desk.stored()
    assert desk.counts(me, FILES) == (1, 0)


def test_the_number_reported_is_the_number_removed(desk):
    me = desk.account("me")
    desk.connect("mine.csv", me)
    assert desk.counts(me, "Metadata") == (2, 0)
    # Clearing the file already takes its details with it.
    assert desk.removed(me, FILES, "Metadata") == {FILES: 1, "Metadata": 0}


def test_metadata_never_removes_the_last_record_of_a_stored_copy(desk):
    me = desk.account("me")
    _, stored = desk.connect("mine.csv", me)
    (desk.data / "sources.jsonl").write_text("")

    assert desk.counts(me, "Metadata") == (0, 0)
    assert desk.counts(me, FILES) == (1, 0)
    assert desk.removed(me, FILES) == {FILES: 1} and not stored.exists()


def test_files_are_left_alone_while_their_registry_is_damaged(desk):
    me = desk.account("me")
    _, stored = desk.connect("mine.csv", me)
    with (desk.data / "sources.jsonl").open("a") as registry:
        registry.write("damaged\n")

    answer = desk.send(
        operation="preview_selection",
        access_token=f"login-of-{me}",
        range="all",
        categories=[FILES],
    )
    assert answer["code"] == "service_unavailable" and stored.exists()


def test_links_are_removed_but_what_they_point_to_stays(desk):
    me = desk.account("me")
    original, stored = desk.connect("mine.csv", me)
    stored.unlink()
    os.link(original, stored)
    outside = original.parent
    database = desk.create_database("mine", me)
    (database / "files" / "folder").symlink_to(outside)
    (database / "file").symlink_to(original)
    (database.parent / "linked").symlink_to(outside)

    desk.removed(me, FILES, "Stored Data", unlinked=True)
    assert original.read_text() == "original-mine.csv"
    assert not stored.exists() and not database.exists()
    assert not (database.parent / "linked").is_symlink()


def test_a_time_range_keeps_older_files(desk):
    me = desk.account("me")
    _, recent = desk.connect("recent.csv", me)
    _, older = desk.connect("older.csv", me, when=EARLIER - 5 * 86400)

    shown = desk.look(me, FILES, range_name="hour")
    assert desk.confirm(me, shown)["value"]["removed"] == {FILES: 1}
    assert older.exists() and not recent.exists()


def test_clearing_metadata_keeps_files_and_databases(desk):
    me = desk.account("me")
    _, stored = desk.connect("mine.csv", me)
    database = desk.create_database("mine", me)

    assert desk.removed(me, "Metadata") == {"Metadata": 3}
    assert stored.exists() and database.exists()
    assert desk.counts(me, FILES) == desk.counts(me, "Stored Data") == (1, 0)


def test_questions_kept_outside_the_data_engine_are_history(desk):
    me = desk.account("me")
    desk.add_line("records.jsonl", category="intelligence", metadata={"question": "secret"})
    for name in ("paige/responses.jsonl", "paige/tasks.jsonl", "memory/memory.jsonl"):
        desk.add_line(name, question="secret")
    assert desk.removed(me, "History", unlinked=True) == {"History": 4}
    assert "secret" not in desk.stored()


def test_memories_without_an_account_need_an_admin(desk):
    me, plain = desk.account("me"), desk.account("plain", role=AccountRole.USER)
    desk.add_memory("old-secret")
    desk.add_memory("my-secret", me)
    desk.add_memory("theirs", plain)

    refused = desk.wipe(plain, "Saved Memories", unlinked=True)
    assert refused["code"] == "refused" and "old-secret" in desk.stored()
    assert desk.removed(me, "Saved Memories", unlinked=True) == {"Saved Memories": 2}
    assert "secret" not in desk.stored() and "theirs" in desk.stored()


def test_everything_clears_together_and_nothing_else_does(desk):
    me = desk.account("me")
    desk.add("mine-secret", owner=me)
    desk.add_memory("mine-secret", me)
    desk.connect("mine-secret.csv", me)
    desk.create_database("mine-secret", me)
    for category in ("account", "generation_artifact", "application_generation"):
        desk.add("kept", owner=me, category=category, data_type="record")
    desk.add_line("security/events.jsonl", value="kept")

    assert set(desk.removed(me, *CATEGORIES)) == set(CATEGORIES)
    assert all(desk.counts(me, category) == (0, 0) for category in CATEGORIES)
    assert "secret" not in desk.stored()
    assert desk.stored().count('"kept"') >= 4


def test_nothing_is_cleared_when_anything_changed_or_the_account_differs(desk):
    me, other = desk.account("me"), desk.account("other")
    desk.add("mine", owner=me)
    _, stored = desk.connect("mine.csv", me)
    desk.add_memory("my-memory", me)

    everything = ("History", FILES, "Saved Memories")
    for options in ({"extra": 1}, {"account_id": other}):
        assert desk.wipe(me, *everything, **options)["code"] == "refused"
    changed = desk.wipe(me, "Saved Memories", extra=1)["value"]
    assert changed["removed"] == {} and "Saved Memories" in changed["failed"]
    assert stored.exists() and "my-memory" in desk.stored()
    assert desk.counts(me, "History") == (1, 0)


@pytest.mark.parametrize(
    "change",
    [
        {"categories": []},
        {"categories": ["Accounts"]},
        {"categories": ["History", "History"]},
        {"categories": [["History"]]},
        {"range": "year"},
        {"user_id": "someone"},
    ],
)
def test_malformed_selections_are_refused(change):
    request = {
        "operation": "preview_selection",
        "access_token": "t",
        "range": "all",
        "categories": ["History"],
    }
    parse_request(json.dumps(request).encode())
    with pytest.raises(InvalidRequestError):
        parse_request(json.dumps({**request, **change}).encode())


@pytest.mark.parametrize(
    "change",
    [
        {"expected": 0},
        {"expected": True},
        {"until": "2026-01-01"},
        {"until": "2026-01-01T00:00:00"},
        {"include_unlinked": 1},
        {"token": None},
        {"password": "p"},
    ],
)
def test_malformed_items_are_refused(change):
    item = {
        "include_unlinked": False,
        "since": None,
        "until": "2026-01-01T00:00:00+00:00",
        "expected": 1,
        "token": "x",
    }

    def request(item):
        body = {"operation": "clear_selection", "access_token": "t", "account_id": "a"}
        return json.dumps({**body, "items": {"History": item}}).encode()

    parse_request(request(item))
    with pytest.raises(InvalidRequestError):
        parse_request(request({**item, **change}))
