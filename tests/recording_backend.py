"""Non-injecting implementation of the platform-neutral InputBackend contract."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple
    time_ns: int


class RecordingBackend:
    def __init__(self, width: float = 1920, height: float = 1080, delay: float = 0):
        self.screen_width = width
        self.screen_height = height
        self.delay = delay
        self.closed = False
        self._condition = threading.Condition()
        self._calls = []

    def _record(self, name, *args):
        if self.delay:
            time.sleep(self.delay)
        with self._condition:
            self._calls.append(Call(name, args, time.monotonic_ns()))
            self._condition.notify_all()

    @property
    def calls(self):
        with self._condition:
            return tuple(self._calls)

    def wait_for_count(self, count, timeout=5):
        with self._condition:
            if not self._condition.wait_for(lambda: len(self._calls) >= count, timeout):
                raise AssertionError(f'Expected {count} calls, got {self._calls!r}')
            return tuple(self._calls)

    def move(self, x: float, y: float, pressure: float,
                 tilt_x: float, tilt_y: float, eraser: bool) -> None:
        self._record('move', x, y, pressure, tilt_x, tilt_y, eraser)

    def pen_down(self, x: float, y: float, pressure: float,
                 tilt_x: float, tilt_y: float, eraser: bool) -> None:
        self._record('pen_down', x, y, pressure, tilt_x, tilt_y, eraser)

    def pen_up(self, x: float, y: float) -> None:
        self._record('pen_up', x, y)

    def pen_leave(self, x: float, y: float) -> None:
        self._record('pen_leave', x, y)

    def button_down(self, x: float, y: float) -> None:
        self._record('button_down', x, y)

    def button_up(self, x: float, y: float) -> None:
        self._record('button_up', x, y)

    def send_shortcut(self, action):
        self._record('shortcut', action)

    def close(self):
        self.closed = True
