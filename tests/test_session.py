"""Controller ownership and orderly cleanup using public collaborator methods."""
import threading
import unittest
from unittest.mock import Mock
from src.calibration import DeviceCapabilities
from src.config import Config
from src.pen_handler import TabletHandler
from src.session import TabletSession
from tests.recording_backend import RecordingBackend


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.cfg=Config()
        self.connector=Mock()
        self.order=[]
        for name in ("connect","prepare_streaming","start_streaming","request_stop","stop"):
            getattr(self.connector,name).side_effect=lambda name=name: self.order.append(name)
        self.connector.prepare_streaming.side_effect=lambda: (
            self.order.append("prepare_streaming") or DeviceCapabilities.from_config(self.cfg.tablet))
        self.backend=RecordingBackend()
        self.factory=Mock(side_effect=lambda: self.order.append("backend") or self.backend)
        self.setup=Mock(side_effect=lambda c: self.order.append("lease"))
        self.restore=Mock(side_effect=lambda c: self.order.append("restore"))
        self.session=TabletSession(self.cfg,self.connector,self.factory,TabletHandler,
                                   self.setup,self.restore,True)

    def test_cancel_before_start_acquires_nothing(self):
        self.session.request_stop()
        self.assertFalse(self.session.start())
        self.session.close()
        self.assertEqual(self.order,[])
        self.assertTrue(self.session.closed)

    def test_prepare_before_takeover_and_worker_failure_requests_stop(self):
        self.assertTrue(self.session.start())
        self.assertEqual(self.order,["connect","backend","prepare_streaming","lease","start_streaming"])
        worker=threading.Thread(target=self.connector.on_failure,args=("wire lost",))
        worker.start(); worker.join(2)
        self.session.wait()
        self.session.close(); self.session.close()
        self.assertEqual(self.order[-3:],["request_stop","restore","stop"])
        self.assertEqual(self.session.failures(),["wire lost"])
        self.assertTrue(self.session.closed)
        self.assertTrue(self.backend.closed)

    def test_bad_backend_does_not_take_over_kindle(self):
        self.factory.side_effect=RuntimeError("backend unavailable")
        with self.assertRaisesRegex(RuntimeError,"backend unavailable"):
            self.session.start()
        self.session.close()
        self.setup.assert_not_called()
        self.restore.assert_not_called()
        self.connector.stop.assert_called_once()

    def test_partial_setup_failure_still_restores(self):
        self.setup.side_effect=RuntimeError("no acknowledgement")
        with self.assertRaisesRegex(RuntimeError,"no acknowledgement"):
            self.session.start()
        self.session.close()
        self.restore.assert_called_once()
        self.connector.start_streaming.assert_not_called()
        self.assertTrue(self.backend.closed)

    def test_cancel_during_setup_restores_before_stream(self):
        self.setup.side_effect=lambda c: self.session.request_stop()
        self.assertFalse(self.session.start())
        self.session.close()
        self.restore.assert_called_once()
        self.connector.start_streaming.assert_not_called()

    def test_restore_failure_does_not_skip_stop(self):
        self.session.start()
        self.restore.side_effect=OSError("lost SSH")
        self.session.close()
        self.assertTrue(any("lost SSH" in reason for reason in self.session.failures()))
        self.connector.stop.assert_called_once()
        self.assertTrue(self.session.closed)

    def test_failed_join_retains_ownership(self):
        self.session.start()
        self.connector.stop.side_effect=TimeoutError("worker still alive")
        with self.assertRaises(TimeoutError):
            self.session.close()
        self.assertFalse(self.session.closed)
        self.assertFalse(self.backend.closed)
        self.assertTrue(callable(self.connector.on_pen))
        self.connector.stop.side_effect=None
        self.session.close()
        self.assertTrue(self.session.closed)
        self.restore.assert_called_once()
        self.assertTrue(self.backend.closed)

    def test_backend_disposed_if_preparation_fails(self):
        self.connector.prepare_streaming.side_effect = RuntimeError("no digitizer")
        with self.assertRaisesRegex(RuntimeError, "no digitizer"):
            self.session.start()
        self.session.close()
        self.assertTrue(self.backend.closed)
        self.setup.assert_not_called()

    def test_worker_cannot_close_session(self):
        self.session.start()
        errors=[]
        def try_close():
            try:
                self.session.close()
            except RuntimeError as exc:
                errors.append(str(exc))
        t=threading.Thread(target=try_close)
        t.start(); t.join(2)
        self.assertEqual(len(errors),1)
        self.connector.stop.assert_not_called()
        self.session.close()
