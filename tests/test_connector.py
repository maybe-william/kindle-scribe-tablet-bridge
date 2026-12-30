"""Exercise the public connector boundary against an actual loopback SSH server."""

from contextlib import contextmanager
from pathlib import Path
import queue
import struct
import tempfile
import threading
import time
import unittest

import paramiko

from src.config import Config, KindleConfig
from src.connector import KindleConnector, parse_capabilities, ssh_connect_kwargs
from src.events import ControlCode, PenFrame
from tests.kindle_stub import DEVICE, HOST, PASSWORD, USER, Digitizer, KindleStub


def profile(stub, path):
    stub.write_known_hosts(path)
    return Config(KindleConfig(host=HOST, port=stub.port, username=USER,
                               password=PASSWORD, known_hosts_path=str(path)))


class Receiver:
    """Test-only consumer of the public callback contract, not a pen handler."""
    def __init__(self):
        self.items = queue.Queue()
        self.failures = queue.Queue()

    def pen(self, frame):
        self.items.put((threading.get_ident(), frame))

    def control(self, code, value):
        self.items.put((threading.get_ident(), (code, value)))

    def read(self, timeout=5):
        return self.items.get(timeout=timeout)


@contextmanager
def connected(angle=0, *, capacity=1024, receiver=None):
    with KindleStub(koreader_angle=angle) as stub, tempfile.TemporaryDirectory() as d:
        r = receiver or Receiver()
        c = KindleConnector(profile(stub, Path(d) / "known_hosts"), on_pen=r.pen,
                            on_control=r.control, on_failure=r.failures.put,
                            queue_capacity=capacity)
        try:
            c.connect()
            yield stub, c, r
        finally:
            c.stop()


