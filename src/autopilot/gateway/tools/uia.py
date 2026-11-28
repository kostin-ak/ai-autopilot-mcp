"""MCP tools for uia."""
from typing import Any

from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    _format_dry_run,
    _format_refusal,
    mcp,
)
from autopilot.gateway.tool_types import ELEMENT_ACTIONS, WINDOW_ACTIONS


@mcp.tool(structured_output=False)
async def get_ui_elements(
    window_title: str | None = None,
    monitor_index: int | None = None,
    hwnd: int | None = None,
    class_name: str | None = None,
) -> str:
    """
    Inspects a window's interactive UI elements (buttons, edits, checkboxes) through
    Windows UI Automation and returns them with click coordinates pre-scaled to the frame.

    A title alone does not identify a window. One application can own several top-level
    windows with the same title -- a main window plus notification popups -- and picking
    the wrong one yields an empty element list that looks exactly like an application
    exposing no accessibility tree at all. Pass hwnd to remove all doubt.

    The response always states which window was chosen and how, so an empty result is
    distinguishable from a mis-resolved target. Resolution is one of: 'hwnd',
    'unique', 'largest-of-N' (the title matched several windows and the largest by area
    won), 'win32-title' (matched by the Win32 title rather than the UIA name -- these are
    different strings for the same window), or 'foreground'.

    Elements whose centre lies outside the given monitor are counted in
    skipped_off_monitor rather than returned with a negative click_target.

    Args:
        window_title: Substring of the window title.
        monitor_index: Which monitor's frame the coordinates are scaled to.
        hwnd: Exact handle from list_windows_and_monitors. Takes priority over the title.
        class_name: Win32 window class, narrows a title search.
    """
    params = {
        "window_title": window_title,
        "monitor_index": monitor_index,
        "hwnd": hwnd,
        "class_name": class_name,
    }
    resp = await runtime._send_daemon_request("get_ui_elements", params)
    if resp.get("status") != "ok":
        return f"Ошибка инспекции элементов: {resp.get('message', 'Неизвестная ошибка')}"

    data = resp.get("data", {})
    elements = data.get("elements", [])
    skipped = data.get("skipped_off_monitor", 0)
    mon = data.get("monitor", {})
    frame = data.get("frame", [])
    tgt = data.get("target") or {}

    header: list[str] = []
    if data.get("session_warning"):
        header.append(f"ВНИМАНИЕ: {data['session_warning']}")
    header.append(f"Найдено интерактивных элементов: {len(elements)}")
    if tgt:
        header.append(
            f"Целевое окно: handle={tgt.get('handle')} '{tgt.get('title')}' "
            f"class='{tgt.get('class_name')}' pid={tgt.get('pid')} "
            f"границы={tgt.get('bounds')} выбрано={tgt.get('resolution')}"
        )
    if mon:
        header.append(
            f"Монитор {mon.get('index')} '{mon.get('name')}' "
            f"границы={mon.get('bounds')} кадр={frame}"
        )
    if data.get("ambiguous_title") and data.get("hint_ambiguous"):
        header.append(data["hint_ambiguous"])
    if skipped:
        header.append(f"Пропущено вне этого монитора: {skipped}")
        if data.get("hint"):
            header.append(data["hint"])
    if data.get("warning"):
        header.append(f"Предупреждение: {data['warning']}")

    if not elements:
        detail = "\n".join(header)
        return (
            f"Интерактивные элементы UI не найдены или окно не поддерживает Accessibility.\n{detail}"
        )

    output = list(header)
    for el in elements:
        title = el.get("title") or el.get("automation_id") or "Без названия"
        c_type = el.get("control_type", "Control")
        target = el.get("click_target", [0, 0])
        output.append(f"[{c_type}] '{title}' -> click_target: x={target[0]}, y={target[1]}")

    return "\n".join(output)

