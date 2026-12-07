import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from unittest.mock import patch

from app.models.model_management import ModelManager, ModelUncertainError
from app.models.online_update import OnlineModelUpdater
from robot_model_deploy import deploy_model
from server import Handler


class StudioHandler(Handler):
    def do_GET(self):
        if self.path == "/api/info":
            self.send_json(dict(token="test", studio=True, demo=False, readonly=False))
        else:
            super().do_GET()


class PendingModelTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.motion_enabled = True
        self.phase = "idle"
        self.events = []
        self.models = {}
        self.empty_slots = []
        self.supports_custom_models = False
        self.reject = set()
        for slot in ("walk", "ground_pick"):
            path = self.root / f"{slot}.onnx"
            path.write_bytes(slot.encode())
            self.models[slot] = dict(id=slot, path=str(path), sha256=self.digest(slot.encode()), active=False)
        self.manager = ModelManager(self.root, self.query)
        server = ThreadingHTTPServer(("127.0.0.1", 0), StudioHandler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.controller = SimpleNamespace(token="test", demo=False)
        server.studio = True
        server.model_manager = self.manager
        server.online_model_updater = OnlineModelUpdater(self.manager, lambda: nullcontext(self))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{server.server_port}"

    @staticmethod
    def digest(content):
        return hashlib.sha256(content).hexdigest()

    def test_model_version_follows_verified_sha_and_survives_manager_restart(self):
        sha = self.models["walk"]["sha256"]
        self.assertEqual(self.manager.model_versions(list(self.models.values())), {})
        self.manager.record_model_version("walk", sha, "1.0.1")
        reopened = ModelManager(self.root, self.query)
        self.assertEqual(reopened.model_versions(list(self.models.values())),
                         {"walk": {"version": "1.0.1", "sha256": sha}})
        walk = next(item for item in reopened.list_models()["models"] if item["id"] == "walk")
        self.assertEqual(walk["model_version"], "1.0.1")
        self.models["walk"]["sha256"] = self.digest(b"different")
        self.assertEqual(reopened.model_versions(list(self.models.values())), {})

    def test_record_version_rejects_changed_file_or_sha_and_keeps_higher_version(self):
        sha = self.models["walk"]["sha256"]
        self.manager.record_model_version("walk", sha, "1.2.0")
        self.assertEqual(self.manager.record_model_version("walk", sha, "1.0.9")["version"], "1.2.0")
        with self.assertRaises(ValueError):
            self.manager.record_model_version("walk", self.digest(b"different"), "2.0.0")
        Path(self.models["walk"]["path"]).write_bytes(b"different")
        with self.assertRaises(ValueError):
            self.manager.record_model_version("walk", sha, "2.0.0")
        self.assertEqual(self.manager.model_versions(list(self.models.values()))["walk"]["version"], "1.2.0")

    def test_online_apply_records_version_and_manual_same_sha_clears_it(self):
        model = b"new online model"
        result = self.manager.apply("walk", io.BytesIO(model), len(model), "velocity.onnx", model_version="1.1.0")
        self.assertEqual(result["model"]["model_version"], "1.1.0")
        self.assertEqual(self.manager.model_versions(list(self.models.values()))["walk"]["sha256"], self.digest(model))
        result = self.manager.apply("walk", io.BytesIO(model), len(model), "manual.onnx")
        self.assertEqual(result["status"], "unchanged")
        self.assertIsNone(result["model"]["model_version"])
        self.assertEqual(self.manager.model_versions(list(self.models.values())), {})

    def test_package_import_verifies_hash_and_preserves_selected_model_version(self):
        self.manager.record_model_version("walk", self.models["walk"]["sha256"], "2.0.0")
        content = b"explicitly selected package model"
        url = self.base + "/api/models/import?" + urlencode({"slot": "walk", "name": "walk.onnx"})
        headers = {"X-Console-Token": "test", "X-Console-Client": "test", "X-Studio-Workspace": "models",
                   "Content-Type": "application/octet-stream", "X-Model-Version": "1.0.0",
                   "X-Model-SHA256": self.digest(b"wrong")}
        with self.assertRaises(HTTPError):
            urlopen(Request(url, data=content, headers=headers), timeout=5)
        self.assertEqual(self.models["walk"]["sha256"], self.digest(b"walk"))
        headers["X-Model-SHA256"] = self.digest(content)
        with urlopen(Request(url, data=content, headers=headers), timeout=5) as response:
            result = json.load(response)
        self.assertEqual(result["model"]["sha256"], self.digest(content))
        self.assertEqual(result["model"]["model_version"], "1.0.0")

    def test_restore_clears_version_even_when_default_has_same_sha(self):
        sha = self.models["walk"]["sha256"]
        self.manager.defaults.mkdir()
        (self.manager.defaults / "walk.onnx").write_bytes(b"walk")
        self.manager.record_model_version("walk", sha, "1.0.1")
        result = self.manager.restore("walk")
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(self.manager.model_versions(list(self.models.values())), {})

    def test_model_version_recording_failure_is_reported_after_apply(self):
        original = self.manager._set_version
        def fail_version(slot, version=None, sha256=None):
            if version is not None:
                raise OSError("disk full")
            return original(slot, version, sha256)
        with patch.object(self.manager, "_set_version", side_effect=fail_version):
            with self.assertRaisesRegex(ModelUncertainError, "模型已应用.*disk full"):
                self.manager.apply("walk", io.BytesIO(b"new"), 3, "velocity.onnx", model_version="1.0.1")
        self.assertEqual(self.models["walk"]["sha256"], self.digest(b"new"))
        self.assertEqual(self.manager.model_versions(list(self.models.values())), {})

    def test_rejected_update_preserves_previous_confirmed_version(self):
        sha = self.models["walk"]["sha256"]
        self.manager.record_model_version("walk", sha, "1.0.1")
        self.reject.add("walk")
        with self.assertRaisesRegex(ValueError, "拒绝更新模型"):
            self.manager.apply("walk", io.BytesIO(b"new"), 3, "velocity.onnx", model_version="1.1.0")
        self.assertEqual(self.manager.model_versions(list(self.models.values()))["walk"]["version"], "1.0.1")

    def test_online_apply_rechecks_current_version_and_rejects_downgrade(self):
        sha = self.models["walk"]["sha256"]
        self.manager.record_model_version("walk", sha, "1.2.0")
        with self.assertRaisesRegex(ValueError, "当前模型版本已变化"):
            self.manager.apply("walk", io.BytesIO(b"new"), 3, "velocity.onnx",
                               model_version="1.3.0", expected_current_version=None)
        with self.assertRaisesRegex(ValueError, "低于当前版本"):
            self.manager.apply("walk", io.BytesIO(b"new"), 3, "velocity.onnx", model_version="1.1.0")
        self.assertEqual(self.models["walk"]["sha256"], sha)

    def test_independent_managers_preserve_concurrent_version_records(self):
        managers = [ModelManager(self.root, self.query) for _ in range(2)]
        tasks = [(managers[0], "walk"), (managers[1], "ground_pick")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: item[0].record_model_version(
                item[1], self.models[item[1]]["sha256"], "1.0.1"), tasks))
        self.assertEqual([item["version"] for item in results], ["1.0.1", "1.0.1"])
        self.assertEqual(set(self.manager.model_versions(list(self.models.values()))), {"walk", "ground_pick"})

    def test_corrupt_version_file_is_unknown_and_other_slots_can_be_recorded(self):
        self.manager.current.mkdir()
        self.manager.versions_path.write_text("not json")
        self.assertEqual(self.manager.model_versions(list(self.models.values())), {})
        self.manager.record_model_version("ground_pick", self.models["ground_pick"]["sha256"], "1.0.1")
        self.assertEqual(set(self.manager.model_versions(list(self.models.values()))), {"ground_pick"})

    def verify(self):
        pass

    def query(self, calls, timeout):
        result = {}
        for method, params in calls:
            if method == "robot.managedModels":
                value = dict(enabled=True, models=list(self.models.values()), empty_slots=self.empty_slots,
                             supports_custom_models=self.supports_custom_models)
            elif method == "robot.policies":
                value = dict(rest_phase=self.phase, motion_enabled=self.motion_enabled, enabled=True, homed=True)
            elif method == "robot.rest":
                self.events.append("rest")
                self.motion_enabled = False
                self.phase = "rested"
                value = dict(accepted=True)
            elif method == "robot.applyModel":
                slot = params["id"]
                self.events.append(slot)
                value = dict(accepted=slot not in self.reject, operation_id=slot)
                if value["accepted"]:
                    if params["path"] == "none":
                        del self.models[slot]
                        if slot == "velstand":
                            self.empty_slots.append(slot)
                    else:
                        if slot in self.empty_slots:
                            self.empty_slots.remove(slot)
                        self.models[slot] = dict(id=slot, active=False, path=params["path"],
                                                 sha256=params["candidate_sha256"])
            elif method == "robot.modelUpdateStatus":
                value = dict(operation_id=params["operation_id"], state="applied")
            elif method in ("robot.init", "robot.enable"):
                if method == "robot.enable":
                    self.events.append("resume")
                    self.motion_enabled = params["on"]
                    if self.motion_enabled:
                        self.phase = "idle"
                value = dict(accepted=True)
            else:
                raise AssertionError(method)
            result[method] = value
        return result

    def stage(self, slot, content):
        path = self.root / "replacement.onnx"
        path.write_bytes(content)
        return deploy_model(path, slot, SimpleNamespace(
            deploy_robot=True, stage_only=True, robot_url=self.base))

    def post(self, endpoint, body, content_type="application/json"):
        request = Request(self.base + "/api/models/" + endpoint, headers={
            "X-Console-Token": "test", "X-Console-Client": "test", "X-Studio-Workspace": "models",
            "Content-Type": content_type,
        }, data=json.dumps(body).encode() if content_type == "application/json" else body)
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def apply(self, expected):
        return self.post("apply-pending", {"pending": expected})

    def test_export_streams_the_loaded_model_and_keeps_its_original_name(self):
        self.post("stage?slot=walk&name=next.onnx", b"next", "application/octet-stream")
        path = self.root / "行走 策略.onnx"
        path.write_bytes(b"walk")
        self.models["walk"]["path"] = str(path)
        query = urlencode({"slot": "walk", "sha256": self.models["walk"]["sha256"]})
        headers = {"X-Console-Token": "test", "X-Console-Client": "test", "X-Studio-Workspace": "models"}
        request = Request(f"{self.base}/api/models/export?{query}", headers=headers)
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.read(), b"walk")
            self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
            self.assertEqual(response.headers["Content-Disposition"],
                             "attachment; filename*=UTF-8''" + quote(path.name))
        self.assertEqual(self.events, [])
        self.assertTrue(self.motion_enabled)
        self.assertEqual(self.manager.list_pending()[0]["name"], "next.onnx")

    def test_export_rejects_missing_session_and_changed_model(self):
        headers = {"X-Console-Token": "test", "X-Console-Client": "test", "X-Studio-Workspace": "models"}
        query = urlencode({"slot": "walk", "sha256": self.models["walk"]["sha256"]})
        url = f"{self.base}/api/models/export?{query}"
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(url, timeout=5)
        self.assertEqual(unauthorized.exception.code, 403)
        Path(self.models["walk"]["path"]).write_bytes(b"changed")
        with self.assertRaises(HTTPError) as changed:
            urlopen(Request(url, headers=headers), timeout=5)
        with changed.exception as response:
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertEqual(json.load(response)["error"], "模型文件与已加载内容不一致")

    def test_model_get_and_upload_require_the_session_and_model_workspace(self):
        headers = {"X-Console-Client": "test", "X-Studio-Workspace": "models",
                   "Content-Type": "application/octet-stream"}
        for path, data in (("pending", None), ("stage?slot=walk&name=new.onnx", b"new")):
            for changes, message in (({}, "会话无效，请刷新页面"),
                                     ({"X-Console-Token": "test", "X-Studio-Workspace": "status"}, "请先打开模型管理")):
                with self.subTest(path=path, message=message):
                    request = Request(self.base + "/api/models/" + path, data=data, headers={**headers, **changes})
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(request, timeout=5)
                    with caught.exception as response:
                        self.assertEqual(response.code, 403)
                        error = json.load(response)
                        self.assertEqual(error["error"], message)
                        if not changes:
                            self.assertEqual(error["code"], "invalid_session")
        self.assertEqual(self.manager.list_pending(), [])

    def test_direct_and_device_apply_use_the_same_response_and_motion_session(self):
        binary = self.post("apply?slot=walk&name=upload.onnx", b"uploaded", "application/octet-stream")
        path = self.root / "local.onnx"
        path.write_bytes(b"local")
        local = self.post("apply-device", {"slot": "walk", "path": str(path)})
        self.assertEqual(self.events, ["rest", "walk", "resume"] * 2)
        for result, data in ((binary, b"uploaded"), (local, b"local")):
            self.assertEqual(result["status"], "applied")
            self.assertTrue(result["policy_restarted"])
            self.assertEqual(result["model"]["sha256"], self.digest(data))

    def test_online_endpoints_accept_legacy_requests_with_the_device_configured_source(self):
        selection = {"walk": {"sha256": "b" * 64, "current_sha256": "a" * 64}}
        legacy = {"url": "https://legacy.invalid/models"}
        with patch.object(OnlineModelUpdater, "preview", return_value={"updates": []}) as preview:
            self.assertEqual(self.post("online/check", legacy), {"updates": []})
            preview.assert_called_once_with()
        with patch.object(OnlineModelUpdater, "start", return_value={"job": {}}) as start:
            self.assertEqual(self.post("online", {**legacy, "selection": selection}), {"job": {}})
            start.assert_called_once_with(selection=selection)

    def test_builtin_model_can_be_staged_while_robotd_is_unavailable(self):
        with patch.object(self.manager, "query", side_effect=OSError("robotd offline")):
            result = self.stage("kick_right", b"new right kick")
        self.assertEqual(result["status"], "staged")
        self.assertEqual(self.manager.list_pending(), [result["model"]])
        self.assertEqual(result["model"]["id"], "kick_right")
        self.assertEqual(self.events, [])
        self.assertTrue(self.motion_enabled)

    def test_builtin_model_can_be_staged_before_robotd_loads_it(self):
        self.models.clear()
        result = self.stage("kick_right", b"new right kick")
        self.assertEqual(result["status"], "staged")
        self.assertEqual(self.manager.list_pending(), [result["model"]])
        self.assertEqual(result["model"]["id"], "kick_right")
        self.assertEqual(self.events, [])

    def test_unavailable_slot_can_be_discarded_without_stopping_motion(self):
        endpoint = "stage?slot=roulade&name=model.onnx"
        old = self.post(endpoint, b"old", "application/octet-stream")["model"]
        self.assertEqual(self.manager.list_pending(), [old])
        self.assertEqual(self.events, [])
        with patch.object(self.manager, "query", side_effect=OSError("robotd offline")):
            new = self.post(endpoint, b"new", "application/octet-stream")["model"]
        result = self.apply({"roulade": new["sha256"]})
        self.assertEqual(result["items"][0]["status"], "failed")
        self.assertIsNone(result["policy_restarted"])
        self.assertEqual(self.events, [])

        self.stage("walk", b"new walk")
        result = self.apply({"roulade": new["sha256"], "walk": self.digest(b"new walk")})
        self.assertEqual([item["status"] for item in result["items"]], ["failed", "applied"])
        self.assertEqual(self.events, ["rest", "walk", "resume"])
        with self.assertRaises(HTTPError) as stale:
            self.post("discard-pending", {"slot": "roulade", "sha256": old["sha256"]})
        stale.exception.close()
        self.assertEqual(self.manager.list_pending(), [new])
        with patch.object(self.manager, "query", side_effect=OSError("robotd offline")):
            self.post("discard-pending", {"slot": "roulade", "sha256": new["sha256"]})
        self.assertEqual(self.manager.list_pending(), [])
        self.assertFalse(list(self.manager.pending.glob("*-named-*")))

    def test_interrupted_delete_never_reapplies_its_pending_replacement(self):
        self.supports_custom_models = True
        endpoint = "stage?slot=custom&name=custom.onnx"
        old = self.post(endpoint, b"loaded", "application/octet-stream")["model"]
        slot = old["id"]
        self.apply({slot: old["sha256"]})
        new = self.post(endpoint, b"replacement", "application/octet-stream")["model"]
        command = {"slot": slot, "sha256": old["sha256"]}
        with patch.object(self.manager, "_save_pending", side_effect=OSError("cleanup unavailable")):
            with self.assertRaises(HTTPError) as failed:
                self.post("delete", command)
            self.assertEqual(failed.exception.code, 503)
            failed.exception.close()
        self.assertNotIn(slot, self.models)
        reopened = ModelManager(self.root, self.query)
        self.assertEqual(reopened.list_pending(), [])
        self.events.clear()
        with self.assertRaises(HTTPError) as rejected:
            self.apply({slot: new["sha256"]})
        rejected.exception.close()
        self.assertNotIn(slot, self.models)
        self.assertEqual(self.events, [])
        self.assertEqual(reopened.list_models(finish_deletions=True)["pending"], [])
        self.assertFalse(list(self.manager.pending.glob("*-named-*")))
        self.assertEqual(self.post("delete", command)["status"], "deleted")
        explicit = self.post(endpoint, b"another upload", "application/octet-stream")["model"]
        self.assertEqual(self.post("delete", command)["status"], "deleted")
        self.assertEqual(self.manager.list_pending(), [explicit])
        self.assertEqual(self.events, [])

    def test_rejected_delete_keeps_its_pending_replacement(self):
        self.supports_custom_models = True
        endpoint = "stage?slot=custom&name=custom.onnx"
        old = self.post(endpoint, b"loaded", "application/octet-stream")["model"]
        slot = old["id"]
        self.apply({slot: old["sha256"]})
        new = self.post(endpoint, b"replacement", "application/octet-stream")["model"]
        self.reject.add(slot)
        with self.assertRaises(HTTPError) as rejected:
            self.post("delete", {"slot": slot, "sha256": old["sha256"]})
        rejected.exception.close()
        self.assertEqual(self.manager.list_pending(), [new])
        self.assertIn(slot, self.models)

    def test_web_upload_and_device_file_use_same_pending_list(self):
        upload = self.post("stage?slot=walk&name=local.onnx", b"local", "application/octet-stream")
        device = self.root / "device.onnx"
        device.write_bytes(b"device")
        copied = self.post("stage-device", {"slot": "ground_pick", "path": str(device)})
        self.assertEqual([upload["status"], copied["status"]], ["staged", "staged"])
        self.assertEqual(self.manager.list_pending(), [upload["model"], copied["model"]])
        self.assertEqual(self.events, [])
        self.assertTrue(self.motion_enabled)

    def test_builtin_model_can_be_staged_without_a_loaded_slot(self):
        with patch.object(self.manager, "_rpc", side_effect=AssertionError("unexpected robotd query")):
            staged = self.stage("kick_right", b"replacement")
        self.assertEqual(staged["status"], "staged")
        self.assertEqual(staged["model"]["id"], "kick_right")
        self.assertEqual(self.manager.list_pending(), [staged["model"]])
        self.assertEqual(self.events, [])

    def test_custom_models_are_listed_after_the_shared_apply(self):
        self.supports_custom_models = True
        local_model = self.root / "first.onnx"
        local_model.write_bytes(b"first")
        first = deploy_model(local_model, "custom", SimpleNamespace(
            deploy_robot=True, robot_url=self.base))["model"]
        second = self.post("stage?slot=custom&name=second.onnx", b"second", "application/octet-stream")["model"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.manager.custom_models(), [])
        result = self.apply({item["id"]: item["sha256"] for item in (first, second)})
        self.assertEqual([item["status"] for item in result["items"]], ["applied", "applied"])
        self.assertEqual(self.manager.list_pending(), [])
        self.assertEqual(self.manager.custom_models(), [
            {"id": item["id"], "name": item["name"]} for item in (first, second)
        ])

    def test_delete_only_removes_the_confirmed_custom_model_and_its_pending_replacement(self):
        self.supports_custom_models = True
        built_in = self.models["walk"].copy()
        with self.assertRaises(HTTPError) as rejected:
            self.post("delete", {"slot": "walk", "sha256": built_in["sha256"]})
        self.assertEqual(rejected.exception.code, 400)
        self.assertEqual(self.events, [])

        item = self.post("stage?slot=custom&name=stand.onnx", b"custom", "application/octet-stream")["model"]
        slot = item["id"]
        self.apply({slot: item["sha256"]})
        installed = Path(self.models[slot]["path"])
        self.post("stage?slot=custom&name=stand.onnx", b"replacement", "application/octet-stream")
        self.assertTrue(installed.is_file())
        with self.assertRaises(HTTPError) as stale:
            self.post("delete", {"slot": slot, "sha256": "0" * 64})
        self.assertEqual(stale.exception.code, 400)
        self.assertTrue(installed.is_file())

        result = self.post("delete", {"slot": slot, "sha256": item["sha256"]})
        self.assertEqual((result["status"], result["id"]), ("deleted", slot))
        self.assertEqual(self.manager.custom_models(), [])
        self.assertEqual(self.manager.list_pending(), [])
        self.assertFalse(installed.exists())
        self.assertEqual(self.models["walk"], built_in)

    def test_fixed_entrypoint_tracks_applied_and_default_versions(self):
        self.manager.policies.mkdir()
        entrypoint = self.manager.policies / "velocity.onnx"
        entrypoint.write_bytes(b"legacy")
        alternate = self.manager.policies / "walking.onnx"
        alternate.write_bytes(b"walking")
        self.assertTrue(self.manager.sync_policy_entrypoints()["walk"])
        self.assertTrue(entrypoint.is_symlink())
        self.assertEqual(entrypoint.read_bytes(), b"walk")
        self.assertEqual(alternate.read_bytes(), b"walking")
        history = self.root / "model-history" / f"{self.digest(b'legacy')}-velocity.onnx"
        self.assertEqual(history.read_bytes(), b"legacy")

        self.stage("walk", b"replacement")
        self.assertEqual(entrypoint.read_bytes(), b"walk")
        self.apply({"walk": self.digest(b"replacement")})
        self.assertEqual(entrypoint.read_bytes(), b"replacement")
        current = next(model for model in self.manager.list_models()["models"] if model["id"] == "walk")
        self.assertEqual(current["original_name"], "replacement.onnx")
        self.assertEqual(current["policy_entrypoint"], str(entrypoint))
        self.assertEqual(entrypoint.resolve(), Path(current["path"]))

        self.manager.defaults.mkdir()
        default = self.manager.defaults / "walk.onnx"
        default.write_bytes(b"factory")
        self.post("restore", {"slot": "walk"})
        self.assertEqual(entrypoint.read_bytes(), b"factory")
        self.assertFalse(Path(current["path"]).exists())

    def test_clearing_velstand_removes_its_fixed_entrypoint(self):
        self.empty_slots.append("velstand")
        self.manager.apply("velstand", io.BytesIO(b"new"), 3, "velstand-original.onnx")
        entrypoint = self.manager.policies / "velstand.onnx"
        self.assertEqual(entrypoint.read_bytes(), b"new")
        self.post("restore", {"slot": "velstand"})
        self.assertFalse(entrypoint.is_symlink())
        self.assertFalse(entrypoint.exists())

    def test_restore_all_uses_one_rest_and_resume_for_every_slot(self):
        self.manager.defaults.mkdir()
        (self.manager.defaults / "walk.onnx").write_bytes(b"default walk")
        (self.manager.defaults / "ground_pick.onnx").write_bytes(b"default pick")
        self.empty_slots.append("velstand")
        self.manager.apply("velstand", io.BytesIO(b"new"), 3, "velstand-original.onnx")
        self.events.clear()

        result = self.post("restore-all", {})

        self.assertEqual(result["items"], [
            {"id": "walk", "status": "applied"},
            {"id": "ground_pick", "status": "applied"},
            {"id": "velstand", "status": "applied"},
        ])
        self.assertTrue(result["policy_restarted"])
        self.assertEqual(self.events, ["rest", "walk", "ground_pick", "velstand", "resume"])
        self.assertEqual((self.manager.policies / "velocity.onnx").read_bytes(), b"default walk")
        self.assertEqual((self.manager.policies / "ground_pick.onnx").read_bytes(), b"default pick")
        self.assertFalse((self.manager.policies / "velstand.onnx").is_symlink())

    def test_restore_all_reports_missing_default_and_restores_other_slots(self):
        self.manager.defaults.mkdir()
        (self.manager.defaults / "ground_pick.onnx").write_bytes(b"default pick")

        result = self.post("restore-all", {})

        self.assertEqual(result["items"], [
            {"id": "walk", "status": "failed", "error": "未配置默认模型"},
            {"id": "ground_pick", "status": "applied"},
        ])
        self.assertEqual(self.events, ["rest", "ground_pick", "resume"])

    def test_link_failure_keeps_previous_target_until_reconciled(self):
        first = self.manager.apply("walk", io.BytesIO(b"first"), 5, "first.onnx")
        entrypoint = self.manager.policies / "velocity.onnx"
        with patch.object(self.manager, "_sync_policy_entrypoint", side_effect=OSError("link failed")):
            updated = self.manager.apply("walk", io.BytesIO(b"second"), 6, "second.onnx")
        self.assertIsNone(updated["model"]["policy_entrypoint"])
        self.assertEqual(entrypoint.resolve(), Path(first["model"]["path"]))
        self.assertEqual(entrypoint.read_bytes(), b"first")
        self.manager.initialize_policy_entrypoints(threading.Event())
        self.assertEqual(entrypoint.resolve(), Path(updated["model"]["path"]))

    def test_startup_retries_when_only_one_policy_entrypoint_failed(self):
        stop = threading.Event()
        results = [{"walk": False, "ground_pick": True}, {"walk": True, "ground_pick": True}]
        with patch.object(self.manager, "sync_policy_entrypoints", side_effect=results) as sync, \
                patch.object(stop, "wait") as wait:
            self.manager.initialize_policy_entrypoints(stop)
        self.assertEqual(sync.call_count, 2)
        wait.assert_called_once_with(1)

    def test_uploads_survive_reopening_and_apply_with_one_rest(self):
        self.stage("walk", b"older")
        self.stage("walk", b"new walk")
        self.stage("ground_pick", b"new pick")
        self.assertEqual(self.events, [])
        self.assertTrue(self.motion_enabled)
        self.assertEqual(self.models["walk"]["sha256"], self.digest(b"walk"))
        pending = ModelManager(self.root, self.query).list_pending()
        expected = {item["id"]: item["sha256"] for item in pending}
        self.assertEqual(expected, {"walk": self.digest(b"new walk"), "ground_pick": self.digest(b"new pick")})
        self.assertEqual(len(list(self.manager.pending.glob("*-named-*"))), 2)
        self.assertTrue(self.apply(expected)["policy_restarted"])
        self.assertEqual(self.events, ["rest", "walk", "ground_pick", "resume"])
        self.assertEqual(self.manager.list_pending(), [])

    def test_expired_selection_and_failed_slot(self):
        self.stage("walk", b"new walk")
        self.stage("ground_pick", b"new pick")
        with self.assertRaises(HTTPError) as rejected:
            self.apply({"walk": self.digest(b"new walk")})
        rejected.exception.close()
        self.assertEqual(rejected.exception.code, 400)
        self.assertEqual(self.events, [])
        self.reject.add("walk")
        response = self.apply({"walk": self.digest(b"new walk"), "ground_pick": self.digest(b"new pick")})
        self.assertEqual([item["status"] for item in response["items"]], ["failed", "applied"])
        self.assertEqual([item["id"] for item in self.manager.list_pending()], ["walk"])