class ConnectorContractTests(unittest.TestCase):
    def test_key_auth_and_password_are_distinct_explicit_choices(self):
        opts = ssh_connect_kwargs(KindleConfig(host="scribe.local", password="test"))
        self.assertEqual(opts["password"], "test")
        self.assertFalse(opts["look_for_keys"] or opts["allow_agent"])
        opts = ssh_connect_kwargs(KindleConfig(host="scribe.local", password="not used",
                                                key_path="/tmp/key", key_passphrase="phrase"))
        self.assertEqual(opts["key_filename"], "/tmp/key")
        self.assertEqual(opts["passphrase"], "phrase")
        self.assertNotIn("password", opts)

    def test_unknown_host_is_rejected_without_running_commands(self):
        with KindleStub(koreader_angle=0) as stub:
            cfg = Config(KindleConfig(host=HOST, port=stub.port, username=USER,
                                      password=PASSWORD))
            c = KindleConnector(cfg)
            try:
                with self.assertRaises(paramiko.SSHException):
                    c.connect()
                self.assertEqual(stub.commands, ())
            finally:
                c.stop()

    def test_changed_host_key_is_rejected_without_running_commands(self):
        with KindleStub(koreader_angle=0) as stub, tempfile.TemporaryDirectory() as d:
            path = Path(d) / "known_hosts"
            cfg = profile(stub, path)
            different = paramiko.RSAKey.generate(2048)
            path.write_text(f"[{HOST}]:{stub.port} {different.get_name()} {different.get_base64()}\n")
            c = KindleConnector(cfg)
            try:
                with self.assertRaises(paramiko.BadHostKeyException):
                    c.connect()
                self.assertEqual(stub.commands, ())
            finally:
                c.stop()

    def test_bad_password_fails_before_commands(self):
        with KindleStub(koreader_angle=0) as stub, tempfile.TemporaryDirectory() as t:
            cfg = profile(stub, Path(t) / "known_hosts")
            cfg.kindle.password = "wrong credential"
            c = KindleConnector(cfg)
            try:
                with self.assertRaises(paramiko.AuthenticationException):
                    c.connect()
                self.assertEqual(stub.commands, ())
            finally:
                c.stop()

    def test_device_discovery_and_capabilities_are_session_local(self):
        with connected(270) as (stub, c, r):
            self.assertIn("Wacom Digitizer", c.detect_devices().values())
            caps = c.prepare_streaming()
            self.assertEqual(c.pen_device, DEVICE)
            self.assertEqual(caps.x, (0, 15725))
            self.assertEqual(caps.y, (0, 20966))
            self.assertEqual(caps.pressure, (0, 4095))
            self.assertEqual(caps.tilt_x, (-90, 90))
            self.assertEqual(c.rotation, 90)
            self.assertEqual(c.config.pen_device, "")
            self.assertEqual(c.config.tablet.kindle_max_pressure, 4095)
            with self.assertRaises(ValueError):
                c.read_device_caps("/dev/input/event2; echo unsafe")

    def test_missing_rotation_requires_koreader_setup_before_stream(self):
        with connected(None) as (stub, c, r):
            with self.assertRaisesRegex(RuntimeError, "rotation publisher unavailable"):
                c.prepare_streaming()
            with self.assertRaises(RuntimeError):
                c.start_streaming()
            self.assertNotIn(f"cat {DEVICE}", stub.commands)

    def test_initial_rotation_precedes_pen_then_live_rotation_and_release(self):
        with connected(270) as (stub, c, r):
            c.prepare_streaming()
            c.start_streaming()
            stub.wait_for_stream()
            owner, initial = r.read()
            self.assertEqual(initial, (ControlCode.CTRL_ROTATION, 90))
            stub.send(b"".join(Digitizer().stroke(steps=3)), chunk_sizes=(1, 7, 41))
            frames = []
            for _ in range(7):
                thread, value = r.read()
                self.assertEqual(owner, thread)
                self.assertIsInstance(value, PenFrame)
                frames.append(value)
            self.assertEqual([f.touching for f in frames], [False, True, True, True, True, False, False])
            self.assertEqual(frames[0].x, 1000)
            self.assertEqual(frames[-1].x, 1300)
            stub.set_rotation(90)
            self.assertEqual(r.read(), (owner, (ControlCode.CTRL_ROTATION, 270)))
            c.request_stop()
            self.assertEqual(r.read(), (owner, (ControlCode.CTRL_DISCONNECT, 0)))
            # Controller still has its authenticated connection for restoration.
            self.assertTrue(c.ssh.get_transport().is_active())
            self.assertIsNone(c.failure)
            self.assertFalse(any("tablet-daemon" in cmd or "pkill" in cmd or
                                 "lab126_gui" in cmd or "/tmp/tablet-shortcut" in cmd
                                 for cmd in stub.commands))
        self.assertTrue(c.closed)

    def test_syn_dropped_aborts_and_releases_input(self):
        with connected(0) as (stub, c, r):
            c.prepare_streaming()
            c.start_streaming()
            stub.wait_for_stream()
            owner, _ = r.read()
            d = Digitizer()
            stub.send(d.report(in_range=True, x=100, y=200))
            self.assertIsInstance(r.read()[1], PenFrame)
            stub.send(d.report(touching=True, pressure=500))
            self.assertTrue(r.read()[1].touching)
            stub.send(struct.pack("<IIHHi", 0, 0, 0, 3, 0))
            self.assertIn("SYN_DROPPED", r.failures.get(timeout=5))
            self.assertEqual(r.read(), (owner, (ControlCode.CTRL_DISCONNECT, 0)))
            self.assertIn("SYN_DROPPED", c.failure)

    def test_lost_ssh_reports_failure_and_clears_output(self):
        with connected(0) as (stub, c, r):
            c.prepare_streaming()
            c.start_streaming()
            stub.wait_for_stream()
            owner, _ = r.read()
            stub.disconnect()
            self.assertTrue(r.failures.get(timeout=5))
            self.assertEqual(r.read(), (owner, (ControlCode.CTRL_DISCONNECT, 0)))

    def test_hover_coalescing_never_drops_stroke_edges_or_contact_moves(self):
        class SlowFirstHover(Receiver):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()
            def pen(self, frame):
                if not self.entered.is_set():
                    self.entered.set()
                    if not self.release.wait(5):
                        raise TimeoutError("test did not release dispatcher")
                super().pen(frame)

        r = SlowFirstHover()
        with connected(0, receiver=r) as (stub, c, _):
            c.prepare_streaming()
            c.start_streaming()
            stub.wait_for_stream()
            owner, _ = r.read()
            d = Digitizer()
            stub.send(d.report(in_range=True, x=100, y=200))
            self.assertTrue(r.entered.wait(5))
            payload = [d.report(x=x) for x in range(101, 151)]
            payload += [d.report(touching=True, pressure=500),
                        d.report(x=151, pressure=600), d.report(x=152, pressure=700),
                        d.report(touching=False, pressure=0),
                        d.report(x=153), d.report(x=154), d.report(in_range=False)]
            try:
                stub.send(b"".join(payload))
                deadline = time.monotonic() + 5
                while c.backlog()[0] < len(payload):
                    if time.monotonic() > deadline:
                        self.fail("Expected complete queued workload before draining")
                    time.sleep(.01)
            finally:
                r.release.set()
            frames = []
            while True:
                _, frame = r.read()
                frames.append(frame)
                if not frame.in_range:
                    break
            self.assertEqual([f.x for f in frames if f.touching], [150, 151, 152])
            self.assertEqual([f.x for f in frames], [100, 150, 150, 151, 152, 152, 154, 154])
            self.assertFalse(frames[-2].touching)

    def test_queue_overload_releases_instead_of_replaying_stale_strokes(self):
        class BlockedReceiver(Receiver):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def pen(self, frame):
                self.entered.set()
                if not self.release.wait(5):
                    raise TimeoutError("test did not release dispatcher")
                super().pen(frame)

        r = BlockedReceiver()
        with connected(0, capacity=2, receiver=r) as (stub, c, _):
            c.prepare_streaming()
            c.start_streaming()
            stub.wait_for_stream()
            owner, _ = r.read()
            d = Digitizer()
            try:
                stub.send(d.report(in_range=True, x=100, y=200))
                self.assertTrue(r.entered.wait(5))
                stub.send(b"".join([d.report(touching=True, pressure=500)] +
                                   [d.report(x=x) for x in range(101, 110)]))
                self.assertIn("queue remained full", r.failures.get(timeout=5))
            finally:
                r.release.set()
            self.assertEqual(r.read(), (owner, PenFrame(x=100, y=200, in_range=True)))
            self.assertEqual(r.read(), (owner, (ControlCode.CTRL_DISCONNECT, 0)))
            self.assertTrue(r.items.empty())

    def test_capability_parser_handles_absinfo_and_malformed_fields(self):
        self.assertEqual(parse_capabilities("00:0 15725\n01:5 20 100 0 0 1\n"
                                           "18:not a number\n1a:-50:60\nff:1 2"),
                         {"x": (0, 15725), "y": (20, 100), "tilt_x": (-50, 60)})
