import contextlib
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.sensors.calibration import Calibration
from vendor.imu import imu_accel_calibration as accel


class ImuCalibrationProgressTests(unittest.TestCase):
    def test_rejected_face_shows_reason_until_retry_and_then_verifies(self):
        calibration = Calibration(Path(accel.__file__), 'test-port')
        calibration.owner = 'test-client'
        calibration.state.update(active=True, operation='calibrate')
        placements = []
        verification = []
        measurements = iter((
            ValueError('静止检查失败'),
            {'accel_mean': [1., 0., 0.]},
            {'accel_mean': [1., 0., 0.]},
            {'accel_mean': [-1., 0., 0.]},
            {'accel_mean': [-1., 0., 0.]},
        ))

        def simulate_continue(reader, hz, message, error):
            calibration._event(dict(waiting=True, message=message, error=error))
            placements.append(calibration.snapshot())
            resumed = calibration.control('calibration_next', calibration.owner)
            self.assertFalse(resumed['waiting'])
            self.assertNotIn('error', resumed)

        def capture_window(reader, args, report, attempt, key, seconds, label):
            if key == 'verification':
                verification.append(calibration.snapshot())
            value = next(measurements)
            if isinstance(value, ValueError):
                raise value
            return value

        args = SimpleNamespace(face=[], warmup=0, hz=50, output=None,
                               samples_seconds=5, verify_seconds=3)
        report = dict(attempts=[], pending_faces=['+X', '-X'], measurement={}, verification={})
        patches = (
            patch.object(accel, 'console_event', side_effect=lambda **event: calibration._event(event)),
            patch.object(accel, 'wait_for_placement', side_effect=simulate_continue),
            patch.object(accel, 'capture_window', side_effect=capture_window),
            patch.object(accel, 'collect'),
            patch.object(accel, 'save_progress'),
            patch.object(accel, 'print_face_feedback'),
            patch('app.sensors.calibration.os.write'),
            contextlib.redirect_stdout(io.StringIO()),
        )
        with contextlib.ExitStack() as stack:
            for mock in patches:
                stack.enter_context(mock)
            accel.capture_faces(None, args, report)

        first, retry, next_face = placements
        self.assertTrue(first['waiting'])
        self.assertIsNone(first['error'])
        self.assertTrue(retry['waiting'])
        self.assertEqual(retry['error'], '静止检查失败')
        self.assertIn('重新放稳', retry['message'])
        self.assertEqual(retry['pending_faces'], ['+X', '-X'])
        self.assertEqual(next_face['message'], '+X 已采集，请摆放下一面')
        self.assertIsNone(next_face['error'])
        self.assertEqual(next_face['pending_faces'], ['-X'])
        self.assertEqual([state['current_face'] for state in verification], ['+X', '-X'])
        self.assertTrue(all(state['message'] == '独立验证中' and not state['waiting']
                            for state in verification))
        self.assertEqual([attempt['accepted'] for attempt in report['attempts']], [False, True, True])
        self.assertEqual(report['pending_faces'], [])
