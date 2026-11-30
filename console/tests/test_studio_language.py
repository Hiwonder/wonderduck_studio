import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.system.runtime_config import StudioLanguageStore
from server import Handler


class StudioLanguageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "language.json"
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.studio = True
        server.controller = SimpleNamespace(token="session")
        server.studio_language = StudioLanguageStore(self.path)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/api/language"

    def call(self, data=None, *, authenticated=False):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers.update({"X-Console-Token": "session", "X-Console-Client": "test"})
        request = Request(self.url, headers=headers,
                          data=None if data is None else json.dumps(data).encode())
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    def test_language_can_be_queried_and_survives_restarting_the_store(self):
        self.assertEqual(self.call(), {"language": "zh", "configured": False})
        self.assertEqual(self.call({"language": "en"}, authenticated=True),
                         {"language": "en", "configured": True})
        self.assertEqual(self.call(), StudioLanguageStore(self.path).snapshot())
        self.assertEqual(self.call({"language": "zh", "if_unset": True}, authenticated=True),
                         {"language": "en", "configured": True})

    def test_language_requires_a_session_to_write(self):
        with self.assertRaises(HTTPError) as failure:
            self.call({"language": "en"})
        with failure.exception as response:
            self.assertEqual(response.code, 403)
            self.assertEqual(json.load(response)["code"], "invalid_session")
        self.assertFalse(self.path.exists())

    def test_language_rejects_unsupported_values(self):
        with self.assertRaises(HTTPError) as failure:
            self.call({"language": "fr"}, authenticated=True)
        with failure.exception as response:
            self.assertEqual(response.code, 400)
        self.assertFalse(self.path.exists())
