"""MCP gateway connecting LLM tools to the Autopilot Daemon.

Requires MCP SDK v2 (``mcp>=2.0,<3``). The former FastMCP fallback is gone:
``mcp.server.fastmcp`` no longer exists in v2 and the branch could only ever
raise, silently masking a real installation problem.

Tool definitions live in ``autopilot.gateway.tools.*``; importing this module
registers all of them on the single ``mcp`` server from ``gateway.runtime``.
"""
from autopilot.gateway.runtime import _format_image_and_text, mcp
from autopilot.gateway.tools.apps import (
    attach_window,
    detach_window,
    get_app_profile,
    get_attached_window,
    launch_app,
    list_app_profiles,
)
from autopilot.gateway.tools.browser import get_browser_landmarks, get_browser_page_context
from autopilot.gateway.tools.memory import forget_task, list_tasks, recall_task, remember_task
from autopilot.gateway.tools.screen import (
    get_cursor_state,
    get_screen_state,
    hold_key,
    keyboard_action,
    list_windows_and_monitors,
    mouse_action,
    release_control,
    scroll_screen,
    take_control,
    wait,
)
from autopilot.gateway.tools.session import (
    execute_batch,
    execute_input_sequence,
    get_hud_state,
    reset_user_override,
    wait_for_event,
)
from autopilot.gateway.tools.terminal import (
    find_text_context,
    find_text_on_screen,
    read_screen_text,
    read_terminal,
    wait_for_text,
    wait_terminal,
    write_terminal,
)
from autopilot.gateway.tools.uia import (
    act_on_element,
    find_and_act,
    find_element,
    get_snapshot,
    get_ui_elements,
    probe_target,
    resolve_clickable,
    window_action,
)

__all__ = [
    "_format_image_and_text",
    "act_on_element",
    "attach_window",
    "detach_window",
    "execute_batch",
    "execute_input_sequence",
    "find_and_act",
    "find_element",
    "find_text_context",
    "find_text_on_screen",
    "forget_task",
    "get_app_profile",
    "get_attached_window",
    "get_browser_landmarks",
    "get_browser_page_context",
    "get_cursor_state",
    "get_hud_state",
    "get_screen_state",
    "get_snapshot",
    "get_ui_elements",
    "hold_key",
    "keyboard_action",
    "launch_app",
    "list_app_profiles",
    "list_tasks",
    "list_windows_and_monitors",
    "mouse_action",
    "probe_target",
    "read_screen_text",
    "read_terminal",
    "recall_task",
    "release_control",
    "remember_task",
    "reset_user_override",
    "resolve_clickable",
    "scroll_screen",
    "take_control",
    "wait",
    "wait_for_event",
    "wait_for_text",
    "wait_terminal",
    "window_action",
    "write_terminal",
    "mcp",
    "main",
]


def main() -> None:
    """Entry point for the ``autopilot-mcp`` console script."""
    mcp.run()

if __name__ == "__main__":
    main()
