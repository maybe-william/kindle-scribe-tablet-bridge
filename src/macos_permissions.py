"""macOS authorization checks and native, user-initiated permission requests.

Only request permissions actually required by the selected feature. Imports
and native library access are lazy so Windows and headless tests are unaffected.
"""
from __future__ import annotations

import ctypes
import logging

log = logging.getLogger(__name__)


class MacPermissionError(RuntimeError):
    """Permission is still unavailable; the user can retry after granting it."""


def _framework(name):
    return ctypes.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


def _bool_function(library, name):
    function = getattr(library, name)
    function.argtypes = []
    function.restype = ctypes.c_bool
    return function


def _request_accessibility(services):
    """Call AXIsProcessTrustedWithOptions with a real CFDictionary.

    Use ctypes like the existing CoreGraphics injection backend; no additional
    PyObjC framework needs to be installed or packaged.
    """
    cf = _framework("CoreFoundation")
    request = services.AXIsProcessTrustedWithOptions
    request.argtypes = [ctypes.c_void_p]
    request.restype = ctypes.c_bool
    create = cf.CFDictionaryCreate
    create.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_long,
                       ctypes.c_void_p, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    release = cf.CFRelease
    release.argtypes = [ctypes.c_void_p]
    release.restype = None
    key = ctypes.c_void_p.in_dll(services, "kAXTrustedCheckOptionPrompt")
    value = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")
    keys = (ctypes.c_void_p * 1)(key.value)
    values = (ctypes.c_void_p * 1)(value.value)
    # Retrieve the actual callback struct addresses for CF object equality
    # and retention; the opaque first byte is used only to obtain its address.
    key_callbacks = ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")
    value_callbacks = ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks")
    options = create(None, keys, values, 1, ctypes.byref(key_callbacks),
                     ctypes.byref(value_callbacks))
    if not options:
        raise RuntimeError("Could not create Accessibility request options")
    try:
        return bool(request(options))
    finally:
        release(options)


def _accessibility_functions():
    services = _framework("ApplicationServices")
    return (_bool_function(services, "AXIsProcessTrusted"),
            lambda: _request_accessibility(services))


def _screen_recording_functions():
    graphics = _framework("CoreGraphics")
    try:
        preflight = _bool_function(graphics, "CGPreflightScreenCaptureAccess")
    except AttributeError:
        # The permission APIs did not exist before macOS Catalina. Actual
        # capture still goes through the OS and is subject to its rules.
        return None, None
    try:
        request = _bool_function(graphics, "CGRequestScreenCaptureAccess")
    except AttributeError:
        request = None
    return preflight, request


def _require(preflight, request, name, instructions, *, prompt):
    if preflight is None:
        log.debug("macOS %s preflight API is unavailable", name)
        return
    if preflight():
        return
    if prompt and request is not None:
        log.info("macOS %s permission is missing; requesting authorization.", name)
        try:
            granted = bool(request())
        except Exception as exc:
            log.warning("Native %s permission request failed: %s", name, exc)
        else:
            log.info("macOS %s permission request returned %s", name, granted)
            # The Accessibility prompt is asynchronous. Never treat opening
            # that prompt itself as authorization.
            if granted or preflight():
                return
    raise MacPermissionError(
        f"macOS {name} permission is not granted to this running app.\n\n"
        f"{instructions}\n\n"
        "If kindle-scribe-tablet-bridge is already enabled, quit the app, remove its old "
        "permission entry, add the current .app bundle, and reopen it."
    )


def require_accessibility(*, prompt=True):
    """Required before connecting or initializing the macOS pen backend."""
    preflight, request = _accessibility_functions()
    _require(preflight, request, "Accessibility",
             "In System Settings → Privacy & Security → Accessibility, "
             "allow kindle-scribe-tablet-bridge (or the terminal when running the CLI), "
             "then restart the terminal or app and reconnect.",
             prompt=prompt)


def require_screen_recording(*, prompt=True):
    """Required for the mirrored drawing session."""
    preflight, request = _screen_recording_functions()
    _require(preflight, request, "Screen Recording",
             "In System Settings → Privacy & Security → Screen & System Audio "
             "Recording, allow kindle-scribe-tablet-bridge, then restart the terminal or app and reconnect. "
             "macOS may require quitting and reopening the app first.",
             prompt=prompt)
