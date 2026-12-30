"""Native Windows Ink pen output using the documented User32 injection ABI.

The module is importable on any host. WinDLL is only opened by the real
adapter/preflight; tests use the same packet layout with a fake API.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import ctypes as C
from dataclasses import dataclass
import logging
import time

log = logging.getLogger(__name__)

# Windows uses 32-bit LONG/DWORD even on 64-bit hosts. Do not use the host's
# c_long: it is 64 bits on many Unix test hosts.
U32, I32 = C.c_uint32, C.c_int32
ULONG_PTR = C.c_size_t
PT_PEN = 3
FEEDBACK_NONE = 3
IN_RANGE, IN_CONTACT = 0x0002, 0x0004
DOWN, UPDATE, UP = 0x10000, 0x20000, 0x40000
PEN_INVERTED, PEN_ERASER = 0x0002, 0x0004
PEN_MASK_PRESSURE, PEN_MASK_TILT_X, PEN_MASK_TILT_Y = 1, 4, 8
MOUSE_MOVE, RIGHT_DOWN, RIGHT_UP = 0x0001, 0x0008, 0x0010
MOUSE_VIRTUAL_DESK, MOUSE_ABSOLUTE = 0x4000, 0x8000
ERROR_NOT_READY = 21
ERROR_INVALID_PARAMETER = 87
RESET_LIMIT = 3
RESET_WINDOW_SECONDS = 10.0


class Point(C.Structure):
    _fields_ = [("x", I32), ("y", I32)]


class Rect(C.Structure):
    _fields_ = [("left", I32), ("top", I32), ("right", I32), ("bottom", I32)]


class PointerInfo(C.Structure):
    _fields_ = [
        ("pointerType", U32), ("pointerId", U32), ("frameId", U32),
        ("pointerFlags", U32), ("sourceDevice", C.c_void_p), ("hwndTarget", C.c_void_p),
        ("ptPixelLocation", Point), ("ptHimetricLocation", Point),
        ("ptPixelLocationRaw", Point), ("ptHimetricLocationRaw", Point),
        ("dwTime", U32), ("historyCount", U32), ("InputData", I32),
        ("dwKeyStates", U32), ("PerformanceCount", C.c_uint64),
        ("ButtonChangeType", U32),
    ]


class PenInfo(C.Structure):
    _fields_ = [("pointerInfo", PointerInfo), ("penFlags", U32), ("penMask", U32),
                ("pressure", U32), ("rotation", U32), ("tiltX", I32), ("tiltY", I32)]


class TouchInfo(C.Structure):
    _fields_ = [("pointerInfo", PointerInfo), ("touchFlags", U32), ("touchMask", U32),
                ("rcContact", Rect), ("rcContactRaw", Rect),
                ("orientation", U32), ("pressure", U32)]


class PointerUnion(C.Union):
    # The touch alternative is larger than PenInfo; keep the complete ABI.
    _fields_ = [("pointerInfo", PointerInfo), ("penInfo", PenInfo), ("touchInfo", TouchInfo)]


class PointerTypeInfo(C.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", U32), ("data", PointerUnion)]


class MouseInput(C.Structure):
    _fields_ = [("dx", I32), ("dy", I32), ("mouseData", U32), ("dwFlags", U32),
                ("time", U32), ("dwExtraInfo", ULONG_PTR)]


class KeyboardInput(C.Structure):
    _fields_ = [("wVk", C.c_uint16), ("wScan", C.c_uint16), ("dwFlags", U32),
                ("time", U32), ("dwExtraInfo", ULONG_PTR)]


class HardwareInput(C.Structure):
    _fields_ = [("uMsg", U32), ("wParamL", C.c_uint16), ("wParamH", C.c_uint16)]


class InputUnion(C.Union):
    _fields_ = [("mi", MouseInput), ("ki", KeyboardInput), ("hi", HardwareInput)]


class Input(C.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", U32), ("data", InputUnion)]


def _bind(user32, name, args, result):
    fn = getattr(user32, name)
    fn.argtypes, fn.restype = args, result
    return fn


def _user32():
    return C.WinDLL("user32", use_last_error=True)


def _last_error():
    # Tests run on hosts where ctypes has no Win32 last-error API.
    return getattr(C, "get_last_error", lambda: 0)()


def _error(operation, code):
    return RuntimeError(
        f"{operation} failed (Windows error {code}). "
        "Use an unlocked desktop and run both this app and the drawing app "
        "at normal user privilege. Secure/elevated windows may block input."
    )


class PenInjectionError(RuntimeError):
    """An explicit rejection from InjectSyntheticPointerInput, not SendInput."""

    def __init__(self, code, detail):
        self.code = code
        super().__init__(f"Injecting Windows pen event failed (Windows error {code}): {detail}")


@dataclass(frozen=True)
class PenPacket:
    """Bounded diagnostic metadata, never screenshot pixels or credentials."""

    flags: int
    pointer_id: int
    point: tuple[int, int]
    pressure: int
    tilt: tuple[int, int]
    pen_flags: int
    pen_mask: int

    @classmethod
    def from_native(cls, packet):
        pen = packet.penInfo
        info = pen.pointerInfo
        return cls(info.pointerFlags, info.pointerId,
                   (info.ptPixelLocation.x, info.ptPixelLocation.y),
                   pen.pressure, (pen.tiltX, pen.tiltY), pen.penFlags, pen.penMask)

    def __str__(self):
        return (f"flags=0x{self.flags:05x} id={self.pointer_id} point={self.point} "
                f"pressure={self.pressure} tilt={self.tilt} "
                f"penFlags=0x{self.pen_flags:x} penMask=0x{self.pen_mask:x}")


@contextmanager
def physical_pixels(user32):
    """Use real pixel coordinates on this thread, then restore its context."""
    set_context = _bind(user32, "SetThreadDpiAwarenessContext", [C.c_void_p], C.c_void_p)
    previous = set_context(C.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    if not previous:
        raise _error("Setting per-monitor DPI awareness", _last_error())
    try:
        yield
    finally:
        set_context(previous)


@dataclass(frozen=True)
class DisplayGeometry:
    width: int
    height: int
    virtual_x: int
    virtual_y: int
    virtual_width: int
    virtual_height: int

    def __post_init__(self):
        if (min(self.width, self.height, self.virtual_width, self.virtual_height) <= 0
                or self.virtual_x > 0 or self.virtual_y > 0
                or self.width - self.virtual_x > self.virtual_width
                or self.height - self.virtual_y > self.virtual_height):
            raise RuntimeError("Invalid Windows primary/virtual display geometry")

    def virtual_point(self, x, y):
        # The primary display's desktop origin is (0,0). Pen injection expects
        # positions measured from the top-left of the virtual desktop.
        px = max(0, min(round(x), self.width - 1)) - self.virtual_x
        py = max(0, min(round(y), self.height - 1)) - self.virtual_y
        return px, py

    def mouse_point(self, x, y):
        px, py = self.virtual_point(x, y)
        # SendInput's absolute virtual-desktop coordinates use 0..65535.
        return ((2 * px + 1) * 65536 // (2 * self.virtual_width),
                (2 * py + 1) * 65536 // (2 * self.virtual_height))


def _geometry(user32):
    metric = _bind(user32, "GetSystemMetrics", [I32], I32)
    # Caller holds the per-monitor-aware context.
    return DisplayGeometry(*(metric(i) for i in (0, 1, 76, 77, 78, 79)))


def capture_windows_primary(user32=None, grab=None):
    """Capture the same physical primary-display pixels used by the pen."""
    if user32 is None:
        user32 = _user32()
    if grab is None:
        from PIL.ImageGrab import grab
    with physical_pixels(user32):
        geometry = _geometry(user32)
        image = grab(all_screens=False).convert("L")
    if image.size != (geometry.width, geometry.height):
        raise RuntimeError("Windows screen capture and primary display dimensions differ. "
                           "Check display scaling or reconnect after changing monitors.")
    return image, geometry.width, geometry.height


class Win32API:
    """Thin resource owner; all native calls check their return values."""
    def __init__(self, user32=None, *, last_error=None):
        self.user32 = user32 if user32 is not None else _user32()
        self._last_error = last_error if last_error is not None else _last_error
        try:
            self._create = _bind(self.user32, "CreateSyntheticPointerDevice",
                                 [U32, U32, U32], C.c_void_p)
            self._inject = _bind(self.user32, "InjectSyntheticPointerInput",
                                 [C.c_void_p, C.POINTER(PointerTypeInfo), U32], I32)
            self._destroy = _bind(self.user32, "DestroySyntheticPointerDevice",
                                  [C.c_void_p], None)
            self._send_input = _bind(self.user32, "SendInput", [U32, C.POINTER(Input), I32], U32)
            with physical_pixels(self.user32):
                self.geometry = _geometry(self.user32)
        except AttributeError as exc:
            raise RuntimeError("Native Windows pen input requires Windows 10 version 1809 "
                               "or later (including Windows 11).") from exc
        self._handle = None
        self._last_packet = None
        self._open_pen()

    def _open_pen(self):
        self._handle = self._create(PT_PEN, 1, FEEDBACK_NONE)
        if not self._handle:
            raise _error("Creating Windows synthetic pen", self._last_error())
        self._last_packet = None

    def reset_pen(self):
        """Discard the invalid native stream; never replay a rejected packet."""
        self.close()
        with physical_pixels(self.user32):
            if _geometry(self.user32) != self.geometry:
                raise RuntimeError("Windows display geometry changed; reconnect to recalibrate")
        self._open_pen()

    def pen(self, packet):
        if not self._handle:
            raise RuntimeError("Windows pen device is closed")
        # Back-to-back edge events may hit a native timing limit. Retry only
        # ERROR_NOT_READY, never an ambiguous or other failed injection.
        deadline = time.monotonic() + 0.05
        while True:
            with physical_pixels(self.user32):
                if self._inject(self._handle, C.byref(packet), 1):
                    self._last_packet = PenPacket.from_native(packet)
                    return
                # Read last-error before another native operation can change it.
                code = self._last_error()
            if code != ERROR_NOT_READY or time.monotonic() >= deadline:
                detail = (f"rejected [{PenPacket.from_native(packet)}]; "
                          f"last accepted [{self._last_packet}]")
                error = PenInjectionError(code, detail)
                log.warning("%s", error)
                raise error
            time.sleep(0.001)

    def right_button(self, x, y, pressed):
        if not self._handle:
            raise RuntimeError("Windows pen device is closed")
        dx, dy = self.geometry.mouse_point(x, y)
        packet = Input()
        packet.type = 0  # INPUT_MOUSE
        packet.mi = MouseInput(dx, dy, 0,
                               MOUSE_MOVE | MOUSE_VIRTUAL_DESK | MOUSE_ABSOLUTE |
                               (RIGHT_DOWN if pressed else RIGHT_UP), 0, 0)
        with physical_pixels(self.user32):
            if self._send_input(1, C.byref(packet), C.sizeof(packet)) != 1:
                raise _error("Sending Windows auxiliary mouse button", self._last_error())

    def close(self):
        if self._handle:
            self._destroy(self._handle)
            self._handle = None


class WindowsInputBackend:
    """One physical synthetic pen; ordered hover, contact and release."""

    def __init__(self, api=None):
        self.api = api if api is not None else Win32API()
        self.screen_width = self.api.geometry.width
        self.screen_height = self.api.geometry.height
        self._near = self._tip = self._aux = self._eraser = False
        self._closed = self._closing = False
        # Track physical pen position independently from auxiliary mouse events.
        self._position = self._pen_position = (0, 0)
        self._tilt = (0, 0)
        self._wait_for_lift = False
        self._invalid_stream = False
        self._resets = deque()

    def _emit(self, x, y, flags, pressure=0, tilt=(0, 0), eraser=False):
        if self._closed:
            raise RuntimeError("Windows pen backend is closed")
        if self._invalid_stream:
            raise RuntimeError("Windows pen stream is invalid; no more pen packets may be injected")
        packet = PointerTypeInfo()
        packet.type = PT_PEN
        pen = packet.penInfo
        pen.pointerInfo.pointerType = PT_PEN
        pen.pointerInfo.pointerId = 1
        pen.pointerInfo.pointerFlags = flags
        pen.pointerInfo.ptPixelLocation = Point(*self.api.geometry.virtual_point(x, y))
        pen.penFlags = (PEN_INVERTED | PEN_ERASER) if eraser else 0
        # Barrel rotation is intentionally not advertised; the Kindle pipeline
        # does not supply it. Native pressure is normalized to 0..1024.
        pen.penMask = PEN_MASK_PRESSURE | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
        pen.pressure = round(max(0, min(pressure, 1)) * 1024)
        pen.tiltX, pen.tiltY = (round(max(-1, min(t, 1)) * 90) for t in tilt)
        self.api.pen(packet)
        self._position = self._pen_position = (x, y)
        self._tilt = tilt

    @contextmanager
    def _recover_invalid_parameter(self, *, interrupted_contact):
        try:
            yield
        except PenInjectionError as exc:
            if exc.code != ERROR_INVALID_PARAMETER:
                raise
            # A rejected transition may invalidate Windows' entire pen stream.
            # Even if recovery fails, cleanup must not inject into that stream.
            self._invalid_stream = True
            if self._closing:
                raise
            now = time.monotonic()
            while self._resets and now - self._resets[0] >= RESET_WINDOW_SECONDS:
                self._resets.popleft()
            if len(self._resets) >= RESET_LIMIT:
                raise RuntimeError(
                    f"Windows pen recovery limit reached ({RESET_LIMIT} resets in "
                    f"{RESET_WINDOW_SECONDS:g}s); disconnecting safely. Last rejection: {exc}"
                ) from exc
            self._resets.append(now)
            try:
                # Release a held auxiliary mouse button before replacing the pen.
                # Do not send another pen packet into an invalid native stream.
                self.button_up(*self._position)
                self.api.reset_pen()
            except Exception as reset_error:
                raise RuntimeError(
                    f"Windows pen recovery failed after error 87: {reset_error}; "
                    f"original rejection: {exc}"
                ) from reset_error
            self._near = self._tip = False
            self._invalid_stream = False
            self._wait_for_lift = interrupted_contact
            log.warning("Windows pen recovered from error 87; %s (reset %d/%d in %gs).",
                        "discarding remainder of interrupted stroke until lift"
                        if interrupted_contact else "ready for next hover or stroke",
                        len(self._resets), RESET_LIMIT, RESET_WINDOW_SECONDS)

    def _enter(self, x, y, tilt, eraser):
        if self._near and self._eraser != eraser:
            self.button_up(*self._position)
            self._leave_pen()
        if not self._near:
            self._emit(x, y, IN_RANGE | UPDATE, tilt=tilt, eraser=eraser)
            self._near, self._eraser = True, eraser
            return True
        return False

    def move(self, x, y, pressure, tilt_x, tilt_y, eraser):
        if self._wait_for_lift:
            return
        tilt = (tilt_x, tilt_y)
        with self._recover_invalid_parameter(interrupted_contact=self._tip):
            if not self._enter(x, y, tilt, eraser):
                self._emit(x, y, IN_RANGE | UPDATE | (IN_CONTACT if self._tip else 0),
                           pressure if self._tip else 0, tilt, eraser)

    def pen_down(self, x, y, pressure, tilt_x, tilt_y, eraser):
        if self._wait_for_lift:
            return
        tilt = (tilt_x, tilt_y)
        with self._recover_invalid_parameter(interrupted_contact=True):
            self._enter(x, y, tilt, eraser)
            flags = UPDATE if self._tip else DOWN
            self._emit(x, y, IN_RANGE | IN_CONTACT | flags, pressure, tilt, eraser)
            self._tip = True

    def _release_tip(self):
        if self._tip:
            # Release at the last ACCEPTED pen coordinate, not at a new
            # position received in the same device report as tip-up. An UP
            # must never implicitly draw/move a still-active contact.
            self._emit(*self._pen_position, IN_RANGE | UP,
                       tilt=self._tilt, eraser=self._eraser)
            self._tip = False

    def pen_up(self, x, y):
        if self._wait_for_lift:
            # Physical lift ends the suppression period; no stale native UP.
            self._wait_for_lift = False
            return
        if self._tip:
            with self._recover_invalid_parameter(interrupted_contact=False):
                self._release_tip()
                old_point = self.api.geometry.virtual_point(*self._pen_position)
                if self.api.geometry.virtual_point(x, y) != old_point:
                    # Any new coordinates are a zero-pressure HOVER after UP.
                    self._emit(x, y, IN_RANGE | UPDATE, tilt=self._tilt, eraser=self._eraser)

    def button_down(self, x, y):
        if not self._aux and not self._wait_for_lift:
            self.api.right_button(x, y, True)
            self._aux = True
            self._position = (x, y)

    def button_up(self, x, y):
        if self._aux:
            self.api.right_button(x, y, False)
            self._aux = False
            self._position = (x, y)

    def _leave_pen(self):
        if self._invalid_stream:
            # No legal transition is known. The controller will destroy the
            # synthetic device once the dispatcher has stopped.
            return
        self._release_tip()
        if self._near:
            self._emit(*self._pen_position, UPDATE, tilt=self._tilt, eraser=self._eraser)
            self._near = False

    def pen_leave(self, x, y):
        self._wait_for_lift = False
        failure = None
        try:
            self.button_up(x, y)
        except Exception as exc:
            failure = exc
        # Proximity ended: no need to hover at a new coordinate before exit.
        try:
            with self._recover_invalid_parameter(interrupted_contact=False):
                self._leave_pen()
        except Exception as exc:
            failure = failure or exc
        if failure:
            raise failure

    def close(self):
        """After dispatch has joined, retry releases and destroy the device."""
        if self._closed:
            return
        self._closing = True
        try:
            self.pen_leave(*self._position)
        finally:
            try:
                self.api.close()
            finally:
                self._closed = True


def check_windows():
    """Non-injecting preflight before SSH. No macOS-style prompts on Windows."""
    api = Win32API()
    try:
        try:
            capture_windows_primary(user32=api.user32)
        except OSError as exc:
            raise RuntimeError(f"Windows desktop capture is unavailable: {exc}. "
                               "Use an unlocked interactive desktop.") from exc
    finally:
        api.close()
