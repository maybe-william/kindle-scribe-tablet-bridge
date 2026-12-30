"""Public pen/control callbacks to the recording InputBackend."""
from dataclasses import replace
import unittest

from src.events import ControlCode, PenFrame
from tests.foundation_support import handler_for


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.handler, self.backend = handler_for()
        self.hover = PenFrame(x=1000, y=2000, in_range=True)
        self.down = replace(self.hover, touching=True, pressure=400, tilt_x=-12, tilt_y=17)

    def names(self):
        return [c.name for c in self.backend.calls]

    def rotate(self, angle=0):
        self.handler.on_control(ControlCode.CTRL_ROTATION, angle)

    def test_initial_rotation_required_and_stroke_uses_calibrated_coordinates(self):
        self.handler.on_pen(self.down)
        self.assertEqual(self.names(), [])
        self.rotate(90)
        for f in (self.hover, self.down, replace(self.down,x=1100), self.hover, PenFrame()):
            self.handler.on_pen(f)
        self.assertEqual(self.names(), ["move","pen_down","move","pen_up","pen_leave"])
        c = self.handler.reference_calibration()
        self.assertEqual(self.backend.calls[1].args[:2], c.map_coords(1000,2000))
        self.assertAlmostEqual(self.backend.calls[1].args[2], (400/4095)**.7)
        self.assertEqual(self.backend.calls[1].args[3:5], (17/90,12/90))
        self.assertEqual(self.handler.reference_pen_state().lift_count,1)

    def test_buttons_merge_into_one_logical_right_button_and_release(self):
        self.rotate()
        for f in (replace(self.hover,button1=True), replace(self.hover,button1=True,button2=True),
                  replace(self.hover,button2=True), self.hover, PenFrame()):
            self.handler.on_pen(f)
        self.assertEqual(self.names().count("button_down"),1)
        self.assertEqual(self.names().count("button_up"),1)
        self.assertEqual(self.names()[-1],"pen_leave")

    def test_rotation_during_contact_releases_old_coordinate_and_waits_for_lift(self):
        self.rotate()
        self.handler.on_pen(self.down)
        last=self.backend.calls[-1].args[:2]
        self.rotate(270)
        self.assertEqual(self.names(),["pen_down","pen_up","pen_leave"])
        self.assertEqual(self.backend.calls[-2].args,last)
        self.handler.on_pen(replace(self.down,x=1500))
        self.assertEqual(len(self.names()),3)
        self.assertTrue(self.handler.reference_pen_state().touching)
        self.handler.on_pen(self.hover)
        self.assertEqual(self.handler.reference_pen_state().lift_count,1)
        self.handler.on_pen(self.down)
        self.assertEqual(self.names()[-2:],["move","pen_down"])
        self.assertNotEqual(self.backend.calls[-1].args[:2],last)

    def test_disconnect_releases_at_last_position_and_is_terminal(self):
        self.rotate()
        self.handler.on_pen(replace(self.down,button1=True))
        self.handler.on_control(ControlCode.CTRL_DISCONNECT,0)
        self.handler.on_control(ControlCode.CTRL_DISCONNECT,0)
        self.handler.on_pen(self.down)
        self.assertEqual(self.names(), ["button_down","pen_down","button_up","pen_up","pen_leave"])
        self.assertFalse(self.handler.reference_pen_state().touching)

    def test_failed_auxiliary_release_still_attempts_tip_and_leave(self):
        self.rotate()
        self.handler.on_pen(replace(self.down,button1=True))
        def fail(*args):
            raise OSError("button release failed")
        self.backend.button_up=fail
        with self.assertRaisesRegex(OSError,"button release failed"):
            self.handler.release_input()
        self.assertEqual(self.names()[-2:], ["pen_up","pen_leave"])
        self.assertFalse(self.handler.reference_pen_state().touching)

    def test_eraser_tool_starts_after_proximity_exit(self):
        self.rotate()
        self.handler.on_pen(self.hover)
        self.handler.on_pen(replace(self.hover,eraser=True))
        self.handler.on_pen(replace(self.down,eraser=True))
        self.assertEqual(self.names(),["move","pen_leave","move","pen_down"])
        self.assertTrue(self.backend.calls[-1].args[-1])
