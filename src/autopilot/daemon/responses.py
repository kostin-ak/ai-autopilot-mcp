"""Shared response shapes used by daemon action handlers.

Frame-returning actions used to assemble the same dictionary by hand. They drifted:
some omitted the monitor block, others omitted the cursor and scale factors, even though
a caller needs those fields to convert a frame coordinate into a physical one. Keeping
the builder here makes the invariant a property of the response layer rather than a
convention every action must remember.
"""
from __future__ import annotations

from typing import Any


def frame_block(
    encoded: str,
    w: int,
    h: int,
    sx: float,
    sy: float,
    mon: Any,
    cursor: list[int] | tuple[int, int] | None,
    cursor_abs: tuple[int, int],
    **extra: Any,
) -> dict[str, Any]:
    """Return the one shape every frame-returning action answers with.

    ``cursor`` is the already-computed position inside the returned frame. Passing it in
    keeps this builder free of monitor geometry; the caller owns that conversion.
    ``extra`` carries genuinely action-specific fields, such as the coordinates a mouse
    action was asked to hit.
    """
    block: dict[str, Any] = {
        "screenshot": encoded,
        "scaled_width": w,
        "scaled_height": h,
        "scale_x": sx,
        "scale_y": sy,
        "cursor": list(cursor) if cursor is not None else None,
        "cursor_desktop": list(cursor_abs),
        "monitor": {
            "index": mon.index,
            "name": mon.name,
            "bounds": [mon.left, mon.top, mon.width, mon.height],
        },
    }
    block.update(extra)
    return block
