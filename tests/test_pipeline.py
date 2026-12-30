"""Real loopback SSH through the rebuilt end-to-end headless drawing session.

The endpoint models the lease/frame vocabulary, separately from the actual
Lua tests in test_koreader_screen. No real desktop capture or native injection.
"""
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
import tempfile
import threading
import time
import unittest

from PIL import Image
from src.config import Config, KindleConfig
from src.main import create_session
from tests.kindle_stub import KindleStub, Digitizer, HOST, USER, PASSWORD, DEVICE
from tests.recording_backend import RecordingBackend


def eventually(predicate, timeout=5):
    limit=time.monotonic()+timeout
    while not predicate():
        if time.monotonic()>=limit:
            raise AssertionError("Expected state did not arrive before deadline")
        time.sleep(.01)


@contextmanager
def pipeline(angle=0, *, ready=True, capture=None):
    backend=RecordingBackend(width=640,height=480)
    def local_capture():
        # A synthetic desktop changes as contact motion and pen-up are delivered.
        count=sum(c.name in ("move","pen_up") for c in backend.calls)
        return Image.new("L",(640,480),min(255,17*count)),640,480
    with KindleStub(koreader_angle=angle,screen_ready=ready) as stub, tempfile.TemporaryDirectory() as d:
        p=Path(d)/"known_hosts"
        stub.write_known_hosts(p)
        cfg=Config(KindleConfig(host=HOST,port=stub.port,username=USER,password=PASSWORD,
                                known_hosts_path=str(p)))
        session=create_session(cfg,backend_factory=lambda:backend,
                               capture=capture if capture is not None else local_capture)
        try:
            yield stub,session,backend
        finally:
            if not session.closed:
                session.close()


