import hashlib
import io
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from app.models.online_update import OnlineModelUpdater, parse_versions


class OnlineModelUpdateTests(unittest.TestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.model_versions.return_value = {}
        self.control = Mock()
        self.updater = OnlineModelUpdater(self.manager, lambda: nullcontext(self.control),
                                          opener=lambda *_args, **_kwargs: MockResponse(b"model"))
        self.phase = "idle"
        self.enabled = True
        self.rest_succeeds = False
        self.disable_takes_effect = True
        self.control.query.side_effect = self.command
        self.manager.query.side_effect = self.status

    def command(self, calls, timeout):
        (method, params), = calls
        if method == "robot.rest":
            self.phase = "rested" if self.rest_succeeds else "failed"
            self.enabled = not self.rest_succeeds
        elif method == "robot.enable":
            if params["on"] or self.disable_takes_effect:
                self.enabled = params["on"]
        elif method != "robot.init":
            raise AssertionError(method)
        return {method: {"accepted": True}}

    def status(self, calls, timeout):
        return {"robot.policies": {"rest_phase": self.phase, "motion_enabled": self.enabled,
                                   "enabled": True, "homed": True}}

    def test_manual_update_after_rest_failure_keeps_policy_disabled(self):
        with self.updater.manual_operation() as (before_apply, policy_restarted):
            before_apply()
            self.assertFalse(policy_restarted)
            self.assertFalse(self.enabled)
        self.assertFalse(self.enabled)

    def test_manual_update_rechecks_policy_at_submission(self):
        with self.assertRaisesRegex(ValueError, "策略仍在运行"):
            with self.updater.manual_operation() as (before_apply, _):
                self.enabled = True
                before_apply()

    def test_manual_update_resumes_after_successful_rest(self):
        self.rest_succeeds = True
        with self.updater.manual_operation() as (before_apply, policy_restarted):
            before_apply()
            self.assertTrue(policy_restarted)
            self.assertFalse(self.enabled)
        self.assertTrue(self.enabled)

    def test_paused_model_update_does_not_acquire_control_or_start_policy(self):
        self.enabled = False
        with patch.object(self.updater, "control_factory") as acquire:
            with self.updater.manual_operation() as (before_apply, policy_restarted):
                before_apply()
                self.assertIsNone(policy_restarted)
            acquire.assert_not_called()
        self.control.query.assert_not_called()
        self.assertFalse(self.enabled)

    def test_batch_updates_after_rest_failure(self):
        def apply(slot, source, size, filename, *, before_apply, **checks):
            before_apply()
            self.assertEqual(source.read(), b"model")
            return {"status": "applied", "model": {"id": slot}}

        self.manager.apply.side_effect = apply
        job = self.run_batch()
        self.assertEqual(job["rest"]["state"], "policy_disabled")
        self.assertEqual(job["resume"]["state"], "skipped")
        self.assertTrue(all(item["state"] == "applied" for item in job["items"]))
        self.assertFalse(self.enabled)

    def test_batch_blocks_when_strategy_disable_is_unconfirmed(self):
        self.disable_takes_effect = False
        job = self.run_batch()
        self.manager.apply.assert_not_called()
        self.assertEqual(job["rest"]["state"], "failed")
        self.assertTrue(all(item["state"] == "not_started" for item in job["items"]))

    def test_preview_compares_models_and_only_downloads_selected_update_after_confirmation(self):
        digest = lambda content: hashlib.sha256(content).hexdigest()
        self.manager._loaded.return_value = True, [
            {"id": "walk", "sha256": digest(b"same")},
            {"id": "stand", "sha256": digest(b"old stand")},
            {"id": "ground_pick", "sha256": digest(b"old pick")},
        ]
        remote = {"velocity.onnx": b"same", "stand.onnx": b"new stand", "ground_pick.onnx": b"new pick"}
        downloads = []

        def open_remote(request, **_):
            filename = request.full_url.rsplit("/", 1)[1]
            downloads.append(filename)
            return MockResponse(remote[filename])

        def apply(slot, source, size, filename, *, before_apply, expected_sha256, expected_current_sha256,
                  expected_current_version):
            before_apply()
            self.assertEqual(slot, "ground_pick")
            self.assertEqual(source.read(), b"new pick")
            self.assertEqual(expected_sha256, digest(b"new pick"))
            self.assertEqual(expected_current_sha256, digest(b"old pick"))
            self.assertIsNone(expected_current_version)
            return {"status": "applied", "model": {"id": slot}}

        self.updater.opener = open_remote
        self.manager.apply.side_effect = apply
        with patch.object(self.updater, "check", return_value={"status": "compatible"}):
            preview = self.updater.preview()
            self.assertEqual([item["slot"] for item in preview["updates"]], ["ground_pick", "stand"])
            self.assertEqual(set(downloads), set(remote))
            self.control.query.assert_not_called()
            self.manager.apply.assert_not_called()
            selected = preview["updates"][0]
            self.assertEqual(selected["version_status"], "unknown")
            self.assertFalse(selected["default_selected"])
            selected["allow_unknown"] = True
            selection = {"ground_pick": selected}
            downloads.clear()
            self.updater.start(selection=selection)
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.assertEqual(downloads, ["ground_pick.onnx"])
        self.manager.apply.assert_called_once()
        self.assertEqual(self.updater.status()["job"]["items"][0]["state"], "applied")

    def test_stale_selection_is_rejected_before_acquiring_control(self):
        self.manager._loaded.return_value = True, [{"id": "walk", "sha256": "a" * 64}]
        with patch.object(self.updater, "check", return_value={"status": "compatible"}):
            with self.assertRaisesRegex(ValueError, "当前模型已变化"):
                self.updater.start(selection={"walk": {"current_sha256": "b" * 64, "sha256": "c" * 64}})
        self.control.query.assert_not_called()
        self.manager.apply.assert_not_called()

    def run_batch(self):
        digest = hashlib.sha256(b"model").hexdigest()
        self.manager._loaded.return_value = True, [
            {"id": slot, "sha256": "a" * 64}
            for slot in ("ground_pick", "sitstand", "stand", "walk", "kick_left", "kick_right")
        ]
        selection = {model["id"]: {"sha256": digest, "current_sha256": model["sha256"],
                                     "version": None, "current_version": None, "allow_unknown": True}
                     for model in self.manager._loaded.return_value[1]}
        with patch.object(self.updater, "check", return_value={"status": "compatible"}):
            self.updater.start(selection=selection)
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        return self.updater.status()["job"]

    def test_manifest_versions_and_legacy_manifest(self):
        base = b'{"hardware_version":"1.0.0","image_version":"1.0.0"}'
        self.assertNotIn("models", parse_versions(base, "服务器"))
        profile = b'{"hardware_version":"1.0.0","image_version":"1.0.0","device_profile":"WD-RK3566-1G-SD32G"}'
        self.assertEqual(parse_versions(profile, "本机")["device_profile"], "WD-RK3566-1G-SD32G")
        with self.assertRaisesRegex(ValueError, "设备配置码"):
            parse_versions(b'{"hardware_version":"1.0.0","image_version":"1.0.0","device_profile":"RK3566"}', "本机")
        with self.assertRaisesRegex(ValueError, "模型版本清单"):
            parse_versions(b'{"hardware_version":"1.0.0","image_version":"1.0.0","models":{"walk":{"version":"1.1","sha256":"bad"}}}', "服务器")

    def test_preview_version_comparison_and_registers_matching_models(self):
        self.manager._loaded.return_value = True, [
            {"id": "walk", "sha256": "a" * 64},
            {"id": "stand", "sha256": "b" * 64},
            {"id": "sitstand", "sha256": "c" * 64},
            {"id": "ground_pick", "sha256": "d" * 64},
        ]
        self.manager.model_versions.return_value = {
            "walk": {"version": "1.9.0", "sha256": "a" * 64},
            "stand": {"version": "1.10.0", "sha256": "b" * 64},
            "sitstand": {"version": "1.0.0", "sha256": "c" * 64},
        }
        compatibility = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.10.0", "sha256": "e" * 64},
            "stand": {"version": "1.9.0", "sha256": "f" * 64},
            "sitstand": {"version": "1.0.0", "sha256": "e" * 64},
            "ground_pick": {"version": "1.0.1", "sha256": "d" * 64},
        }}}
        with patch.object(self.updater, "check", return_value=compatibility), \
                patch.object(self.updater, "_download") as download:
            result = self.updater.preview()
        updates = {item["slot"]: item for item in result["updates"]}
        self.assertEqual(updates["walk"]["version_status"], "upgrade")
        self.assertTrue(updates["walk"]["default_selected"])
        self.assertEqual(updates["sitstand"]["version_status"], "same_version_changed")
        self.assertFalse(updates["sitstand"]["default_selected"])
        failed = {item["id"]: item["error"] for item in result["failed"]}
        self.assertIn("低于当前版本", failed["stand"])
        self.assertIn("未加载", failed["kick_left"])
        self.manager.record_model_version.assert_called_once_with("ground_pick", "d" * 64, "1.0.1")
        download.assert_not_called()

    def test_unknown_requires_opt_in_and_downgrade_is_rejected(self):
        self.manager._loaded.return_value = True, [{"id": "walk", "sha256": "a" * 64}]
        selection = {"walk": {"sha256": "b" * 64, "current_sha256": "a" * 64,
                              "version": "1.0.0", "current_version": None}}
        compatibility = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.0.0", "sha256": "b" * 64}}}}
        with patch.object(self.updater, "check", return_value=compatibility):
            with self.assertRaisesRegex(ValueError, "人工选择"):
                self.updater.start(selection=selection)
            self.manager.model_versions.return_value = {"walk": {"version": "2.0.0", "sha256": "a" * 64}}
            selection["walk"].update(current_version="2.0.0", allow_unknown=True)
            with self.assertRaisesRegex(ValueError, "禁止降级"):
                self.updater.start(selection=selection)
        self.control.query.assert_not_called()

    def test_changed_manifest_and_invalid_download_cannot_apply(self):
        digest = hashlib.sha256(b"model").hexdigest()
        self.manager._loaded.return_value = True, [{"id": "walk", "sha256": "a" * 64}]
        self.manager.model_versions.return_value = {"walk": {"version": "1.0.0", "sha256": "a" * 64}}
        selected = {"walk": {"sha256": digest, "current_sha256": "a" * 64,
                             "version": "2.0.0", "current_version": "1.0.0"}}
        compatibility = {"status": "compatible", "required": {"models": {
            "walk": {"version": "2.0.0", "sha256": digest}}}}
        changed = {"status": "compatible", "required": {"models": {
            "walk": {"version": "2.0.1", "sha256": digest}}}}
        with patch.object(self.updater, "check", side_effect=[compatibility, changed]):
            self.updater.start(selection=selected)
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.manager.apply.assert_not_called()
        self.assertEqual(self.updater.status()["job"]["items"][0]["state"], "failed")

        self.updater.opener = lambda *_args, **_kwargs: MockResponse(b"wrong model")
        with patch.object(self.updater, "check", return_value=compatibility):
            self.updater.start(selection=selected)
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.manager.apply.assert_not_called()
        self.assertEqual(self.updater.status()["job"]["items"][0]["state"], "failed")

    def test_online_upgrade_passes_version_and_records_baseline_errors(self):
        digest = hashlib.sha256(b"model").hexdigest()
        self.manager._loaded.return_value = True, [
            {"id": "walk", "sha256": "a" * 64},
            {"id": "stand", "sha256": "b" * 64},
        ]
        self.manager.model_versions.return_value = {"walk": {"version": "1.0.0", "sha256": "a" * 64}}
        self.manager.record_model_version.side_effect = OSError("disk full")
        selection = {"walk": {"sha256": digest, "current_sha256": "a" * 64,
                              "version": "1.0.1", "current_version": "1.0.0"}}
        compatibility = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.0.1", "sha256": digest},
            "stand": {"version": "1.0.1", "sha256": "b" * 64}}}}
        self.manager.apply.return_value = {"status": "applied", "model": {"id": "walk"}}
        with patch.object(self.updater, "check", return_value=compatibility):
            preview = self.updater.preview()
            self.assertIn("disk full", next(item["error"] for item in preview["failed"] if item["id"] == "stand"))
            self.updater.start(selection=selection)
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.assertEqual(self.updater.status()["job"]["items"][0]["state"], "applied")
        self.assertEqual(self.manager.apply.call_args.kwargs["model_version"], "1.0.1")
        self.assertEqual(self.manager.apply.call_args.kwargs["expected_current_version"], "1.0.0")

    def test_legacy_request_automatically_updates_only_known_newer_models(self):
        digest = hashlib.sha256(b"model").hexdigest()
        self.manager._loaded.return_value = True, [
            {"id": "walk", "sha256": "a" * 64},
            {"id": "stand", "sha256": "b" * 64},
            {"id": "sitstand", "sha256": "c" * 64},
            {"id": "ground_pick", "sha256": "d" * 64},
            {"id": "kick_left", "sha256": "e" * 64},
        ]
        self.manager.model_versions.return_value = {
            "walk": {"version": "1.0.0", "sha256": "a" * 64},
            "stand": {"version": "2.0.0", "sha256": "b" * 64},
            "sitstand": {"version": "1.0.0", "sha256": "c" * 64},
        }
        compatibility = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.0.1", "sha256": digest},
            "stand": {"version": "1.0.0", "sha256": digest},
            "sitstand": {"version": "1.0.0", "sha256": digest},
            "ground_pick": {"version": "1.0.1", "sha256": digest},
            "kick_left": {"version": "1.0.1", "sha256": "e" * 64},
        }}}
        self.manager.apply.return_value = {"status": "applied", "model": {"id": "walk"}}
        with patch.object(self.updater, "check", return_value=compatibility):
            self.updater.start()
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.manager.record_model_version.assert_called_once_with("kick_left", "e" * 64, "1.0.1")
        self.manager.apply.assert_called_once()
        self.assertEqual(self.manager.apply.call_args.args[0], "walk")
        self.assertEqual(self.manager.apply.call_args.kwargs["model_version"], "1.0.1")
        self.assertEqual(self.manager.apply.call_args.kwargs["expected_current_version"], "1.0.0")
        self.assertEqual([item["slot"] for item in self.updater.status()["job"]["items"]], ["walk"])

    def test_legacy_request_without_proven_upgrade_does_not_start(self):
        self.manager._loaded.return_value = True, [{"id": "walk", "sha256": "a" * 64}]
        for compatibility in (
            {"status": "compatible"},
            {"status": "compatible", "required": {"models": {
                "walk": {"version": "1.0.1", "sha256": "b" * 64}}}},
        ):
            with self.subTest(compatibility=compatibility), patch.object(self.updater, "check", return_value=compatibility):
                with self.assertRaisesRegex(ValueError, "没有可自动更新"):
                    self.updater.start()
        self.control.query.assert_not_called()
        self.manager.apply.assert_not_called()

    def test_legacy_request_rechecks_manifest_before_applying(self):
        digest = hashlib.sha256(b"model").hexdigest()
        self.manager._loaded.return_value = True, [{"id": "walk", "sha256": "a" * 64}]
        self.manager.model_versions.return_value = {"walk": {"version": "1.0.0", "sha256": "a" * 64}}
        original = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.0.1", "sha256": digest}}}}
        changed = {"status": "compatible", "required": {"models": {
            "walk": {"version": "1.0.2", "sha256": digest}}}}
        with patch.object(self.updater, "check", side_effect=[original, changed]):
            self.updater.start()
            self.assertTrue(self.updater.operation_lock.acquire(timeout=5))
        self.updater.operation_lock.release()
        self.manager.apply.assert_not_called()
        self.assertEqual(self.updater.status()["job"]["items"][0]["state"], "failed")

class MockResponse(io.BytesIO):
    headers = {}
