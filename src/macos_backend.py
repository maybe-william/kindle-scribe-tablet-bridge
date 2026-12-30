"""CoreGraphics implementation of the platform-neutral tablet output contract.

Only this adapter knows about Quartz event types and fields. Importing this
module does not load native frameworks, and tests can inject a Quartz double.
"""
from __future__ import annotations

from .macos_permissions import require_accessibility


class MacOSInputBackend:
    # Session-local synthetic tablet identifier; not a physical vendor ID.
    DEVICE_ID = 0x5342
    PEN = 1
    ERASER = 3

    def __init__(self, quartz=None):
        if quartz is None:
            require_accessibility(prompt=False)
            import Quartz as quartz
        self.q = quartz
        bounds = quartz.CGDisplayBounds(quartz.CGMainDisplayID())
        self.screen_width = float(bounds.size.width)
        self.screen_height = float(bounds.size.height)
        self._origin = float(bounds.origin.x), float(bounds.origin.y)
        self._source = quartz.CGEventSourceCreate(quartz.kCGEventSourceStatePrivate)
        if self._source is None:
            raise RuntimeError("Could not create a CoreGraphics event source")
        self._tip = self._aux = self._near = False
        self._eraser = False

    def _point(self, x, y):
        # Keep input inside the primary display rather than its exclusive edge.
        return (self._origin[0] + max(0, min(x, self.screen_width - 0.001)),
                self._origin[1] + max(0, min(y, self.screen_height - 0.001)))

    def _integer(self, event, field, value):
        self.q.CGEventSetIntegerValueField(event, getattr(self.q, field), int(value))

    def _double(self, event, field, value):
        self.q.CGEventSetDoubleValueField(event, getattr(self.q, field), float(value))

    def _post(self, event):
        if event is None:
            raise RuntimeError("Could not construct CoreGraphics input event")
        self.q.CGEventPost(self.q.kCGHIDEventTap, event)

    def _proximity(self, x, y, enter, eraser):
        q = self.q
        event = q.CGEventCreate(self._source)
        if event is None:
            raise RuntimeError("Could not construct pen proximity event")
        q.CGEventSetType(event, q.kCGEventTabletProximity)
        q.CGEventSetLocation(event, self._point(x, y))
        self._integer(event, "kCGTabletProximityEventDeviceID", self.DEVICE_ID)
        self._integer(event, "kCGTabletProximityEventSystemTabletID", self.DEVICE_ID)
        self._integer(event, "kCGTabletProximityEventPointerID", self.ERASER if eraser else self.PEN)
        self._integer(event, "kCGTabletProximityEventPointerType", self.ERASER if eraser else self.PEN)
        self._integer(event, "kCGTabletProximityEventEnterProximity", enter)
        self._post(event)

    def _ensure_proximity(self, x, y, eraser):
        if self._near and self._eraser != eraser:
            self._proximity(x, y, False, self._eraser)
            self._near = False
        if not self._near:
            self._eraser, self._near = eraser, True
            self._proximity(x, y, True, eraser)

    def _mouse(self, kind, button, x, y, *, tablet=False, pressure=0, tx=0, ty=0):
        q = self.q
        event = q.CGEventCreateMouseEvent(self._source, kind, self._point(x, y), button)
        if event is None:
            raise RuntimeError("Could not construct pointer event")
        if tablet:
            self._integer(event, "kCGMouseEventSubtype", q.kCGEventMouseSubtypeTabletPoint)
            self._integer(event, "kCGTabletEventDeviceID", self.DEVICE_ID)
            self._integer(event, "kCGTabletEventPointX", round(65535 * x / self.screen_width))
            self._integer(event, "kCGTabletEventPointY", round(65535 * y / self.screen_height))
            self._integer(event, "kCGTabletEventPointButtons", int(self._tip) | (int(self._aux) << 1))
            self._double(event, "kCGMouseEventPressure", pressure)
            self._double(event, "kCGTabletEventPointPressure", pressure)
            self._double(event, "kCGTabletEventTiltX", tx)
            self._double(event, "kCGTabletEventTiltY", ty)
        if kind in (q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp,
                    q.kCGEventRightMouseDown, q.kCGEventRightMouseUp):
            self._integer(event, "kCGMouseEventClickState", 1)
        self._post(event)

    def move(self, x, y, pressure, tilt_x, tilt_y, eraser):
        q = self.q
        self._ensure_proximity(x, y, eraser)
        if self._tip:
            kind, button = q.kCGEventLeftMouseDragged, q.kCGMouseButtonLeft
        elif self._aux:
            kind, button = q.kCGEventRightMouseDragged, q.kCGMouseButtonRight
        else:
            kind, button = q.kCGEventMouseMoved, q.kCGMouseButtonLeft
        self._mouse(kind, button, x, y, tablet=True,
                    pressure=pressure, tx=tilt_x, ty=tilt_y)

    def pen_down(self, x, y, pressure, tilt_x, tilt_y, eraser):
        self._ensure_proximity(x, y, eraser)
        self._tip = True
        self._mouse(self.q.kCGEventLeftMouseDown, self.q.kCGMouseButtonLeft,
                    x, y, tablet=True, pressure=pressure, tx=tilt_x, ty=tilt_y)

    def pen_up(self, x, y):
        if self._tip:
            self._tip = False
            try:
                self._mouse(self.q.kCGEventLeftMouseUp, self.q.kCGMouseButtonLeft, x, y, tablet=True)
            except Exception:
                self._tip = True
                raise

    def button_down(self, x, y):
        if not self._aux:
            self._aux = True
            self._mouse(self.q.kCGEventRightMouseDown, self.q.kCGMouseButtonRight, x, y)

    def button_up(self, x, y):
        if self._aux:
            self._aux = False
            try:
                self._mouse(self.q.kCGEventRightMouseUp, self.q.kCGMouseButtonRight, x, y)
            except Exception:
                self._aux = True
                raise

    def pen_leave(self, x, y):
        failure = None
        for release in (self.button_up, self.pen_up):
            try:
                release(x, y)
            except Exception as exc:
                failure = failure or exc
        if self._near:
            try:
                self._proximity(x, y, False, self._eraser)
            except Exception as exc:
                failure = failure or exc
            else:
                self._near = False
        if failure:
            raise failure

    def close(self):
        # The dispatcher has already released contact and proximity. Drop the
        # retained CoreGraphics source only after there can be no more events.
        self._source = None
