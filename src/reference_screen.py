"""Optional, best-effort KOReader screenshot worker; never owns pen input."""
from __future__ import annotations

import hashlib
import logging
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .koreader_screen import ACK_PATH, FRAME_PREFIX, log_mirror_telemetry
from .macos_permissions import require_screen_recording

log = logging.getLogger(__name__)
INTERVAL = 5.0  # Idle fallback in the optional pen-lift mode.
MIN_REFRESH_INTERVAL = 1.0  # Pen-lift mode only.
CACHE_INTERVAL = 0.5  # Continuous capture and publication cadence.
CACHE_JOIN_TIMEOUT = 8.0
PEN_LIFT_DELAY = 0.25
LIFT_CAPTURE_ATTEMPTS = 3  # Distinct eligible cached frames, not repeat uploads.
PEN_STATE_POLL = 0.05  # Compatibility for callers without a wake event.
LONG_EDGE = 800
IO_TIMEOUT = 5.0


@dataclass(frozen=True)
class ReferencePenState:
    """Latest dispatched contact edge, shared read-only with the worker."""
    touching: bool = False
    lift_count: int = 0
    last_lift_at: float | None = None


def capture_primary():
    """Return an image and its bounds in the host input coordinate system."""
    from PIL import Image
    if sys.platform == "darwin":
        from Quartz import CGMainDisplayID, CGDisplayBounds
        # The controller requests authorization before the session. A periodic
        # capture never opens another system prompt on its background thread.
        require_screen_recording(prompt=False)
        bounds = CGDisplayBounds(CGMainDisplayID())
        # A bounded subprocess; -m restricts capture to the main display.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.png"
            try:
                subprocess.run(["/usr/sbin/screencapture", "-x", "-m", str(path)],
                               check=True, timeout=4, capture_output=True)
                with Image.open(path) as captured:
                    image = captured.convert("L")
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or b"").decode(errors="replace").strip()
                raise RuntimeError(
                    "macOS Screen Recording preflight passed, but screencapture "
                    f"failed (exit {exc.returncode}): {detail or 'no diagnostic'}"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("macOS screenshot capture timed out.") from exc
            except OSError as exc:
                raise RuntimeError(f"macOS screenshot image could not be read: {exc}") from exc
        return image, bounds.size.width, bounds.size.height
    if sys.platform == "win32":
        from .windows_backend import capture_windows_primary
        return capture_windows_primary()
    raise RuntimeError("Screen mirroring is supported on macOS and Windows only.")


def encode_frame(image, screen_width, screen_height, calibration, *, long_edge=LONG_EDGE):
    """Sample the effective calibrated rectangle in logical orientation."""
    from PIL import Image
    if screen_width <= 0 or screen_height <= 0:
        raise ValueError("Invalid capture bounds")
    c = calibration
    width, height = c.width * c.scale, c.height * c.scale
    left, top = c.offset_x, c.offset_y
    right, bottom = left + width, top + height
    # Never substitute the configured region or stretch the whole desktop.
    # Retina captures may have more pixels than host input coordinates.
    if (left < -1e-6 or top < -1e-6 or right > screen_width + 1e-6
            or bottom > screen_height + 1e-6):
        raise RuntimeError("Pen mapping is outside the captured primary display. "
                           "Check display scaling and reconnect.")
    sx, sy = image.width / screen_width, image.height / screen_height
    box = (max(0, left * sx), max(0, top * sy),
           min(image.width, right * sx), min(image.height, bottom * sy))
    factor = long_edge / max(width, height)
    w, h = max(1, round(width * factor)), max(1, round(height * factor))
    # capture_primary already supplies grayscale images; avoid copying a
    # full-resolution desktop twice on each half-second cache cycle.
    grayscale = image if image.mode == "L" else image.convert("L")
    gray = grayscale.resize((w, h), Image.Resampling.LANCZOS, box=box)
    # 16 shades stored as one byte each; avoid requiring a decoder on Kindle.
    gray = gray.point([round(i / 17) * 17 for i in range(256)])
    header = f"{uuid.uuid4().hex} {c.rotation} {w} {h}\n".encode("ascii")
    return header + gray.tobytes()


def frame_command(token, clear=False, *, regions=False):
    """Token-local file and atomic replace; input comes only through stdin."""
    if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise ValueError("Invalid screen session token")
    path = FRAME_PREFIX + token
    if clear:
        return (f"rm -f '{path}' '{path}.pending' '{path}.rendered' '{path}.rendered.pending' "
                f"'{path}.regions' '{path}.regions.pending'")
    trace = path + ".rendered"
    if regions:
        path += ".regions"
    return f"""set -eu
umask 077
frame='{path}'
ack='{ACK_PATH}'
[ "$(cat "$ack" 2>/dev/null)" = '{token}' ] || exit 1
tmp="$frame.pending"
rm -f "$tmp"
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
# One staging file per session, never a growing queue.
( set -C; cat > "$tmp" )
[ "$(cat "$ack" 2>/dev/null)" = '{token}' ] || exit 1
mv -f "$tmp" "$frame"
# Report the exact frame commit and latest earlier display acknowledgement.
# No additional SSH channel or wait for the e-ink controller is needed.
if read -r serial fields < "$frame" && read -r uptime rest < /proc/uptime; then
    printf 'mirror-commit serial=%s uptime=%s\n' "$serial" "$uptime"
fi
cat '{trace}' 2>/dev/null || :
"""


class FrameTransport:
    """Independent SSH channels; only the mirroring worker uses them."""
    def __init__(self, ssh, token):
        self.ssh, self.token = ssh, token

    def _run(self, command, payload=b""):
        transport = self.ssh.get_transport()
        if transport is None:
            raise RuntimeError("SSH is not connected")
        with transport.open_session(timeout=IO_TIMEOUT) as channel:
            channel.settimeout(0.25)
            channel.set_combine_stderr(True)
            timer = threading.Timer(IO_TIMEOUT, channel.close)
            timer.daemon = True
            timer.start()
            try:
                channel.exec_command(command)
            finally:
                timer.cancel()
            deadline = time.monotonic() + IO_TIMEOUT
            offset = 0
            while offset < len(payload):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Screenshot upload timed out")
                try:
                    sent = channel.send(payload[offset:offset+32768])
                except socket.timeout:
                    continue
                if not sent:
                    raise OSError("Screenshot upload channel closed")
                offset += sent
            channel.shutdown_write()
            output = bytearray()
            def receive_status():
                chunk = channel.recv(4096)
                output.extend(chunk[:max(0, 4096 - len(output))])

            while not channel.exit_status_ready():
                if channel.recv_ready():
                    receive_status()
                if time.monotonic() >= deadline:
                    raise TimeoutError("Screenshot command timed out")
                time.sleep(0.005)
            while channel.recv_ready():
                receive_status()
                if time.monotonic() >= deadline:
                    raise TimeoutError("Screenshot command diagnostic timed out")
            if channel.recv_exit_status() != 0:
                raise RuntimeError("Kindle rejected the screenshot command")
            return bytes(output)

    def publish(self, payload):
        log_mirror_telemetry(self._run(frame_command(self.token), payload))

    def publish_regions(self, payload):
        log_mirror_telemetry(self._run(frame_command(self.token, regions=True), payload))

    def clear(self):
        self._run(frame_command(self.token, clear=True))


@dataclass(frozen=True)
class CachedFrame:
    calibration: object
    started_at: float
    captured_at: float
    ready_at: float
    payload: bytes
    digest: bytes


class LatestFrameCache:
    """One producer, one replaceable immutable frame, no SSH or pen I/O.

    A capture is local only. Stop invalidates the slot immediately, including
    a capture that was in progress. Slow captures skip missed cadence ticks.
    """
    def __init__(self, calibration, capture, enabled, wake):
        self._calibration = calibration
        self._capture = capture
        self._enabled = enabled
        self._wake = wake
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest = None
        self._error = None
        self._thread = threading.Thread(target=self._run, name="screen-cache", daemon=True)
        self._started = False

    def start(self):
        self._thread.start()
        self._started = True

    def snapshot(self):
        with self._lock:
            return self._latest, self._error

    def stop(self):
        self._stop.set()
        with self._lock:
            self._latest = None
        self._wake.set()

    def close(self):
        self.stop()
        if self._started:
            self._thread.join(timeout=CACHE_JOIN_TIMEOUT)
            if self._thread.is_alive():
                raise TimeoutError("Local screenshot cache did not terminate")

    def _run(self):
        try:
            while not self._stop.is_set() and self._enabled():
                c = self._calibration()
                if c is None:
                    self._stop.wait(PEN_STATE_POLL)
                    continue
                started = time.monotonic()
                image, w, h = self._capture()
                captured = time.monotonic()
                try:
                    payload = encode_frame(image, w, h, c)
                finally:
                    image.close()
                digest = hashlib.blake2b(payload.partition(b" ")[2],
                                         digest_size=16).digest()
                ready = time.monotonic()
                if self._stop.is_set() or not self._enabled():
                    return
                # Rotation can change while a screenshot is being prepared.
                # Never publish a cache entry for the old drawable rectangle.
                if c == self._calibration():
                    frame = CachedFrame(c, started, captured, ready, payload, digest)
                    with self._lock:
                        if self._stop.is_set():
                            return
                        self._latest = frame
                    self._wake.set()
                    del frame
                # Release the producer's working bytes; only the current slot
                # and an optional in-flight uploader may retain a frame.
                del payload
                # Start-to-start cadence. If a capture overruns, sample the
                # desktop again now; never replay missed capture ticks.
                self._stop.wait(max(0.0, CACHE_INTERVAL - (time.monotonic() - started)))
        except Exception as exc:
            if not self._stop.is_set() and self._enabled():
                with self._lock:
                    self._error = exc
                self._wake.set()


class ReferenceScreen:
    """Session-owned worker. GUI only requests state changes, never performs I/O."""
    def __init__(self, transport, calibration, capture=capture_primary, *,
                 pen_state=None, wake_event=None, continuous=True):
        self._transport = transport
        self._calibration = calibration
        self._capture = capture
        self._continuous = continuous
        self._pen_state = pen_state if pen_state is not None else ReferencePenState
        self._direct_wake = wake_event is not None
        self._wake = wake_event if self._direct_wake else threading.Event()
        self._condition = threading.Condition()
        self._state = "idle"
        self._error = ""
        self._closing = False
        self._thread = threading.Thread(target=self._run, name="screen-reference", daemon=True)

    def start(self):
        self._thread.start()

    def status(self):
        with self._condition:
            return self._state, self._error

    def request(self, enabled):
        with self._condition:
            if self._closing:
                return
            if enabled and self._state in ("idle", "error"):
                self._state, self._error = "starting", ""
            elif not enabled and self._state in ("starting", "active"):
                self._state = "stopping"
            self._condition.notify_all()
            self._wake.set()

    def _enabled(self):
        with self._condition:
            return not self._closing and self._state in ("starting", "active")

    def _run(self):
        # One upload at a time. Keep the publication cap across Stop/Start
        # cycles; the independent cache may prepare frames during an upload.
        next_allowed = 0.0
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closing or
                                         self._state in ("starting", "stopping"))
                if self._closing:
                    return
            error = ""
            previous = None
            consumed_lift = None
            seen_lift = None
            unchanged_lift_attempts = 0
            previous_digest = None
            last_checked_at = float("-inf")
            idle_due = 0.0
            rotation_deadline = time.monotonic() + 5
            cache = LatestFrameCache(self._calibration, self._capture,
                                     self._enabled, self._wake)
            try:
                if self._enabled():
                    if self._continuous:
                        log.info("Mirror: continuous %.2fs cadence, latest changed frame only",
                                 CACHE_INTERVAL)
                    else:
                        log.info("Mirror: pen-lift mode (%s), %.2fs local cache, "
                                 "%.2fs settling, %.1fs upload limit, %.1fs idle fallback",
                                 "direct signal" if self._direct_wake else "polling",
                                 CACHE_INTERVAL, PEN_LIFT_DELAY, MIN_REFRESH_INTERVAL, INTERVAL)
                    cache.start()
                while self._enabled():
                    # Clear before reading the snapshots: any change after this
                    # point sets the flag again, including Stop/Close. Recheck
                    # enabled after clearing so cancellation cannot be lost.
                    self._wake.clear()
                    if not self._enabled():
                        break
                    now = time.monotonic()
                    c = self._calibration()
                    pen = None if self._continuous else self._pen_state()
                    frame, capture_error = cache.snapshot()
                    if capture_error is not None:
                        raise capture_error
                    if pen is not None and seen_lift != pen.lift_count:
                        seen_lift = pen.lift_count
                        unchanged_lift_attempts = 0

                    # The lift is a separate pending request. Idle fallback
                    # never clears it, and never delays it until idle_due.
                    reason = None
                    if c is None:
                        if now >= rotation_deadline:
                            raise RuntimeError("No initial KOReader rotation; install the rotation patch and reconnect.")
                        deadline = rotation_deadline
                    elif self._continuous:
                        # Capture completion wakes us, even during contact.
                        # No settling delay, idle timer, or pending lift.
                        reason = "continuous"
                        settled_at = 0.0
                        deadline = next_allowed
                    elif pen.touching:
                        deadline = None  # Wait for contact to end, or cancellation.
                    else:
                        if previous is None:
                            reason = "initial"
                        elif pen.lift_count != consumed_lift:
                            reason = "pen-lift"
                        elif c != previous:
                            reason = "rotation"
                        elif now >= idle_due:
                            reason = "idle"
                        if reason is None:
                            deadline = idle_due
                        else:
                            # Fast local captures do not imply fast uploads.
                            # The most recent lift controls settling, and the
                            # network cooldown applies only to publications.
                            settled_at = (pen.last_lift_at + PEN_LIFT_DELAY
                                          if pen.last_lift_at is not None else 0.0)
                            deadline = max(settled_at, next_allowed)

                    if reason is not None and now >= deadline:
                        # Only consider new cache entries for the current
                        # mapping (and after settling in pen-lift mode).
                        # A later cache completion wakes us automatically.
                        if (frame is None or frame.calibration != c
                                or frame.started_at < settled_at
                                or frame.started_at <= last_checked_at):
                            deadline = None
                        elif (not self._enabled() or c != self._calibration()
                              or (pen is not None and pen != self._pen_state())):
                            # A concurrent edge or rotation changed eligibility.
                            # Re-read the state and latest frame, not a queued job.
                            del frame
                            continue
                        else:
                            last_checked_at = frame.started_at
                            if (frame.digest == previous_digest and reason == "pen-lift"
                                    and unchanged_lift_attempts + 1 < LIFT_CAPTURE_ATTEMPTS):
                                # Nothing to upload yet. Retry with a NEW cache
                                # entry; don't retransmit or consume the lift.
                                unchanged_lift_attempts += 1
                                log.info("Mirror: lift=%d unchanged (attempt %d/%d); "
                                         "waiting for a fresh cache entry", pen.lift_count,
                                         unchanged_lift_attempts, LIFT_CAPTURE_ATTEMPTS)
                            else:
                                if frame.digest != previous_digest:
                                    started = time.monotonic()
                                    # The cap measures START to START in continuous
                                    # mode. Slow SSH uploads do not earn extra
                                    # cooldown, nor create a queue of old images.
                                    try:
                                        self._transport.publish(frame.payload)
                                    finally:
                                        next_allowed = (started + CACHE_INTERVAL if self._continuous
                                                        else time.monotonic() + MIN_REFRESH_INTERVAL)
                                    finished = time.monotonic()
                                    trigger = reason if pen is None else f"{reason} lift={pen.lift_count}"
                                    log.info("Mirror: published trigger=%s serial=%s bytes=%d "
                                             "capture+gray=%.1fms encode=%.1fms cache_age=%.1fms "
                                             "upload=%.1fms capture_to_ack=%.1fms",
                                             trigger, frame.payload[:32].decode("ascii"),
                                             len(frame.payload),
                                             (frame.captured_at - frame.started_at) * 1000,
                                             (frame.ready_at - frame.captured_at) * 1000,
                                             (started - frame.ready_at) * 1000,
                                             (finished - started) * 1000,
                                             (finished - frame.started_at) * 1000)
                                else:
                                    log.debug("Mirror: unchanged trigger=%s; no upload", reason)
                                previous = c
                                if pen is not None:
                                    consumed_lift = pen.lift_count
                                previous_digest = frame.digest
                                if not self._continuous:
                                    idle_due = time.monotonic() + INTERVAL
                                with self._condition:
                                    if self._state == "starting":
                                        self._state = "active"
                            del frame
                            continue

                    # Do not retain a replaced cache entry just while idle.
                    del frame
                    # Wait for a pen edge, cache completion, or a deadline.
                    # Keep a polling fallback for standalone callers without
                    # a handler signalling calibration/contact changes.
                    timeout = (None if deadline is None else
                               max(0.0, deadline - time.monotonic()))
                    if not self._direct_wake:
                        timeout = PEN_STATE_POLL if timeout is None else min(timeout, PEN_STATE_POLL)
                    self._wake.wait(timeout)
            except Exception as exc:
                error = str(exc)
                log.warning("Screen mirroring stopped: %s", exc)
            finally:
                # Invalidate local frames immediately, clear AFTER any
                # in-flight publication, then join the local capture worker.
                cache.stop()
                try:
                    self._transport.clear()
                except Exception as exc:
                    log.warning("Could not clear reference image: %s", exc)
                    error = error or str(exc)
                try:
                    cache.close()
                except Exception as exc:
                    log.warning("Could not stop reference cache: %s", exc)
                    error = error or str(exc)
                    # Do not start another capture thread while one is stuck.
                    with self._condition:
                        self._closing = True
                with self._condition:
                    self._state = "error" if error else "idle"
                    self._error = error
                    self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            self._wake.set()
        self._thread.join(timeout=20)
        if self._thread.is_alive():
            raise TimeoutError("Screen mirroring worker did not terminate")
