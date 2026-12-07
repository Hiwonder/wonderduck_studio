import http.client
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.models import http_api
from server import Handler


class FanControlTests(unittest.TestCase):
    def test_fan_settings_and_model_routes_coexist(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            settings_path = Path(folder) / "fan.json"
            fan = SimpleNamespace(
                MAX_THRESHOLD_C=85, MIN_THRESHOLD_C=40, SETTINGS_PATH=settings_path,
                read_settings=lambda: {"always_on": False, "threshold_c": 75},
                validate_settings=lambda command: {"always_on": command["always_on"], "threshold_c": command["threshold_c"]},
            )
            server.supports_fan_control = True
            server.controller = SimpleNamespace(token="test-token")
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                def call(method, path, data=None, workspace="system"):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    headers = {"X-Console-Client": "test", "X-Console-Token": "test-token",
                               "X-Studio-Workspace": workspace, "Content-Type": "application/json"}
                    try:
                        conn.request(method, path, body=None if data is None else json.dumps(data), headers=headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

                with patch.dict(sys.modules, {"exp_b_fan": fan}), \
                        patch.object(Handler, "model_api", return_value=object()), \
                        patch.dict(http_api.POST_ROUTES, {"/api/models/online/check": lambda api, command: {"models": []}}):
                    status, data = call("GET", "/api/fan-control")
                    self.assertEqual((status, data["threshold_c"]), (200, 75))
                    status, data = call("POST", "/api/fan-control", {"always_on": True, "threshold_c": 70})
                    self.assertEqual((status, data["always_on"], data["threshold_c"]), (200, True, 70))
                    self.assertEqual(json.loads(settings_path.read_text()), {"always_on": True, "threshold_c": 70})
                    status, _ = call("POST", "/api/fan-control", {"always_on": True, "threshold_c": 70}, "models")
                    self.assertEqual(status, 403)
                    status, data = call("POST", "/api/models/online/check", {}, "models")
                    self.assertEqual((status, data), (200, {"models": []}))
            finally:
                server.shutdown()
                worker.join()
