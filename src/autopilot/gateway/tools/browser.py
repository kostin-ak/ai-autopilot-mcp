"""MCP tools for browser."""


from autopilot.browser import targets as browser_targets
from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    mcp,
)


@mcp.tool(structured_output=False)
async def get_browser_landmarks(
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    time_budget_ms: int | None = None,
) -> str:
    """Finds browser chrome landmarks through UIA/MSAA, without CDP or WebDriver BiDi.

    This is the browser mode for an already-running Firefox or Chromium window. It
    does not start a browser, request a debug port, close tabs, change the address bar,
    or mutate page state. The returned address-bar and tab paths can be passed to
    act_on_element. The current tab is read through SelectionItem, not inferred from
    keyboard focus. Bookmark absence is reported as an observation, not as an error:
    the toolbar may simply be hidden.

    Paths are snapshot-relative: re-read the landmarks after a substantial tree change
    before acting. Stable AutomationIds are included where the browser exposes them.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        max_nodes: Snapshot node cap (default 500).
        max_depth: Snapshot depth cap (default 40). Browser context menus can be deep;
            a low cap can truncate the walk before the address bar and tab strip.
        time_budget_ms: Wall-clock walk budget (default 1500).
    """
    resp = await runtime._send_daemon_request("browser_landmarks", {
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
        "max_nodes": max_nodes, "max_depth": max_depth, "time_budget_ms": time_budget_ms,
    })
    if resp.get("status") != "ok":
        return f"Ошибка поиска браузерных адресов: {resp.get('message', 'Неизвестная ошибка')}"
    data = resp.get("data", {})
    header = []
    if data.get("session_warning"):
        header.append(f"ВНИМАНИЕ: {data['session_warning']}")
    snapshot = data.get("snapshot") or {}
    header.append(
        f"Снимок: {snapshot.get('nodes')} узлов за {snapshot.get('elapsed_ms')} мс; "
        f"усечён={snapshot.get('truncated')} причина={snapshot.get('truncated_reason')}"
    )
    return "\n".join([*header, browser_targets.format_browser_landmarks(data)])


# Unstructured on purpose: the element list is a compact agent-facing view of one
# snapshot, not a stable schema for clients to build on.

@mcp.tool(structured_output=False)
async def get_browser_page_context(
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    time_budget_ms: int | None = None,
    max_elements: int | None = None,
) -> str:
    """Reads the current page through UIA/MSAA, without CDP or WebDriver BiDi.

    This is the observation layer of browser mode B for an already-running Firefox
    or Chromium window. It reports the current URL and tab title, page document
    nodes, the focused element and a bounded list of actionable page elements.
    Browser chrome is excluded by AutomationId, so a tab's close button is not
    offered as a page control. It never navigates, closes tabs, starts a browser,
    requests a debug port or reads the operator's profile.

    UIA/MSAA has no navigation lifecycle: `loading` is always "unknown" instead of
    a guess. Paths are snapshot-relative; re-read before acting.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        max_nodes: Snapshot node cap (default 500).
        max_depth: Snapshot depth cap (default 40).
        time_budget_ms: Wall-clock walk budget (default 1500).
        max_elements: Page elements to show, 1..100 (default 25).
    """
    resp = await runtime._send_daemon_request("browser_page_context", {
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
        "max_nodes": max_nodes, "max_depth": max_depth,
        "time_budget_ms": time_budget_ms, "max_elements": max_elements,
    })
    if resp.get("status") != "ok":
        return (f"Ошибка чтения страницы браузера: "
                f"{resp.get('message', 'Неизвестная ошибка')}")
    data = resp.get("data", {})
    snapshot = data.get("snapshot") or {}
    header = (
        f"Снимок: {snapshot.get('nodes')} узлов за {snapshot.get('elapsed_ms')} мс; "
        f"усечён={snapshot.get('truncated')} причина={snapshot.get('truncated_reason')}"
    )
    return "\n".join([header, browser_targets.format_browser_page_context(data)])

