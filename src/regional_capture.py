"""Best-effort native primary-display subrectangle capture.

Coordinates are in the same system used by native pen injection. Failures
are handled by the caller's known-working full-desktop fallback.
"""
from __future__ import annotations

import ctypes as C
import struct
import subprocess
import tempfile
from pathlib import Path

from .macos_permissions import require_screen_recording


def capture_macos_region(box, *, prefer_quartz=True):
    """Capture a composited region without the full-screen PNG workflow."""
    import Quartz as Q
    from PIL import Image
    require_screen_recording(prompt=False)
    l, t, r, b = box
    w, h = r-l, b-t
    bounds = Q.CGDisplayBounds(Q.CGMainDisplayID())
    if not (0 <= l < r <= bounds.size.width and 0 <= t < b <= bounds.size.height):
        raise RuntimeError("Regional capture outside main display")
    # The composited-window function uses global display coordinates (main
    # display starts at zero). On OS releases where it is unavailable, the
    # system screenshot program still has a bounded rectangle mode.
    try:
        if not prefer_quartz:
            raise RuntimeError("Use system regional screenshot")
        cg = Q.CGWindowListCreateImage(Q.CGRectMake(l, t, w, h),
                                      Q.kCGWindowListOptionOnScreenOnly,
                                      Q.kCGNullWindowID, Q.kCGWindowImageDefault)
        if cg is None or Q.CGImageGetBitsPerPixel(cg) != 32 or Q.CGImageGetBitsPerComponent(cg) != 8:
            raise RuntimeError("Unsupported regional Core Graphics image")
        iw, ih = Q.CGImageGetWidth(cg), Q.CGImageGetHeight(cg)
        if not iw or not ih or abs(iw/w - ih/h) > .05:
            raise RuntimeError("Regional Core Graphics image has unexpected geometry")
        bitmap = Q.CGImageGetBitmapInfo(cg)
        order, alpha = bitmap & 0x7000, bitmap & 31
        if order == 0x2000 and alpha in (2, 4, 6):
            raw = "BGRX"
        elif order in (0, 0x4000) and alpha in (1, 3, 5):
            raw = "RGBX"
        else:
            raise RuntimeError("Unsupported Core Graphics pixel order")
        data = bytes(Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(cg)))
        image = Image.frombytes("RGB", (iw, ih), data, "raw", raw,
                                Q.CGImageGetBytesPerRow(cg), 1).convert("L")
        image.info["capture_path"] = "mac-quartz"
        return image
    except Exception:
        # Stay regional even if the in-memory API is deprecated/unavailable.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "region.png"
            subprocess.run(["/usr/sbin/screencapture", "-x", f"-R{l},{t},{w},{h}", str(path)],
                           check=True, timeout=4, capture_output=True)
            with Image.open(path) as image:
                if abs(image.width/w - image.height/h) > .05:
                    raise RuntimeError("Regional screenshot has unexpected geometry")
                result = image.convert("L")
                result.info["capture_path"] = "mac-screencapture"
                return result


def capture_windows_region(box, user32=None, gdi32=None):
    """Capture just the requested pixels using a top-down 32-bit GDI DIB."""
    from PIL import Image
    from .windows_backend import _bind, _geometry, _user32, physical_pixels, U32, I32
    user32 = user32 if user32 is not None else _user32()
    gdi32 = gdi32 if gdi32 is not None else C.WinDLL("gdi32", use_last_error=True)
    H = C.c_void_p
    get_dc = _bind(user32, "GetDC", [H], H)
    release_dc = _bind(user32, "ReleaseDC", [H, H], I32)
    make_dc = _bind(gdi32, "CreateCompatibleDC", [H], H)
    delete_dc = _bind(gdi32, "DeleteDC", [H], I32)
    dib = _bind(gdi32, "CreateDIBSection", [H, H, U32, C.POINTER(H), H, U32], H)
    select = _bind(gdi32, "SelectObject", [H, H], H)
    delete = _bind(gdi32, "DeleteObject", [H], I32)
    blit = _bind(gdi32, "BitBlt", [H, I32, I32, I32, I32, H, I32, I32, U32], I32)
    flush = _bind(gdi32, "GdiFlush", [], I32)
    l, t, r, b = box
    w, h = r-l, b-t
    with physical_pixels(user32):
        geometry = _geometry(user32)
        if not (0 <= l < r <= geometry.width and 0 <= t < b <= geometry.height):
            raise RuntimeError("Regional capture outside primary display")
        display = get_dc(None)
        if not display:
            raise RuntimeError("GetDC failed")
        target = bitmap = old = None
        try:
            target = make_dc(display)
            if not target:
                raise RuntimeError("CreateCompatibleDC failed")
            info = C.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32,
                                                       0, 0, 0, 0, 0, 0))
            bits = H()
            bitmap = dib(target, C.cast(info, H), 0, C.byref(bits), None, 0)
            if not bitmap or not bits.value:
                raise RuntimeError("CreateDIBSection failed")
            old = select(target, bitmap)
            if not old or old == H(-1).value:
                old = None
                raise RuntimeError("SelectObject failed")
            if not blit(target, 0, 0, w, h, display, l, t, 0x00CC0020 | 0x40000000):
                raise RuntimeError("Regional BitBlt failed")
            if not flush():
                raise RuntimeError("GdiFlush failed")
            data = C.string_at(bits, w*h*4)
            return Image.frombytes("RGB", (w, h), data, "raw", "BGRX").convert("L")
        finally:
            if old:
                select(target, old)
            if bitmap:
                delete(bitmap)
            if target:
                delete_dc(target)
            release_dc(None, display)
