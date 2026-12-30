"""Tests for the independent simulator and recording backend."""
import struct
import unittest

from tests.kindle_stub import DEVICE, Digitizer, fragments, route_command
from tests.recording_backend import RecordingBackend


def decode(data):
    return list(struct.iter_unpack('<IIHHi', data))


class SimulatorTests(unittest.TestCase):
    def test_wire_format_and_timestamps(self):
        digitizer = Digitizer(period_us=1_000_001)
        self.assertEqual(decode(digitizer.report(in_range=True, x=12)), [
            (0, 0, 1, 0x140, 1), (0, 0, 3, 0, 12), (0, 0, 0, 0, 0)])
        self.assertEqual(decode(digitizer.report(touching=True, pressure=500)), [
            (1, 1, 3, 0x18, 500), (1, 1, 1, 0x14a, 1), (1, 1, 0, 0, 0)])

    def test_tool_change_and_buttons(self):
        d = Digitizer()
        d.report(in_range=True, button1=True)
        self.assertEqual([r[2:] for r in decode(d.report(eraser=True, button1=False, button2=True))],
                         [(1, 0x140, 0), (1, 0x141, 1), (1, 0x14b, 0),
                          (1, 0x14c, 1), (0, 0, 0)])

    def test_stroke_releases_contact_and_proximity(self):
        d = Digitizer()
        reports = list(d.stroke(steps=3))
        self.assertEqual(len(reports), 7)
        self.assertTrue(all(decode(report)[-1][2:] == (0, 0, 0) for report in reports))
        self.assertFalse(d.state.touching)
        self.assertFalse(d.state.in_range)
        self.assertEqual(d.state.pressure, 0)

    def test_invalid_state_does_not_mutate_generator(self):
        d = Digitizer()
        for changes in ({'pressure': 9000}, {'touching': True}, {'pressure': 1}):
            with self.assertRaises(ValueError):
                d.report(**changes)
        self.assertEqual(d.timestamp_us, 0)
        self.assertFalse(d.state.touching)

    def test_fragmentation_preserves_bytes(self):
        data = b''.join(Digitizer().stroke())
        chunks = list(fragments(data, (1, 7, 19)))
        self.assertEqual(b''.join(chunks), data)
        self.assertEqual(list(map(len, chunks[:3])), [1, 7, 19])
        with self.assertRaises(ValueError):
            list(fragments(data, (0,)))

    def test_command_routing_never_executes_shell(self):
        self.assertEqual(route_command('cat ' + DEVICE), (True, b'', 0))
        self.assertEqual(route_command('cat ' + DEVICE + '; echo oops')[2], 127)
        self.assertEqual(route_command('rm -rf /')[2], 127)
        caps = route_command('for axis in 00 01 18 1a 1b; do '
                             'axis_file="/sys/class/input/event2/device/abs_$axis"; done')
        self.assertEqual(caps, (False, b'00:0 15725\n01:0 20966\n18:0 4095\n'
                                      b'1a:-90 90\n1b:-90 90\n', 0))

    def test_recording_receiver(self):
        receiver = RecordingBackend()
        receiver.pen_down(2, 3, .5, -.1, .2, False)
        receiver.pen_up(2, 3)
        calls = receiver.wait_for_count(2)
        self.assertEqual([c.name for c in calls], ['pen_down', 'pen_up'])
        self.assertEqual(calls[0].args, (2, 3, .5, -.1, .2, False))
        self.assertLessEqual(calls[0].time_ns, calls[1].time_ns)


if __name__ == '__main__':
    unittest.main()
