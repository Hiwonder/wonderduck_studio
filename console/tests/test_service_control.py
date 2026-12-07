import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.robot import workspace_rest
from app.system import service_control


class ServiceRestartTests(unittest.TestCase):
    def restart(self, reload_needed, rest_error=None, precise_allowed=True):
        guard = Mock()
        guard.contains.return_value = True
        calls = []

        def run(arguments, _description):
            calls.append(arguments)
            if "-l" in arguments and not precise_allowed:
                raise RuntimeError("not allowed")
            return reload_needed if "show" in arguments else ""

        with patch.object(service_control, "ManualPageGuard", return_value=guard), \
                patch.object(service_control, "_check_maintenance"), \
                patch.object(service_control, "ensure_rest", side_effect=rest_error) as ensure_rest, \
                patch.object(service_control, "rest_status", return_value=("rested", False)), \
                patch.object(service_control, "_run", side_effect=run), \
                patch.object(service_control.threading, "Timer") as timer:
            try:
                result = service_control.restart_robotd("/robot.sock")
                ensure_rest.assert_called_once_with("/robot.sock", timeout=10.0)
            finally:
                if timer.called:
                    timer.call_args.args[1]()
        return result, calls, timer.call_args.args[0]

    def test_restart_uses_precise_timer_without_unneeded_reload(self):
        result, calls, expiry = self.restart("no\n")
        self.assertIsNone(result["rest_warning"])
        self.assertFalse(any("daemon-reload" in command for command in calls))
        scheduled = next(command for command in calls if "/usr/bin/systemd-run" in command and "-l" not in command)
        self.assertIn("--on-active=2s", scheduled)
        self.assertIn("--timer-property=AccuracySec=100ms", scheduled)
        self.assertEqual(expiry, 35)

    def test_changed_service_config_is_reloaded(self):
        _, calls, _ = self.restart("yes\n")
        self.assertTrue(any("daemon-reload" in command for command in calls))

    def test_rest_failure_still_schedules_restart(self):
        result, calls, _ = self.restart("no\n", RuntimeError("rest failed"))
        self.assertEqual(result["rest_warning"], "rest failed")
        self.assertTrue(any("/usr/bin/systemd-run" in command for command in calls))

    def test_rest_timeout_still_schedules_restart(self):
        result, calls, _ = self.restart("no\n", TimeoutError())
        self.assertEqual(result["rest_warning"], "等待机器人休息完成超时")
        self.assertTrue(any("/usr/bin/systemd-run" in command and "-l" not in command for command in calls))

    def test_rest_wait_honors_restart_deadline(self):
        now = [0.0]
        clock = SimpleNamespace(monotonic=lambda: now[0],
                                sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        with patch.object(workspace_rest, "time", clock), \
                patch.object(workspace_rest, "rest_status", return_value=("resting", True)):
            with self.assertRaises(TimeoutError):
                workspace_rest.ensure_rest("/robot.sock", timeout=service_control.RESTART_REST_TIMEOUT)
        self.assertEqual(now[0], 10.0)

    def test_older_sudoers_falls_back_to_the_authorized_restart(self):
        _, calls, expiry = self.restart("no\n", precise_allowed=False)
        scheduled = next(command for command in calls if "/usr/bin/systemd-run" in command and "-l" not in command)
        self.assertNotIn("--timer-property=AccuracySec=100ms", scheduled)
        self.assertGreaterEqual(expiry, 62)
