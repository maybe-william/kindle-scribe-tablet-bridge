"""POC reference screen: geometry, atomic transport and independent controls."""
import subprocess
import shlex
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from src.calibration import Calibration, DeviceCapabilities
from src.config import TabletConfig
from src.events import ControlCode, PenFrame
from src.reference_screen import (CACHE_INTERVAL, MIN_REFRESH_INTERVAL, PEN_LIFT_DELAY,
                                           ReferenceScreen, encode_frame, frame_command)
from src.koreader_screen import ACK_PATH, FRAME_PREFIX
from src.session import TabletSession
from tests.foundation_support import config_for, handler_for


class ReferenceGeometryTests(unittest.TestCase):
    def test_calibrated_crop_and_orientation_all_four_angles(self):
        # The dark rectangle is the exact drawable area; surrounding UI is white.
        tablet = TabletConfig(screen_region=(.1, .2, .7, .6))
        caps = DeviceCapabilities.from_config(tablet, {"x": (10, 310), "y": (20, 420)})
        for angle in (0, 90, 180, 270):
            with self.subTest(angle=angle):
                cal = Calibration.build(tablet, caps, 1000, 800, angle)
                image = Image.new("L", (2000, 1600), 255)  # Retina factor 2
                box = tuple(round(v * 2) for v in (cal.offset_x, cal.offset_y,
                    cal.offset_x + cal.width * cal.scale, cal.offset_y + cal.height * cal.scale))
                image.paste(0, box)
                # Asymmetric left/right markers detect unwanted flips.
                midpoint = (box[0] + box[2]) // 2
                image.paste(68, (midpoint, box[1], box[2], box[3]))
                header, pixels = encode_frame(image, 1000, 800, cal).split(b"\n", 1)
                _, actual_angle, w, h = header.split()
                w, h = int(w), int(h)
                self.assertEqual(int(actual_angle), angle)
                self.assertEqual(max(w, h), 800)
                self.assertAlmostEqual(w / h, cal.width / cal.height, delta=.003)
                self.assertEqual(len(pixels), w*h)
                self.assertEqual(pixels[(h//2)*w+w//4], 0)
                self.assertEqual(pixels[(h//2)*w+(3*w)//4], 68)
                self.assertTrue(set(pixels) <= set(range(0, 256, 17)))

    def test_wait_for_initial_rotation_then_publish_actual_calibration(self):
        handler, _ = handler_for(config_for())
        self.assertIsNone(handler.reference_calibration())
        for angle in (270, 90, 0, 180):
            handler.on_control(ControlCode.CTRL_ROTATION, angle)
            self.assertIsNotNone(handler.reference_calibration())
            self.assertEqual(handler.reference_calibration().rotation, angle)


class ReferencePenTests(unittest.TestCase):
    def test_only_contact_edges_change_reference_pen_state(self):
        handler, backend = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        hover = PenFrame(in_range=True, x=100, y=200)
        down = PenFrame(in_range=True, touching=True, x=100, y=200, pressure=100)
        initial = handler.reference_pen_state()
        handler.on_pen(hover)
        self.assertIs(handler.reference_pen_state(), initial)
        handler.on_pen(down)
        contact = handler.reference_pen_state()
        self.assertTrue(contact.touching)
        self.assertEqual(contact.lift_count, 0)
        handler.on_pen(down)
        self.assertIs(handler.reference_pen_state(), contact)
        handler.on_pen(hover)
        lifted = handler.reference_pen_state()
        self.assertFalse(lifted.touching)
        self.assertEqual(lifted.lift_count, 1)
        self.assertIsNotNone(lifted.last_lift_at)
        self.assertEqual(backend.calls[-1].name, "pen_up")
        self.assertTrue(contact.touching)  # old snapshot did not mutate
        handler.on_pen(hover)
        handler.on_pen(PenFrame())
        self.assertIs(handler.reference_pen_state(), lifted)
        handler.on_pen(down)
        handler.on_pen(PenFrame())  # proximity exits without a separate lift
        self.assertEqual(handler.reference_pen_state().lift_count, 2)
        self.assertFalse(handler.reference_pen_state().touching)
        handler.on_pen(PenFrame())
        self.assertEqual(handler.reference_pen_state().lift_count, 2)
        handler.on_pen(down)
        handler.release_input()
        self.assertEqual(handler.reference_pen_state().lift_count, 3)
        self.assertFalse(handler.reference_pen_state().touching)


class ReferenceProtocolTests(unittest.TestCase):
    def test_atomic_frame_and_token_isolation(self):
        token = "a" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ack, path = root / "ack", root / ("frame-" + token)
            # The shell command normally runs on Linux/Kindle, not the Mac.
            uptime = root / "uptime"
            uptime.write_text("1234.56 7890.12\n")
            def run(clear=False, payload=b"", regions=False):
                command = (frame_command(token, clear, regions=regions)
                           .replace(ACK_PATH, str(ack))
                           .replace(FRAME_PREFIX, str(root / "frame-"))
                           .replace("/proc/uptime", shlex.quote(str(uptime))))
                return subprocess.run(["sh", "-c", command], input=payload,
                                      capture_output=True, timeout=3)
            ack.write_text("b" * 32)
            self.assertNotEqual(run(payload=b"new").returncode, 0)
            self.assertFalse(path.exists())
            ack.write_text(token)
            payload = b"frame\n\x00\xff"
            self.assertEqual(run(payload=payload).returncode, 0)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(list(root.glob("frame-*")), [path])
            pending = Path(str(path) + ".pending")
            pending.write_bytes(b"aborted previous upload")
            for i in range(25):
                frame = payload + str(i).encode()
                self.assertEqual(run(payload=frame).returncode, 0)
                self.assertEqual(path.read_bytes(), frame)
                self.assertEqual(list(root.glob("frame-*")), [path])
            pending.write_bytes(b"aborted final upload")
            trace = Path(str(path) + ".rendered")
            trace_pending = Path(str(trace) + ".pending")
            trace.write_bytes(b"mirror-render loaded=abc painted=abc\n")
            trace_pending.touch()
            serial = b"c" * 32
            result = run(payload=serial + b" 0 2 2\nabcd")
            self.assertEqual(result.returncode, 0)
            self.assertIn(b"mirror-commit serial=" + serial + b" uptime=1234.56\n", result.stdout)
            self.assertIn(trace.read_bytes(), result.stdout)
            full_before = path.read_bytes()
            regional = Path(str(path) + ".regions")
            regional_pending = Path(str(regional) + ".pending")
            for i in range(5):
                region = b"x" + bytes([i])
                self.assertEqual(run(payload=region, regions=True).returncode, 0)
                self.assertEqual(regional.read_bytes(), region)
                self.assertEqual(path.read_bytes(), full_before)
            regional_pending.touch()
            self.assertEqual(run(clear=True).returncode, 0)
            self.assertFalse(regional.exists())
            self.assertFalse(regional_pending.exists())
            self.assertFalse(path.exists())
            self.assertFalse(pending.exists())
            self.assertFalse(trace.exists())
            self.assertFalse(trace_pending.exists())

    def test_bad_token_rejected(self):
        with self.assertRaises(ValueError):
            frame_command("not a valid token")


class ReferenceWorkerTests(unittest.TestCase):
    def wait_for(self, fn):
        deadline = time.monotonic() + 3
        while not fn():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(.01)

    def test_start_stop_then_restart_and_live_rotation(self):
        handler, _ = handler_for(config_for())
        transport = Mock()
        capture = Mock(side_effect=lambda: (Image.new("L", (1920, 1080)), 1920, 1080))
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event())
        worker.start()
        try:
            self.assertEqual(worker.status()[0], "idle")
            worker.request(True)
            self.assertEqual(worker.status()[0], "starting")
            capture.assert_not_called()
            handler.on_control(ControlCode.CTRL_ROTATION, 90)
            self.wait_for(lambda: worker.status()[0] == "active")
            self.assertEqual(transport.publish.call_args.args[0].split()[1], b"90")
            handler.on_control(ControlCode.CTRL_ROTATION, 270)
            self.wait_for(lambda: transport.publish.call_count >= 2)
            self.assertEqual(transport.publish.call_args.args[0].split()[1], b"270")
            worker.request(False)
            self.wait_for(lambda: worker.status()[0] == "idle")
            transport.clear.assert_called_once()
            worker.request(True)
            self.wait_for(lambda: worker.status()[0] == "active")
            self.assertEqual(transport.publish.call_count, 3)
        finally:
            worker.close()
        self.assertEqual(transport.clear.call_count, 2)

    def test_continuous_default_publishes_during_contact_at_half_second_cadence(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
        transport = Mock()
        captures, publishes = [], []

        def capture():
            captures.append(time.monotonic())
            return Image.new("L", (1920, 1080), len(captures) * 17), 1920, 1080

        def publish(payload):
            publishes.append(time.monotonic())

        transport.publish.side_effect = publish
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event())
        with self.assertLogs("src.reference_screen", level="INFO") as logs:
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: len(publishes) >= 3)
                self.assertTrue(handler.reference_pen_state().touching)
                self.assertEqual(handler.reference_pen_state().lift_count, 0)
                for i in (1, 2):
                    self.assertGreaterEqual(publishes[i] - publishes[i-1], .49)
                    self.assertLess(publishes[i] - publishes[i-1], .85)
                    self.assertGreaterEqual(captures[i] - captures[i-1], .49)
                self.assertEqual(worker.status(), ("active", ""))
            finally:
                worker.close()
        self.assertTrue(any("published trigger=continuous" in line
                            and "capture+gray=" in line and "encode=" in line
                            and "upload=" in line and "capture_to_ack=" in line
                            for line in logs.output))

    def test_continuous_slow_upload_skips_old_frames_without_extra_cooldown(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        entered, release, fifth_capture, release_capture = (
            threading.Event() for _ in range(4))
        transport = Mock()
        captures, publishes = [], []

        def capture():
            captures.append(len(captures) + 1)
            if captures[-1] == 5:
                fifth_capture.set()
                if not release_capture.wait(3):
                    raise TimeoutError("test capture was not released")
            return Image.new("L", (1920, 1080), captures[-1] * 17), 1920, 1080

        def publish(payload):
            publishes.append((time.monotonic(), payload.split(b"\n", 1)[1][0]))
            if len(publishes) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test upload was not released")

        transport.publish.side_effect = publish
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 wake_event=handler.reference_wake_event())
        with patch("src.reference_screen.CACHE_INTERVAL", .3):
            worker.start()
            try:
                worker.request(True)
                self.assertTrue(entered.wait(3))
                # Four completed frames, one capture paused, one SSH upload.
                self.assertTrue(fifth_capture.wait(3))
                self.assertEqual([value for _, value in publishes], [17])
                at_release = time.monotonic()
                release.set()
                self.wait_for(lambda: len(publishes) >= 2)
                # Skip frames 2 and 3; send frame 4 as soon as SSH is free.
                self.assertEqual(publishes[1][1], 68)
                self.assertLess(publishes[1][0] - at_release, .25)
                worker.request(False)
                release_capture.set()
                self.wait_for(lambda: worker.status()[0] == "idle")
                self.assertEqual(len(publishes), 2)
                transport.clear.assert_called_once()
            finally:
                release.set()
                release_capture.set()
                worker.close()

    def test_continuous_slow_capture_does_not_add_another_interval(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        first_capture, release, second_capture = (threading.Event() for _ in range(3))
        captures = []

        def capture():
            captures.append(time.monotonic())
            if len(captures) == 1:
                first_capture.set()
                if not release.wait(3):
                    raise TimeoutError("test capture was not released")
            else:
                second_capture.set()
            return Image.new("L", (1920, 1080), 0), 1920, 1080

        worker = ReferenceScreen(Mock(), handler.reference_calibration, capture,
                                 wake_event=handler.reference_wake_event())
        with patch("src.reference_screen.CACHE_INTERVAL", .3):
            worker.start()
            try:
                worker.request(True)
                self.assertTrue(first_capture.wait(3))
                time.sleep(.4)
                released = time.monotonic()
                release.set()
                self.assertTrue(second_capture.wait(3))
                self.assertLess(captures[1] - released, .25)
            finally:
                release.set()
                worker.close()

    def test_lifts_coalesce_and_refresh_is_capped_even_when_idle_timer_due(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        down = PenFrame(in_range=True, touching=True, x=100, y=200, pressure=100)
        up = PenFrame(in_range=True, x=100, y=200)
        transport = Mock()
        published = []
        capture_times = []

        def capture():
            capture_times.append(time.monotonic())
            return Image.new("L", (1920, 1080), len(capture_times) * 17), 1920, 1080

        transport.publish.side_effect = lambda _: published.append(time.monotonic())
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event(), continuous=False)
        with patch("src.reference_screen.INTERVAL", 1.2):
            handler.on_pen(down)
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: len(capture_times) >= 1)
                self.assertEqual(published, [])  # Local capture is not a send.
                handler.on_pen(up)
                self.wait_for(lambda: worker.status()[0] == "active")
                self.assertEqual(len(published), 1)

                handler.on_pen(down)
                # Past both the one-second cap and the idle deadline.
                capture_count = len(capture_times)
                time.sleep(1.4)
                self.assertGreater(len(capture_times), capture_count)
                self.assertEqual(len(published), 1)
                handler.on_pen(up)
                time.sleep(.06)
                handler.on_pen(down)
                handler.on_pen(up)
                latest_lift = handler.reference_pen_state().last_lift_at
                self.wait_for(lambda: len(published) == 2)
                self.assertGreaterEqual(published[1], latest_lift + PEN_LIFT_DELAY)

                # Several short strokes while the cap is active leave just one
                # pending refresh, not one queued capture per lift.
                for _ in range(4):
                    handler.on_pen(down)
                    handler.on_pen(up)
                    time.sleep(.04)
                self.assertEqual(len(published), 2)
                self.wait_for(lambda: len(published) == 3)
                self.assertGreaterEqual(published[2] - published[1],
                                        MIN_REFRESH_INTERVAL)
                self.assertGreater(len(capture_times), len(published))
            finally:
                worker.close()

    def test_lift_is_serviced_before_five_second_idle_deadline(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        color = [0]
        worker = ReferenceScreen(
            transport, handler.reference_calibration,
            lambda: (Image.new("L", (1920, 1080), color[0]), 1920, 1080),
            pen_state=handler.reference_pen_state,
            wake_event=handler.reference_wake_event(), continuous=False)
        # A 30-second fallback polling period makes a missing direct wake fail.
        with patch("src.reference_screen.PEN_STATE_POLL", 30), \
                self.assertLogs("src", level="INFO") as logs:
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: worker.status()[0] == "active")
                # Let the worker reach its idle-deadline wait.
                time.sleep(.1)
                handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
                color[0] = 51
                handler.on_pen(PenFrame(in_range=True))
                # wait_for's three-second deadline is shorter than the idle timer.
                self.wait_for(lambda: transport.publish.call_count == 2)
            finally:
                worker.close()
        self.assertTrue(any("published trigger=pen-lift lift=1" in m for m in logs.output))

    def test_lift_retries_when_first_capture_precedes_rendered_stroke(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        color = [0]
        worker = ReferenceScreen(
            transport, handler.reference_calibration,
            lambda: (Image.new("L", (1920, 1080), color[0]), 1920, 1080),
            pen_state=handler.reference_pen_state,
            wake_event=handler.reference_wake_event(), continuous=False)
        with patch.multiple("src.reference_screen",
                            CACHE_INTERVAL=.20, MIN_REFRESH_INTERVAL=.10,
                            PEN_LIFT_DELAY=.05), \
                self.assertLogs("src", level="INFO") as logs:
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: worker.status()[0] == "active")
                handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
                handler.on_pen(PenFrame(in_range=True))
                # Keep the app's image unchanged until a fresh eligible cached
                # frame is rejected. The next cache entry will show the stroke.
                self.wait_for(lambda: any("unchanged (attempt 1/3)" in m
                                          for m in logs.output))
                transport.publish.assert_called_once()
                color[0] = 85
                self.wait_for(lambda: transport.publish.call_count == 2)
            finally:
                worker.close()
        self.assertTrue(any("published trigger=pen-lift lift=1" in m for m in logs.output))

    def test_unchanged_lift_has_bounded_delivery_attempts(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        capture = Mock(side_effect=lambda: (Image.new("L", (1920, 1080)), 1920, 1080))
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event(), continuous=False)
        with patch.multiple("src.reference_screen",
                            CACHE_INTERVAL=.1, MIN_REFRESH_INTERVAL=.1,
                            PEN_LIFT_DELAY=.02), \
                self.assertLogs("src", level="INFO") as logs:
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: worker.status()[0] == "active")
                handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
                handler.on_pen(PenFrame(in_range=True))
                self.wait_for(lambda: any("unchanged (attempt 2/3)" in m
                                          for m in logs.output))
                count = capture.call_count
                time.sleep(.4)
                # The local cache keeps running, but the unchanged lift must
                # not cause unbounded delivery retries or duplicate uploads.
                self.assertGreater(capture.call_count, count)
                self.assertEqual(sum("unchanged (attempt " in m for m in logs.output), 2)
                transport.publish.assert_called_once()
            finally:
                worker.close()

    def test_stop_wakes_worker_waiting_for_pen_lift(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
        transport = Mock()
        capture = Mock(side_effect=lambda: (Image.new("L", (1920, 1080)), 1920, 1080))
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event(), continuous=False)
        with patch("src.reference_screen.CACHE_INTERVAL", .1):
            worker.start()
            try:
                time.sleep(.12)
                capture.assert_not_called()
                worker.request(True)
                self.wait_for(lambda: capture.call_count >= 2)
                transport.publish.assert_not_called()
                worker.request(False)
                self.wait_for(lambda: worker.status()[0] == "idle")
                count = capture.call_count
                time.sleep(.25)
                self.assertEqual(capture.call_count, count)
                transport.clear.assert_called_once()
                transport.publish.assert_not_called()
            finally:
                worker.close()

    def test_local_cache_cadence_does_not_send_unrequested_frames(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        captures = []
        def capture():
            captures.append(time.monotonic())
            return Image.new("L", (1920, 1080), len(captures) * 17), 1920, 1080

        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event(), continuous=False)
        worker.start()
        try:
            worker.request(True)
            self.wait_for(lambda: worker.status()[0] == "active")
            self.wait_for(lambda: len(captures) >= 3)
            self.assertGreaterEqual(captures[1] - captures[0], CACHE_INTERVAL - .01)
            self.assertGreaterEqual(captures[2] - captures[1], CACHE_INTERVAL - .01)
            transport.publish.assert_called_once()
        finally:
            worker.close()

    def test_continuous_idle_refresh_skips_duplicate_images(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        color = [0]
        capture = Mock(side_effect=lambda: (
            Image.new("L", (1920, 1080), color[0]), 1920, 1080))
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event())
        with patch("src.reference_screen.CACHE_INTERVAL", .1):
            worker.start()
            try:
                worker.request(True)
                self.wait_for(lambda: worker.status()[0] == "active")
                self.wait_for(lambda: capture.call_count >= 2)
                # A new serial alone is not a changed screenshot.
                transport.publish.assert_called_once()
                color[0] = 85
                self.wait_for(lambda: transport.publish.call_count == 2)
            finally:
                worker.close()

    def test_complete_stroke_during_capture_discards_stale_frame(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        entered, release = threading.Event(), threading.Event()
        transport = Mock()
        attempts = []

        def capture():
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test capture was not released")
            return Image.new("L", (1920, 1080), attempts[-1] * 17), 1920, 1080

        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event(), continuous=False)
        with patch.multiple("src.reference_screen",
                            MIN_REFRESH_INTERVAL=.15, PEN_LIFT_DELAY=.05,
                            PEN_STATE_POLL=.01):
            worker.start()
            try:
                worker.request(True)
                self.assertTrue(entered.wait(3))
                handler.on_pen(PenFrame(in_range=True, touching=True, pressure=100))
                handler.on_pen(PenFrame(in_range=True))
                release.set()
                self.wait_for(lambda: worker.status()[0] == "active")
                self.assertGreaterEqual(len(attempts), 2)
                transport.publish.assert_called_once()
                pixels = transport.publish.call_args.args[0].split(b"\n", 1)[1]
                self.assertNotEqual(set(pixels), {17})  # Pre-lift cached image forbidden.
            finally:
                release.set()
                worker.close()

    def test_stop_serializes_clear_after_inflight_upload(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        entered, release = threading.Event(), threading.Event()
        calls = []
        def publish(payload):
            entered.set()
            release.wait(3)
            calls.append("publish")
        transport = Mock()
        transport.publish.side_effect = publish
        transport.clear.side_effect = lambda: calls.append("clear")
        capture = Mock(side_effect=lambda: (Image.new("L", (1920, 1080)), 1920, 1080))
        worker = ReferenceScreen(transport, handler.reference_calibration, capture,
                                 pen_state=handler.reference_pen_state,
                                 wake_event=handler.reference_wake_event())
        worker.start()
        try:
            worker.request(True)
            self.assertTrue(entered.wait(3))
            # The next local frame is prepared even while SSH is blocked.
            self.wait_for(lambda: capture.call_count >= 3)
            transport.publish.assert_called_once()
            worker.request(False)
            release.set()
            self.wait_for(lambda: worker.status()[0] == "idle")
            self.assertEqual(calls, ["publish", "clear"])
        finally:
            release.set()
            worker.close()

    def test_capture_error_is_reported_by_reference_worker(self):
        handler, _ = handler_for(config_for())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        transport = Mock()
        worker = ReferenceScreen(transport, handler.reference_calibration,
                                 Mock(side_effect=RuntimeError("capture denied")))
        worker.start()
        try:
            worker.request(True)
            self.wait_for(lambda: worker.status()[0] == "error")
            self.assertEqual(worker.status()[1], "capture denied")
            transport.clear.assert_called_once()
            transport.publish.assert_not_called()
        finally:
            worker.close()

    def test_session_controls_and_cleanup_order(self):
        connector, reference = Mock(), Mock()
        events = []
        reference.close.side_effect = lambda: events.append("mirror")
        reference.status.return_value = ("idle", "")
        session = TabletSession(config_for(), connector, Mock(), Mock(), Mock(),
                                lambda _: events.append("restore"), True,
                                reference_factory=lambda *_: reference)
        self.assertTrue(session.start())
        reference.start.assert_called_once()
        self.assertEqual(session.reference_status(), ("idle", ""))
        session.request_reference(True)
        session.request_reference(False)
        self.assertEqual([c.args for c in reference.request.call_args_list], [(True,), (False,)])
        session.close()
        self.assertEqual(events, ["mirror", "restore"])
        self.assertEqual(session.reference_status(), ("unavailable", ""))
        self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