@mcp.tool()
async def probe_target(
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
) -> str:
    """
    Classifies a target window before a control path is chosen, and says which path it supports.

    Call this before deciding between the accessibility tree and pixel coordinates.
    It reports the target's classification, the pattern inventory found inside the
    target, the measured cost per element in microseconds, how many nodes a trial
    walk found, whether the window is minimized, and a concrete recommendation.

    Classification is based on a trial walk, not on first-level fan-out. Chromium
    and Electron place a view chain four to six levels deep above the real content,
    so a window reporting two children at depth one can still expose hundreds of
    usable nodes.

    Classifications:
      'terminal'  - a console host. Readable through TextPattern and writable through
                    WM_CHAR to its input child window, both without using the cursor.
                    ValuePattern reports IsReadOnly=0 there and then does nothing.
      'rich'      - a usable accessibility tree. Semantic path, Class B.
      'partial'   - tree present but names sparsely populated. Match on role and
                    position as well as text.
      'opaque'    - no usable tree. Pixel path, which means Class A and the cursor.
      'expensive' - walking costs orders of magnitude more than a normal window, so
                    any snapshot will be incomplete. Use a small max_nodes.

    Cost per element varies by a factor of 100 between targets (217 us on one
    browser page, 16.9 ms on another, 41 ms on a Qt window), which is why it is
    measured here rather than assumed.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
    """
    resp = await runtime._send_daemon_request("probe_target", {
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
    })
    if resp.get("status") != "ok":
        return f"Ошибка обследования цели: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    lines = [
        f"Цель: handle={d.get('handle')} '{d.get('title')}' "
        f"class='{d.get('class_name')}' pid={d.get('pid')} выбрано={d.get('resolution')}",
        f"Классификация: {d.get('classification')}",
        f"Элементов первого уровня: {d.get('child_count')}  "
        f"узлов в пробном обходе: {d.get('tree_sample')} "
        f"(пригодных {d.get('useful_nodes')})  "
        f"площадь окна: {d.get('area')} px²  "
        f"стоимость узла: {d.get('us_per_node')} мкс  свёрнуто: {d.get('iconic')}",
    ]
    patterns = d.get("patterns") or []
    lines.append(
        "Паттерны цели: "
        + (", ".join(patterns[:14]) if patterns else "не обнаружено")
    )
    for note in d.get("notes") or []:
        lines.append(f"Замечание: {note}")
    lines.append(f"Рекомендация: {d.get('recommendation')}")
    return "\n".join(lines)


# Unstructured on purpose: up to 150 nodes per page. See ContentBlock.

@mcp.tool(structured_output=False)
async def get_snapshot(
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    monitor_index: int | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    time_budget_ms: int | None = None,
    token: str | None = None,
    auto_restore: bool = False,
) -> str:
    """
    Returns a bounded semantic snapshot of a window's accessibility tree.

    This is the primary observation path. It does not use the cursor, works on
    inactive and occluded windows, and does not depend on the screenshot scale.
    Coordinates in the output are in frame space (width 1280), ready for
    mouse_action, and elements outside the given monitor are marked rather than
    given a negative coordinate.

    The snapshot is deliberately incomplete whenever the target is large. The
    header says which limit was hit and, for time and node limits, gives a token to
    continue from. Pass that token back to page through the rest. Truncation by
    depth cannot be resumed -- raise max_depth instead.

    Each line is: path [role] 'text' @x,y {patterns}. The path is a stable
    sibling-index address and is what resolve_clickable takes. Text annotated as
    class-sourced is a control class name, not UI content: good for telling
    elements apart, not for identifying a message recipient.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        monitor_index: Which monitor's frame the coordinates are scaled to.
        max_nodes: Node cap for this page (default 400).
        max_depth: Depth cap (default 40). Raising it is the only way past a
            depth truncation, which unlike the other two is terminal -- it emits
            no continuation token.
        time_budget_ms: Wall-clock budget for the walk (default 150). This is the
            primary limit, because cost per node varies by a factor of 100 between
            targets.
        token: Continuation token from a previous truncated snapshot.
        auto_restore: Restore the window first if it is minimized. Off by default
            because it changes the user's desktop.
    """
    resp = await runtime._send_daemon_request("get_snapshot", {
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
        "monitor_index": monitor_index, "max_nodes": max_nodes,
        "max_depth": max_depth, "time_budget_ms": time_budget_ms,
        "token": token, "auto_restore": auto_restore,
    })
    if resp.get("status") != "ok":
        return f"Ошибка снимка дерева: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    session_note = (
        f"ВНИМАНИЕ: {d['session_warning']}" if d.get("session_warning") else None
    )
    header = [session_note] if session_note else []
    header.append(
        f"Цель: handle={d.get('handle')} выбрано={d.get('resolution')}  "
        f"монитор {d.get('monitor', {}).get('index')} кадр={d.get('frame')}"
    )
    header.append(
        f"Узлов: {d.get('node_count')} (действующих {d.get('actionable_count')})  "
        f"время {d.get('elapsed_ms')} мс  запросов {d.get('queries')}  "
        f"отказов {d.get('failed_queries')}"
    )
    if d.get("monitor_hint"):
        header.append(f"НЕВЕРНЫЙ МОНИТОР: {d['monitor_hint']}")
    if d.get("minimized"):
        header.append(
            "ОКНО СВЁРНУТО: дерево читается, но координаты недействительны и захват "
            "вернёт чёрный кадр. Разверните окно перед действием по координатам."
        )
    if d.get("auto_restored"):
        header.append("Окно было развёрнуто автоматически.")
    for w in (d.get("warnings") or [])[:4]:
        header.append(f"Внимание: {w}")

    tree = d.get("tree") or ""
    nodes = d.get("nodes") or []
    offscreen_actionable = sum(
        1 for n in nodes if n.get("frame_point") is None and n.get("abs_point")
    )
    footer = []
    if offscreen_actionable:
        footer.append(
            f"{offscreen_actionable} действующих элементов лежат вне этого кадра; "
            "повторите с monitor_index их монитора."
        )
    return "\n".join([*header, "", tree, *footer])