class PipelineTests(unittest.TestCase):
    def test_whole_stroke_rotated_capture_during_contact_then_restore(self):
        with pipeline(270) as (stub,s,r):
            self.assertTrue(s.start())
            stub.wait_for_stream()
            eventually(lambda:stub.screen_snapshot()[2]==1)
            owner,first,_,_=stub.screen_snapshot()
            self.assertIsNotNone(owner)
            header=first.split(b"\n",1)[0].split()
            self.assertEqual(header[1],b"90")
            self.assertGreater(int(header[2]),int(header[3]))
            d=Digitizer()
            stroke=list(d.stroke(steps=3))
            stub.send(b"".join(stroke[:-2]),chunk_sizes=(1,7,19))
            r.wait_for_count(5)
            # The pen is still touching; do not wait for the final pen-up.
            eventually(lambda:stub.region_snapshot()[1]>=1)
            region, _ = stub.region_snapshot()
            self.assertEqual(region.split(b"\n", 1)[0].split()[1:3], [first[:32], b"90"])
            self.assertEqual(stub.screen_snapshot()[2],1)
            start=time.monotonic()
            stub.send(b"".join(stroke[-2:]))
            calls=r.wait_for_count(7)
            self.assertEqual([c.name for c in calls],["move","pen_down","move","move","move","pen_up","pen_leave"])
            self.assertAlmostEqual(calls[1].args[2],(400/4095)**.7)
            self.assertAlmostEqual(calls[2].args[3],17/90)
            # No pen-up trigger; full synchronization is independent.
            self.assertEqual(stub.screen_snapshot()[1],first)
            self.assertLess(time.monotonic()-start,5)
            s.close()
            self.assertIsNone(stub.screen_snapshot()[0])
            self.assertIsNone(stub.screen_snapshot()[1])
            self.assertIsNone(stub.region_snapshot()[0])
            self.assertEqual(s.failures(),[])
        self.assertFalse(stub.errors,stub.errors)

    def test_strokes_and_live_rotation_never_connect_different_mappings(self):
        with pipeline() as (stub,s,r):
            s.start(); stub.wait_for_stream()
            d=Digitizer()
            stub.send(d.report(in_range=True,x=1000,y=2000)+d.report(touching=True,pressure=400))
            r.wait_for_count(2)
            last=r.calls[-1].args[:2]
            stub.set_rotation(90)
            r.wait_for_count(4,timeout=4)
            self.assertEqual([c.name for c in r.calls[-2:]],["pen_up","pen_leave"])
            self.assertEqual(r.calls[-2].args,last)
            stub.send(d.report(x=1100)+d.report(touching=False,pressure=0)+d.report(touching=True,pressure=600))
            r.wait_for_count(6)
            self.assertEqual([c.name for c in r.calls[-2:]],["move","pen_down"])
            self.assertNotEqual(r.calls[-1].args[:2],last)
            s.close()

    def test_many_batched_contact_samples_are_not_coalesced(self):
        with pipeline() as (stub,s,r):
            s.start(); stub.wait_for_stream()
            d=Digitizer()
            # Five 100-sample strokes in separately acknowledged bursts.
            # Each must preserve its down, 100 drag samples, up and leave.
            for i in range(5):
                payload=b"".join(d.stroke(steps=100))
                stub.send(payload)
                r.wait_for_count((i+1)*104)
            calls=r.calls
            self.assertEqual(len(calls),520)
            self.assertEqual(sum(c.name=="pen_down" for c in calls),5)
            self.assertEqual(sum(c.name=="move" for c in calls),505)
            self.assertEqual(sum(c.name=="pen_up" for c in calls),5)
            self.assertEqual(sum(c.name=="pen_leave" for c in calls),5)
            s.close()
            self.assertEqual(s.failures(),[])

    def test_missing_rotation_never_activates_screen(self):
        with pipeline(None) as (stub,s,r):
            with self.assertRaisesRegex(RuntimeError,"rotation publisher unavailable"):
                s.start()
            self.assertIsNone(stub.screen_snapshot()[0])
            self.assertNotIn(f"cat {DEVICE}",stub.commands)
            s.close()
            self.assertEqual(r.calls,())

    def test_missing_screen_patch_never_opens_digitizer(self):
        with pipeline(ready=False) as (stub,s,r):
            with self.assertRaisesRegex(RuntimeError,"screen unavailable"):
                s.start()
            self.assertNotIn(f"cat {DEVICE}",stub.commands)
            s.close()
            self.assertIsNone(stub.screen_snapshot()[0])
            self.assertEqual(r.calls,())

    def test_capture_failure_restores_reader_instead_of_leaving_blank_overlay(self):
        def bad_capture():
            raise RuntimeError("capture denied")
        with pipeline(capture=bad_capture) as (stub,s,r):
            s.start()
            # Deadline guard ensures a regression fails rather than hanging.
            timer=threading.Timer(6,s.request_stop); timer.start()
            try:
                s.wait()
            finally:
                timer.cancel()
            s.close()
            self.assertTrue(any("capture denied" in e for e in s.failures()))
            self.assertIsNone(stub.screen_snapshot()[0])

    def test_idle_controller_renews_lease_without_pen_activity(self):
        with patch("src.main.RENEW_SECONDS", .15), pipeline() as (stub,s,r):
            errors=[]
            def owner():
                try:
                    if s.start():
                        s.wait()
                except Exception as exc:
                    errors.append(exc)
                finally:
                    s.close()
                    errors.extend(s.failures())
            t=threading.Thread(target=owner)
            t.start()
            try:
                eventually(lambda:stub.screen_snapshot()[3]>=2)
                self.assertIsNotNone(stub.screen_snapshot()[0])
                self.assertEqual(r.calls,())
            finally:
                s.request_stop()
                t.join(8)
            self.assertFalse(t.is_alive())
            self.assertEqual(errors,[])
            self.assertIsNone(stub.screen_snapshot()[0])

    def test_network_loss_releases_contact_and_wakes_controller(self):
        with pipeline() as (stub,s,r):
            s.start(); stub.wait_for_stream()
            d=Digitizer()
            stub.send(d.report(in_range=True,x=1000,y=2000)+d.report(touching=True,pressure=500,button1=True))
            r.wait_for_count(3)
            stub.disconnect()
            timer=threading.Timer(5,s.request_stop); timer.start()
            try:
                s.wait()
            finally:
                timer.cancel()
            r.wait_for_count(6)
            self.assertEqual([c.name for c in r.calls[-3:]],["button_up","pen_up","pen_leave"])
            # Remote restore cannot be acknowledged over a dead SSH channel;
            # the separately tested Lua expiration is the safety fallback.
            s.close()
            self.assertTrue(s.closed)
            failures=s.failures()
            self.assertTrue(any("Digitizer" in f for f in failures))
            self.assertTrue(any("lease will expire" in f for f in failures))
