"""HUD highlights that show where an action landed."""
from __future__ import annotations

import asyncio
import logging

from autopilot import config

logger = logging.getLogger(__name__)


class HighlightsMixin:
    """Short-lived rectangles drawn on the overlay, never in the capture."""

    def _flash_rect(self, rect: tuple | None, level: str, action: str) -> None:
        """Asks the overlay to flash a rect, if highlighting is enabled.

        Presentation only: any failure here is logged and swallowed. A flash that
        cannot render must never change whether an action ran, how it verified, or
        what it reported. The signal is thread-safe; the slot runs on the GUI thread.
        """
        if not config.ACTION_HIGHLIGHTS or rect is None:
            return
        try:
            x, y, width, height = rect
            self.overlay.sig_flash_action.emit(int(x), int(y), int(width), int(height),
                                               str(level), str(action))
        except Exception as exc:  # pragma: no cover - presentation must not break actions
            logger.debug("action highlight failed: %s", exc)

    async def _flash_element(self, handle: int, path: str, level: str,
                             action: str) -> None:
        """Flashes the bounding rect of the element an action just touched.

        Read after the action, not before: for scroll_into_view the rect is only
        meaningful once the element has actually scrolled into view, and for
        set_value/invoke the target's layout may have shifted as a result.
        element_bounds returns None for offscreen or degenerate elements, which is
        exactly when there is nothing truthful to mark.
        """
        if not config.ACTION_HIGHLIGHTS:
            return
        try:
            rect = await asyncio.to_thread(self.uia.element_bounds, handle, path)
        except Exception as exc:  # presentation must never fail the action itself
            logger.debug("element highlight read failed: %s", exc)
            return
        self._flash_rect(rect, level, action)

    async def _flash_window(self, handle: int, level: str, action: str) -> None:
        """Flashes a window's rect for window-level and terminal actions."""
        if not config.ACTION_HIGHLIGHTS:
            return
        try:
            bounds = await asyncio.to_thread(self.uia.window_bounds, handle)
        except Exception as exc:  # presentation must never fail the action itself
            logger.debug("window highlight read failed: %s", exc)
            return
        if not bounds:
            return
        left, top, right, bottom = bounds
        # Minimized windows sit at the Win32 sentinel position; there is nothing on
        # screen to mark, and flashing the sentinel would be a lie about location.
        if left <= -30000 and top <= -30000:
            return
        self._flash_rect((left, top, right - left, bottom - top), level, action)

    async def _flash_foreground(self, level: str, action: str) -> None:
        """Flashes the focused window for keyboard actions, which name no element."""
        if not config.ACTION_HIGHLIGHTS:
            return
        import ctypes
        try:
            hwnd = await asyncio.to_thread(ctypes.windll.user32.GetForegroundWindow)
        except Exception as exc:  # presentation must never fail the action itself
            logger.debug("foreground highlight read failed: %s", exc)
            return
        if hwnd:
            await self._flash_window(int(hwnd), level, action)

    async def _flash_monitor(self, monitor_index: int | None, level: str,
                             action: str) -> None:
        """Flashes the monitor bounds for scrolling, whose target is whatever is under it."""
        if not config.ACTION_HIGHLIGHTS:
            return
        try:
            bbox, _ = await asyncio.to_thread(self.vision.get_monitor_bounds, monitor_index)
        except Exception as exc:  # presentation must never fail the action itself
            logger.debug("monitor highlight read failed: %s", exc)
            return
        if bbox:
            self._flash_rect(
                (bbox["left"], bbox["top"], bbox["width"], bbox["height"]), level, action
            )
