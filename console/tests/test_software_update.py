import hashlib
import http.client

from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer

from app.system import software_update
from app.system.runtime_config import software_build
from server import Handler, RequestBody


class SoftwareUpdateTests(unittest.TestCase):
    def setUp(self):
        def public_source(updater):
            name = updater[updater.index('--source') + 1]
            return {'source': name, 'channel': 'main', 'scheme': 'https', 'port': 443,
                    'host': 'gitee.com' if name == 'gitee' else 'api.github.com'}
        patcher = patch.object(software_update, 'update_source', side_effect=public_source)
        self.source_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_update_availability_uses_device_profile_with_legacy_device_tree_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "scripts" / "update.py").touch()
            profile = root / "device-version.json"
            compatible = root / "compatible"
            compatible.write_bytes(b"arduino,imola\0")

            profile.write_text('{"device_profile":"WD-RK3566-1G-SD32G"}', encoding="utf-8")
            self.assertFalse(software_update.available(root, compatible, profile))
            profile.write_text('{"device_profile":"WD-UNOQ-4G-32G"}', encoding="utf-8")
            self.assertTrue(software_update.available(root, compatible, profile))
            profile.write_text('{"hardware_version":"1.0.0"}', encoding="utf-8")
            self.assertTrue(software_update.available(root, compatible, profile))

            compatible.write_bytes(b"rockchip,rk3566\0")
            self.assertTrue(software_update.available(root, compatible, profile))
            profile.write_text('{"device_profile":"WD-RK3566-1G-SD32G"}', encoding="utf-8")
            self.assertTrue(software_update.available(root, compatible, profile))

    def test_upload_and_device_data_routes_read_query_parameters(self):
        with tempfile.TemporaryDirectory() as directory, \
                ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, \
                patch.object(software_update, "available", return_value=True), \
                patch.object(software_update, "active", return_value=False):
            server.studio = True
            server.robot_root = Path(directory)
            server.controller = SimpleNamespace(
                token="test-token", demo=False, readonly=False, lock=threading.RLock(),
                client_workspaces={"test-client": ("system", 0)},
            )
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
            worker.start()
            try:
                headers = {"X-Console-Client": "test-client", "X-Console-Token": "test-token",
                           "X-Studio-Workspace": "system", "Content-Type": "application/octet-stream"}
                for path, body, expected in (
                        ("/api/software-update/package?kind=source", b"source", 200),
                        ("/api/device-data?kind=gamepad-idle", b"not-json", 400)):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                    try:
                        connection.request("POST", path, body=body, headers=headers)
                        response = connection.getresponse()
                        response.read()
                        self.assertEqual(response.status, expected)
                    finally:
                        connection.close()
                source = software_update.upload_location(server.robot_root, "test-client") / "source.tar"
                self.assertEqual(source.read_bytes(), b"source")
            finally:
                server.shutdown()
                worker.join()

    def test_rollback_schedules_only_the_displayed_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup_id = ".software-update-example"
            (root / backup_id).mkdir()
            (root / backup_id / "previous.tar").touch()
            marker = b"runtime marker"
            (root / ".runtime-release.json").write_bytes(marker)
            (root / ".software-update-backup.json").write_text(json.dumps({
                "stage": backup_id, "version": "0.1.4",
                "installed_marker_sha256": hashlib.sha256(marker).hexdigest(),
            }))
            with patch.object(software_update, "schedule") as schedule:
                with self.assertRaisesRegex(ValueError, "备份已变化"):
                    software_update.handle(root, "/socket", {"language": "zh", "action": "rollback",
                                                            "backup_id": "wrong"}, 8090)
                schedule.assert_not_called()
                software_update.handle(root, "/socket", {"language": "zh", "action": "rollback",
                                                        "backup_id": backup_id}, 8090)
            self.assertEqual(schedule.call_args.args[-1], ["--rollback", backup_id])

    def test_offline_requires_both_packages_and_preserves_them_after_rejection(self):
        client = 'offline-client'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request = dict(action='offline-install', language='zh')
            with patch.object(software_update, 'active', return_value=False), \
                    patch.object(software_update, 'software_build', return_value=('0.1.5', None)), \
                    patch.object(software_update, 'synchronize_clock') as sync, \
                    patch.object(software_update, 'schedule_update') as schedule, \
                    patch.object(software_update, 'run_updater') as preflight:
                with self.assertRaisesRegex(ValueError, '请加载源码包'):
                    software_update.handle(root, '/run/robotd.sock', request, 8090, client)
                software_update.upload_package(root, client, 'source', 3, RequestBody(BytesIO(b'src'), 3))
                with self.assertRaisesRegex(ValueError, '请加载构建包'):
                    software_update.handle(root, '/run/robotd.sock', request, 8090, client)
                preflight.assert_not_called()
                software_update.upload_package(root, client, 'build', 3, RequestBody(BytesIO(b'bad'), 3))
                preflight.side_effect = RuntimeError('运行包 SHA-256 不匹配')
                with self.assertRaisesRegex(RuntimeError, 'SHA-256'):
                    software_update.handle(root, '/run/robotd.sock', request, 8090, client)
                schedule.assert_not_called()
                uploads = software_update.upload_location(root, client)
                self.assertEqual((uploads / 'source.tar').read_bytes(), b'src')
                software_update.upload_package(root, client, 'build', 3, RequestBody(BytesIO(b'new'), 3))
                preflight.side_effect = None
                preflight.return_value = json.dumps({'version': '0.1.6', 'sha256': 'a' * 64})
                accepted = software_update.handle(root, '/run/robotd.sock', request, 8090, client)
                sync.assert_not_called()
                scheduled = schedule.call_args.args[0]
                self.assertNotIn('--source', scheduled)
                source, build = map(Path, scheduled[scheduled.index('--offline') + 1:][:2])
                self.assertEqual((source.read_bytes(), build.read_bytes()), (b'src', b'new'))
                self.assertEqual(source.parent.name, '.software-update-offline-' + accepted['job_id'])

    def test_matching_version_is_compared_by_digest(self):
        installed = "a" * 64
        for current_digest, expected_version in ((installed, None), ("b" * 64, "0.1.5"), (None, "0.1.5")):
            with self.subTest(current_digest=current_digest), \
                    patch.object(software_update, "software_build", return_value=("0.1.5", current_digest)), \
                    patch.object(software_update, "check_update_network"), \
                    patch.object(software_update, "synchronize_clock"), \
                    patch.object(software_update, "run_updater",
                                 return_value=json.dumps({"version": "0.1.5", "sha256": installed,
                                                          "release_notes": "Notes for this version"})):
                result = software_update.handle(Path("/robot"), "/run/robotd.sock",
                                                {"action": "check", "language": "zh"}, 8090)
            self.assertEqual(result["version"], expected_version)
            self.assertNotIn("release_notes", result)
            if expected_version:
                self.assertEqual(result["sha256"], installed)

    def test_new_version_includes_release_notes(self):
        latest = {"version": "0.1.5", "sha256": "b" * 64, "release_notes": "First change\nSecond change"}
        with patch.object(software_update, "software_build", return_value=("0.1.4", "a" * 64)), \
                patch.object(software_update, "check_update_network"), \
                patch.object(software_update, "synchronize_clock"), \
                patch.object(software_update, "run_updater", return_value=json.dumps(latest)):
            result = software_update.handle(Path("/robot"), "/run/robotd.sock",
                                            {"action": "check", "language": "en"}, 8090)
        self.assertEqual(result, {"current": "0.1.4", **latest})

    def test_check_probes_network_before_restarting_time_service(self):
        steps = []
        def run_clock_command(command, _description):
            if command[0].endswith("/timedatectl"):
                return next(sync_status)
            if command[0].endswith("/systemctl"):
                return ("Id=systemd-timesyncd.service\nLoadState=not-found\nActiveState=inactive\n\n"
                        "Id=ntp.service\nLoadState=loaded\nActiveState=active\n")
            steps.append("NTP")
            self.assertEqual(command, ["sudo", "-n", "/usr/bin/systemctl", "restart", "ntp.service"])
            return ""

        sync_status = iter(("no\n", "no\n", "yes\n"))
        with patch.object(software_update, "_run", side_effect=run_clock_command), \
                patch.object(software_update, "check_update_network", side_effect=lambda source: steps.append(source['source'])), \
                patch.object(software_update.time, "sleep"), \
                patch.object(software_update, "software_build", return_value=("0.1.5", None)), \
                patch.object(software_update, "run_updater", side_effect=lambda *_: steps.append("HTTPS") or
                             json.dumps({"version": "0.1.5", "sha256": "a" * 64})):
            software_update.handle(Path("/robot"), "/run/robotd.sock",
                                   {"action": "check", "language": "zh"}, 8090)
        self.assertEqual(steps, ["gitee", "NTP", "HTTPS"])

    def test_synchronized_clock_skips_time_service_restart(self):
        with patch.object(software_update, "_run", return_value="yes\n") as run:
            software_update.synchronize_clock()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/timedatectl", "show", "--property=NTPSynchronized", "--value"])

    def test_sync_starts_installed_timesyncd_when_inactive(self):
        units = ("Id=systemd-timesyncd.service\nLoadState=loaded\nActiveState=inactive\n\n"
                 "Id=ntp.service\nLoadState=not-found\nActiveState=inactive\n")
        with patch.object(software_update, "_run", side_effect=("no\n", units, "", "yes\n")) as run:
            software_update.synchronize_clock()
        self.assertEqual(run.call_args_list[2].args[0],
                         ["sudo", "-n", "/usr/bin/systemctl", "restart", "systemd-timesyncd.service"])

    def test_missing_time_services_report_explicit_error(self):
        units = ("Id=systemd-timesyncd.service\nLoadState=not-found\nActiveState=inactive\n\n"
                 "Id=ntp.service\nLoadState=not-found\nActiveState=inactive\n")
        with patch.object(software_update, "_run", side_effect=("no\n", units)) as run:
            with self.assertRaisesRegex(RuntimeError, "设备未安装可用的网络时间同步服务"):
                software_update.synchronize_clock()
        self.assertEqual(run.call_count, 2)

    def test_network_timeout_stops_before_time_sync(self):
        with patch.object(software_update, "software_build", return_value=("0.1.5", None)), \
                patch.object(software_update.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 5)) as probe, \
                patch.object(software_update, "synchronize_clock") as sync, \
                patch.object(software_update, "run_updater") as updater:
            with self.assertRaisesRegex(RuntimeError, "设备无法连接更新服务器"):
                software_update.handle(Path("/robot"), "/run/robotd.sock",
                                       {"action": "check", "language": "en"}, 8090)
        self.assertEqual(probe.call_args.args[0][-2:], ["api.github.com", "443"])
        self.assertEqual(probe.call_args.kwargs["timeout"], 5)
        sync.assert_not_called()
        updater.assert_not_called()

    def test_check_reports_time_sync_timeout_before_connecting(self):
        with patch.object(software_update, "clock_synchronized", return_value=False), \
                patch.object(software_update, "clock_sync_service", return_value="ntp.service"), \
                patch.object(software_update.time, "monotonic", side_effect=(0, 25)), \
                patch.object(software_update, "check_update_network"), \
                patch.object(software_update, "_run"), \
                patch.object(software_update, "software_build", return_value=("0.1.5", None)), \
                patch.object(software_update, "run_updater") as updater:
            with self.assertRaisesRegex(RuntimeError, "网络时间同步超时"):
                software_update.handle(Path("/robot"), "/run/robotd.sock",
                                       {"action": "check", "language": "zh"}, 8090)
        updater.assert_not_called()

    def test_reinstall_is_bound_to_the_confirmed_build(self):
        requested = "b" * 64
        with patch.object(software_update, "software_build", return_value=("0.1.5", "a" * 64)), \
                patch.object(software_update, "active", return_value=False), \
                patch.object(software_update, "run_updater"), patch.object(software_update, "_run") as run:
            software_update.handle(Path("/robot"), "/run/robotd.sock",
                                   {"action": "install", "language": "en", "version": "0.1.5",
                                    "sha256": requested}, 8090)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--expected-sha256") + 1], requested)

    def test_internal_update_checks_and_schedules_the_development_release(self):
        internal = {'source': 'internal', 'channel': 'develop', 'scheme': 'http',
                    'host': '192.168.35.236', 'port': 3000}
        self.source_mock.side_effect = None
        self.source_mock.return_value = internal
        latest = {'version': '0.1.7-dev.1.10', 'sha256': 'b' * 64, 'release_notes': 'Test release'}
        for language in ('zh', 'en'):
            with self.subTest(language=language), \
                    patch.object(software_update, 'software_build', return_value=('0.1.7-dev.1.9', 'a' * 64)), \
                    patch.object(software_update, 'check_update_network') as network, \
                    patch.object(software_update, 'synchronize_clock') as clock, \
                    patch.object(software_update, 'run_updater', return_value=json.dumps(latest)), \
                    patch.object(software_update, 'schedule', return_value={'accepted': True}) as schedule:
                result = software_update.handle(Path('/robot'), '/run/robotd.sock',
                                                {'action': 'check', 'language': language}, 8090)
                self.assertEqual(result, {'current': '0.1.7-dev.1.9', 'source': 'internal', **latest})
                network.assert_called_once_with(internal)
                clock.assert_not_called()
                software_update.handle(Path('/robot'), '/run/robotd.sock',
                                       {'action': 'install', 'language': language, **latest}, 8090)
                self.assertIn('--version', schedule.call_args.args[-1])
                self.assertIn('0.1.7-dev.1.10', schedule.call_args.args[-1])

    def test_development_version_order_distinguishes_build_numbers(self):
        order = software_update.release_order
        self.assertLess(order('0.1.7-dev.1.9'), order('0.1.7-dev.1.10'))
        self.assertLess(order('0.1.7-dev.1.10'), order('0.1.7'))
        self.assertLess(order('0.1.7'), order('0.1.8-dev.0.0'))

    def test_internal_network_probe_uses_configured_port(self):
        source = {'host': '192.168.35.236', 'port': 3000}
        with patch.object(software_update.subprocess, 'run') as probe:
            software_update.check_update_network(source)
        self.assertEqual(probe.call_args.args[0][-2:], ['192.168.35.236', '3000'])

    def test_local_build_does_not_inherit_a_stale_release_digest(self):
        digest = "a" * 64
        revision = "1" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".runtime-release.json").write_text(json.dumps({
                "install_status": "installed", "tag": "v0.1.5", "version": "0.1.5",
                "source_revision": revision, "sha256": digest,
            }))
            identity = root / "identity.json"
            identity.write_text(json.dumps({"version": "0.1.5", "revision": revision}))
            self.assertEqual(software_build(root, identity), ("0.1.5", digest))
            identity.write_text(json.dumps({"version": "0.1.5", "revision": "2" * 40}))
            self.assertEqual(software_build(root, identity), ("0.1.5", None))
