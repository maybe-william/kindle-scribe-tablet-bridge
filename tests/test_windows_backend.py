"""Test native packet shapes and lifecycle without touching the host desktop."""
import ctypes as C
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from src.input_backend import InputBackend
from src import windows_backend as win


class APIRecorder:
    def __init__(self):
        # A monitor to the left and a monitor above the primary display.
        self.geometry = win.DisplayGeometry(2560, 1440, -1920, -1080, 4480, 2520)
        self.packets = []
        self.buttons = []
        self.closed = 0

    def pen(self, packet):
        self.packets.append(win.PointerTypeInfo.from_buffer_copy(bytes(packet)))

    def right_button(self, x, y, pressed):
        self.buttons.append((x, y, pressed))

    def close(self):
        self.closed += 1


class NativeDouble:
    def __init__(self):
        self.contexts = []
        self.SetThreadDpiAwarenessContext = Mock(side_effect=self.set_context)
        self.GetSystemMetrics = Mock(side_effect={
            0: 2560, 1: 1440, 76: -1920, 77: -1080, 78: 4480, 79: 2520,
        }.__getitem__)
        self.CreateSyntheticPointerDevice = Mock(return_value=17)
        self.DestroySyntheticPointerDevice = Mock()
        self.InjectSyntheticPointerInput = Mock(return_value=1)
        self.SendInput = Mock(return_value=1)

    def set_context(self, value):
        self.contexts.append(value.value if isinstance(value, C.c_void_p) else value)
        return 3


class WindowsBackendTests(unittest.TestCase):
    def setUp(self):
        self.api = APIRecorder()
        self.backend = win.WindowsInputBackend(self.api)

    def test_native_pen_contract_hover_contact_lift_leave(self):
        b = self.backend
        self.assertIsInstance(b, InputBackend)
        self.assertEqual((b.screen_width, b.screen_height), (2560, 1440))
        b.move(100, 200, .9, .1, -.2, False)
        b.pen_down(100, 200, .25, .5, -.5, False)
        b.move(101, 202, .75, -1, 1, False)
        b.pen_up(101, 202)
        b.move(105, 205, 0, 0, 0, False)
        b.pen_leave(105, 205)
        b.pen_leave(105, 205)
        info = [p.penInfo for p in self.api.packets]
        self.assertTrue(all(p.type == win.PT_PEN for p in self.api.packets))
        self.assertTrue(all(p.pointerInfo.pointerId == 1 for p in info))
        self.assertEqual([p.pointerInfo.pointerFlags for p in info], [
            win.IN_RANGE | win.UPDATE,
            win.IN_RANGE | win.IN_CONTACT | win.DOWN,
            win.IN_RANGE | win.IN_CONTACT | win.UPDATE,
            win.IN_RANGE | win.UP,
            win.IN_RANGE | win.UPDATE,
            win.UPDATE,
        ])
        self.assertEqual([p.pressure for p in info], [0, 256, 768, 0, 0, 0])
        self.assertEqual((info[1].tiltX, info[1].tiltY), (45, -45))
        self.assertEqual((info[2].tiltX, info[2].tiltY), (-90, 90))
        self.assertEqual(info[2].penMask, 13)  # pressure and tilt, no twist
        point = info[0].pointerInfo.ptPixelLocation
        self.assertEqual((point.x, point.y), (2020, 1280))

    def test_clamps_to_primary_display_and_no_pressure_when_hovering(self):
        self.backend.move(-10, 9000, 1, -5, 8, False)
        pen = self.api.packets[-1].penInfo
        self.assertEqual((pen.pointerInfo.ptPixelLocation.x, pen.pointerInfo.ptPixelLocation.y),
                         (1920, 2519))
        self.assertEqual((pen.pressure, pen.tiltX, pen.tiltY), (0, -90, 90))

    def test_eraser_and_auxiliary_mouse_release_are_independent(self):
        b = self.backend
        b.button_down(12, 34)
        b.move(12, 34, 0, 0, 0, True)
        b.pen_down(12, 34, .5, 0, 0, True)
        b.close()
        b.close()
        self.assertEqual(self.api.buttons, [(12, 34, True), (12, 34, False)])
        self.assertEqual([p.penInfo.penFlags for p in self.api.packets],
                         [win.PEN_INVERTED | win.PEN_ERASER] * 4)
        self.assertEqual(self.api.packets[-2].penInfo.pointerInfo.pointerFlags,
                         win.IN_RANGE | win.UP)
        self.assertEqual(self.api.packets[-1].penInfo.pointerInfo.pointerFlags, win.UPDATE)
        self.assertEqual(self.api.closed, 1)

    def test_failed_release_retries_during_close(self):
        b = self.backend
        b.pen_down(10, 20, .5, 0, 0, False)
        original = self.api.pen
        self.api.pen = Mock(side_effect=[RuntimeError("release failed"), None])
        with self.assertRaisesRegex(RuntimeError, "release failed"):
            b.pen_up(10, 20)
        self.api.pen = original
        b.close()
        self.assertEqual(self.api.packets[-2].penInfo.pointerInfo.pointerFlags,
                         win.IN_RANGE | win.UP)
        self.assertEqual(self.api.closed, 1)

    def test_destroy_even_if_final_release_fails(self):
        self.backend.pen_down(1, 2, .5, 0, 0, False)
        self.api.pen = Mock(side_effect=RuntimeError("blocked"))
        with self.assertRaisesRegex(RuntimeError, "blocked"):
            self.backend.close()
        self.assertEqual(self.api.closed, 1)


