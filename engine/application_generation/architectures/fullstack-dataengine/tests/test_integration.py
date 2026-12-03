"""End-to-end tests: real server, real API, real Data Engine store.

Each test starts backend/server.py as a separate process with its own
temporary Data Engine store, so nothing outside the temporary directory
is written. The persistence test stops the server and starts a new one
on the same store to prove that the data survived.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_ID = "app-under-test"
DATA_ENGINE_FIELDS = {"id", "source", "category", "data_type", "value", "unit", "created_at", "updated_at"}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    def __init__(self, data_dir: str) -> None:
        self.port = free_port()
        environment = {
            **os.environ,
            "APP_DATA_DIR": data_dir,
            "APP_PORT": str(self.port),
            "APP_ID": APP_ID,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "backend" / "server.py")],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("Server exited: " + (self.process.stdout.read() if self.process.stdout else ""))
            try:
                if self.call("GET", "/api/health")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError("Server did not start")

    def call(self, method, path, body=None, token=None, raw=False):
        data = body if raw else (None if body is None else json.dumps(body).encode())
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None and not raw:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = response.read()
                if response.headers.get("Content-Type") == "application/json":
                    return response.status, json.loads(payload or b"null")
                return response.status, payload
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"null")

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=15)
        if self.process.stdout:
            self.process.stdout.close()


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.server = Server(self.data.name)

    def tearDown(self):
        self.server.stop()
        self.data.cleanup()

    def account(self, name="ana", password="correct horse"):
        self.assertEqual(self.server.call("POST", "/api/auth/register", {"username": name, "password": password})[0], 201)
        status, body = self.server.call("POST", "/api/auth/login", {"username": name, "password": password})
        self.assertEqual(status, 200)
        return body["token"]

    def stored_records(self):
        return json.loads((Path(self.data.name) / "records.json").read_text(encoding="utf-8"))

    def test_api_requires_sign_in(self):
        self.assertEqual(self.server.call("GET", "/api/records")[0], 401)
        self.assertEqual(self.server.call("GET", "/api/files")[0], 401)
        self.assertEqual(self.server.call("POST", "/api/auth/login", {"username": "x", "password": "wrong pass"})[0], 401)

    def test_invalid_input_is_rejected(self):
        token = self.account()
        self.assertEqual(self.server.call("POST", "/api/auth/register", {"username": "ana", "password": "another pw"})[0], 400)
        self.assertEqual(self.server.call("POST", "/api/records", {"category": "fitness"}, token)[0], 400)
        self.assertEqual(self.server.call("POST", "/api/records", {"category": "account", "data_type": "x", "value": 1}, token)[0], 400)
        self.assertEqual(self.server.call("POST", "/api/records", {"category": "Bad Name", "data_type": "x", "value": 1}, token)[0], 400)
        self.assertEqual(self.server.call("PUT", "/api/files/..%2Fescape", b"data", token, raw=True)[0], 400)

    def test_records_and_files_persist_across_restart(self):
        token = self.account()
        kept = {"category": "fitness", "data_type": "distance", "value": 3.1, "unit": "mi"}
        status, created = self.server.call("POST", "/api/records", kept, token)
        self.assertEqual(status, 201)
        status, removed = self.server.call("POST", "/api/records", {**kept, "value": 9.9}, token)
        self.assertEqual(status, 201)
        self.assertEqual(self.server.call("DELETE", f"/api/records/{removed['entity_id']}", token=token)[0], 200)
        image = b"\xff\xd8\xff image bytes"
        status, upload = self.server.call("PUT", "/api/files/photo.jpg", image, token, raw=True)
        self.assertEqual(status, 201)

        self.server.stop()
        self.server = Server(self.data.name)

        status, records = self.server.call("GET", "/api/records", token=token)
        self.assertEqual(status, 200, "session must survive the restart")
        self.assertEqual(
            [(r["entity_id"], r["category"], r["data_type"], r["content"], r["unit"]) for r in records],
            [(created["entity_id"], "fitness", "distance", 3.1, "mi")],
        )
        status, files = self.server.call("GET", "/api/files", token=token)
        self.assertEqual([f["sha256"] for f in files], [upload["sha256"]])
        status, body = self.server.call("GET", f"/api/files/{upload['entity_id']}", token=token)
        self.assertEqual((status, body), (200, image))

    def test_data_engine_store_is_authoritative(self):
        token = self.account(password="secret-password-1")
        self.server.call("POST", "/api/records", {"category": "message", "data_type": "text", "value": "hello", "unit": "record"}, token)
        sys.path.insert(0, str(ROOT / "persistence" / "vendor"))
        from engine.validation import validate_record

        stored = self.stored_records()
        self.assertGreaterEqual(len(stored), 3)
        for record in stored:
            self.assertEqual(set(record), DATA_ENGINE_FIELDS)
            self.assertTrue(validate_record(record))
            self.assertEqual(record["source"], APP_ID)
        raw = json.dumps(stored)
        self.assertNotIn("secret-password-1", raw)
        self.assertNotIn(token, raw)
        self.assertEqual(
            {(r["category"], r["data_type"]) for r in stored},
            {("account", "credential"), ("account", "session"), ("message", "text")},
        )
        # The Data Engine store (plus its own lock and backup) is the only state on disk.
        on_disk = {p.name for p in Path(self.data.name).iterdir()}
        self.assertTrue(on_disk <= {"records.json", "records.json.lock", "records.json.backup", "uploads"}, on_disk)

    def test_users_are_isolated(self):
        ana = self.account("ana")
        ben = self.account("ben")
        _, record = self.server.call("POST", "/api/records", {"category": "message", "data_type": "text", "value": "private"}, ana)
        self.assertEqual(self.server.call("GET", "/api/records", token=ben)[1], [])
        self.assertEqual(self.server.call("DELETE", f"/api/records/{record['entity_id']}", token=ben)[0], 404)
        self.assertEqual(len(self.server.call("GET", "/api/records", token=ana)[1]), 1)

    def test_sign_out_ends_the_session(self):
        token = self.account()
        self.assertEqual(self.server.call("POST", "/api/auth/logout", token=token)[0], 200)
        self.assertEqual(self.server.call("GET", "/api/records", token=token)[0], 401)

    def test_frontend_is_served_as_modules(self):
        status, page = self.server.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'type="module"', page)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.server.port}/src/api.js", timeout=20) as response:
            self.assertEqual(response.headers["Content-Type"], "text/javascript")
            self.assertNotIn(b"localStorage", response.read())


if __name__ == "__main__":
    unittest.main()
