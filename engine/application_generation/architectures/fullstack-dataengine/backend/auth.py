"""Accounts and sessions, stored as Data Engine records.

category "account", data_type "credential": username + PBKDF2 hash.
category "account", data_type "session": SHA-256 of the session token.
The plain token is never stored.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from persistence import store

ITERATIONS = 200_000


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS).hex()


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def register(username: str, password: str) -> str:
    username = username.strip()
    if not username or len(username) > 64 or len(password) < 8:
        raise ValueError("Username is required and password needs 8+ characters.")

    def unique(rows: list[dict]) -> None:
        taken = store.current("account", "credential", rows)
        if any(a["username"].casefold() == username.casefold() for a in taken.values()):
            raise ValueError("That username is taken.")

    salt = secrets.token_bytes(16)
    user_id = store.new_id()
    store.append(
        "account",
        "credential",
        {"entity_id": user_id, "username": username, "salt": salt.hex(), "password_hash": _hash(password, salt)},
        guard=unique,
    )
    return user_id


def login(username: str, password: str) -> str:
    accounts = store.current("account", "credential").values()
    account = next((a for a in accounts if a["username"].casefold() == username.strip().casefold()), None)
    if account is None or not hmac.compare_digest(
        _hash(password, bytes.fromhex(account["salt"])), account["password_hash"]
    ):
        raise PermissionError("Wrong username or password.")
    token = secrets.token_urlsafe(32)
    store.append("account", "session", {"entity_id": _token_id(token), "user_id": account["entity_id"]})
    return token


def user_for_token(token: str | None) -> str | None:
    if not token:
        return None
    session = store.current("account", "session").get(_token_id(token))
    return session["user_id"] if session else None


def logout(token: str) -> None:
    session = store.current("account", "session").get(_token_id(token))
    if session:
        store.delete(session)