@mcp.tool(structured_output=False)
async def find_element(
    name: str | None = None,
    role: str | None = None,
    automation_id: str | None = None,
    element_class: str | None = None,
    exact: bool = False,
    enabled_only: bool = True,
    max_results: int = 10,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
    time_budget_ms: int | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
) -> str:
    """Finds controls by semantic criteria and returns ready-to-use paths.

    This is a search over one bounded UIA snapshot, not a new automation backend.
    It exists so the agent does not have to dump 150 nodes and visually spot the
    right one: ask for `name="Save", role="Button"` and get the path plus a frame
    coordinate suitable for `act_on_element` or `mouse_action`.

    `name` matches the accessibility name only, never a class name used as a display
    hint. Matching is case-insensitive substring by default; `exact=True` switches
    all filters to exact comparison. At least one filter is required -- an empty
    search has no answer and must not be reported as a successful empty result.

    Args:
        name: Accessibility name substring (or exact value with `exact=True`).
        role: UIA control type, e.g. `Button`, `Edit`, `ListItem`.
        automation_id: UIA AutomationId, useful for Firefox chrome.
        element_class: Win32/UIA class name of the element.
        exact: Compare all supplied filters exactly instead of by substring.
        enabled_only: Skip disabled elements (default True).
        max_results: Maximum matches to return, 1..50 (default 10).
        hwnd: Window to search. Takes priority over title search.
        window_title: Substring of the window title.
        window_class: Win32 window class, narrows a title search.
        time_budget_ms: Bounded walk budget, 10..10000 ms.
        max_nodes: Maximum nodes inspected, 1..2000.
        max_depth: Maximum tree depth, 1..40.
    """
    resp = await runtime._send_daemon_request(
        "find_element",
        {
            "name": name, "role": role, "automation_id": automation_id,
            "element_class": element_class, "exact": exact,
            "enabled_only": enabled_only, "max_results": max_results,
            "hwnd": hwnd, "window_title": window_title,
            "class_name": window_class, "time_budget_ms": time_budget_ms,
            "max_nodes": max_nodes, "max_depth": max_depth,
        },
    )
    if resp.get("status") != "ok":
        return f"ОШИБКА: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    filters = d.get("filters") or {}
    criteria = ", ".join(
        f"{key}={filters[key]!r}"
        for key in ("name", "role", "automation_id", "element_class")
        if key in filters
    )
    lines = [
        f"Найдено {d.get('returned')} из {d.get('matched_total')} совпадений "
        f"({criteria}) в окне handle={d.get('handle')} ({d.get('resolution')}).",
        f"Обход: {d.get('queries')} запросов, {d.get('elapsed_ms')} мс, "
        f"усечение={d.get('truncated_reason') or 'нет'}.",
    ]
    if d.get("monitor_hint"):
        lines.append(f"НЕВЕРНЫЙ МОНИТОР: {d['monitor_hint']}")
    if d.get("minimized"):
        lines.append("Окно свёрнуто: координаты недействительны, дерево читается.")
    if d.get("truncated") and d.get("next_token"):
        lines.append(f"Дерево усечено; token={d['next_token']} для продолжения.")
    for warning in (d.get("warnings") or [])[:3]:
        lines.append(f"Внимание: {warning}")

    matches = d.get("matches") or []
    if not matches:
        lines.append("Совпадений нет. Проверьте роль/регистр или снимите enabled_only.")
    for index, match in enumerate(matches, 1):
        point = match.get("frame_point")
        where = f" @{point[0]},{point[1]}" if point else " (вне кадра)"
        line = (f"{index}. path={match.get('path')} [{match.get('role')}] "
                f"{match.get('text')!r}{where}")
        if match.get("automation_id"):
            line += f" id={match['automation_id']!r}"
        if match.get("patterns"):
            line += " {" + ", ".join(match["patterns"][:6]) + "}"
        if not match.get("enabled"):
            line += " [disabled]"
        if match.get("offscreen"):
            line += " [вне экрана]"
        lines.append(line)
    return "\n".join(lines)

