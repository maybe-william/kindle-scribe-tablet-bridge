"""Test immutable geometry directly, not via the event handler."""
import unittest
from dataclasses import FrozenInstanceError
from src.calibration import Calibration, DeviceCapabilities
from src.config import TabletConfig


class CalibrationTests(unittest.TestCase):
    def test_nonzero_origins_and_aspect_fit(self):
        t = TabletConfig()
        caps = DeviceCapabilities.from_config(t, {"x": (10,1010), "y": (20,2020)})
        c = Calibration.build(t, caps, 1920, 1080)
        self.assertEqual(c.map_coords(10,20), (690,0))
        self.assertEqual(c.map_coords(1010,2020), (1230,1080))
        self.assertEqual(c.map_coords(-1,5000), (690,1080))
        self.assertEqual(c.map_coords(510,1020), (960,540))
        r = Calibration.build(t, caps, 1920,1080,90)
        self.assertEqual(r.map_coords(510,1020), (960,540))
        self.assertEqual(r.map_coords(10,20), (0,1020))

    def test_calibration_matches_region_without_stretching(self):
        t = TabletConfig(screen_region=(.1,.2,.4,.5))
        caps = DeviceCapabilities.from_config(t)
        for angle in (0,90,180,270):
            c = Calibration.build(t, caps, 1920,1080,angle)
            x,y=c.offset_x,c.offset_y
            self.assertGreaterEqual(x,192-1e-6)
            self.assertGreaterEqual(y,216-1e-6)
            self.assertLessEqual(x+c.width*c.scale,960+1e-6)
            self.assertLessEqual(y+c.height*c.scale,756+1e-6)
            self.assertAlmostEqual(c.width*c.scale/(c.height*c.scale), c.width/c.height)

    def test_pressure_floor_and_clamping(self):
        t = TabletConfig(pressure_curve=2, pressure_floor=.2)
        c = Calibration.build(t, DeviceCapabilities.from_config(t, {"pressure": (100,500)}), 1920,1080)
        self.assertEqual([c.map_pressure(p) for p in (-5,100,300,500,1000)], [0,0,.25,1,1])
        self.assertEqual(c.map_pressure(100, True), .2)

    def test_asymmetric_tilt_rotation_and_disabled_tilt(self):
        t = TabletConfig()
        caps = DeviceCapabilities.from_config(t, {"tilt_x": (-40,80), "tilt_y": (-60,30)})
        for angle, wanted in ((0,(.5,-.5)),(90,(-.5,-.5)),(180,(-.5,.5)),(270,(.5,.5))):
            self.assertEqual(Calibration.build(t,caps,1920,1080,angle).map_tilt_pair(40,-30), wanted)
        t.enable_tilt=False
        self.assertEqual(Calibration.build(t,caps,1920,1080).map_tilt_pair(100,-100),(0,0))

    def test_invalid_reported_ranges_fall_back_independently(self):
        caps = DeviceCapabilities.from_config(TabletConfig(), {
            "x":(9,9),"y":(20,100),"pressure":(-10,100),"tilt_x":(0,90),"tilt_y":(-50,60)})
        self.assertEqual(caps.x,(0,15725))
        self.assertEqual(caps.y,(20,100))
        self.assertEqual(caps.pressure,(0,4095))
        self.assertEqual(caps.tilt_x,(-90,90))
        self.assertEqual(caps.tilt_y,(-50,60))
        with self.assertRaises(FrozenInstanceError):
            caps.x=(0,100)

    def test_invalid_geometry_rejected(self):
        t=TabletConfig()
        caps=DeviceCapabilities.from_config(t)
        for w,h,angle in ((0,100,0),(100,float("inf"),0),(100,100,45)):
            with self.subTest(w=w,h=h,angle=angle), self.assertRaises(ValueError):
                Calibration.build(t,caps,w,h,angle)
