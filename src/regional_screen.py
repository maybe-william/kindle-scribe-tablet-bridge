"""Hybrid full-frame/pen-centred reference mirroring.

Full frames establish a generation. Independent regional bundles contain up to
three position-stamped samples for that generation; no unbounded queue and no
pen-up scheduling. The single producer and single uploader overlap.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import logging
import math
import sys
import threading
import time
import uuid

from .reference_screen import (
    CACHE_JOIN_TIMEOUT, ReferenceScreen, capture_primary, encode_frame,
)

log = logging.getLogger(__name__)
FULL_INTERVAL = 10.0
FULL_EDGE = 600
REGION_EDGE = 100
GRID_EDGE = 800
MAX_REGIONS = 3
GRAY = [round(i / 17) * 17 for i in range(256)]


@dataclass(frozen=True)
class Region:
    grid_w: int
    grid_h: int
    x: int
    y: int
    w: int
    h: int
    # Host logical coordinates, including fractional calibration boundaries.
    host_box: tuple[float, float, float, float]

    @property
    def capture_box(self):
        l, t, r, b = self.host_box
        return math.floor(l + 1e-7), math.floor(t + 1e-7), math.ceil(r - 1e-7), math.ceil(b - 1e-7)


def region_at(c, x, y):
    """The tile is centred in the 800-edge reference grid, clipped at edges."""
    gw = max(1, round(c.width * GRID_EDGE / max(c.width, c.height)))
    gh = max(1, round(c.height * GRID_EDGE / max(c.width, c.height)))
    host_w, host_h = c.width * c.scale, c.height * c.scale
    # Clamp the rectangle, not the pen. At an edge show the visible part.
    cx = min(gw - 1, max(0, int((x - c.offset_x) * gw / host_w)))
    cy = min(gh - 1, max(0, int((y - c.offset_y) * gh / host_h)))
    l, t = max(0, cx - REGION_EDGE // 2), max(0, cy - REGION_EDGE // 2)
    r, b = min(gw, cx + REGION_EDGE // 2), min(gh, cy + REGION_EDGE // 2)
    box = (c.offset_x + l * host_w / gw, c.offset_y + t * host_h / gh,
           c.offset_x + r * host_w / gw, c.offset_y + b * host_h / gh)
    return Region(gw, gh, l, t, r - l, b - t, box)


def crop_from_full(capture, box):
    """Fallback/test seam: capture the full primary and extract logical box."""
    image, width, height = capture()
    try:
        l, t, r, b = box
        if not (0 <= l < r <= width + 1e-6 and 0 <= t < b <= height + 1e-6):
            raise RuntimeError("Regional capture outside primary display")
        sx, sy = image.width / width, image.height / height
        return image.crop((round(l * sx), round(t * sy),
                           round(r * sx), round(b * sy)))
    finally:
        image.close()


def region_capture_for(capture):
    """Prefer platform-native regional acquisition; fall back once per session."""
    native = capture is capture_primary
    warned = False
    announced = None
    prefer_quartz = True

    def grab(box):
        nonlocal native, warned, announced, prefer_quartz
        if native:
            try:
                if sys.platform == "darwin":
                    from .regional_capture import capture_macos_region
                    image = capture_macos_region(box, prefer_quartz=prefer_quartz)
                    mode = image.info.get("capture_path", "mac-region")
                    if mode == "mac-screencapture":
                        prefer_quartz = False
                elif sys.platform == "win32":
                    from .regional_capture import capture_windows_region
                    image = capture_windows_region(box)
                    mode = "windows-gdi"
                else:
                    raise RuntimeError("Unsupported regional capture platform")
                if announced != mode:
                    log.info("Mirror: regional acquisition path=%s", mode)
                    announced = mode
                return image
            except Exception as exc:
                if not warned:
                    log.warning("Regional desktop capture unavailable; using full capture: %s", exc)
                    warned = True
                native = False
        if announced != "full-crop":
            log.info("Mirror: regional acquisition path=full-crop")
            announced = "full-crop"
        return crop_from_full(capture, box)
    return grab


def encode_region(image, region):
    """Resample exact fractional logical bounds, then quantize like full frames."""
    from PIL import Image
    l, t, r, b = region.capture_box
    a, d, e, f = region.host_box
    sx, sy = image.width / (r - l), image.height / (b - t)
    box = (max(0, (a-l)*sx), max(0, (d-t)*sy),
           min(image.width, (e-l)*sx), min(image.height, (f-t)*sy))
    gray = image if image.mode == "L" else image.convert("L")
    try:
        small = gray.resize((region.w, region.h), Image.Resampling.LANCZOS, box=box)
        try:
            quantized = small.point(GRAY)
            try:
                return quantized.tobytes()
            finally:
                quantized.close()
        finally:
            small.close()
    finally:
        if gray is not image:
            gray.close()


@dataclass(frozen=True)
class Full:
    calibration: object
    payload: bytes
    serial: bytes
    captured_at: float
    capture_ms: float


@dataclass(frozen=True)
class Tile:
    base: bytes
    sequence: int
    region: Region
    pixels: bytes
    captured_at: float
    capture_ms: float


def bundle(full, tiles):
    """A bounded, absolute-position bundle; raw pixels may contain newlines."""
    assert 1 <= len(tiles) <= MAX_REGIONS
    first = tiles[0].region
    serial = uuid.uuid4().hex
    header = (f"{serial} {full.serial.decode('ascii')} {full.calibration.rotation} "
              f"{first.grid_w} {first.grid_h} {len(tiles)}\n").encode("ascii")
    parts = [header]
    for tile in tiles:
        r = tile.region
        assert tile.base == full.serial and (r.grid_w, r.grid_h) == (first.grid_w, first.grid_h)
        parts.extend((f"{tile.sequence} {r.x} {r.y} {r.w} {r.h}\n".encode("ascii"), tile.pixels))
    return b"".join(parts)


class HybridCache:
    """One local producer, a durable latest full frame and at most three tiles."""
    def __init__(self, calibration, position, capture, capture_region, wake, fps):
        self.calibration, self.position = calibration, position
        self.capture, self.capture_region = capture, capture_region
        self.wake, self.period = wake, 1 / fps
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.full = None
        self.tiles = deque(maxlen=MAX_REGIONS)
        self.error = None
        self.thread = threading.Thread(target=self._run, name="hybrid-cache", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def close(self):
        self.stop()
        if self.thread.ident is not None:
            self.thread.join(CACHE_JOIN_TIMEOUT)
        if self.thread.is_alive():
            raise TimeoutError("Local hybrid screenshot cache did not terminate")

    def take(self, published):
        with self.lock:
            if self.error:
                raise self.error
            if self.full is None:
                return None, ()
            if self.full.serial != published:
                # Full sync cannot be superseded by its own regional updates.
                return self.full, ()
            tiles = tuple(self.tiles)
            self.tiles.clear()
            return self.full, tiles

    def _run(self):
        full, due, sequence, previous = None, 0.0, 0, None
        try:
            while not self.stop_event.is_set():
                started = time.monotonic()
                c = self.calibration()
                if c is not None and (full is None or full.calibration != c or started >= due):
                    image, w, h = self.capture()
                    try:
                        payload = encode_frame(image, w, h, c, long_edge=FULL_EDGE)
                    finally:
                        image.close()
                    if c == self.calibration() and not self.stop_event.is_set():
                        full = Full(c, payload, payload[:32], started,
                                    (time.monotonic() - started) * 1000)
                        due, sequence, previous = started + FULL_INTERVAL, 0, None
                        with self.lock:
                            self.full = full
                            self.tiles.clear()
                        self.wake.set()
                elif c is not None:
                    pos = self.position()
                    if pos is not None and pos[0] == c:
                        region = region_at(c, *pos[1:])
                        image = self.capture_region(region.capture_box)
                        try:
                            pixels = encode_region(image, region)
                        finally:
                            image.close()
                        # Compare both captured location and contents. A new
                        # base resets dedup; never suppress an update at a new location.
                        digest = (region, hashlib.blake2b(pixels, digest_size=16).digest())
                        if (previous != digest and c == self.calibration()
                                and not self.stop_event.is_set()):
                            sequence += 1
                            previous = digest
                            tile = Tile(full.serial, sequence, region, pixels, started,
                                        (time.monotonic() - started) * 1000)
                            with self.lock:
                                self.tiles.append(tile)
                            self.wake.set()
                self.stop_event.wait(max(0, self.period - (time.monotonic() - started)))
        except Exception as exc:
            if not self.stop_event.is_set():
                with self.lock:
                    self.error = exc
                self.wake.set()


class HybridReferenceScreen(ReferenceScreen):
    """Reuse session controls; only this scheduler is used by the application."""
    def __init__(self, transport, calibration, position, capture=capture_primary, *,
                 capture_region=None, wake_event=None, fps=15):
        if type(fps) is not int or not 1 <= fps <= 30:
            raise ValueError("mirror_fps must be an integer between 1 and 30")
        self._position = position
        self._capture_region = capture_region or region_capture_for(capture)
        self._fps = fps
        super().__init__(transport, calibration, capture, wake_event=wake_event)

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closing or
                                         self._state in ("starting", "stopping"))
                if self._closing:
                    return
            error, published = "", None
            next_send = 0.0
            rotation_deadline = time.monotonic() + 5
            cache = HybridCache(self._calibration, self._position, self._capture,
                                self._capture_region, self._wake, self._fps)
            try:
                if self._enabled():
                    log.info("Mirror: hybrid %d FPS, %ds full sync, %d pending regions",
                             self._fps, int(FULL_INTERVAL), MAX_REGIONS)
                    cache.start()
                while self._enabled():
                    self._wake.clear()
                    if not self._enabled():
                        break
                    now = time.monotonic()
                    c = self._calibration()
                    if c is None and now >= rotation_deadline:
                        raise RuntimeError("No initial KOReader rotation; reinstall rotation patch")
                    if now < next_send:
                        self._wake.wait(next_send - now)
                        continue
                    full, tiles = cache.take(published)
                    if full is None or full.calibration != c:
                        self._wake.wait(.05)
                        continue
                    if not self._enabled() or c != self._calibration():
                        continue
                    if full.serial != published:
                        payload = full.payload
                        started = time.monotonic()
                        self._transport.publish(payload)
                        published = full.serial
                        kind, capture_ms, age = "full", full.capture_ms, started - full.captured_at
                        with self._condition:
                            if self._state == "starting":
                                self._state = "active"
                    elif tiles:
                        payload = bundle(full, tiles)
                        started = time.monotonic()
                        self._transport.publish_regions(payload)
                        kind = f"regions:{len(tiles)}"
                        capture_ms, age = tiles[-1].capture_ms, started - tiles[-1].captured_at
                    else:
                        self._wake.wait(.05)
                        continue
                    finished = time.monotonic()
                    next_send = started + 1 / self._fps
                    log.info("Mirror: hybrid %s serial=%s bytes=%d capture+encode=%.1fms "
                             "sample_age=%.1fms upload=%.1fms",
                             kind, payload[:32].decode("ascii"), len(payload),
                             capture_ms, age * 1000, (finished - started) * 1000)
            except Exception as exc:
                error = str(exc)
                log.warning("Screen mirroring stopped: %s", exc)
            finally:
                cache.stop()
                try:
                    self._transport.clear()
                except Exception as exc:
                    error = error or str(exc)
                    log.warning("Could not clear reference image: %s", exc)
                try:
                    cache.close()
                except Exception as exc:
                    error = error or str(exc)
                    with self._condition:
                        self._closing = True
                with self._condition:
                    self._state, self._error = ("error" if error else "idle"), error
                    self._condition.notify_all()