@mcp.tool()
async def resolve_clickable(
    path: str,
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    monitor_index: int | None = None,
) -> str:
    """
    Resolves the precise clickable point of one snapshot node, in frame coordinates.

    A snapshot carries a node's rectangle centre, because asking UIA for its own
    clickable point is a live round trip costing 162 us per node -- 26% of a walk.
    Call this for the single element you are about to act on. It is also fresher
    than the snapshot value, and it returns None rather than a stale coordinate
    when the element is offscreen, minimized, or the tree has changed.

    Args:
        path: The node's path from a snapshot, e.g. '1.0.2'.
        hwnd: Exact handle of the window the snapshot came from.
        window_title: Substring of the window title.
        class_name: Win32 window class.
        monitor_index: Which monitor's frame to scale the point into.
    """
    resp = await runtime._send_daemon_request("resolve_clickable", {
        "path": path, "hwnd": hwnd, "window_title": window_title,
        "class_name": class_name, "monitor_index": monitor_index,
    })
    if resp.get("status") != "ok":
        return f"Точка клика не получена: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    fp = d.get("frame_point")
    if fp is None:
        containing = d.get("containing_monitor")
        where = (
            f"Повторите с monitor_index={containing}." if containing is not None
            else "Повторите с monitor_index того монитора, на котором лежит элемент."
        )
        return (
            f"Узел {d.get('path')} находится вне монитора {d.get('monitor_index')}. "
            + where
        )
    return (
        f"Узел {d.get('path')}: точка клика в кадре x={fp[0]}, y={fp[1]} "
        f"(абсолютные {d.get('abs_point')}, монитор {d.get('monitor_index')})."
    )


