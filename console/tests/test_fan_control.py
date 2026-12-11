import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import server as server_module
from app.models import http_api
from server import Handler


ROOT = Path(__file__).resolve().parents[4]


class FanControlTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = Path(folder.name)
        self.settings = directory / "fan.json"
        self.config = directory / "fan-control.json"
        self.version = directory / "device-version.json"
        self.version.write_text('{"hardware_version":"1.0.1"}', encoding="utf-8")
        self.config.write_text(json.dumps({
            "backend": "gpio",
            "settings": str(self.settings),
            "thermal_types": ["soc-thermal"],
            "gpio": {"chip": "/dev/gpiochip2", "line": 19, "active_high": True},
        }), encoding="utf-8")
        patcher = patch.multiple(server_module, FAN_CONTROL_CONFIG=self.config, DEVICE_VERSION_FILE=self.version)
        patcher.start()
        self.addCleanup(patcher.stop)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.studio = True
        server.controller = SimpleNamespace(token="session", demo=False)
        server.robot_root = ROOT
        server.supports_fan_control = server_module.supports_fan_control(ROOT)
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.opener = build_opener(ProxyHandler({}))

    def call(self, data=None, *, path="/api/fan-control", workspace="system"):
        headers = {"Content-Type": "application/json"}
        if data is not None:
            headers.update({
                "X-Console-Token": "session",
                "X-Console-Client": "test",
                "X-Studio-Workspace": workspace,
            })
        request = Request(self.url + path, headers=headers,
                          data=None if data is None else json.dumps(data).encode())
        with self.opener.open(request, timeout=2) as response:
            return json.load(response)

    def test_stale_fan_configuration_cannot_enable_rk3566_hardware_1_0_0(self):
        self.version.write_text('{"hardware_version":"1.0.0","image_version":"1.0.1"}', encoding="utf-8")
        self.server.supports_fan_control = server_module.supports_fan_control(ROOT)
        self.assertFalse(self.server.supports_fan_control)
        with self.assertRaises(HTTPError) as failure:
            self.call()
        with failure.exception as response:
            self.assertEqual(response.code, 404)

    def test_reads_and_writes_the_shared_policy_file(self):
        self.assertEqual(self.call(), {
            "always_on": False,
            "threshold_c": 75,
            "min_threshold_c": 40,
            "max_threshold_c": 85,
        })
        self.assertEqual(self.call({"always_on": True, "threshold_c": 70}), {
            "always_on": True,
            "threshold_c": 70,
            "min_threshold_c": 40,
            "max_threshold_c": 85,
        })
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")),
                         {"always_on": True, "threshold_c": 70})

    def test_rejects_invalid_threshold_without_writing(self):
        with self.assertRaises(HTTPError) as failure:
            self.call({"always_on": False, "threshold_c": 30})
        with failure.exception as response:
            self.assertEqual(response.code, 400)
        self.assertFalse(self.settings.exists())

    def test_fan_settings_and_model_routes_coexist(self):
        with self.assertRaises(HTTPError) as failure:
            self.call({"always_on": True, "threshold_c": 70}, workspace="models")
        with failure.exception as response:
            self.assertEqual(response.code, 403)
        with patch.object(Handler, "model_api", return_value=object()), patch.dict(
            http_api.POST_ROUTES, {"/api/models/online/check": lambda api, command: {"models": []}}
        ):
            self.assertEqual(self.call({}, path="/api/models/online/check", workspace="models"), {"models": []})
