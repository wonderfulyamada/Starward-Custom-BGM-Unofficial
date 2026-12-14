"""Regression: production monitor must satisfy pygame-ce 2.5.8 VIDEO_INIT_CHECK."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from gamepad_input import _GamepadMonitor

class StopMonitor(BaseException):
    pass

class StrictPygame:
    JOYBUTTONDOWN = 1
    JOYBUTTONUP = 2
    def __init__(self, already=False, fail_once=False):
        self.ready = already
        self.fail_once = fail_once
        self.display_calls = 0
        self.thread_ids = []
        self.display = SimpleNamespace(get_init=lambda: self.ready, init=self.init_display)
        self.joystick = SimpleNamespace(init=self.init_joystick, get_count=lambda: 0)
        self.event = SimpleNamespace(pump=self.pump, get=self.get)
        self.pumped = 0
    def init_display(self):
        self.display_calls += 1
        self.thread_ids.append(threading.get_ident())
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError('temporary video init fault')
        self.ready = True
    def init_joystick(self):
        self.thread_ids.append(threading.get_ident())
    def pump(self):
        self.thread_ids.append(threading.get_ident())
        if not self.ready:
            raise RuntimeError('video system not initialized')
        self.pumped += 1
    def get(self):
        if not self.ready:
            raise RuntimeError('video system not initialized')
        return []

class MonitorDisplayInitTests(unittest.TestCase):
    def run_monitor(self, pygame, sleeps):
        monitor = _GamepadMonitor(pygame_module=pygame, autostart=False)
        with patch('gamepad_input.time.sleep',side_effect=sleeps):
            with self.assertRaises(StopMonitor):
                monitor._run()
        return monitor
    def test_production_monitor_initializes_display_before_pumping(self):
        pygame = StrictPygame()
        monitor = self.run_monitor(pygame,[StopMonitor()])
        self.assertTrue(monitor.started.is_set())
        self.assertEqual(pygame.display_calls,1)
        self.assertEqual(pygame.pumped,1)
        self.assertEqual(set(pygame.thread_ids),{threading.get_ident()})
    def test_retries_temporary_display_init_failure(self):
        pygame = StrictPygame(fail_once=True)
        monitor = self.run_monitor(pygame,[None,StopMonitor()])
        self.assertTrue(monitor.started.is_set())
        self.assertEqual(pygame.display_calls,2)
        self.assertEqual(pygame.pumped,1)
    def test_event_reaches_registration_after_display_initialization(self):
        pygame = StrictPygame()
        event = SimpleNamespace(type=pygame.JOYBUTTONDOWN, button=5)
        pygame.event.get = lambda: [event]
        received = []
        class Capture:
            def _capture_event(self, value, *_types):
                received.append(value.button)
        capture = Capture()
        monitor = _GamepadMonitor(pygame_module=pygame, autostart=False)
        monitor.captures.add(capture)
        with patch('gamepad_input.time.sleep',side_effect=StopMonitor()):
            with self.assertRaises(StopMonitor):
                monitor._run()
        self.assertEqual(received,[5])
    def test_does_not_reinitialize_already_initialized_display(self):
        pygame = StrictPygame(already=True)
        self.run_monitor(pygame,[StopMonitor()])
        self.assertEqual(pygame.display_calls,0)
        self.assertEqual(pygame.pumped,1)

if __name__ == '__main__':
    unittest.main()