@mcp.tool()
async def act_on_element(
    action: ELEMENT_ACTIONS,
    path: str,
    text: str | None = None,
    value: float | None = None,
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    dry_run: bool = False,
    allow_host_input: bool = False,
) -> str:
    """
    Acts on a snapshot node through a UIA pattern, without using the cursor.

    This is the Class B path: the window need not be focused or visible, and the
    human can keep using the machine. Prefer it over mouse_action and
    keyboard_action whenever the node's patterns allow it, because it is both more
    reliable and parallel-safe.

    Every action is confirmed by reading the element back, except invoke, which has
    no readable state of its own. The result says plainly which happened. A
    'verified: False' outcome means the call was accepted and the state did not
    change -- that is a real failure mode, not a theoretical one: on a terminal
    ValuePattern.SetValue reports IsReadOnly=0, accepts the call, and changes
    nothing at all.

    Mutations in password, finance or mail applications additionally require the
    operator's physical Ctrl+Alt+Enter while the daemon shows its HUD prompt. The
    target application is read from the resolved element, not from this request.

    Actions:
      'invoke'           - press a button or menu item. Not verifiable; confirm the
                           effect by observing afterwards.
      'set_value'        - write text into an edit or value field. Requires `text`.
      'toggle'           - flip a checkbox or toggle button; before/after returned.
      'select'           - select a list, tree or tab item.
      'expand'           - open a combo box or tree node.
      'collapse'         - close one.
      'scroll_into_view' - scroll a node marked off-screen into view, then re-read its
                           coordinates. Verified through IsOffscreen.
      'focus'            - give a node the keyboard focus without moving the mouse, so
                           typed text lands there. Verified through HasKeyboardFocus.
      'set_range_value'  - set a slider or spinner. Requires `value`, a number inside
                           the element's own range; an out-of-range value is refused
                           rather than clamped.

    Args:
        action: One of the nine above.
        path: The node's path from a get_snapshot result, e.g. '1.0.2'.
        text: The value to write, for 'set_value' only.
        value: The number to set, for 'set_range_value' only.
        hwnd: Exact handle of the window the snapshot came from.
        window_title: Substring of the window title.
        class_name: Win32 window class.
        dry_run: Resolve and classify the target, report, change nothing.
        allow_host_input: Permit input into the host's own process tree. Refused by
            default, because the window that renders the conversation belongs to it
            and typing there becomes a message the agent then reads as user input.
    """
    resp = await runtime._send_daemon_request("element_action", {
        "action": action, "path": path, "text": text, "value": value,
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
        "dry_run": dry_run, "allow_host_input": allow_host_input,
    })
    if resp.get("status") == "refused":
        return _format_refusal(resp)
    if resp.get("status") != "ok":
        return f"Действие не выполнено: {resp.get('message', 'Неизвестная ошибка')}"
    if resp.get("dry_run"):
        return _format_dry_run(resp)

    return _format_class_b_result(resp, target="узле")


@mcp.tool()
async def window_action(
    action: WINDOW_ACTIONS,
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    dry_run: bool = False,
    allow_host_input: bool = False,
) -> str:
    """
    Acts on a whole window through UIA, without using the cursor or taking focus.

    Class B throughout, so this runs against an inactive or occluded window and does
    not disturb the human. Two of these are prerequisites for observation rather than
    conveniences: a minimized window captures as a black frame that looks exactly like
    an empty one, so restore it before any screenshot, and a window left open by a
    failed close usually has a modal dialog on it that has to be answered first.

    Actions:
      'restore'   - bring a minimized or maximized window back to normal.
      'minimize'  - minimize it.
      'maximize'  - maximize it.
      'close'     - request a close. Verified by the handle ceasing to exist, so an
                    application that answers with an unsaved-changes dialog reports
                    "still open" instead of a false success.
      'move'      - move to screen coordinates. Requires `x` and `y`.
      'resize'    - resize in pixels. Requires `width` and `height`.
      'activate'  - bring to the foreground. Measured: a background process cannot do
                    this with SetForegroundWindow alone -- it returned false and brought
                    nothing forward 2 times out of 2 -- so this attaches the input
                    threads first and confirms through GetForegroundWindow, because the
                    API's return value is nonzero even when all it did was flash the
                    taskbar button. A minimized window is refused with a pointer to
                    'restore': activation does not un-minimize, and reporting success
                    would describe a window that is still an icon.

    'move' and 'resize' are confirmed against the window rectangle with a few pixels of
    tolerance, because Transform positions the bounding rectangle while some window
    managers place the client area a border-width away. A window reporting CanMove=0 or
    CanResize=0 refuses the call rather than reporting a change that did not happen.

    Args:
        action: One of the six above.
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        x: Target left edge in physical screen pixels, for 'move'.
        y: Target top edge in physical screen pixels, for 'move'.
        width: Target width in pixels, for 'resize'.
        height: Target height in pixels, for 'resize'.
        dry_run: Resolve and classify the target, report, change nothing.
        allow_host_input: Permit acting on a window owned by the host's own process
            tree. Refused by default.
    """
    resp = await runtime._send_daemon_request("window_action", {
        "action": action, "hwnd": hwnd, "window_title": window_title,
        "class_name": class_name, "x": x, "y": y, "width": width, "height": height,
        "dry_run": dry_run, "allow_host_input": allow_host_input,
    })
    if resp.get("status") == "refused":
        return _format_refusal(resp)
    if resp.get("status") != "ok":
        return f"Действие не выполнено: {resp.get('message', 'Неизвестная ошибка')}"
    if resp.get("dry_run"):
        return _format_dry_run(resp)

    return _format_class_b_result(resp, target="окне")


