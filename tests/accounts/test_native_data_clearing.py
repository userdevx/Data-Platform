"""Verify clearing history, using real storage, accounts and keyring."""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from engine.accounts.messaging_login import LoginRefusedError
from engine.accounts.models import AccountRole, AccountStatus
from engine.accounts.native_data_clearing import DataClearing, handle
from engine.data_engine.record_writer import DataEngineRecordWriter
from engine.intelligence.history import IntelligenceHistoryWriter
from engine.intelligence.history_clearing import (
    DataEngineHistoryStore,
    HistoryClearingService,
    JsonlHistoryStore,
    created_at,
)
from engine.intelligence.models import IntelligenceRequest
from engine.query import QueryService
from engine.storage.json_backend import LocalJsonStorageBackend
from tests.accounts.test_native_authentication import (  # noqa: F401
    environment,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("DATAWORC_TEST_REAL_KEYRING") != "1",
    reason="Requires real keyring integration",
)

NOW = datetime.now(timezone.utc)


class Logins:
    """Who is logged in. The messaging server's part is tested on its own."""

    def __init__(self):
        self.active = {}

    def add(self, user_id):
        self.active[f"login-of-{user_id}"] = user_id

    def user_id(self, access_token):
        if access_token not in self.active:
            raise LoginRefusedError
        return self.active[access_token]


class Desk:
    """One user's data on disk, and the requests the app sends about it."""

    def __init__(self, environment, tmp_path):
        self.accounts = environment[0]
        self.logins = Logins()
        self.path = tmp_path / "records.json"
        self.old_file = tmp_path / "history.jsonl"
        self.query = QueryService(LocalJsonStorageBackend(str(self.path)))
        self.writer = DataEngineRecordWriter(query_service=self.query)

    def account(self, username, role=AccountRole.ADMIN, status=AccountStatus.ACTIVE):
        account = self.accounts.create_account(
            username=username,
            email=f"{username}@example.test",
            role=role,
            status=status,
        )
        self.logins.add(account.user_id)
        return account.user_id

    def add(self, text, *, owner=None, age=timedelta(minutes=5), **changes):
        value = {"inquiry": text, "created_at": (NOW - age).isoformat()}
        if owner:
            value["user_id"] = owner
        record = {
            "source": "application_interface",
            "category": "conversation",
            "data_type": "user_inquiry",
            "value": value,
            "unit": "record",
            **changes,
        }
        self.writer.write(**record)

    def add_old(self, text, category="intelligence_history", **fields):
        with self.old_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"category": category, "text": text, **fields}) + "\n")

    def stored(self):
        """Everything on disk, including the storage backup."""
        return "".join(
            path.read_text(encoding="utf-8")
            for path in self.path.parent.iterdir()
            if path.is_file() and path.name.startswith(("records", "history"))
        )

    def _build(self):
        return DataClearing(
            login=self.logins,
            accounts=self.accounts,
            sections={
                "History": HistoryClearingService(
                    stores=[
                        DataEngineHistoryStore(self.query),
                        JsonlHistoryStore(self.old_file),
                    ],
                    writer=self.writer,
                )
            },
            memories=None,
        )

    def send(self, **request):
        return handle(json.dumps(request).encode(), self._build)

    def ask(self, access_token, range_name="all", **changes):
        return self.send(
            operation="preview_selection",
            access_token=access_token,
            range=range_name,
            categories=["History"],
            **changes,
        )

    def preview(self, user_id, range_name="all"):
        return self.ask(f"login-of-{user_id}", range_name)["value"]["categories"]["History"]

    def clear(self, user_id, preview, *, unlinked=False, access_token=None, **changes):
        item = {
            "include_unlinked": unlinked,
            "since": preview["since"],
            "until": preview["until"],
            "expected": preview["linked"] + (preview["unlinked"] if unlinked else 0),
            "token": preview["token_with_unlinked" if unlinked else "token"],
        }
        answer = self.send(
            operation="clear_selection",
            access_token=f"login-of-{user_id}" if access_token is None else access_token,
            account_id=user_id,
            items={"History": {**item, **changes}},
        )
        if not answer["ok"]:
            return answer
        return {"ok": True, "value": {"removed": answer["value"]["removed"]["History"]}}


@pytest.fixture
def desk(environment, tmp_path):  # noqa: F811
    folder = tmp_path / "data"
    folder.mkdir()
    return Desk(environment, folder)


def test_clears_only_the_users_own_history(desk):
    me, other = desk.account("me"), desk.account("other")
    desk.add("mine-secret", owner=me)
    desk.add("theirs", owner=other)
    desk.add("nobodys")

    preview = desk.preview(me)
    assert (preview["linked"], preview["unlinked"]) == (1, 1)
    assert desk.clear(me, preview) == {"ok": True, "value": {"removed": 1}}

    stored = desk.stored()
    assert "mine-secret" not in stored
    assert "theirs" in stored and "nobodys" in stored