class Win32BindingTests(unittest.TestCase):
    def test_abi_sizes_and_union_layout_on_64_bit(self):
        # Win64 SDK layouts; still check fixed-width fields on every test host.
        self.assertEqual(C.sizeof(win.Point), 8)
        self.assertEqual(C.sizeof(win.Rect), 16)
        self.assertEqual(C.sizeof(win.U32), 4)
        self.assertEqual(C.sizeof(win.PointerUnion), C.sizeof(win.TouchInfo))
        if C.sizeof(C.c_void_p) == 8:
            self.assertEqual(C.sizeof(win.PointerInfo), 96)
            self.assertEqual(C.sizeof(win.PenInfo), 120)
            self.assertEqual(C.sizeof(win.PointerTypeInfo), 152)
            self.assertEqual(C.sizeof(win.Input), 40)
            self.assertEqual(win.PointerTypeInfo.data.offset, 8)

    def test_create_one_pen_and_retry_transient_not_ready(self):
        native = NativeDouble()
        native.InjectSyntheticPointerInput.side_effect = [0, 1, 1]
        api = win.Win32API(native, last_error=lambda: win.ERROR_NOT_READY)
        native.CreateSyntheticPointerDevice.assert_called_once_with(3, 1, 3)
        b = win.WindowsInputBackend(api)
        b.move(123, 456, 0, 0, 0, False)
        self.assertEqual(native.InjectSyntheticPointerInput.call_count, 2)
        pointer_arg = native.InjectSyntheticPointerInput.call_args.args[1]
        packet = C.cast(pointer_arg, C.POINTER(win.PointerTypeInfo)).contents
        self.assertEqual(packet.penInfo.pointerInfo.pointerFlags, win.IN_RANGE | win.UPDATE)
        self.assertEqual(native.contexts[-1], 3)
        b.close()
        native.DestroySyntheticPointerDevice.assert_called_once_with(17)

    def test_other_injection_error_is_reported_without_retry(self):
        native = NativeDouble()
        api = win.Win32API(native, last_error=lambda: 5)
        native.InjectSyntheticPointerInput.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "Windows error 5"):
            win.WindowsInputBackend(api).move(0, 0, 0, 0, 0, False)
        native.InjectSyntheticPointerInput.assert_called_once()
        api.close()

    def test_native_auxiliary_button_maps_to_absolute_virtual_desktop(self):
        native = NativeDouble()
        api = win.Win32API(native, last_error=lambda: 0)
        captured = []
        def send(count, ptr, size):
            captured.append((count, win.Input.from_buffer_copy(
                bytes(C.cast(ptr, C.POINTER(win.Input)).contents)), size))
            return 1
        native.SendInput.side_effect = send
        api.right_button(100, 200, True)
        api.right_button(100, 200, False)
        self.assertEqual([p.mi.dwFlags for _, p, _ in captured], [
            win.MOUSE_MOVE | win.MOUSE_VIRTUAL_DESK | win.MOUSE_ABSOLUTE | win.RIGHT_DOWN,
            win.MOUSE_MOVE | win.MOUSE_VIRTUAL_DESK | win.MOUSE_ABSOLUTE | win.RIGHT_UP,
        ])
        x, y = api.geometry.mouse_point(100, 200)
        self.assertEqual((captured[0][1].mi.dx, captured[0][1].mi.dy), (x, y))
        self.assertEqual((captured[0][0], captured[0][2]), (1, C.sizeof(win.Input)))
        api.close()

    def test_windows_capture_uses_physical_primary_display_not_virtual_desktop(self):
        native = NativeDouble()
        grab = Mock(return_value=Image.new("RGB", (2560, 1440)))
        image, width, height = win.capture_windows_primary(native, grab)
        self.assertEqual((image.mode, image.size, width, height), ("L", (2560, 1440), 2560, 1440))
        grab.assert_called_once_with(all_screens=False)
        self.assertEqual(native.contexts[-1], 3)
        grab.return_value = Image.new("RGB", (1707, 960))  # e.g. DPI-scaled mismatch
        with self.assertRaisesRegex(RuntimeError, "dimensions differ"):
            win.capture_windows_primary(native, grab)
        self.assertEqual(native.contexts[-1], 3)

    def test_preflight_captures_locally_and_destroys_pen_without_injecting(self):
        native = NativeDouble()
        api = win.Win32API(native, last_error=lambda: 0)
        with patch.object(win, "Win32API", return_value=api), \
             patch.object(win, "capture_windows_primary", side_effect=RuntimeError("capture unavailable")):
            with self.assertRaisesRegex(RuntimeError, "capture unavailable"):
                win.check_windows()
        native.InjectSyntheticPointerInput.assert_not_called()
        native.SendInput.assert_not_called()
        native.DestroySyntheticPointerDevice.assert_called_once_with(17)

    def test_missing_native_apis_report_required_version(self):
        with self.assertRaisesRegex(RuntimeError, "Windows 10 version 1809"):
            win.Win32API(object(), last_error=lambda: 0)


