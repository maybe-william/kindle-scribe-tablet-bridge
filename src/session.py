"""One controller owns a drawing session; workers report facts, never stop it."""
from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

from .input_backend import InputBackend


class TabletSession:
    """Single-use resource scope, controlled by the thread calling start/close.

    Only request_stop() and the failure callback cross thread boundaries.
    Neither performs cleanup. The dispatcher owns the handler until joined.
    """

    def __init__(self, config, connector, backend_factory: Callable[[], InputBackend], handler_factory,
                 setup, restore, clear_screen=False, *, heartbeat=None, heartbeat_interval=5,
                 reference_factory=None):
        self.config = config
        self.connector = connector
        self._backend_factory = backend_factory
        self._handler_factory = handler_factory
        self._setup = setup
        self._restore = restore
        self._clear_screen = clear_screen
        self._heartbeat = heartbeat
        self._heartbeat_interval = heartbeat_interval
        self._reference_factory = reference_factory
        self._reference = None
        self._backend = None
        self._stop_requested = threading.Event()
        self._failures = queue.Queue()
        self._owner = None
        self._restore_pending = False
        self._connected = False
        self._started = False
        self.closed = False

    def request_stop(self):
        """Safe from a signal handler, GUI thread or worker; no I/O here."""
        self._stop_requested.set()

    def _failed(self, reason):
        self._failures.put(reason)
        self.request_stop()

    def _check_owner(self):
        if self._owner != threading.get_ident():
            raise RuntimeError("Session lifecycle belongs to its controller thread")

    def start(self):
        """Acquire resources once; caller must close even on partial startup."""
        if self._started or self.closed:
            raise RuntimeError("A drawing session cannot be reused")
        self._started = True
        self._owner = threading.get_ident()
        if self._stop_requested.is_set():
            return False
        self.connector.connect()
        self._connected = True
        if self._stop_requested.is_set():
            return False
        # Validate the backend, hardware ranges and initial KOReader rotation
        # before requesting a visible takeover. Failure before this point does
        # not touch the reader's screen.
        self._backend = self._backend_factory()
        capabilities = self.connector.prepare_streaming()
        handler = self._handler_factory(self.config, self._backend, capabilities)
        if self._stop_requested.is_set():
            return False
        # Mark restoration necessary BEFORE issuing a potentially partial setup.
        if self._clear_screen:
            self._restore_pending = True
            if self._setup(self.connector) is False:
                raise RuntimeError("Could not request Kindle tablet mode")
        if self._stop_requested.is_set():
            return False
        self.connector.on_pen = handler.on_pen
        self.connector.on_control = handler.on_control
        self.connector.on_failure = self._failed
        if self._stop_requested.is_set():
            return False
        self.connector.start_streaming()
        if self._reference_factory is not None and not self._stop_requested.is_set():
            self._reference = self._reference_factory(self.connector, handler)
            if self._reference is not None:
                self._reference.start()
        return not self._stop_requested.is_set()

    def reference_status(self):
        reference = self._reference
        if reference is None or self._stop_requested.is_set():
            return "unavailable", ""
        return reference.status()

    def request_reference(self, enabled):
        reference = self._reference
        if reference is not None and not self._stop_requested.is_set():
            reference.request(enabled)

    def wait(self):
        self._check_owner()
        next_heartbeat = time.monotonic() + self._heartbeat_interval
        while not self._stop_requested.is_set():
            if self._reference is not None:
                state, error = self._reference.status()
                if state == "error":
                    self._failed(f"Screen mirroring failed: {error}")
                    break
            now = time.monotonic()
            if self._heartbeat is not None and now >= next_heartbeat:
                try:
                    self._heartbeat()
                except Exception as exc:
                    self._failed(f"Tablet screen heartbeat failed: {exc}")
                    break
                next_heartbeat = time.monotonic() + self._heartbeat_interval
            delay = max(0, next_heartbeat - time.monotonic()) if self._heartbeat else None
            if self._reference is not None:
                delay = 0.2 if delay is None else min(delay, 0.2)
            self._stop_requested.wait(delay)

    def failures(self):
        """Controller collects worker reports, including final-release errors."""
        self._check_owner()
        reports = []
        while True:
            try:
                reports.append(self._failures.get_nowait())
            except queue.Empty:
                return reports

    def close(self):
        self._check_owner()
        if self.closed:
            return
        self.request_stop()
        try:
            if self._connected:
                # Cancel the input pipeline first. Restoration still needs SSH.
                self.connector.request_stop()
                try:
                    if self._reference is not None:
                        try:
                            self._reference.close()
                        except Exception as exc:
                            self._failures.put(f"Screen mirroring cleanup failed: {exc}")
                    if self._restore_pending:
                        self._restore_pending = False
                        try:
                            if self._restore(self.connector) is False:
                                self._failures.put("Kindle UI restoration could not be confirmed")
                        except Exception as exc:
                            self._failures.put(f"Kindle UI restoration could not be confirmed: {exc}; lease will expire")
                finally:
                    self.connector.stop()
                    self._connected = False
        finally:
            # Never claim closed or clear callbacks if a worker is still alive.
            if not self._connected:
                if self._backend is not None:
                    try:
                        self._backend.close()
                    except Exception as exc:
                        self._failures.put(f"Native input cleanup failed: {exc}")
                    finally:
                        self._backend = None
                self.connector.on_pen = None
                self.connector.on_control = None
                self.connector.on_failure = None
                self._reference = None
                self.closed = True
