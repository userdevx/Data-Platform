"""Verify that an account is only ever taken from the messaging server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from engine.accounts.messaging_login import LoginRefusedError, MessagingLogin
from engine.accounts.native_data_clearing import handle

ANSWERS = {
    "good": (200, {"user_id": "@me:example.test"}),
    "unbound": (200, {"user_id": "@stranger:example.test"}),
    "nameless": (200, {}),
    "broken": (500, {}),
    "moved": (302, {}),
}


class Accounts:
    def resolve_matrix_identity(self, matrix_user_id):
        if matrix_user_id == "@me:example.test":
            return SimpleNamespace(user_id="user_me")
        return None


class Server(BaseHTTPRequestHandler):
    paths = []

    def do_GET(self):
        self.paths.append(self.path)
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        status, body = ANSWERS.get(token, (401, {"errcode": "M_UNKNOWN_TOKEN"}))
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/elsewhere")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *_):
        """Keep requests out of the test output."""


@pytest.fixture
def login():
    Server.paths.clear()
    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    yield MessagingLogin(server=address, identities=Accounts())
    server.shutdown()
    server.server_close()


def test_the_account_comes_from_the_server(login):
    assert login.user_id("good") == "user_me"


@pytest.mark.parametrize(
    "token", ["", "wrong", "unbound", "nameless", "good\r\nX-Other: 1", "gööd"]
)
def test_anything_but_a_current_login_is_refused(login, token):
    with pytest.raises(LoginRefusedError):
        login.user_id(token)


def test_a_server_problem_is_not_a_refusal_or_a_login(login):
    with pytest.raises(HTTPError):
        login.user_id("broken")
    unreachable = MessagingLogin(server="http://127.0.0.1:1", identities=Accounts())
    with pytest.raises(URLError):
        unreachable.user_id("good")


def test_a_login_is_never_passed_on_to_another_address(login):
    with pytest.raises(HTTPError):
        login.user_id("moved")
    assert "/elsewhere" not in Server.paths


def test_the_caller_cannot_choose_the_server(login, monkeypatch):
    fake = login._url.split("/_matrix")[0]
    monkeypatch.setenv("MESSAGING_MATRIX_BASE_URL", fake)
    request = {"operation": "preview", "access_token": "good", "range": "all"}
    assert not handle(json.dumps(request).encode())["ok"]
    assert Server.paths == []
