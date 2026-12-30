"""Incremental decoder for the Linux evdev digitizer stream.

The stream is a sequence of little-endian input_event records; only SYN_REPORT
commits a pen snapshot. Host-generated control events are not wire records.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import struct


class ControlCode(Enum):
    # Internal, platform-neutral control messages (not Linux event numbers).
    CTRL_ROTATION = "rotation"
    CTRL_DISCONNECT = "disconnect"


class InputStateLost(RuntimeError):
    """The remote evdev state can no longer be interpreted safely."""


@dataclass(frozen=True)
class PenFrame:
    x: int = 0
    y: int = 0
    pressure: int = 0
    tilt_x: int = 0
    tilt_y: int = 0
    distance: int = 0
    in_range: bool = False
    touching: bool = False
    button1: bool = False
    button2: bool = False
    eraser: bool = False


# Linux input-event-codes.h; independent of the old tablet daemon.
_AXIS_FIELDS = {0x00: "x", 0x01: "y", 0x18: "pressure", 0x19: "distance",
                0x1A: "tilt_x", 0x1B: "tilt_y"}
_SWITCH_FIELDS = {0x14A: "touching", 0x14B: "button1", 0x14C: "button2"}
_EV_SYN, _EV_KEY, _EV_ABS = 0, 1, 3
_SYN_REPORT, _SYN_DROPPED = 0, 3
_TOOL_PEN, _TOOL_RUBBER = 0x140, 0x141


class EventParser:
    """Accept arbitrary byte fragments and return committed immutable frames.

    SYN_DROPPED requires an evdev state ioctl to recover reliably. The remote
    cat stream cannot provide that ioctl; abort instead of guessing state.
    """

    def __init__(self, arch_bits: int = 32):
        if type(arch_bits) is not int or arch_bits not in (32, 64):
            raise ValueError("Linux input_event ABI must be 32 or 64 bits")
        self._record = struct.Struct("<IIHHi" if arch_bits == 32 else "<QQHHi")
        self._remainder = bytearray()
        self._pending = {}
        self._raw = {}
        self._tool_pen = False
        self._tool_eraser = False
        self._committed = PenFrame()
        self._lost = False

    @property
    def event_size(self) -> int:
        return self._record.size

    @property
    def pen(self) -> PenFrame:
        """Last completed report; partial records cannot mutate it."""
        return self._committed

    def _lose_state(self, reason):
        self._lost = True
        self._pending.clear()
        raise InputStateLost(reason)

    def _record_event(self, kind, code, value):
        if kind == _EV_ABS:
            if name := _AXIS_FIELDS.get(code):
                self._pending[name] = value
            return None
        if kind == _EV_KEY:
            # Key autorepeat is not a contact transition.
            if value not in (0, 1):
                return None
            if code == _TOOL_PEN:
                self._tool_pen = bool(value)
            elif code == _TOOL_RUBBER:
                self._tool_eraser = bool(value)
            elif name := _SWITCH_FIELDS.get(code):
                self._pending[name] = bool(value)
            return None
        if kind != _EV_SYN:
            return None
        if code == _SYN_DROPPED:
            self._lose_state("Digitizer event queue overran (SYN_DROPPED); reconnect with the pen lifted")
        if code != _SYN_REPORT:
            return None
        if self._tool_pen and self._tool_eraser:
            self._lose_state("Digitizer reported two simultaneous pen tools")
        active = self._tool_pen or self._tool_eraser
        self._raw.update(self._pending)
        candidate = replace(self._committed, **self._raw,
                            in_range=active, eraser=self._tool_eraser)
        self._pending.clear()
        if active and not {"x", "y"}.issubset(self._raw):
            # A new evdev reader does not receive an initial state snapshot.
            # Never move a desktop pointer to an invented zero coordinate.
            if candidate.touching:
                self._lose_state("Initial contact lacks both coordinates; reconnect with the pen lifted")
            return None
        if not active:
            # Proximity exit is authoritative even when a separate contact
            # release wasn't observed. Do not leave a pressed tool behind.
            self._raw.update(touching=False, button1=False, button2=False, pressure=0)
            candidate = replace(candidate, touching=False, button1=False,
                                button2=False, pressure=0)
        elif not candidate.touching:
            candidate = replace(candidate, pressure=0)
        if candidate == self._committed:
            return None
        self._committed = candidate
        return candidate

    def feed(self, data: bytes) -> list[PenFrame]:
        if self._lost:
            raise InputStateLost("Digitizer decoder requires a new session")
        self._remainder.extend(data)
        size = self.event_size
        end = len(self._remainder) // size * size
        frames = []
        for offset in range(0, end, size):
            _, _, kind, code, value = self._record.unpack_from(self._remainder, offset)
            frame = self._record_event(kind, code, value)
            if frame is not None:
                frames.append(frame)
        del self._remainder[:end]
        return frames
