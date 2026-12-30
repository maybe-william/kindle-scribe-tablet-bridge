"""Binary parser behavior independent of SSH, UI and native input."""

import dataclasses
import random
import struct
import unittest

from src.events import EventParser, InputStateLost, PenFrame
from tests.kindle_stub import Digitizer, fragments


class EventParserTests(unittest.TestCase):
    def test_snapshots_are_complete_immutable_and_keep_contact_edges(self):
        data = b"".join(Digitizer().stroke(steps=3))
        frames = EventParser().feed(data)
        self.assertEqual(len(frames), 7)
        self.assertEqual([f.touching for f in frames], [False, True, True, True, True, False, False])
        self.assertEqual([f.in_range for f in frames], [True] * 6 + [False])
        self.assertEqual(frames[0].x, 1000)
        self.assertEqual(frames[1].pressure, 400)
        self.assertEqual((frames[2].tilt_x, frames[2].tilt_y), (-12, 17))
        self.assertEqual(frames[-1].pressure, 0)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            frames[0].x = 999

    def test_every_byte_boundary_and_random_fragmentation(self):
        data = b"".join(Digitizer().stroke(steps=3))
        expected = EventParser().feed(data)
        for split in range(len(data) + 1):
            parser = EventParser()
            self.assertEqual(parser.feed(data[:split]) + parser.feed(data[split:]), expected)
        rng = random.Random(11)
        for _ in range(20):
            parser = EventParser()
            chunks = fragments(data, [rng.randint(1, 73) for _ in range(9)])
            self.assertEqual([f for chunk in chunks for f in parser.feed(chunk)], expected)

    def test_no_publication_or_state_change_before_report(self):
        parser = EventParser()
        data = Digitizer().report(in_range=True, x=12, y=34)
        self.assertEqual(parser.feed(data[:-1]), [])
        self.assertEqual(parser.pen, PenFrame())
        self.assertEqual(parser.feed(data[-1:]), [PenFrame(x=12, y=34, in_range=True)])
        unknown = struct.pack("<IIHHi", 0, 0, 3, 65535, 8)
        sync = struct.pack("<IIHHi", 0, 0, 0, 0, 0)
        self.assertEqual(parser.feed(unknown + sync), [])

    def test_tool_switch_button_edges_and_64_bit_records(self):
        d, parser = Digitizer(), EventParser()
        f = parser.feed(d.report(in_range=True, x=10, y=20, button1=True))[0]
        self.assertTrue(f.button1)
        f = parser.feed(d.report(eraser=True, button1=False, button2=True))[0]
        self.assertTrue(f.eraser and f.button2)
        self.assertFalse(f.button1)
        f = parser.feed(d.report(eraser=False, button2=False, in_range=False))[0]
        self.assertFalse(f.in_range or f.eraser or f.button2)
        p = EventParser(64)
        raw = b"".join(struct.pack("<QQHHi", 2**33, 100, *record)
                       for record in ((1, 0x140, 1), (3, 0, 12), (3, 1, 45), (0, 0, 0)))
        self.assertEqual(p.event_size, 24)
        self.assertEqual(p.feed(raw[:21]) + p.feed(raw[21:]),
                         [PenFrame(x=12, y=45, in_range=True)])

    def test_proximity_exit_clears_contact_without_separate_release(self):
        parser, d = EventParser(), Digitizer()
        parser.feed(d.report(in_range=True, x=10, y=20))
        parser.feed(d.report(touching=True, pressure=500, button1=True))
        raw = b"".join(struct.pack("<IIHHi", 0, 0, *record)
                       for record in ((1, 0x140, 0), (0, 0, 0)))
        f = parser.feed(raw)[0]
        self.assertFalse(f.touching or f.in_range or f.button1)
        self.assertEqual(f.pressure, 0)

    def test_initial_partial_position_never_invents_a_pointer_coordinate(self):
        parser, d = EventParser(), Digitizer()
        self.assertEqual(parser.feed(d.report(in_range=True, x=10)), [])
        self.assertEqual(parser.pen, PenFrame())
        self.assertEqual(parser.feed(d.report(y=20)), [PenFrame(x=10, y=20, in_range=True)])
        parser, d = EventParser(), Digitizer()
        parser.feed(d.report(in_range=True, x=10))
        with self.assertRaisesRegex(InputStateLost, "lacks both coordinates"):
            parser.feed(d.report(touching=True, pressure=500))

    def test_overrun_is_explicit_and_decoder_cannot_resume_from_unknown_state(self):
        parser = EventParser()
        parser.feed(Digitizer().report(in_range=True, x=10, y=20))
        with self.assertRaisesRegex(InputStateLost, "SYN_DROPPED"):
            parser.feed(struct.pack("<IIHHi", 0, 0, 0, 3, 0))
        with self.assertRaises(InputStateLost):
            parser.feed(b"")
