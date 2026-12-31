"""Desktop requests to preview and clear a logged-in user's data.

Each request carries the access token of a login, never an account. The
messaging server says who it belongs to, so nobody can act on another
account's data, not even by running this module directly.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from engine.accounts.messaging_login import (
    MESSAGING_SERVER,
    LoginRefusedError,
    MessagingLogin,
)
from engine.accounts.models import AccountRole, AccountStatus, UserAccount
from engine.accounts.repository import AccountRepository
from engine.accounts.service import AccountService
from engine.backend import get_backend
from engine.data_management.sections import build_sections
from engine.intelligence.history_clearing import (
    RANGES,
    HistoryChangedError,
    HistoryClearingService,
    HistoryScope,
)
from engine.memory.clearing import MemorySelectionChanged, SavedMemoryClearingService
from engine.query import QueryService

LOGGER = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 16 * 1024
ROOT = Path(__file__).resolve().parents[2]
MEMORIES = "Saved Memories"
# The order they are cleared in. Metadata goes last, because its records say
# who owns the rest.
CATEGORIES = (MEMORIES, "Connected Files", "Stored Data", "History", "Metadata")

Fields = dict[str, type | tuple[type, ...]]
ITEM: Fields = {
    "include_unlinked": bool,
    "since": (str, type(None)),
    "until": str,
    "expected": int,
    "token": str,
}
OPERATIONS: dict[str, Fields] = {
    "preview_selection": {"access_token": str, "range": str, "categories": list},
    "clear_selection": {"access_token": str, "account_id": str, "items": dict},
}

GENERIC_MESSAGE = "Couldn't read or clear your data. Try again."
CHANGED_MESSAGE = (
    "Your data changed, so nothing was cleared. Check the new numbers and try again."
)

INTERRUPTED_MESSAGE = (
    "Stopped partway, so some of it may be gone. Check the new numbers and try again."
)


class InvalidRequestError(ValueError):
    """The request is malformed or contains unexpected fields."""


class ClearingRefusedError(RuntimeError):
    """The request is not allowed. The message is shown to the user."""


class DataClearing:
    def __init__(
        self,
        *,
        login: MessagingLogin,
        accounts: AccountService,
        sections: Mapping[str, HistoryClearingService],
        memories: Callable[[], SavedMemoryClearingService],
    ) -> None:
        self._login = login
        self._accounts = accounts
        self._sections = sections
        self._memories = memories

    def _active_account(self, access_token: str) -> UserAccount:
        try:
            user_id = self._login.user_id(access_token)
        except LoginRefusedError:
            raise ClearingRefusedError("Log in again, then try again.") from None
        self._accounts.rebuild_indexes()
        account = self._accounts.get_account(user_id)
        if account is None or account.status != AccountStatus.ACTIVE:
            raise ClearingRefusedError("This account can't clear data.")
        return account

    def preview_selection(self, request: dict[str, Any]) -> dict[str, Any]:
        account = self._active_account(request["access_token"])
        return {
            "account_id": account.user_id,
            "categories": {
                category: self._preview(account, category, request["range"])
                for category in request["categories"]
            },
        }

    def clear_selection(self, request: dict[str, Any]) -> dict[str, Any]:
        account = self._active_account(request["access_token"])
        # The account ID ties the request to its preview. It proves nothing.
        if account.user_id != request["account_id"]:
            raise ClearingRefusedError("The account changed. Check the numbers and try again.")
        items = request["items"]
        confirmed = self._confirm(account, items)

        removed: dict[str, int] = {}
        ordered = [category for category in CATEGORIES if category in items]
        for position, category in enumerate(ordered):
            try:
                removed[category] = self._remove(
                    account, category, items[category], confirmed.get(category)
                )
            except Exception as error:
                LOGGER.error("%s not cleared: %s", category, type(error).__name__)
                refused = isinstance(error, ClearingRefusedError)
                message = str(error) if refused else INTERRUPTED_MESSAGE
                return {
                    "removed": removed,
                    "failed": {category: message},
                    "not_attempted": ordered[position + 1 :],
                }
        return {"removed": removed, "failed": {}, "not_attempted": []}

    def _preview(self, account: UserAccount, category: str, range_name: str) -> dict[str, Any]:
        service = self._memories() if category == MEMORIES else self._sections[category]
        return {
            **service.preview(account.user_id, range_name),
            "can_clear_unlinked": account.role == AccountRole.ADMIN,
        }

    def _confirm(
        self, account: UserAccount, items: Mapping[str, dict[str, Any]]
    ) -> dict[str, frozenset[str]]:
        """Check everything before anything is removed."""
        unlinked = any(item["include_unlinked"] for item in items.values())
        if unlinked and account.role != AccountRole.ADMIN:
            raise ClearingRefusedError(
                "Only an admin can clear data that isn't linked to an account."
            )
        confirmed = {}
        for category, item in items.items():
            if category == MEMORIES:
                continue  # Its service checks the preview token under its own lock.
            try:
                confirmed[category] = self._sections[category].confirm(
                    _scope(account, item), expected=item["expected"], token=item["token"]
                )
            except HistoryChangedError:
                raise ClearingRefusedError(CHANGED_MESSAGE) from None
        return confirmed

    def _remove(
        self,
        account: UserAccount,
        category: str,
        item: dict[str, Any],
        confirmed: frozenset[str] | None,
    ) -> int:
        if confirmed is not None:
            return self._sections[category].remove(_scope(account, item), confirmed)
        try:
            return self._memories().clear(
                user_id=account.user_id,
                since=item["since"],
                until=item["until"],
                expected=item["expected"],
                token=item["token"],
                include_unlinked=item["include_unlinked"],
            )
        except MemorySelectionChanged:
            raise ClearingRefusedError(CHANGED_MESSAGE) from None


def _scope(account: UserAccount, item: dict[str, Any]) -> HistoryScope:
    return HistoryScope(
        user_id=account.user_id,
        include_unlinked=item["include_unlinked"],
        since=item["since"],
        until=item["until"],
    )


def build_data_clearing() -> DataClearing:
    query_service = QueryService(get_backend())
    repository = AccountRepository(query_service=query_service)

    return DataClearing(
        login=MessagingLogin(server=MESSAGING_SERVER, identities=repository),
        accounts=AccountService(repository=repository),
        sections=build_sections(ROOT, query_service),
        memories=lambda: SavedMemoryClearingService(
            root=ROOT,
            backend_path=query_service.backend.data_file,
        ),
    )


def _moment(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidRequestError("Invalid date") from None
    if moment.tzinfo is None:
        raise InvalidRequestError("Date needs a time zone")
    return moment


def _check_fields(values: dict[str, Any], fields: Fields) -> None:
    if set(values) != set(fields):
        raise InvalidRequestError("Unknown fields")
    for name, expected in fields.items():
        allowed = expected if isinstance(expected, tuple) else (expected,)
        if type(values[name]) not in allowed:
            raise InvalidRequestError(f"Invalid {name}")


def _parse_item(item: Any) -> dict[str, Any]:
    if type(item) is not dict:
        raise InvalidRequestError("Invalid item")
    _check_fields(item, ITEM)
    if item["expected"] < 1:
        raise InvalidRequestError("Nothing to clear")
    since = item["since"]
    return {
        **item,
        "since": None if since is None else _moment(since),
        "until": _moment(item["until"]),
    }


def _check_categories(names: list[Any]) -> None:
    known = all(type(name) is str and name in CATEGORIES for name in names)
    if not names or not known or len(names) != len(set(names)):
        raise InvalidRequestError("Unknown categories")


def parse_request(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_REQUEST_BYTES:
        raise InvalidRequestError("Request too large")
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        raise InvalidRequestError("Request is not valid JSON") from None
    if type(request) is not dict or type(request.get("operation")) is not str:
        raise InvalidRequestError("Unknown operation")
    operation = request["operation"]
    if operation not in OPERATIONS:
        raise InvalidRequestError("Unknown operation")

    fields = OPERATIONS[operation]
    values = {name: value for name, value in request.items() if name != "operation"}
    _check_fields(values, fields)
    if "range" in fields and request["range"] not in RANGES:
        raise InvalidRequestError("Unknown range")
    if operation == "preview_selection":
        _check_categories(request["categories"])
    if operation == "clear_selection":
        _check_categories(list(request["items"]))
        request["items"] = {
            category: _parse_item(item) for category, item in request["items"].items()
        }
    return request


def _failure(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def handle(
    raw: bytes,
    build: Callable[[], DataClearing] = build_data_clearing,
) -> dict[str, Any]:
    try:
        request = parse_request(raw)
        clearing = build()
        run = getattr(clearing, request["operation"])
        return {"ok": True, "value": run(request)}
    except InvalidRequestError:
        return _failure("invalid_request", GENERIC_MESSAGE)
    except ClearingRefusedError as error:
        return _failure("refused", str(error))
    except Exception as error:
        LOGGER.error("Data not cleared: %s", type(error).__name__)
        return _failure("service_unavailable", GENERIC_MESSAGE)


def main() -> int:
    result = handle(sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1))
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
