"""Dispatched pen state, calibration, and the native-output boundary."""
from __future__ import annotations

import threading
import time
import logging

from .calibration import Calibration, DeviceCapabilities
from .events import ControlCode, PenFrame
from .input_backend import InputBackend
from .reference_screen import ReferencePenState

log = logging.getLogger(__name__)


class TabletHandler:
    """One dispatcher owns pen output; reference workers see immutable snapshots.

    Do not draw until an initial rotation is known. A rotation during contact
    ends the old stroke at its last accepted position and waits for a physical
    lift, rather than connecting two different coordinate systems with a line.
    """

    def __init__(self, config, backend: InputBackend, capabilities: DeviceCapabilities):
        self.config = config
        self.backend = backend
        self.capabilities = capabilities
        # Validate geometry/settings immediately, but don't publish the mapping
        # until the rotation control message arrives.
        self._build(0)
        self._calibration = None
        self._reference = ReferencePenState()
        self._reference_position = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._position = None
        self._tip = self._button = self._near = False
        self._eraser = False
        self._blocked = False
        self._terminal = False

    def _build(self, angle):
        return Calibration.build(self.config.tablet, self.capabilities,
                                 self.backend.screen_width, self.backend.screen_height, angle)

    def reference_calibration(self):
        with self._lock:
            return self._calibration

    def reference_pen_state(self):
        with self._lock:
            return self._reference

    def reference_position(self):
        """Last successfully dispatched near-pen position and its mapping."""
        with self._lock:
            return self._reference_position

    def reference_wake_event(self):
        return self._wake

    def _contact(self, touching):
        # Publish a lift only AFTER the native release has been submitted.
        with self._lock:
            old = self._reference
            if old.touching == touching:
                return
            self._reference = ReferencePenState(
                touching, old.lift_count + int(not touching),
                time.monotonic() if not touching else old.last_lift_at)
        self._wake.set()

    def _release_output(self):
        """Try every outstanding release, even if one native call fails."""
        with self._lock:
            self._reference_position = None
        if self._position is None:
            return
        x, y = self._position
        failure = None
        if self._button:
            try:
                self.backend.button_up(x, y)
            except Exception as exc:
                failure = exc
            else:
                self._button = False
        if self._tip:
            try:
                self.backend.pen_up(x, y)
            except Exception as exc:
                failure = failure or exc
            else:
                self._tip = False
        if self._near or self._tip or self._button:
            try:
                self.backend.pen_leave(x, y)
            except Exception as exc:
                failure = failure or exc
            else:
                self._near = self._tip = self._button = False
        if failure:
            raise failure

    def release_input(self):
        """Idempotent output cleanup, on the dispatch thread."""
        try:
            self._release_output()
        finally:
            self._contact(False)
            self._blocked = False

    def on_control(self, code, value):
        if code == ControlCode.CTRL_DISCONNECT:
            if not self._terminal:
                self._terminal = True
                self.release_input()
            return
        if self._terminal or code != ControlCode.CTRL_ROTATION:
            return
        if type(value) is not int or value not in (0, 90, 180, 270):
            log.warning("Ignoring invalid tablet rotation")
            return
        current = self.reference_calibration()
        if current is not None and current.rotation == value:
            return
        new = self._build(value)
        if current is not None:
            # Also release the auxiliary button before the mapping changes.
            self._blocked = self.reference_pen_state().touching or self._button
            self._release_output()
        with self._lock:
            self._calibration = new
            self._reference_position = None
        self._wake.set()

    def on_pen(self, frame: PenFrame):
        if self._terminal:
            return
        c = self.reference_calibration()
        if c is None:
            return
        if not frame.in_range:
            self.release_input()
            return
        touching = frame.touching
        auxiliary = frame.button1 or frame.button2
        if self._blocked:
            if touching or auxiliary:
                return
            self._blocked = False
        if self._near and frame.eraser != self._eraser:
            # Switching tools during a stroke must not create a cross-tool drag.
            self._release_output()
            if touching:
                self._blocked = True
                return
        x, y = c.map_coords(frame.x, frame.y)
        pressure = c.map_pressure(frame.pressure, True) if touching else 0.0
        tx, ty = c.map_tilt_pair(frame.tilt_x, frame.tilt_y)
        self._position = x, y
        self._eraser = frame.eraser
        # A press is marked before calling the backend: posting may fail
        # after some native side effect; cleanup must still attempt release.
        self._near = True
        if touching:
            self._contact(True)
        if auxiliary and not self._button:
            self._button = True
            self.backend.button_down(x, y)
        elif self._button and not auxiliary:
            self.backend.button_up(x, y)
            self._button = False
        if touching and not self._tip:
            self._tip = True
            self.backend.pen_down(x, y, pressure, tx, ty, frame.eraser)
        elif self._tip and not touching:
            self.backend.pen_up(x, y)
            self._tip = False
        else:
            self.backend.move(x, y, pressure, tx, ty, frame.eraser)
        if not touching:
            self._contact(False)
        with self._lock:
            self._reference_position = (c, x, y)