def test_admin_clears_unlinked_history_everywhere_it_is_kept(desk):
    me, other = desk.account("me"), desk.account("other")
    desk.add("unlinked-secret")
    desk.add("theirs", owner=other)
    desk.add("a memory", category="memory", data_type="episodic_memory")
    desk.add_old("old-secret")
    desk.add_old("not history", category="something_else")

    preview = desk.preview(me)
    assert preview["unlinked"] == 2
    assert desk.clear(me, preview, unlinked=True)["value"] == {"removed": 2}

    stored = desk.stored()
    assert "secret" not in stored
    assert all(text in stored for text in ("theirs", "a memory", "not history"))
    assert desk.preview(me)["unlinked"] == 0


def test_a_user_who_is_not_an_admin_cannot_clear_unlinked_history(desk):
    me = desk.account("me", role=AccountRole.USER)
    desk.add("nobodys")

    preview = desk.preview(me)
    assert preview["can_clear_unlinked"] is False
    assert desk.clear(me, preview, unlinked=True)["code"] == "refused"
    assert "nobodys" in desk.stored()


def test_a_record_naming_someone_else_is_never_cleared(desk):
    me, other = desk.account("me"), desk.account("other")
    value = {"user_id": me, "metadata": {"user_id": other}}
    desk.add("shared", value=value)

    preview = desk.preview(me)
    assert (preview["linked"], preview["unlinked"]) == (0, 0)


def test_time_range_keeps_older_and_undated_history(desk):
    me = desk.account("me")
    desk.add("recent", owner=me)
    desk.add("yesterday", owner=me, age=timedelta(hours=20))
    desk.add_old("undated", user_id=me)

    preview = desk.preview(me, "hour")
    assert (preview["linked"], preview["undated_kept"]) == (1, 1)
    assert desk.clear(me, preview)["value"] == {"removed": 1}
    assert desk.preview(me)["linked"] == 2
    assert "yesterday" in desk.stored() and "undated" in desk.stored()


def test_the_storage_date_is_used_when_a_chat_has_none(desk):
    chat = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stored = datetime(2026, 2, 1, tzinfo=timezone.utc)
    record = {"timestamp": stored.isoformat(), "value": {"inquiry": "text"}}

    assert created_at(record) == stored
    record["value"]["created_at"] = chat.isoformat()
    assert created_at(record) == chat


def test_a_disabled_or_unknown_account_clears_nothing(desk):
    me = desk.account("me")
    disabled = desk.account("disabled", status=AccountStatus.DISABLED)
    desk.add("theirs", owner=disabled)
    preview = desk.preview(me)

    for user_id in (disabled, "user_" + "0" * 32):
        assert desk.clear(user_id, preview, expected=1)["code"] == "refused"
    assert "theirs" in desk.stored()


@pytest.mark.parametrize("token", ["", "made-up", "login-of-"])
def test_nothing_is_counted_or_cleared_without_a_login(desk, token):
    me = desk.account("me")
    desk.add("mine", owner=me)

    counted = desk.ask(token)
    cleared = desk.clear(me, desk.preview(me), access_token=token)
    assert (counted["code"], cleared["code"]) == ("refused", "refused")
    assert "mine" in desk.stored()


def test_a_request_cannot_choose_the_account(desk):
    me, other = desk.account("me"), desk.account("other")
    desk.add("theirs", owner=other)

    named = desk.ask(f"login-of-{me}", user_id=other)
    assert named["code"] == "invalid_request"
    assert desk.clear(me, desk.preview(other))["code"] == "refused"
    assert "theirs" in desk.stored()


def test_nothing_is_cleared_when_the_count_no_longer_matches(desk):
    me = desk.account("me")
    desk.add("mine", owner=me)

    result = desk.clear(me, desk.preview(me), expected=5)
    assert result["code"] == "refused"
    assert "mine" in desk.stored()


def test_a_message_sent_after_the_preview_is_kept(desk):
    me = desk.account("me")
    desk.add("before", owner=me)
    preview = desk.preview(me)
    desk.add("after", owner=me, age=timedelta(minutes=-5))

    assert desk.clear(me, preview)["value"] == {"removed": 1}
    assert "after" in desk.stored()


def test_new_history_is_still_saved_with_unique_ids(desk):
    me = desk.account("me")
    for number in range(4):
        desk.add(f"entry-{number}", owner=me if number < 3 else None)
    assert desk.clear(me, desk.preview(me))["value"] == {"removed": 3}

    history = IntelligenceHistoryWriter(root=desk.path.parent, query_service=desk.query)
    for number in range(4):
        history.write_inquiry(
            IntelligenceRequest.create(
                question=f"Question {number}?",
                source="application_interface",
                metadata={},
            )
        )

    ids = [record["id"] for record in desk.query.get_all_records()]
    assert len(ids) == len(set(ids)) == 6
    assert desk.preview(me)["unlinked"] >= 1


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b'{"operation":"preview","access_token":"t","range":"all"}',
        b'{"operation":"clear","access_token":"t","expected":1}',
        b" " * (16 * 1024 + 1),
    ],
)
def test_malformed_request_never_opens_storage(raw):
    def build():
        raise AssertionError("storage was opened")

    assert handle(raw, build)["code"] == "invalid_request"
