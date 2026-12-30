"""Platform-neutral output boundary for tablet input.

The drawing pipeline translates raw digitizer frames into calibrated actions.
Only the selected OS backend interprets those actions as native input events.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class InputBackend(Protocol):
    """An ordered, synchronous pen-output sink.

    Geometry describes the primary display in the same logical coordinate
    units used by calibration and screen capture (origin at the upper left).
    Do not substitute physical Retina pixels for logical display dimensions.

    Position is already calibrated; pressure is in [0, 1], tilt in [-1, 1]
    on each axis, and eraser identifies the active tool. Contact and proximity
    transitions are explicit, not inferred from pressure. The dispatcher is
    the sole caller during a drawing session; backends need not be thread-safe.
    Return from an operation after accepting it, or raise on failure. Release
    operations must be safe during cleanup, including after partial failures.

    No native imports, SSH protocol, screenshot capture, GUI or keyboard
    shortcut policy belong in this interface.
    """

    @property
    def screen_width(self) -> float:
        """Width of the calibrated primary display in logical units."""
        ...

    @property
    def screen_height(self) -> float:
        """Height of the calibrated primary display in logical units."""
        ...

    def move(self, x: float, y: float, pressure: float,
             tilt_x: float, tilt_y: float, eraser: bool) -> None:
        """Update hover or an existing stroke without initiating contact."""
        ...

    def pen_down(self, x: float, y: float, pressure: float,
                 tilt_x: float, tilt_y: float, eraser: bool) -> None:
        """Begin a tip-contact stroke (or primary pointer press)."""
        ...

    def pen_up(self, x: float, y: float) -> None:
        """End tip contact while the tool can remain in proximity."""
        ...

    def pen_leave(self, x: float, y: float) -> None:
        """Clear tool proximity and release any remaining tip contact."""
        ...

    def button_down(self, x: float, y: float) -> None:
        """Press the auxiliary pointer button, independent of tip contact."""
        ...

    def button_up(self, x: float, y: float) -> None:
        """Release the auxiliary pointer button."""
        ...

    def close(self) -> None:
        """Dispose native resources once the dispatcher has fully stopped.

        Called by the session controller, including after partial startup.
        Idempotent; no further drawing operations may follow.
        """
        ...
