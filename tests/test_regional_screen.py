"""Hybrid mirroring contracts: coordinates, bounded catch-up, transport and cadence."""
import ctypes as C
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from src.calibration import Calibration, DeviceCapabilities
from src.config import TabletConfig, validate_tablet
from src.events import ControlCode, PenFrame
from src.regional_screen import HybridReferenceScreen, encode_region, region_at
from src.regional_capture import capture_windows_region, capture_macos_region
from tests.foundation_support import config_for, handler_for
from tests.test_windows_backend import NativeDouble


def wait_for(fn, timeout=4):
    until = time.monotonic() + timeout
    while not fn():
        if time.monotonic() >= until:
            raise AssertionError("timed out waiting for hybrid frame")
        time.sleep(.005)


def decode(payload):
    header, rest = payload.split(b"\n", 1)
    serial, base, angle, gw, gh, count = header.split()
    items = []
    for _ in range(int(count)):
        line, rest = rest.split(b"\n", 1)
        seq, x, y, w, h = map(int, line.split())
        pixels, rest = rest[:w*h], rest[w*h:]
        assert len(pixels) == w*h
        items.append((seq, x, y, w, h, pixels))
    assert not rest
    return base, int(angle), (int(gw), int(gh)), items


class HybridGeometryTests(unittest.TestCase):
    def test_default_and_fps_validation(self):
        self.assertEqual(TabletConfig().mirror_fps, 15)
        validate_tablet(TabletConfig(mirror_fps=8))
        for val in (0, 31, True, 8.5):
            with self.assertRaises(ValueError):
                validate_tablet(TabletConfig(mirror_fps=val))

    def test_position_tracks_only_successfully_dispatched_near_pen_and_rotation(self):
        handler, _ = handler_for()
        self.assertIsNone(handler.reference_position())
        handler.on_control(ControlCode.CTRL_ROTATION, 0)
        handler.on_pen(PenFrame(in_range=True, x=100, y=200))
        c, x, y = handler.reference_position()
        self.assertEqual((x, y), c.map_coords(100, 200))
        handler.on_pen(PenFrame(in_range=True, touching=True, x=500, y=600, pressure=200))
        self.assertEqual(handler.reference_position()[1:], c.map_coords(500, 600))
        handler.on_control(ControlCode.CTRL_ROTATION, 90)
        self.assertIsNone(handler.reference_position())
        handler.on_pen(PenFrame(in_range=True, x=700, y=800))
        self.assertEqual(handler.reference_position()[0].rotation, 90)
        handler.on_pen(PenFrame())
        self.assertIsNone(handler.reference_position())

    def test_centered_and_clipped_region_all_four_rotations(self):
        settings = TabletConfig(screen_region=(.1, .15, .7, .7))
        caps = DeviceCapabilities.from_config(settings)
        for angle in (0, 90, 180, 270):
            with self.subTest(angle=angle):
                c = Calibration.build(settings, caps, 1920, 1080, angle)
                x, y = c.map_coords(settings.kindle_max_x//2, settings.kindle_max_y//2)
                r = region_at(c, x, y)
                self.assertEqual((r.w,r.h), (100,100))
                self.assertEqual(max(r.grid_w,r.grid_h),800)
                l,t,right,b = r.host_box
                self.assertAlmostEqual((l+right)/2, x, delta=3)
                self.assertAlmostEqual((t+b)/2, y, delta=3)
                edge = region_at(c,c.offset_x,c.offset_y)
                self.assertEqual((edge.x,edge.y,edge.w,edge.h),(0,0,50,50))
                self.assertGreaterEqual(edge.capture_box[0], 0)
                self.assertLessEqual(edge.capture_box[2], 1920)
                image = Image.new("L", (200,200), 128)
                try:
                    self.assertEqual(encode_region(image,r), bytes([136])*10000)
                finally:
                    image.close()

    def test_macos_region_uses_logical_rectangle_and_decodes_padded_bgra(self):
        from types import SimpleNamespace
        q = Mock()
        q.CGDisplayBounds.return_value = SimpleNamespace(
            size=SimpleNamespace(width=1920,height=1080))
        q.CGRectMake.side_effect = lambda *coords: coords
        q.CGImageGetWidth.return_value = q.CGImageGetHeight.return_value = 2
        q.CGImageGetBitsPerPixel.return_value = 32
        q.CGImageGetBitsPerComponent.return_value = 8
        q.CGImageGetBitmapInfo.return_value = 0x2002
        q.CGImageGetBytesPerRow.return_value = 12
        q.CGDataProviderCopyData.return_value = bytes(
            [0,0,255,255]*2+[1]*4+[255,0,0,255]*2+[1]*4)
        with patch.dict("sys.modules", {"Quartz":q}), patch(
                "src.regional_capture.require_screen_recording"):
            image = capture_macos_region((10,20,12,22))
        try:
            self.assertEqual(image.tobytes(), bytes([76,76,29,29]))
        finally:
            image.close()
        q.CGRectMake.assert_called_once_with(10,20,2,2)

    def test_windows_region_gdi_reads_only_requested_rectangle_and_releases(self):
        user = NativeDouble()
        user.GetDC, user.ReleaseDC = Mock(return_value=1), Mock(return_value=1)
        gdi = Mock()
        gdi.CreateCompatibleDC.return_value = 2
        gdi.SelectObject.side_effect = [4, 3]
        gdi.BitBlt.return_value = gdi.GdiFlush.return_value = 1
        # Top-down BGRX DIB: two red pixels then two blue pixels.
        raw = C.create_string_buffer(bytes([0,0,255,0]*2+[255,0,0,0]*2))
        def make_dib(dc, info, usage, bits, section, offset):
            self.assertEqual(dc,2)
            self.assertEqual(C.string_at(info, 12), b"\x28\x00\x00\x00\x02\x00\x00\x00\xfe\xff\xff\xff")
            C.cast(bits, C.POINTER(C.c_void_p))[0] = C.addressof(raw)
            return 3
        gdi.CreateDIBSection.side_effect = make_dib
        image = capture_windows_region((10,20,12,22),user,gdi)
        try:
            self.assertEqual(image.tobytes(), bytes([76,76,29,29]))
        finally:
            image.close()
        self.assertEqual(gdi.BitBlt.call_args.args[:8],(2,0,0,2,2,1,10,20))
        gdi.DeleteObject.assert_called_once_with(3)
        gdi.DeleteDC.assert_called_once_with(2)
        user.ReleaseDC.assert_called_once_with(None,1)


class HybridWorkerTests(unittest.TestCase):
    def setUp(self):
        self.handler, _ = handler_for(config_for())
        self.handler.on_control(ControlCode.CTRL_ROTATION, 0)
        self.transport = Mock()
        self.captures = []
        self.fulls, self.bundles = [], []
        self.transport.publish.side_effect = lambda payload: self.fulls.append(payload)
        self.transport.publish_regions.side_effect = lambda payload: self.bundles.append(payload)

    def make_worker(self, fps=15, capture_region=None):
        def full():
            return Image.new("L",(1920,1080),51),1920,1080
        def regional(box):
            self.captures.append((time.monotonic(),box))
            return Image.new("L",(box[2]-box[0],box[3]-box[1]),
                             (len(self.captures)%16)*17)
        return HybridReferenceScreen(
            self.transport, self.handler.reference_calibration, self.handler.reference_position,
            full, capture_region=capture_region or regional,
            wake_event=self.handler.reference_wake_event(), fps=fps)

    def pen(self,touching=False):
        self.handler.on_pen(PenFrame(in_range=True,touching=touching,
                                     x=7800,y=10400,pressure=100 if touching else 0))

    def test_15fps_hover_and_contact_no_pen_lift_trigger(self):
        worker = self.make_worker()
        worker.start()
        try:
            worker.request(True)
            wait_for(lambda:len(self.fulls)==1)
            self.assertEqual(max(map(int,self.fulls[0].split(b"\n",1)[0].split()[-2:])),600)
            self.assertEqual(self.bundles,[])
            self.pen()
            wait_for(lambda:len(self.bundles)>=3)
            self.pen(True)
            n=len(self.bundles)
            wait_for(lambda:len(self.bundles)>=n+3)
            for bundle in self.bundles:
                base,angle,grid,regions=decode(bundle)
                self.assertEqual((base,angle,max(grid)),(self.fulls[0][:32],0,800))
                self.assertTrue(all(item[3:5]==(100,100) for item in regions))
            times=[t for t,_ in self.captures[:5]]
            self.assertGreater(times[-1]-times[0], .24)
            self.assertLess(times[-1]-times[0], .65)
            self.assertEqual(len(self.fulls),1)
            self.handler.on_pen(PenFrame())
            time.sleep(.15) # Allow at most the in-flight sample to finish.
            n=len(self.captures)
            time.sleep(.15)
            self.assertEqual(len(self.captures),n)
        finally:
            worker.close()
        self.transport.clear.assert_called_once()

    def test_unchanged_stationary_region_skipped_but_moved_region_sent(self):
        worker=self.make_worker(capture_region=lambda box: Image.new(
            "L", (box[2]-box[0], box[3]-box[1]), 51))
        worker.start()
        try:
            worker.request(True)
            self.pen()
            wait_for(lambda:len(self.bundles)==1)
            time.sleep(.23)
            self.assertEqual(len(self.bundles),1)
            self.handler.on_pen(PenFrame(in_range=True, x=10000,y=10400))
            wait_for(lambda:len(self.bundles)==2)
            x1=decode(self.bundles[0])[3][0][1]
            x2=decode(self.bundles[1])[3][0][1]
            self.assertGreater(x2,x1)
        finally:
            worker.close()

    def test_slow_upload_discards_old_tiles_and_batches_latest_three(self):
        entered, release = threading.Event(),threading.Event()
        def publish(payload):
            self.bundles.append(payload)
            if len(self.bundles)==1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test send not released")
        self.transport.publish_regions.side_effect=publish
        worker=self.make_worker()
        self.pen(True)
        worker.start()
        try:
            worker.request(True)
            self.assertTrue(entered.wait(3))
            wait_for(lambda:len(self.captures)>=9)
            release.set()
            wait_for(lambda:len(self.bundles)>=2)
            _,_,_,regions=decode(self.bundles[1])
            self.assertEqual(len(regions),3)
            seq=[r[0] for r in regions]
            self.assertEqual(seq,list(range(seq[-1]-2,seq[-1]+1)))
            self.assertGreaterEqual(seq[0],6)
        finally:
            release.set()
            worker.close()

    def test_full_timer_independent_of_pen_state_and_rotation_rebases(self):
        worker=self.make_worker(fps=8)
        with patch("src.regional_screen.FULL_INTERVAL", .35):
            worker.start()
            try:
                worker.request(True)
                wait_for(lambda:len(self.fulls)>=2)
                self.assertEqual(self.bundles,[])
                self.pen(True)
                wait_for(lambda:len(self.bundles)>=1)
                old=self.fulls[-1][:32]
                self.handler.on_control(ControlCode.CTRL_ROTATION,90)
                wait_for(lambda:self.fulls[-1].split(b"\n",1)[0].split()[1]==b"90")
                self.assertNotEqual(self.fulls[-1][:32],old)
                self.pen()
                wait_for(lambda:decode(self.bundles[-1])[1]==90)
                base,angle,_,_=decode(self.bundles[-1])
                self.assertIn(base,[p[:32] for p in self.fulls if p.split()[1]==b"90"])
            finally:
                worker.close()

    def test_capture_failure_reports_error_and_clears(self):
        worker=self.make_worker(capture_region=Mock(side_effect=RuntimeError("capture failed")))
        self.pen()
        worker.start()
        try:
            worker.request(True)
            wait_for(lambda:worker.status()[0]=="error")
            self.assertIn("capture failed",worker.status()[1])
            self.assertTrue(self.fulls)
            self.transport.clear.assert_called_once()
        finally:
            worker.close()