def _format_class_b_result(resp: dict[str, Any], target: str) -> str:
    """Renders one Class B ActionResult into the four statuses the model needs.

    Shared by element and window verbs so both report verification the same way. The
    distinction that matters is the middle one: `verified: None` means the action has
    no readable state, so success is only "the call was accepted" -- a materially
    weaker claim that must not read like confirmation.
    """
    d = resp.get("data", {})
    ok = d.get("ok")
    verified = d.get("verified")
    if ok and verified is True:
        status = "ВЫПОЛНЕНО И ПОДТВЕРЖДЕНО"
    elif ok and verified is None:
        status = "ВЫЗОВ ПРИНЯТ, ЭФФЕКТ НЕ ПРОВЕРЕН"
    elif verified is False:
        status = "НЕ ПОДТВЕРЖДЕНО"
    else:
        status = "ОТКАЗ"

    lines = [f"{status}: {d.get('action')} на {target} {d.get('path')}"]
    if d.get("before") is not None or d.get("after") is not None:
        lines.append(f"  было: {d.get('before')!r}  стало: {d.get('after')!r}")
    if d.get("risk_level"):
        # Reported so an escalation is visible at the point it happens rather than
        # only in the trace afterwards.
        lines.append(f"  риск: {d.get('risk_level')} — {d.get('risk_reason', '')}")
    lines.append(f"  {d.get('message')}")
    if ok and verified is None:
        lines.append(
            "  Проверьте результат наблюдением (новый снимок или снимок экрана), "
            "прежде чем считать действие состоявшимся."
        )
    if not ok:
        lines.append(
            "  Повторять вслепую нельзя. Перечитайте цель: путь мог устареть, окно "
            "могло закрыться, или элемент не поддерживает этот паттерн."
        )
    return "\n".join(lines)


def _format_find_recovery(recovery: dict[str, Any]) -> list[str]:
    """Renders the search/re-find report without claiming it proves the action."""
    lines = ["Поиск с восстановлением:"]
    criteria = recovery.get("criteria") or {}
    shown = ", ".join(
        f"{key}={criteria[key]!r}" for key in ("name", "role", "automation_id",
                                              "element_class", "exact", "enabled_only")
        if key in criteria
    )
    lines.append(f"  критерий: {shown}")
    lines.append(
        f"  попыток: {len(recovery.get('attempts') or [])} "
        f"(лимит повторов {recovery.get('max_retries')})"
    )
    for attempt in recovery.get("attempts") or []:
        stale = "устаревший path" if attempt.get("stale_path") else "path принят"
        lines.append(
            f"    {attempt.get('attempt')}: {stale}, path={attempt.get('path')}, "
            f"ok={attempt.get('ok')}, verified={attempt.get('verified')}"
        )
        if attempt.get("monitor_hint"):
            lines.append(f"      {attempt['monitor_hint']}")

    before = recovery.get("before") or {}
    lines.append(
        f"  до: path={before.get('path')} [{before.get('role')}] "
        f"{before.get('text')!r}, совпадений={recovery.get('matched_total_before', '?')}"
    )
    after = recovery.get("after") or {}
    status = after.get("status")
    if status == "unique":
        match = after.get("match") or {}
        lines.append(
            f"  после: path={match.get('path')} [{match.get('role')}] "
            f"{match.get('text')!r}, совпадений={after.get('matched_total')}"
        )
    elif status == "no_match":
        lines.append(
            f"  после: совпадений нет (было {after.get('matched_total')}); "
            "ориентир исчез или изменился."
        )
    elif status == "ambiguous":
        lines.append(
            f"  после: {after.get('matched_total')} совпадений, "
            f"paths={after.get('paths')}; выбор неоднозначен."
        )
    elif status == "unavailable":
        lines.append(f"  после: повторный поиск недоступен: {after.get('message')}")

    changes = recovery.get("changes") or []
    if changes:
        lines.append("  изменения ориентира:")
        for change in changes:
            lines.append(
                f"    {change.get('field')}: {change.get('before')!r} -> "
                f"{change.get('after')!r}"
            )
    else:
        lines.append("  изменения ориентира: не обнаружены")
    lines.append(f"  {recovery.get('note', '')}")
    return lines

