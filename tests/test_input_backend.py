"""The input contract is usable without a native operating system backend."""

import unittest

from src.input_backend import InputBackend
from tests.recording_backend import RecordingBackend


class InputBackendContractTests(unittest.TestCase):
    def test_recording_backend_exposes_the_contract(self):
        recorder = RecordingBackend(width=1440, height=900)
        self.assertIsInstance(recorder, InputBackend)
        backend: InputBackend = recorder
        self.assertEqual((backend.screen_width, backend.screen_height), (1440, 900))

    def test_calibrated_actions_cross_the_boundary_in_order(self):
        recorder = RecordingBackend()
        backend: InputBackend = recorder

        # A zero-pressure hover must not introduce a contact edge. The
        # following contact, movement, button edges and proximity exit are
        # intentionally distinct commands accepted by a native adapter.
        backend.move(100.0, 200.0, 0.0, -0.2, 0.3, False)
        backend.pen_down(100.0, 200.0, 0.4, -0.2, 0.3, False)
        backend.move(105.0, 210.0, 0.8, 0.0, 0.5, False)
        backend.button_down(105.0, 210.0)
        backend.button_up(105.0, 210.0)
        backend.pen_up(105.0, 210.0)
        backend.move(106.0, 211.0, 0.0, 0.0, 0.5, False)
        backend.pen_leave(106.0, 211.0)
        backend.move(300.0, 400.0, 0.0, 0.1, -0.1, True)
        backend.pen_down(300.0, 400.0, 0.6, 0.1, -0.1, True)
        backend.pen_up(300.0, 400.0)
        backend.pen_leave(300.0, 400.0)

        self.assertEqual([(c.name, c.args) for c in recorder.calls], [
            ("move", (100.0, 200.0, 0.0, -0.2, 0.3, False)),
            ("pen_down", (100.0, 200.0, 0.4, -0.2, 0.3, False)),
            ("move", (105.0, 210.0, 0.8, 0.0, 0.5, False)),
            ("button_down", (105.0, 210.0)),
            ("button_up", (105.0, 210.0)),
            ("pen_up", (105.0, 210.0)),
            ("move", (106.0, 211.0, 0.0, 0.0, 0.5, False)),
            ("pen_leave", (106.0, 211.0)),
            ("move", (300.0, 400.0, 0.0, 0.1, -0.1, True)),
            ("pen_down", (300.0, 400.0, 0.6, 0.1, -0.1, True)),
            ("pen_up", (300.0, 400.0)),
            ("pen_leave", (300.0, 400.0)),
        ])

    def test_incomplete_receiver_does_not_satisfy_contract(self):
        class PointerOnly:
            screen_width = 1920
            screen_height = 1080

            def move(self, x, y, pressure, tilt_x, tilt_y, eraser):
                pass

        self.assertNotIsInstance(PointerOnly(), InputBackend)


if __name__ == "__main__":
    unittest.main()
