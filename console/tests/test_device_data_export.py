from pathlib import Path
from types import SimpleNamespace
from http.server import ThreadingHTTPServer
import http.client
import json
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app.actions.action_documents import ActionDocuments
from app.system import device_data
from server import Handler


class DeviceDataExportTests(unittest.TestCase):
    def test_snapshot_contains_settings_tof_and_existing_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actions = ActionDocuments(root / "actions")
            actions.directory.mkdir()
            content = "# format=hiwonder-servo-studio-action-csv-v3\n# action_id=1\n# frame_count=1\n# layout_scale=100\n# layout_servo:20=0,0\nduration_ms,servo:20\n1000,2048\n"
            # Use the repository's parser to check actual action format.
            actions.handle({"operation": "parse", "content": content})
            (actions.directory / "rest.csv").write_text(content, encoding="utf-8")
            actions.offset_directory.mkdir()
            (actions.offset_directory / "servo.csv").write_text("servo offsets", encoding="utf-8")
            server = SimpleNamespace(controller=SimpleNamespace(path="/robot.sock"),
                                     network_announcement=Mock(), mouth_audio=Mock(),
                                     auxiliary_imu=None, action_documents=actions)
            server.network_announcement.snapshot.return_value = {"enabled": True}
            server.mouth_audio.snapshot.return_value = {"enabled": False}
            settings = {kind: {} for kind in device_data.SETTINGS}
            with patch.object(device_data, "CALIBRATION_ROOT", root), \
                    patch.object(device_data, "export_settings", return_value=settings), \
                    patch.object(device_data, "query_robotd", return_value={"robot.getTofOffset": {"offset_mm": -12}}):
                items = device_data.snapshot(server)["items"]
            kinds = {item["kind"] for item in items}
            self.assertTrue(device_data.SETTINGS <= kinds)
            self.assertTrue({"network-announcement", "mouth-audio", "tof-calibration", "action"} <= kinds)
            self.assertNotIn("servo-offsets", kinds)
            self.assertEqual(next(item["content"] for item in items if item["kind"] == "action"), content)

    def test_tof_import_rejects_invalid_values_before_rpc(self):
        server = SimpleNamespace(controller=SimpleNamespace(path="/robot.sock"))
        with patch.object(device_data, "query_robotd", return_value={"robot.setTofOffset": {"accepted": True}}) as query:
            self.assertEqual(device_data.apply(server, "tof-calibration", "", '{"offset_mm": -12}'), {"applied": True})
            self.assertEqual(query.call_args.args[1], (("robot.setTofOffset", {"offset_mm": -12}),))
            query.reset_mock()
            with self.assertRaises(ValueError):
                device_data.apply(server, "tof-calibration", "", '{"offset_mm": 2481}')
            query.assert_not_called()

    def test_export_requires_a_session_and_system_workspace(self):
        with tempfile.TemporaryDirectory() as directory, \
                ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, \
                patch.object(device_data.software_update, "active", return_value=False), \
                patch.object(device_data, "snapshot", return_value={"items": []}) as snapshot:
            server.studio = True
            server.robot_root = Path(directory)
            server.controller = SimpleNamespace(token="token", demo=False, readonly=False)
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                for headers, expected in (({}, 403),
                                          ({"X-Console-Token": "token", "X-Console-Client": "client",
                                            "X-Studio-Workspace": "models"}, 403),
                                          ({"X-Console-Token": "token", "X-Console-Client": "client",
                                            "X-Studio-Workspace": "system"}, 200)):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("GET", "/api/device-data/export", headers=headers)
                    response = connection.getresponse()
                    json.loads(response.read())
                    self.assertEqual(response.status, expected)
                    connection.close()
                snapshot.assert_called_once_with(server)
            finally:
                server.shutdown()
                worker.join()