@mcp.tool(structured_output=False)
async def find_and_act(
    action: ELEMENT_ACTIONS,
    name: str | None = None,
    role: str | None = None,
    automation_id: str | None = None,
    element_class: str | None = None,
    exact: bool = False,
    enabled_only: bool = True,
    max_results: int = 10,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
    text: str | None = None,
    value: float | None = None,
    time_budget_ms: int | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    max_retries: int = 2,
    task: str | None = None,
    landmark: str | None = None,
    dry_run: bool = False,
    allow_host_input: bool = False,
) -> str:
    """Finds one semantic match, acts on it, then re-finds it and reports the delta.

    This is the recovery interface for a refreshed UIA tree. The criteria must
    identify exactly one element; if several match, nothing is done and the
    candidate paths are returned. `max_retries` (0..3) only re-runs the search for
    a stale path, because that failure happens before the UIA pattern is called.
    A failed verification is never retried blindly: it may have changed state.

    `task` and `landmark` can replace the search criteria with a remembered
    landmark. Both must be supplied together; the saved window handle is used
    when no target criteria are given, and an explicit criterion still wins.

    After the action the same search runs again and reports which observed fields
    moved, so the next call can use a fresh path. The re-find describes the
    landmark only; it does not prove the action's effect. Confirm the target
    state separately when the action is `invoke`.

    Args:
        action: One of the Class B element verbs accepted by `act_on_element`.
        name: Accessibility name substring, or exact value with `exact=True`.
        role: UIA control type, e.g. `Button`, `Edit`, `ListItem`.
        automation_id: UIA AutomationId, useful for browser chrome.
        element_class: Win32/UIA class name of the element.
        exact: Compare all supplied filters exactly instead of by substring.
        enabled_only: Skip disabled elements (default True).
        max_results: Search-result cap, 1..50. A unique match is still required.
        hwnd: Window to search. Takes priority over title search.
        window_title: Substring of the window title.
        window_class: Win32 window class, narrows a title search.
        text: Value to write for `set_value`.
        value: Number to set for `set_range_value`.
        time_budget_ms: Bounded walk budget, 10..10000 ms.
        max_nodes: Maximum nodes inspected, 1..2000.
        max_depth: Maximum tree depth, 1..40.
        max_retries: Extra searches after a stale path, 0..3 (default 2).
        task: Named task from `remember_task`, used with `landmark`.
        landmark: Name of the remembered criterion set.
        dry_run: Resolve, classify and re-find; change nothing.
        allow_host_input: Permit input into the host's own process tree. Refused by
            default, because typing there becomes a message the agent reads back.
    """
    resp = await runtime._send_daemon_request("find_and_act", {
        "action": action, "name": name, "role": role,
        "automation_id": automation_id, "element_class": element_class,
        "exact": exact, "enabled_only": enabled_only, "max_results": max_results,
        "hwnd": hwnd, "window_title": window_title, "class_name": window_class,
        "text": text, "value": value, "time_budget_ms": time_budget_ms,
        "max_nodes": max_nodes, "max_depth": max_depth,
        "max_retries": max_retries, "dry_run": dry_run,
        "task": task, "landmark": landmark,
        "allow_host_input": allow_host_input,
    })
    if resp.get("status") == "refused":
        return _format_refusal(resp)
    if resp.get("status") != "ok":
        return f"Действие не выполнено: {resp.get('message', 'Неизвестная ошибка')}"

    recovery = resp.get("data", {}).get("recovery")
    lines = [
        _format_dry_run(resp) if resp.get("dry_run")
        else _format_class_b_result(resp, target="найденном узле")
    ]
    if recovery:
        lines.extend(_format_find_recovery(recovery))
    return "\n".join(lines)


# Unstructured on purpose: a console slice can be thousands of characters.