class WindowsPipelineTests(unittest.TestCase):
    def test_loopback_pen_and_rotated_mirror_then_disconnect(self):
        from pathlib import Path
        import tempfile
        from src.config import Config, KindleConfig
        from src.main import create_session
        from tests.kindle_stub import KindleStub, Digitizer, HOST, USER, PASSWORD
        from tests.test_pipeline import eventually

        api = APIRecorder()
        # A modest primary resolution keeps local frame processing inexpensive.
        api.geometry = win.DisplayGeometry(640, 480, -640, 0, 1280, 480)
        b = win.WindowsInputBackend(api)

        def capture():
            count = sum(p.penInfo.pointerInfo.pointerFlags == win.IN_RANGE | win.UP
                        for p in api.packets)
            return Image.new("L", (640, 480), min(255, 17 * count)), 640, 480

        with KindleStub(koreader_angle=270) as stub, tempfile.TemporaryDirectory() as d:
            hosts = Path(d) / "known_hosts"
            stub.write_known_hosts(hosts)
            config = Config(KindleConfig(host=HOST, port=stub.port, username=USER,
                                         password=PASSWORD, known_hosts_path=str(hosts)))
            session = create_session(config, backend_factory=lambda: b, capture=capture)
            try:
                self.assertTrue(session.start())
                stub.wait_for_stream()
                eventually(lambda: stub.screen_snapshot()[2] == 1)
                first = stub.screen_snapshot()[1]
                sampler = Digitizer()
                stub.send(b"".join(sampler.stroke(steps=3)), chunk_sizes=(1, 7, 19))
                eventually(lambda: len(api.packets) == 7)
                pen = api.packets[2].penInfo
                self.assertEqual((pen.tiltX, pen.tiltY), (17, 12))
                self.assertGreater(pen.pressure, 0)
                eventually(lambda: stub.screen_snapshot()[2] == 2, timeout=4)
                self.assertNotEqual(stub.screen_snapshot()[1], first)
            finally:
                session.close()
            self.assertEqual(session.failures(), [])
            self.assertEqual(api.closed, 1)
            self.assertIsNone(stub.screen_snapshot()[0])
        self.assertFalse(stub.errors, stub.errors)
