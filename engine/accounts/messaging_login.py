"""Confirm which account a login belongs to by asking the messaging server.

Callers present the access token of a login. The account always comes from the
server's answer, so a request can never choose whose data it acts on.
"""

from __future__ import annotations

import json
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# Fixed on purpose: a server chosen by the caller could vouch for anyone.
MESSAGING_SERVER = "http://127.0.0.1:8008"
WHOAMI = "/_matrix/client/v3/account/whoami"
TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 64 * 1024
REFUSED = frozenset({401, 403})


class LoginRefusedError(RuntimeError):
    """The access token doesn't belong to a current DataWorc login."""


class IdentityLookup(Protocol):
    def resolve_matrix_identity(self, matrix_user_id: str) -> Any: ...


class _NoRedirect(HTTPRedirectHandler):
    """Never pass a login on to another address."""

    def redirect_request(self, *_: Any) -> None:
        return None


class MessagingLogin:
    def __init__(self, *, server: str, identities: IdentityLookup) -> None:
        self._url = server.rstrip("/") + WHOAMI
        self._identities = identities
        # The server is local, so a system proxy must never see the token.
        self._opener = build_opener(ProxyHandler({}), _NoRedirect)

    def _matrix_user_id(self, access_token: str) -> str:
        if not access_token or not access_token.isascii() or not access_token.isprintable():
            raise LoginRefusedError
        request = Request(
            self._url, headers={"Authorization": f"Bearer {access_token}"}
        )
        try:
            with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                answer = json.loads(response.read(MAX_RESPONSE_BYTES))
        except HTTPError as error:
            if error.code in REFUSED:
                raise LoginRefusedError from None
            raise
        name = answer.get("user_id") if isinstance(answer, dict) else None
        if not isinstance(name, str) or not name:
            raise LoginRefusedError
        return name

    def user_id(self, access_token: str) -> str:
        identity = self._identities.resolve_matrix_identity(
            self._matrix_user_id(access_token)
        )
        if identity is None:
            raise LoginRefusedError
        return identity.user_id
