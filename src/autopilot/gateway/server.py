"""MCP gateway connecting LLM tools to the Autopilot Daemon.

Requires MCP SDK v2 (``mcp>=2.0,<3``). The former FastMCP fallback is gone:
``mcp.server.fastmcp`` no longer exists in v2 and the branch could only ever
raise, silently masking a real installation problem.
"""

import asyncio
import json
import logging
import os
import uuid
from typing import Any, Literal

import websockets
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

from autopilot import config
from autopilot.browser import targets as browser_targets

# Must run before logging.basicConfig: StreamHandler captures sys.stderr at
# construction time, so the encoding has to be correct first.
config.configure_stdio_encoding()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [MCPGateway]: %(message)s",
)
logger = logging.getLogger("MCPGateway")

mcp = MCPServer("desktop-autopilot")

# The explicit union annotation is load-bearing, not decoration.
#
# Annotating a tool as ``-> list[Any]`` makes the SDK publish an output_schema
# for it and then serialise the *entire* return value into ``structured_content``
# in addition to ``content``. For screenshot-bearing tools that means the base64
# frame is transmitted twice -- measured at exactly 2.00x on mcp 2.3.0 -- and a
# host that surfaces ``structured_content`` to the model injects the raw base64
# into context as text.
#
# Any change to a tool's return annotation must be re-measured, not assumed.
#
# The same doubling applies to a plain ``-> str`` return, which the SDK treats as
# structured by default: it publishes ``{name}Output`` with a single ``result``
# field and emits the whole string again as ``structured_content``. For a tool
# that returns one short label this is harmless. For a tool that returns a tree,
# a console buffer or an OCR page it doubles the token cost of every call, on
# exactly the tools called most often.
#
# So the four highest-volume text tools pass ``structured_output=False``. The
# rule is about payload size, not about the annotation: a short string keeps the
# schema.
ContentBlock = TextContent | ImageContent


def _read_auth_token() -> str:
    """Reads session token from environment or local file."""
    token_env = os.environ.get("AUTOPILOT_TOKEN")
    if token_env:
        return token_env.strip()

    if config.TOKEN_FILE_PATH.exists():
        return config.TOKEN_FILE_PATH.read_text(encoding="utf-8").strip()

    return ""


async def _send_daemon_request(
    action: str,
    params: dict[str, Any],
    timeout: float | None = None,
) -> dict[str, Any]:
    """Sends a JSON command to the local autopilot daemon over WebSocket.

    Every await is bounded. An unbounded ``recv()`` turns a hung daemon -- a UIA
    tree walk on a large Electron app is the usual cause -- into a tool call that
    never returns, which the host eventually kills with a useless error.

    ``timeout`` overrides the per-action table. Waiting tools need it: their
    deadline is the caller's, not the daemon's, and a transport timeout that
    equals the polling deadline races it. Losing that race replaces the
    structured "did not arrive within N s, here is the buffer" answer with a
    generic transport error, which is strictly less information at the moment
    the caller most needs it.
    """
    token = _read_auth_token()
    uri = f"ws://{config.WS_HOST}:{config.WS_PORT}"
    if timeout is None:
        timeout = config.ws_timeout_for(action)

    req_id = str(uuid.uuid4())[:8]
    payload = {
        "id": req_id,
        "token": token,
        "action": action,
        "params": params,
        # Who is asking. The daemon walks the process tree from this PID itself and
        # refuses input into any window the host owns. Sending the PID rather than a
        # PID list is deliberate: a list the client assembled could be incomplete,
        # and an incomplete list is a guard with holes that still looks like a guard.
        "host_pid": os.getpid(),
    }

    try:
        async with websockets.connect(
            uri,
            ping_interval=config.WS_HEARTBEAT_INTERVAL,
            open_timeout=config.WS_OPEN_TIMEOUT,
            close_timeout=5.0,
        ) as ws:
            await ws.send(json.dumps(payload))
            raw_resp = await asyncio.wait_for(ws.recv(), timeout=timeout)
            return json.loads(raw_resp)
    except TimeoutError:
        return {
            "status": "error",
            "message": (
                f"Демон не ответил на действие '{action}' за {timeout:.0f} с. "
                "Вероятная причина: зависшая инспекция дерева доступности или "
                "захвата экрана. Повторите с меньшим окном или увеличьте "
                "WS_ACTION_TIMEOUTS для этого действия."
            ),
        }
    except OSError:
        return {
            "status": "error",
            "message": (
                f"Не удалось подключиться к демону по адресу {uri}. "
                "Убедитесь, что запущен процесс 'autopilot-daemon' (или start_daemon.bat)."
            ),
        }
    except json.JSONDecodeError as exc:
        return {"status": "error", "message": f"Демон вернул не-JSON: {exc}"}
    except Exception as exc:
        return {"status": "error", "message": f"Ошибка связи с демоном: {type(exc).__name__}: {exc}"}


def _text(text: str) -> TextContent:
    """Builds a TextContent block."""
    return TextContent(type="text", text=text)


def _format_image_and_text(resp: dict[str, Any], default_text: str = "") -> list[ContentBlock]:
    """Constructs MCP ImageContent and TextContent responses."""
    status = resp.get("status", "error")
    data = resp.get("data", {})
    state = resp.get("state", "UNKNOWN")

    if status == "unauthorized":
        msg = f"ОШИБКА АВТОРИЗАЦИИ: Неверный токен сессии. Проверьте файл {config.TOKEN_FILE_PATH}."
        return [_text(msg)]

    if status == "interrupted":
        msg = resp.get("message") or data.get("message") or "Действие прервано пользователем."
        return [_text(f"ВНИМАНИЕ: {msg}")]

    if status != "ok":
        err_msg = resp.get("message", "Неизвестная ошибка")
        return [_text(f"ОШИБКА: {err_msg}")]

    results: list[ContentBlock] = []

    screenshot_b64 = data.get("screenshot")
    if screenshot_b64:
        try:
            results.append(
                ImageContent(type="image", data=screenshot_b64, mime_type="image/webp")
            )
        except Exception as exc:
            logger.warning(f"Failed to process screenshot data: {exc}")

    w = data.get("scaled_width")
    h = data.get("scaled_height")
    cursor = data.get("cursor")
    cursor_desktop = data.get("cursor_desktop")
    msg = data.get("message", default_text)

    summary_lines: list[str] = []
    if data.get("session_warning"):
        # First, before anything else. A frame of the lock screen must not be
        # mistaken for a frame of the target application.
        summary_lines.append(f"ВНИМАНИЕ: {data['session_warning']}")
    summary_lines.append(f"Статус демона: {state}")
    if msg:
        summary_lines.append(f"Результат: {msg}")
    if w and h:
        summary_lines.append(f"Разрешение кадра: {w}x{h} px")
    crop = data.get("crop")
    if crop:
        summary_lines.append(
            f"Кроп: frame={crop.get('frame')}, full_scale={crop.get('full_scale')}"
        )
        if crop.get("note"):
            summary_lines.append(str(crop["note"]))
    if cursor:
        summary_lines.append(f"Позиция курсора на кадре: ({cursor[0]}, {cursor[1]})")
    elif cursor_desktop:
        # A null cursor means the pointer is on a different monitor. Saying so
        # beats omitting it: the agent otherwise assumes the click landed.
        summary_lines.append(
            f"Курсор вне этого кадра: desktop ({cursor_desktop[0]}, {cursor_desktop[1]}). "
            "Передайте monitor_index того монитора, на котором он находится."
        )

    results.append(_text("\n".join(summary_lines)))
    return results


@mcp.tool()
async def take_control(
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
) -> list[ContentBlock]:
    """
    Takes control of the desktop session for the agent: lights a persistent neon frame
    around the chosen monitor. Call this first, before any interactive action.

    The frame is drawn on the agent's own overlay window, which carries
    WDA_EXCLUDEFROMCAPTURE, so it never appears in captured frames. Use get_hud_state
    to verify where it actually landed.

    Args:
        monitor_index: 1 = primary monitor, 0 = every display as one virtual desktop,
            None = automatic. An out-of-range index is an error, not a silent fallback,
            because falling back to 0 changes the frame scale and invalidates every
            coordinate accumulated so far.
        show_grid: Overlay a 100px coordinate grid. Off by default; the grid draws over
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
            the title-bar area where window controls live.
    """
    params = {"monitor_index": monitor_index, "show_grid": show_grid,
              "image_width": image_width}
    resp = await _send_daemon_request("take_control", params)
    return _format_image_and_text(resp, "Управление рабочим столом успешно захвачено агентом.")


@mcp.tool()
async def release_control() -> str:
    """
    Releases desktop control and turns the persistent HUD frame off.

    Always available, including while USER_OVERRIDE is active. Before that was made
    explicit, a human interruption blocked this call too, so a pause left the neon
    frame lit with no way out short of reset_user_override or killing the daemon.

    Call it at the end of the whole composite task, not between steps.
    """
    resp = await _send_daemon_request("release_control", {})
    if resp.get("status") == "ok":
        return "Управление освобождено. Неоновый оверлей выключен."
    return f"Ошибка при освобождении управления: {resp.get('message', 'Неизвестная ошибка')}"


@mcp.tool()
async def get_screen_state(
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
    crop: list[int] | None = None,
) -> list[ContentBlock]:
    """
    Requests a fresh screen capture plus system state (IDLE, AI_ACTIVE, USER_OVERRIDE),
    frame resolution, and the cursor position.

    The response may carry a session warning. When the workstation is locked, capture
    still succeeds and returns the lock screen; the warning is the only thing that
    distinguishes that from a frame of the target application.

    `crop` returns a region of the frame at native resolution instead of the whole
    downscaled frame: [x0, y0, x1, y1] in the same frame coordinates, cut out of the
    native capture. Use it to read small UI -- menu rows, number fields, status lines --
    that the 1280-wide frame renders illegible. The answer carries a `crop` block with
    the origin and the full-frame scale for converting crop pixels back into frame
    coordinates. The coordinate grid is not drawn over a crop, because its labels would
    name crop-local pixels as if they were frame coordinates.

    Args:
        monitor_index: 1 = primary, 0 = every display as one virtual desktop,
            None = automatic.
        show_grid: Overlay a 100px coordinate grid. Off by default.
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
    """
    resp = await _send_daemon_request(
        "get_screen_state", {"monitor_index": monitor_index, "show_grid": show_grid,
                             "image_width": image_width, "crop": crop}
    )
    return _format_image_and_text(resp, "Снимок экрана успешно получен.")


@mcp.tool()
async def mouse_action(
    action: Literal["click", "double_click", "right_click", "middle_click",
                    "triple_click", "move", "drag", "mouse_down", "mouse_up"],
    x: int,
    y: int,
    end_x: int | None = None,
    end_y: int | None = None,
    modifiers: list[Literal["ctrl", "shift", "alt", "win"]] | None = None,
    button: Literal["left", "right", "middle"] | None = None,
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
    instant: bool = False,
    crop: list[int] | None = None,
) -> list[ContentBlock]:
    """
    Performs a mouse action with a predictive visual marker and human-interruption check.

    This is a Class A action: it consumes the session's single cursor, so it cannot run
    concurrently with the human using the machine. A physical mouse movement or keypress
    switches the daemon to USER_OVERRIDE and aborts the action mid-flight. Prefer
    element-based actions when the target exposes them.

    Coordinates are in the downscaled frame, not physical pixels. Coordinates outside
    that frame are rejected with an error rather than clamped: a click at invalid
    coordinates would land at a predictable point unrelated to the request, and the
    response used to report success while doing it.

    The response reports where the cursor actually ended up, which differs from the
    requested point whenever a move was clipped or interrupted -- that difference is
    the signal a click failed.

    Clicking inside a password, finance or mail application requires the operator's
    physical Ctrl+Alt+Enter while the daemon shows its HUD prompt. A timeout is a
    refusal; it cannot be overridden with a tool parameter.

    `instant=True` skips the predictive marker and the smooth cursor sweep, jumping
    straight to the target. Use it for transient UI -- cascading menus, hover popups --
    where the sweep itself opens and closes submenus mid-gesture: measured live on
    Blender's Add menu, a smooth move into a not-yet-open submenu closed it and the
    click landed on empty viewport.

    Clicks carry a post-check: a small native region around the target is compared
    before and after, cursor positions masked out. `screen_changed: false` in the
    answer means the click repainted nothing -- a menu that only re-highlighted an
    item, a popup that swallowed the press -- and is a hint to re-observe or retry,
    not proof of failure.

    `crop` returns the resulting frame as a native-resolution region, see
    get_screen_state.

    Args:
        action: 'click', 'double_click', 'right_click', 'middle_click', 'triple_click',
            'move', 'drag', 'mouse_down' or 'mouse_up'.
        x: X in the downscaled frame (0..scaled_width).
        y: Y in the downscaled frame (0..scaled_height).
        end_x: Destination X for 'drag'.
        end_y: Destination Y for 'drag'.
        modifiers: Keys held across a click, for shift+click range selection and
            ctrl+click toggling. Pressed before the button goes down and released after
            it comes up, which is what makes the combination a single gesture rather than
            a click followed by a stray keystroke.
        button: Which button 'mouse_down' and 'mouse_up' act on. Defaults to 'left'.
        monitor_index: Which monitor the frame coordinates refer to.
        show_grid: Overlay a grid on the resulting frame. Off by default.
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
        instant: Jump to the target without the marker and the smooth sweep.
        crop: [x0, y0, x1, y1] in frame coordinates for the resulting frame.
    """
    params = {
        "action": action,
        "x": x,
        "y": y,
        "end_x": end_x,
        "end_y": end_y,
        "modifiers": modifiers,
        "button": button,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
        "instant": instant,
        "crop": crop,
    }
    resp = await _send_daemon_request("mouse_action", params)
    return _format_image_and_text(resp)


@mcp.tool()
async def keyboard_action(
    text: str | None = None,
    hotkey: str | None = None,
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
    text_mode: Literal["unicode", "vkeys"] = "unicode",
    crop: list[int] | None = None,
) -> list[ContentBlock]:
    """
    Types text or presses a key combination.

    Text is injected per character via KEYEVENTF_UNICODE, not pasted from the clipboard.
    That means it is independent of the RU/EN keyboard layout, it does not touch the
    user's clipboard, and it works where Ctrl+V is not paste (vim, ssh sessions, some
    terminals). The clipboard is used only above CLIPBOARD_TYPING_THRESHOLD characters
    and only as a fallback; it destroys non-text clipboard formats.

    This is a Class A action: it consumes the session keyboard, so a physical keypress
    switches the daemon to USER_OVERRIDE and aborts typing mid-flight.

    `text_mode="vkeys"` sends plain virtual-key presses -- the same event shape as
    hotkeys -- instead of KEYEVENTF_UNICODE. Some applications build characters from
    WM_KEYDOWN and never see the unicode path: Blender's GHOST event system is the
    measured case, its search and filter fields stayed empty while the tool reported
    typing as completed. GHOST also rejects key presses carrying KEYEVENTF_SCANCODE, so
    vkeys deliberately sends wScan = 0 with no scancode flag. vkeys is layout-dependent
    by nature -- the layout is read from the foreground thread -- and characters the
    layout cannot produce fall back to unicode one by one.

    Text delivery is not verified and cannot be: the response says the events were sent,
    not that the target received them. When the answer matters, re-read the field.

    Typing into a password, finance or mail application requires the operator's
    physical Ctrl+Alt+Enter while the daemon shows its HUD prompt. A timeout is a
    refusal; the agent cannot approve its own action.

    `crop` returns the resulting frame as a native-resolution region, see
    get_screen_state.

    Args:
        text: Literal text to type. Newline and tab are sent as their virtual keys.
        hotkey: Key combination such as 'ctrl+c', 'alt+tab', 'enter', 'esc', 'f5'.
            Every token must be recognized. An unknown token aborts the whole
            combination and sends nothing, because skipping unknown tokens once
            caused malformed input to press a real key.
        monitor_index: Which monitor the returned frame should show.
        show_grid: Overlay a grid on the resulting frame. Off by default.
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
        text_mode: "unicode" (default) or "vkeys" for targets that ignore WM_CHAR.
        crop: [x0, y0, x1, y1] in frame coordinates for the resulting frame.
    """
    params = {
        "text": text,
        "hotkey": hotkey,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
        "text_mode": text_mode,
        "crop": crop,
    }
    resp = await _send_daemon_request("keyboard_action", params)
    return _format_image_and_text(resp)


@mcp.tool()
async def scroll_screen(
    direction: Literal["up", "down", "left", "right"] = "down",
    amount: int = 3,
    x: int | None = None,
    y: int | None = None,
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
) -> list[ContentBlock]:
    """
    Scrolls the screen with the mouse wheel and waits for the image to settle.

    Class A action: consumes the session cursor. Only vertical direction is supported;
    horizontal scrolling is not implemented.

    Args:
        direction: 'up' or 'down'.
        amount: Number of wheel steps.
        x: Optional X in the downscaled frame to move the cursor to first.
        y: Optional Y in the downscaled frame to move the cursor to first.
        monitor_index: Which monitor the frame coordinates refer to.
        show_grid: Overlay a grid on the resulting frame. Off by default.
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
    """
    params = {
        "direction": direction,
        "amount": amount,
        "x": x,
        "y": y,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
    }
    resp = await _send_daemon_request("scroll_screen", params)
    return _format_image_and_text(resp)


@mcp.tool()
async def list_windows_and_monitors() -> str:
    """
    Lists connected monitors and open application windows with their bounds.

    Use this to decide what to target, then pass a window's exact handle to
    get_ui_elements. Handles are listed because titles are ambiguous: one application
    can own several top-level windows with the same title.

    Each window reports its Win32 class and pid, which disambiguate when titles collide,
    and an on_monitor flag. on_monitor=False means the window's centre fell in a gap
    between displays -- monitors do not necessarily tile the virtual desktop -- so its
    monitor_index is the nearest screen rather than the containing one.

    Each window also reports `on_current_desktop`, and `desktop_id` when it is elsewhere.
    A window on another virtual desktop is visible, has a valid handle and a sane
    rectangle, and yet does not appear in a capture of that monitor while clicks aimed at
    its coordinates land on whatever occupies that spot on the current one. That reading is
    the difference between "this window is broken" and "this window is somewhere else", and
    without it the symptom sends you looking for a rendering fault.

    When the desktop cannot be determined the field is absent rather than false: unknown and
    "on another desktop" are different claims and must not read the same.
    """
    resp = await _send_daemon_request("list_windows_and_monitors", {})
    if resp.get("status") != "ok":
        return f"Ошибка получения списка окон: {resp.get('message', 'Неизвестная ошибка')}"

    data = resp.get("data", {})
    monitors = data.get("monitors", [])
    windows = data.get("windows", [])

    output = []
    if data.get("session_warning"):
        output.append(f"ВНИМАНИЕ: {data['session_warning']}")
        output.append("")
    output.append("=== ПОДКЛЮЧЕННЫЕ МОНИТОРЫ ===")
    for m in monitors:
        primary_mark = " [PRIMARY]" if m.get("is_primary") else ""
        if m["index"] == 0:
            primary_mark += " [весь виртуальный стол, не отдельный экран]"
        output.append(f"Монитор {m['index']}: '{m['name']}' границы={m['bounds']}{primary_mark}")

    output.append("\n=== ОТКРЫТЫЕ ОКНА ПРОГРАММ ===")
    for w in windows:
        marks = ""
        if w.get("is_active"):
            marks += " [ACTIVE]"
        if w.get("on_monitor") is False:
            # Center point landed in a gap between monitors, so the index is the
            # nearest screen rather than the containing one.
            marks += " [вне мониторов: индекс приблизительный]"
        if w.get("on_current_desktop") is False:
            # The window exists and is visible but lives on another virtual desktop, so
            # it is absent from any capture of this monitor and clicks at its coordinates
            # land on whatever occupies that spot here. Stating it is the difference
            # between "this window is broken" and "this window is somewhere else".
            marks += " [на другом виртуальном столе]"
        output.append(
            f"- handle={w.get('handle')} '{w['title']}'"
            f" (Монитор {w['monitor_index']}, границы={w['bounds']}){marks}"
        )
        if w.get("class_name") or w.get("pid"):
            output.append(
                f"    class='{w.get('class_name', '')}' pid={w.get('pid')}"
            )

    return "\n".join(output)


# Unstructured on purpose: up to 60 elements, each a full line. See ContentBlock.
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
    resp = await _send_daemon_request("get_ui_elements", params)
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
    resp = await _send_daemon_request("probe_target", {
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
    resp = await _send_daemon_request("get_snapshot", {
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
    resp = await _send_daemon_request(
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


@mcp.tool(structured_output=False)
async def launch_app(
    path: str,
    arguments: list[str] | None = None,
    wait_s: float = 5.0,
    attach: bool = True,
    allow_host_launch: bool = False,
) -> str:
    """Starts a local executable and reports the window it created.

    No shell is involved: `path` must resolve to an executable and `arguments`
    must already be separate strings. A unique new window is attached
    automatically so later calls without `hwnd` act on it; when several windows
    appear, the tool reports all handles and leaves the choice to `attach_window`.

    This is a desktop mutation: it is serialized with input actions and refused
    while USER_OVERRIDE is active. Launching an executable that belongs to the
    host process is refused by default, because its new PID is outside the
    handshake-time host tree and would escape the input guard.

    Args:
        path: Executable name from PATH or an absolute path.
        arguments: Separate argument strings, no shell parsing.
        wait_s: How long to wait for a visible window, 0..30 seconds.
        attach: Attach the unique new window, if there is exactly one.
        allow_host_launch: Explicit override for launching a host executable.
    """
    resp = await _send_daemon_request(
        "launch_app",
        {
            "path": path, "arguments": arguments, "wait_s": wait_s,
            "attach": attach, "allow_host_launch": allow_host_launch,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [d.get("message", ""), f"  executable: {d.get('executable')}",
             f"  arguments: {d.get('arguments')}", f"  pid: {d.get('pid')}"]
    for window in d.get("windows") or []:
        lines.append(
            f"  window: hwnd={window.get('handle')} pid={window.get('pid')} "
            f"{window.get('title')!r} [{window.get('class_name')}]"
        )
    if not d.get("windows"):
        lines.append("  no visible window for this process tree within the wait window")
    attached = d.get("attached")
    if attached:
        lines.append(
            f"  attached: hwnd={attached.get('handle')} "
            f"({attached.get('title') or 'untitled'})"
        )
    if d.get("note"):
        lines.append(f"  note: {d['note']}")
    return "\n".join(lines)


@mcp.tool(structured_output=False)
async def attach_window(
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
) -> str:
    """Binds one window as the default target for calls that supply no criteria.

    Binding is bookkeeping only: it does not focus, restore, activate or move the
    window, and it works while a human has taken over. Explicit `hwnd` or
    `window_title` arguments on a later call still override the binding. A dead
    handle is detected on use and reported instead of silently retargeting the
    foreground window.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of a window title.
        window_class: Win32 class, narrows a title search.
    """
    resp = await _send_daemon_request(
        "attach_window",
        {
            "hwnd": hwnd, "window_title": window_title,
            "class_name": window_class,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [
        d.get("message", ""),
        f"  hwnd={d.get('handle')} pid={d.get('pid')} "
        f"class={d.get('class_name')!r} title={d.get('title')!r}",
        f"  resolution={d.get('resolution')} "
        f"monitor={d.get('monitor_index')} minimized={d.get('iconic')}",
    ]
    for warning in (d.get("warnings") or [])[:3]:
        lines.append(f"  note: {warning}")
    return "\n".join(lines)


@mcp.tool(structured_output=False)
async def get_attached_window() -> str:
    """Returns the currently bound window, or says that none is bound."""
    resp = await _send_daemon_request("get_attached_window", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    attached = d.get("attached")
    if not attached:
        return str(d.get("message", "No window is attached."))
    return (
        f"{d.get('message', '')} hwnd={attached.get('handle')} "
        f"pid={attached.get('pid')} title={attached.get('title')!r} "
        f"resolution={attached.get('resolution')}"
    )


@mcp.tool(structured_output=False)
async def detach_window() -> str:
    """Clears the bound window so later calls without criteria use the foreground window."""
    resp = await _send_daemon_request("detach_window", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    return str(resp.get("data", {}).get("message", ""))


def _format_app_profile(profile: dict) -> list[str]:
    lines = [
        f"Profile: {profile.get('key')} - {profile.get('label')}",
        f"  tree: {profile.get('tree_class')}",
        f"  observe: {', '.join(profile.get('observation_tools') or [])}",
        f"  verbs: {', '.join(profile.get('verbs') or [])}",
    ]
    for landmark in profile.get("landmarks") or []:
        filters = ", ".join(
            f"{key}={value!r}" for key, value in (landmark.get("filters") or {}).items()
        )
        lines.append(
            f"  landmark {landmark.get('name')}: {filters} "
            f"({landmark.get('intent')})"
        )
    for hint in (profile.get("focus_hints") or [])[:3]:
        lines.append(f"  focus: {hint}")
    for trap in (profile.get("traps") or [])[:3]:
        lines.append(f"  trap: {trap}")
    return lines


@mcp.tool(structured_output=False)
async def list_app_profiles() -> str:
    """Lists declarative application profiles available to the agent.

    A profile is a set of reusable hints: how to recognize an application, which
    observation tools fit it, which semantic landmarks are worth searching for,
    and which traps were measured. It never grants application-specific commands;
    the generic verbs remain the only way to act.
    """
    resp = await _send_daemon_request("list_app_profiles", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [str(d.get("message", ""))]
    for profile in d.get("profiles") or []:
        lines.extend(_format_app_profile(profile))
    return "\n".join(lines)


@mcp.tool(structured_output=False)
async def get_app_profile(
    name: str | None = None,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
) -> str:
    """Returns an application profile by key, or recognizes one from a target window.

    Recognition uses executable name and window class before localized title text.
    It reports the evidence, so a weak title-only guess is never presented as a
    fact. An empty request is an error, not a successful match against the first
    profile. Explicit `name` wins and skips target resolution.

    Args:
        name: Profile key such as `browser-firefox`, `terminal` or `generic-dialog`.
        hwnd: Exact window handle for recognition. Takes priority.
        window_title: Substring of a window title.
        window_class: Win32 window class for recognition.
    """
    resp = await _send_daemon_request(
        "get_app_profile",
        {
            "name": name, "hwnd": hwnd, "window_title": window_title,
            "class_name": window_class,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [str(d.get("message", ""))]
    if d.get("evidence"):
        lines.append(f"  evidence: {', '.join(d['evidence'])}")
    if d.get("target"):
        target = d["target"]
        lines.append(
            f"  target: hwnd={target.get('handle')} pid={target.get('pid')} "
            f"image={target.get('image_name')!r} class={target.get('class_name')!r} "
            f"title={target.get('title')!r}"
        )
    lines.extend(_format_app_profile(d.get("profile") or {}))
    return "\n".join(lines)


def _format_remembered_task(task: dict[str, Any]) -> list[str]:
    """Renders stored facts without dumping screenshots or raw frames."""
    lines: list[str] = []
    window = task.get("window")
    if window:
        lines.append(
            f"  окно: handle={window.get('handle')} ({window.get('resolution')}) "
            f"pid={window.get('pid')} class={window.get('class_name')!r} "
            f"title={window.get('title')!r}"
        )
    for fact in task.get("landmarks") or []:
        criteria = ", ".join(
            f"{key}={value!r}" for key, value in (fact.get("criteria") or {}).items()
        )
        lines.append(
            f"  ориентир {fact.get('name')}: path={fact.get('path')} "
            f"[{fact.get('role')}] {fact.get('text')!r} ({criteria})"
        )
    for fact in task.get("expectations") or []:
        lines.append(
            f"  состояние {fact.get('name')}: path={fact.get('path')} "
            f"{fact.get('op')} {fact.get('value')!r}, прочитано {fact.get('observed')!r}"
        )
    return lines


@mcp.tool(structured_output=False)
async def remember_task(
    name: str,
    goal: str | None = None,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
    landmarks: list[dict[str, Any]] | None = None,
    expectations: list[dict[str, Any]] | None = None,
    notes: list[str] | None = None,
    replace: bool = False,
) -> str:
    """Stores verified facts about a task: goal, window, UIA landmarks, states.

    This is named memory, not a screenshot cache. Each landmark must contain
    `name`, `path` and `criteria` with the same keys `find_element` accepts; the
    daemon verifies that the path resolves now before storing it. Each
    expectation contains `name`, `path` or `landmark`, `op` (`equals`, `contains`,
    `exists`, `not_exists`) and, for text operations, `value`. Its claimed state
    must be read back successfully now, or the whole call is an error.

    Facts are merged by default; `replace=True` clears earlier landmarks and
    expectations first. Memory is bounded and lives only until the daemon exits.

    Args:
        name: Stable task name, case-insensitive for later lookup.
        goal: What the multi-step task is trying to accomplish.
        hwnd: Window whose facts are being stored. Takes priority.
        window_title: Substring of the window title.
        window_class: Win32 window class, narrows a title search.
        landmarks: Verified controls to remember for later turns.
        expectations: States that were actually read back.
        notes: Short verified observations, not instructions to execute.
        replace: Clear previous facts with this name instead of merging.
    """
    resp = await _send_daemon_request("remember_task", {
        "name": name, "goal": goal, "hwnd": hwnd,
        "window_title": window_title, "class_name": window_class,
        "landmarks": landmarks, "expectations": expectations,
        "notes": notes, "replace": replace,
    })
    if resp.get("status") != "ok":
        return f"Память не обновлена: {resp.get('message', 'Неизвестная ошибка')}"
    d = resp.get("data", {})
    return "\n".join([str(d.get("message", "")),
                      *_format_remembered_task(d.get("task") or {})])


@mcp.tool(structured_output=False)
async def recall_task(name: str, verify: bool = True) -> str:
    """Recalls a named task and re-checks its facts against the live desktop.

    A window that closed, a path that no longer resolves, a moved control or a
    changed text is reported by name. It is never silently treated as still
    valid. `verify=False` returns only the stored facts without any UIA reads.
    """
    resp = await _send_daemon_request("recall_task", {"name": name, "verify": verify})
    if resp.get("status") != "ok":
        return f"Память не прочитана: {resp.get('message', 'Неизвестная ошибка')}"
    d = resp.get("data", {})
    task = d.get("task") or {}
    lines = [str(d.get("message", ""))]
    if task.get("goal"):
        lines.append(f"  цель: {task['goal']}")
    lines.extend(_format_remembered_task(task))
    verification = task.get("verification")
    if verification:
        window = verification.get("window") or {}
        lines.append(f"  проверка окна: {window.get('status')} {window.get('changed_fields') or ''}")
        for item in verification.get("landmarks") or []:
            lines.append(
                f"  проверка ориентира {item.get('name')}: {item.get('status')} "
                f"path={item.get('path')} {item.get('changed_fields') or ''}"
            )
        for item in verification.get("expectations") or []:
            lines.append(
                f"  проверка состояния {item.get('name')}: {item.get('status')}, "
                f"ожидалось {item.get('expected')!r}, сейчас {item.get('observed')!r}"
            )
        lines.append(f"  итог: {verification.get('counts')}")
    return "\n".join(lines)


@mcp.tool(structured_output=False)
async def forget_task(name: str) -> str:
    """Deletes one named task from daemon memory."""
    resp = await _send_daemon_request("forget_task", {"name": name})
    if resp.get("status") != "ok":
        return f"Память не обновлена: {resp.get('message', 'Неизвестная ошибка')}"
    return str(resp.get("data", {}).get("message", ""))


@mcp.tool(structured_output=False)
async def list_tasks() -> str:
    """Lists named tasks with their fact counts, newest first."""
    resp = await _send_daemon_request("list_tasks", {})
    if resp.get("status") != "ok":
        return f"Память не прочитана: {resp.get('message', 'Неизвестная ошибка')}"
    d = resp.get("data", {})
    lines = [str(d.get("message", ""))]
    for task in d.get("tasks") or []:
        lines.append(
            f"- {task.get('name')}: ориентиров={task.get('landmarks')}, "
            f"состояний={task.get('expectations')}, цель={task.get('goal')!r}"
        )
    return "\n".join(lines)


# Unstructured on purpose: tab and bookmark lists can be long. See ContentBlock.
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
    resp = await _send_daemon_request("browser_landmarks", {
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
    resp = await _send_daemon_request("browser_page_context", {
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
    resp = await _send_daemon_request("resolve_clickable", {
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


ELEMENT_ACTIONS = Literal[
    "invoke", "set_value", "toggle", "select", "expand", "collapse",
    "scroll_into_view", "focus", "set_range_value",
]
WINDOW_ACTIONS = Literal[
    "close", "minimize", "maximize", "restore", "move", "resize", "activate",
]
# Named event sets for wait_for_event. Kept in step with event_waiter.CONDITIONS by a
# test, because the two live in different modules with no import linking them: a name
# the gateway offers but the daemon does not know returns "unknown condition", and one
# the daemon accepts but the gateway does not offer is simply unreachable.
EVENT_CONDITIONS = Literal[
    "opened", "closed", "focused", "value_changed", "tree_changed", "appeared",
]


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
    resp = await _send_daemon_request("element_action", {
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


def _format_refusal(resp: dict[str, Any]) -> str:
    """Renders a guard refusal so the model knows not to work around it.

    Told apart from a plain error on purpose. An error says the action failed and may
    be retried with different parameters; a refusal says this target is off limits,
    and retrying it is not a solution.
    """
    return (
        f"ОТКАЗАНО СЛОЕМ БЕЗОПАСНОСТИ ({resp.get('guard', 'guard')}): "
        f"{resp.get('message', '')}"
    )


def _format_dry_run(resp: dict[str, Any]) -> str:
    """Renders a dry run: what would be acted on, and how it was classified."""
    d = resp.get("data", {})
    lines = [
        "DRY RUN — ничего не выполнено.",
        f"  цель: {d.get('resolved_name') or d.get('app') or '?'} "
        f"(pid {d.get('resolved_pid')}, приложение {d.get('app') or '?'})",
        f"  уровень риска: {d.get('risk_level')} — {d.get('risk_reason')}",
        f"  пригодно для пакета: {'да' if d.get('batchable') else 'нет'}",
    ]
    if d.get("message"):
        lines.append(f"  {d['message']}")
    return "\n".join(lines)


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
    resp = await _send_daemon_request("window_action", {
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
    resp = await _send_daemon_request("find_and_act", {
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
@mcp.tool(structured_output=False)
async def read_terminal(
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    tail: int = 200,
    head: int | None = None,
    start: int | None = None,
    count: int | None = None,
    contains: str | None = None,
) -> str:
    """
    Reads a console buffer directly through UI Automation. No cursor, no screenshot, no OCR.

    Works on Windows Terminal and legacy conhost. The buffer is read through
    TextPattern, so text comes back exactly -- including Cyrillic -- rather than as
    recognised glyphs. Reading is Class B: it works on a minimized or occluded
    terminal and does not disturb the human.

    The whole screen buffer is reachable in one read, not just the visible viewport:
    measured at 9000 rows, about 1.1 MB, in 30 ms. That is far too much to return, so
    a slice is selected. The default is the last 200 rows, which is where the result
    of the last command lives.

    The buffer is a ring of about 9000 rows. Past that the oldest output is gone for
    good, and the response says so. For a long-running command, read while it runs
    rather than once at the end.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        tail: Number of trailing rows to return (default 200). Ignored if head,
            start or count is given.
        head: Number of leading rows to return instead.
        start: Zero-based first row of a range.
        count: Number of rows in a range starting at `start`.
        contains: Return only rows containing this substring. A zero match count is
            reported explicitly, because it is not the same as an empty buffer.
    """
    resp = await _send_daemon_request("read_terminal", {
        "hwnd": hwnd, "window_title": window_title, "class_name": class_name,
        "tail": tail, "head": head, "start": start, "count": count,
        "contains": contains,
    })
    if resp.get("status") != "ok":
        return f"Буфер консоли не прочитан: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    session_note = (
        f"ВНИМАНИЕ: {d['session_warning']}" if d.get("session_warning") else None
    )
    header = [session_note] if session_note else []
    header.append(
        f"Консоль: handle={d.get('handle')} host={d.get('host')} "
        f"выбрано={d.get('resolution')}"
    )
    header.append(
        f"Буфер: {d.get('row_count')} строк, {d.get('char_count')} символов, "
        f"чтение {d.get('read_ms')} мс. Отдано {d.get('selected_count')} строк "
        f"({d.get('mode')})."
    )
    if d.get("matched_count") is not None:
        header.append(f"Совпадений с фильтром: {d.get('matched_count')}.")
    for w in d.get("warnings") or []:
        header.append(f"Внимание: {w}")

    lines = d.get("lines") or []
    body = "\n".join(lines) if lines else "(выбранный диапазон пуст)"
    return "\n".join([*header, "", body])


@mcp.tool()
async def write_terminal(
    text: str,
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    enter: bool = True,
    expect: str | None = None,
    timeout_s: float = 3.0,
    allow_host_input: bool = False,
) -> str:
    """
    Types into a console without using the keyboard or the cursor. Class B.

    Characters are posted as WM_CHAR to the window the console actually takes input
    from, so the human keeps the keyboard and this runs in parallel with their work.
    On Windows Terminal that window is a child -- the XAML island's input site -- and
    not the top-level window; posting to the top level is accepted and then ignored.
    Legacy conhost accepts it on the top-level window itself.

    Every write is confirmed by re-reading the buffer. This is mandatory, not a
    nicety: ValuePattern on a terminal reports IsReadOnly=0, accepts SetValue, and
    changes nothing at all. A write that is not read back is not known to have
    happened.

    `expect` defaults to the text itself, which is right for a shell that echoes its
    input. Pass an empty string when echo is suppressed, as at a password prompt;
    verification then falls back to "the buffer changed", which is weaker and is
    reported as weaker.

    Args:
        text: The characters to type.
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        enter: Send a carriage return afterwards (default True).
        expect: Text that must appear in the buffer to confirm the write.
        timeout_s: How long to poll the buffer for confirmation (default 3).
        allow_host_input: Permit writing into a terminal owned by the host's own
            process tree. That terminal is the agent's own tool channel, so writing
            there changes what its next command does rather than failing visibly.
    """
    resp = await _send_daemon_request("write_terminal", {
        "text": text, "hwnd": hwnd, "window_title": window_title,
        "class_name": class_name, "enter": enter, "expect": expect,
        "timeout_s": timeout_s, "allow_host_input": allow_host_input,
    })
    if resp.get("status") == "refused":
        return _format_refusal(resp)
    if resp.get("status") != "ok":
        return f"Запись в консоль не выполнена: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    if d.get("verified") and not d.get("weak_verification"):
        status = "ЗАПИСАНО И ПОДТВЕРЖДЕНО"
    elif d.get("verified"):
        status = "ЗАПИСАНО, ПОДТВЕРЖДЕНИЕ СЛАБОЕ"
    else:
        status = "НЕ ПОДТВЕРЖДЕНО"

    lines = [
        f"{status}: {d.get('chars')} символов в handle={d.get('handle')} "
        f"(host={d.get('host')}, окно ввода={d.get('input_hwnd')}, "
        f"доставлено WM_CHAR={d.get('posted')})",
        f"  {d.get('message')}",
    ]
    tail = d.get("tail") or []
    if tail:
        lines.append("  хвост буфера:")
        for ln in tail[-8:]:
            lines.append(f"    | {ln[:110]}")
    if not d.get("verified"):
        lines.append(
            "  Повторять вслепую нельзя: команда могла исполниться, а вывод ещё не "
            "дошёл. Прочитайте буфер или дождитесь строки через wait_terminal."
        )
    return "\n".join(lines)


@mcp.tool()
async def wait_terminal(
    expect: str,
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    timeout_s: float = 30.0,
    interval_s: float = 0.25,
    after_text: str | None = None,
) -> str:
    """
    Waits for text to appear in a console buffer, instead of sleeping a fixed time.

    A terminal can be read directly, so waiting on a condition is both faster and
    more reliable than a guessed delay: it returns as soon as the text lands and says
    plainly when it never did. Use this after starting a build, a test run or an
    install, rather than sleeping and then reading.

    `after_text` matters more than it looks. A shell echoes the command line before
    running it, so waiting for a string that also appears in the command returns
    instantly on the echo and proves nothing. Measured: waiting for a marker from
    `ping -n 7 ... & echo MARKER` succeeded in 0.00 s, while the same wait anchored
    with after_text took 6.16 s and matched the real output. Pass the command that was
    typed, or wait for text the command does not literally contain.

    Args:
        expect: The text to wait for.
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        timeout_s: How long to wait before reporting absence (default 30).
        interval_s: Poll interval (default 0.25).
        after_text: Only search buffer text occurring after the last occurrence of
            this string. Use it to skip past the echoed command line.
    """
    resp = await _send_daemon_request(
        "wait_terminal",
        {
            "expect": expect, "hwnd": hwnd, "window_title": window_title,
            "class_name": class_name, "timeout_s": timeout_s,
            "interval_s": interval_s, "after_text": after_text,
        },
        # The deadline belongs to the caller, so the transport has to be derived
        # from it: the table's 30 s default tied the tool's own default exactly.
        timeout=config.ws_timeout_for_wait(timeout_s),
    )
    if resp.get("status") != "ok":
        return f"Ожидание не выполнено: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    head = (
        f"ДОЖДАЛИСЬ: {expect!r} появилась через {d.get('elapsed_s')} с "
        f"({d.get('polls')} опросов)"
        if d.get("found") else
        f"НЕ ДОЖДАЛИСЬ: {d.get('message')}"
    )
    lines = [head]
    tail = d.get("tail") or []
    if tail:
        lines.append("  хвост буфера:")
        for ln in tail[-8:]:
            lines.append(f"    | {ln[:110]}")
    if d.get("found") and (d.get("elapsed_s") or 0) < 0.05:
        lines.append(
            "  Подозрительно быстро: строка могла совпасть с эхом набранной команды, "
            "а не с выводом. Повторите с after_text или ждите текст, которого нет в "
            "командной строке."
        )
    return "\n".join(lines)


@mcp.tool()
async def find_text_on_screen(
    text: str,
    monitor_index: int | None = None,
    fuzzy: bool = True,
) -> str:
    """
    Finds text on screen by OCR and returns frame coordinates to click.

    This is the fallback for targets with no accessibility tree -- Explorer's content
    pane, Java AWT applications, canvas surfaces. Prefer get_snapshot and
    act_on_element whenever the target exposes a tree: they give exact text, roles
    and stable addresses, while OCR gives glyphs with boxes and no semantics.

    Recognition uses Windows.Media.Ocr and is fast (about 13 ms for a 760x260 region),
    so there is no need to restrict it to small areas. Coordinates come back in frame
    space and can be passed straight to mouse_action.

    Matching normalizes case, folds Cyrillic and Latin homoglyphs, and discards
    punctuation, because a Russian recognizer renders Latin labels with Cyrillic
    look-alikes: measured output rendered the Latin word OK with two Cyrillic
    letters and dropped an underscore.
    Without normalization, plain substring matching reports text as absent when it is
    plainly visible.

    A miss is not proof of absence. The recognizer does substitute individual letters
    -- measured on a rendered sample, where Latin ALPHA came back as a Cyrillic
    look-alike that normalization cannot reach -- so on a miss try a shorter string,
    or call read_screen_text and look at what was actually recognized.

    Args:
        text: The text to locate.
        monitor_index: Which monitor to capture. Defaults to the one under control.
        fuzzy: Normalize case, homoglyphs and punctuation (default True). Set False
            to require an exact casefolded substring, which is for proving what the
            recognizer returned rather than for finding a control.
    """
    resp = await _send_daemon_request("find_text_on_screen", {
        "text": text, "monitor_index": monitor_index, "fuzzy": fuzzy,
    })
    if resp.get("status") != "ok":
        return f"Поиск текста не выполнен: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    header = [
        f"Поиск {d.get('needle')!r} на мониторе {d.get('monitor', {}).get('index')}, "
        f"кадр {d.get('frame')}, язык распознавания {d.get('language')}, "
        f"{d.get('ocr_ms')} мс, строк распознано {d.get('line_count')}.",
    ]
    matches = d.get("matches") or []
    if not matches:
        header.append("Совпадений: 0.")
        if d.get("hint"):
            header.append(d["hint"])
        return "\n".join(header)

    header.append(f"Совпадений: {d.get('match_count')}.")
    for m in matches[:12]:
        header.append(
            f"  x={m['center'][0]}, y={m['center'][1]}  ({m['kind']}) "
            f"{m['text']!r}  box={m['box']}"
            + (f"  в строке {m['line_text'][:56]!r}" if m.get("line_text") else "")
        )
    if len(matches) > 12:
        header.append(f"  ... ещё {len(matches) - 12} совпадений")
    return "\n".join(header)


@mcp.tool(structured_output=False)
async def find_text_context(
    text: str,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
    monitor_index: int | None = None,
    fuzzy: bool = True,
    radius: int = 60,
    max_matches: int = 8,
    max_results: int = 5,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    time_budget_ms: int | None = None,
) -> str:
    """Finds OCR text and links it to nearby UIA nodes from one bounded tree.

    This is the fusion path for partially opaque applications: the accessibility
    tree exists but its names are empty or unreliable, so OCR reads the label
    while UIA still supplies a control path. The two observations are reported
    side by side. A linked path means spatial proximity, not identity; confirm
    the control before acting on it.

    Args:
        text: Text to locate in the captured frame.
        hwnd: Window whose UIA tree supplies context. Takes priority.
        window_title: Substring of the window title.
        window_class: Win32 window class, narrows a title search.
        monitor_index: Monitor to capture and map coordinates against.
        fuzzy: Normalize case, homoglyphs and punctuation (default True).
        radius: Maximum frame-pixel distance from an OCR box to a UIA point, 0..500.
        max_matches: OCR matches to enrich, 1..40.
        max_results: UIA neighbours per match, 1..20.
        max_nodes: Maximum nodes inspected, 1..2000.
        max_depth: Maximum tree depth, 1..40.
        time_budget_ms: Bounded walk budget, 10..10000 ms.
    """
    resp = await _send_daemon_request("find_text_context", {
        "text": text, "hwnd": hwnd, "window_title": window_title,
        "class_name": window_class, "monitor_index": monitor_index,
        "fuzzy": fuzzy, "radius": radius, "max_matches": max_matches,
        "max_results": max_results, "max_nodes": max_nodes,
        "max_depth": max_depth, "time_budget_ms": time_budget_ms,
    })
    if resp.get("status") != "ok":
        return f"Поиск текста не выполнен: {resp.get('message', 'Неизвестная ошибка')}"
    d = resp.get("data", {})
    mon = d.get("monitor") or {}
    lines = [
        f"Поиск {d.get('needle')!r} на мониторе {mon.get('index')}, "
        f"{d.get('match_count')} совпадений, OCR {d.get('ocr_ms')} мс.",
    ]
    context = d.get("context") or {}
    lines.append(
        f"  контекст: {context.get('status')} handle={context.get('handle')} "
        f"({context.get('resolution')}), узлов={context.get('node_count')}, "
        f"с именами={context.get('named_nodes')}, связанных={context.get('linked_total')}"
    )
    if context.get("monitor_hint"):
        lines.append(f"  {context['monitor_hint']}")
    if d.get("hint"):
        lines.append(f"  {d['hint']}")

    for match in d.get("matches") or []:
        lines.append(
            f"  OCR {match.get('text')!r} ({match.get('kind')}) "
            f"@ {match.get('center')} box={match.get('box')}"
        )
        for node in match.get("ui") or []:
            point = node.get("frame_point")
            flags = []
            if node.get("inside_box"):
                flags.append("внутри box")
            if node.get("offscreen"):
                flags.append("вне экрана")
            lines.append(
                f"    path={node.get('path')} [{node.get('role')}] "
                f"{node.get('text')!r} id={node.get('automation_id')!r} "
                f"@{point} d={node.get('distance')}"
                + (f" ({', '.join(flags)})" if flags else "")
            )
        if not match.get("ui"):
            lines.append("    рядом UIA-узлов нет; доступен только пиксельный адрес")
    lines.append(f"  {context.get('note', '')}")
    return "\n".join(lines)


# Unstructured on purpose: up to 120 OCR lines with boxes. See ContentBlock.
@mcp.tool(structured_output=False)
async def read_screen_text(
    monitor_index: int | None = None,
    limit: int = 120,
    with_words: bool = False,
) -> str:
    """
    Reads all recognized text on a monitor, with boxes, through OCR.

    For a target that exposes no accessibility tree this is the only way to see what
    is on screen as text rather than as pixels. It is also how to diagnose a failed
    find_text_on_screen: the recognizer substitutes individual letters, so reading
    what actually came back shows whether the text is absent or merely misread.

    Coordinates are in frame space. Recognition takes tens of milliseconds for a
    full frame.

    Args:
        monitor_index: Which monitor to capture. Defaults to the one under control.
        limit: Maximum number of text lines to return (default 120).
        with_words: Include per-word boxes, not just per-line (default False).
    """
    resp = await _send_daemon_request("read_screen_text", {
        "monitor_index": monitor_index, "limit": limit, "with_words": with_words,
    })
    if resp.get("status") != "ok":
        return f"Чтение текста с экрана не выполнено: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    header = [
        f"Экран: монитор {d.get('monitor', {}).get('index')} "
        f"({d.get('monitor', {}).get('name')}), кадр {d.get('frame')}, "
        f"язык {d.get('language')}, {d.get('ocr_ms')} мс.",
        f"Строк распознано: {d.get('line_count')}"
        + (f", отдано {len(d.get('lines') or [])}." if d.get("truncated") else "."),
    ]
    lines = d.get("lines") or []
    if not lines:
        return "\n".join([*header, "", "Текст не распознан."])

    body = []
    for ln in lines:
        c = ln.get("center") or [0, 0]
        body.append(f"@{c[0]},{c[1]}  {ln.get('text', '')[:150]}")
        for w in ln.get("words") or []:
            body.append(f"      word {w['text'][:60]!r} box={w['box']}")
    return "\n".join([*header, "", *body])


@mcp.tool()
async def wait_for_text(
    text: str,
    monitor_index: int | None = None,
    timeout_s: float = 20.0,
    interval_s: float = 0.75,
    appear: bool = True,
    fuzzy: bool = True,
) -> str:
    """
    Waits for text to appear on (or disappear from) screen, instead of sleeping.

    Use this to wait for a dialog, a progress message, a confirmation or an error,
    rather than sleeping a guessed duration and then looking. It returns as soon as
    the condition holds and says plainly when it never did.

    Polling is coarser than wait_terminal, because each pass captures and recognizes
    a frame instead of reading a buffer. The same caveat applies as for
    find_text_on_screen: OCR substitutes individual letters, so waiting on a long
    distinctive string can time out even when the text is on screen. Prefer a short
    stable fragment, and prefer get_snapshot plus a UIA condition when the target has
    a tree at all.

    Args:
        text: The text to wait for.
        monitor_index: Which monitor to capture. Defaults to the one under control.
        timeout_s: How long to wait before reporting failure (default 20).
        interval_s: Poll interval, minimum 0.15 (default 0.75).
        appear: True to wait for the text to show up, False to wait for it to go
            away -- for example a progress indicator clearing.
        fuzzy: Normalize case, homoglyphs and punctuation (default True).
    """
    resp = await _send_daemon_request(
        "wait_for_text",
        {
            "text": text, "monitor_index": monitor_index, "timeout_s": timeout_s,
            "interval_s": interval_s, "appear": appear, "fuzzy": fuzzy,
        },
        # Safe by coincidence at the 20 s default (transport is 30 s), and broken
        # for any longer wait the caller asks for. Deriving it removes the
        # coincidence.
        timeout=config.ws_timeout_for_wait(timeout_s),
    )
    if resp.get("status") != "ok":
        return f"Ожидание не выполнено: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    want = "появился" if d.get("appear") else "исчез"
    if d.get("found"):
        head = (
            f"ДОЖДАЛИСЬ: текст {d.get('needle')!r} {want} через "
            f"{d.get('elapsed_s')} с ({d.get('polls')} опросов)."
        )
        body = []
        for m in (d.get("matches") or [])[:6]:
            body.append(f"  x={m['center'][0]}, y={m['center'][1]}  "
                        f"{m['text']!r} box={m['box']}")
        return "\n".join([head, *body]) if body else head
    return (
        f"НЕ ДОЖДАЛИСЬ: {d.get('message')}\n"
        "  Отсутствие совпадения не доказывает отсутствие текста: распознаватель "
        "подменяет отдельные буквы. Попробуйте более короткий фрагмент или "
        "прочитайте экран через read_screen_text."
    )


@mcp.tool()
async def reset_user_override() -> str:
    """
    Resets USER_OVERRIDE back to IDLE.

    Call this only after the user has explicitly agreed in chat to continue. A physical
    mouse movement or keypress puts the daemon into USER_OVERRIDE and aborts the running
    action; that is the human reclaiming the machine, and it is not a condition to clear
    automatically.

    The human can also clear it themselves with Ctrl+Alt+Space.

    Note that release_control already works during USER_OVERRIDE, so this tool is not the
    only way out of a pause.
    """
    resp = await _send_daemon_request("reset_override", {})
    if resp.get("status") == "ok":
        return f"Режим паузы успешно сброшен. Текущее состояние: {resp.get('state', 'IDLE')}."
    return f"Не удалось сбросить режим: {resp.get('message', 'Неизвестная ошибка')}"


def main() -> None:
    """Entry point for the ``autopilot-mcp`` console script."""
    mcp.run()


@mcp.tool()
async def get_hud_state() -> str:
    """
    Returns live HUD overlay geometry: window bounds, the framed region in both global
    desktop and widget-local coordinates, the point where the frame is actually painted,
    and a placement_correct flag.

    Use this to confirm the neon frame surrounds the intended monitor. The overlay carries
    WDA_EXCLUDEFROMCAPTURE, so a mis-placed frame never appears in any screenshot -- these
    numbers are the only machine-checkable evidence of where it landed. That matters on
    multi-monitor setups: the overlay window spans the whole virtual desktop, whose origin
    is not (0, 0) when a secondary display sits to the left of or above the primary.
    """
    resp = await _send_daemon_request("hud_state", {})
    if resp.get("status") != "ok":
        return f"Ошибка получения состояния HUD: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    return "\n".join([
        f"Состояние: {resp.get('state')}   оверлей видим: {d.get('visible')}",
        f"Окно оверлея:              {d.get('window')}",
        f"Цель (глобальные коорд.):  {d.get('target_global')}",
        f"Цель (локальные коорд.):   {d.get('target_local')}",
        f"Рамка рисуется в точке:    {d.get('painted_at_global')}",
        f"Размещение корректно:      {d.get('placement_correct')}",
        f"Подсветки действий:        активных={d.get('active_flashes')} "
        f"всего={d.get('flashes_total')}",
    ])


@mcp.tool()
async def wait_for_event(
    condition: EVENT_CONDITIONS | None = None,
    quiet_ms: float | None = None,
    hwnd: int | None = None,
    window_title: str | None = None,
    timeout_s: float = 30.0,
    since_tick: int | None = None,
    events: list[int] | None = None,
) -> str:
    """
    Waits for the UI's own change notifications instead of polling frames or sleeping.

    Delivery measured at about a millisecond against the 100 ms floor of frame polling,
    and it costs no capture per iteration. It also sees changes a pixel diff cannot: a
    value replaced by text of the same length, or a tree that reordered rows which look
    identical.

    Two modes, answering different questions. Give `condition` to wait for something to
    happen; give `quiet_ms` to wait for the interface to stop changing. `quiet_ms` is the
    better default after an action, because it does not require guessing which event a
    particular control emits.

    Conditions: 'opened', 'closed', 'focused', 'value_changed', 'tree_changed',
    'appeared'. Pass raw event codes through `events` only when a condition does not
    cover what you need.

    The wait is anchored to a tick. Omit `since_tick` to anchor at the moment of the
    call, which is what you want after performing an action in a previous turn. Passing
    an older tick deliberately re-reads history, and events older than the anchor are
    discarded and reported as `discarded_stale` rather than matched -- a backlog
    delivered late must not read as "the UI just changed".

    A timeout is a normal outcome of waiting, not a tool failure, so it comes back as a
    report rather than an error.

    Args:
        condition: Named event set to wait for.
        quiet_ms: Instead of a condition, wait for this many milliseconds of silence.
        hwnd: Restrict to one window. Events on its controls carry the control's handle,
            so this matches the whole top-level window, not just the frame.
        window_title: Substring of the window title, when no handle is known.
        timeout_s: How long to wait before reporting that nothing happened (default 30).
        since_tick: Anchor tick from an earlier response. Defaults to now.
        events: Raw WinEvent codes, for cases no named condition covers.
    """
    resp = await _send_daemon_request(
        "wait_for_event",
        {
            "condition": condition, "quiet_ms": quiet_ms, "hwnd": hwnd,
            "window_title": window_title, "timeout_s": timeout_s,
            "since_tick": since_tick, "events": events,
        },
        timeout=config.ws_timeout_for_wait(timeout_s),
    )
    if resp.get("status") != "ok":
        return f"Ожидание не выполнено: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    mode = d.get("mode")
    if d.get("matched"):
        if mode == "quiescence":
            head = (f"УСПОКОИЛОСЬ через {d.get('elapsed_ms')} мс "
                    f"(тишина {d.get('quiescent_ms')} мс).")
        else:
            ev = d.get("event") or {}
            head = (f"ДОЖДАЛИСЬ: {ev.get('kind')} через {d.get('elapsed_ms')} мс "
                    f"(hwnd={ev.get('hwnd')}).")
    else:
        head = f"НЕ ДОЖДАЛИСЬ за {timeout_s:.0f} с. {d.get('message', '')}"
    lines = [head,
             f"  увидено событий: {d.get('events_seen')}, "
             f"отброшено устаревших: {d.get('discarded_stale')}"]
    w = d.get("watcher") or {}
    lines.append(f"  наблюдатель: доставлено {w.get('delivered')}, "
                 f"в буфере {w.get('buffer')}, хук {w.get('hook')}")
    if d.get("since_tick") is not None:
        lines.append(f"  метка since_tick={d.get('since_tick')} — "
                     f"передайте её следующему ожиданию, чтобы не потерять события")
    return "\n".join(lines)


@mcp.tool()
async def execute_batch(
    steps: list[dict],
    hwnd: int | None = None,
    window_title: str | None = None,
    class_name: str | None = None,
    stop_on: Literal["failure", "high_risk", "both"] = "both",
    observe_at_end: bool = True,
    monitor_index: int | None = None,
) -> list[ContentBlock]:
    """
    Runs a sequence of Class B steps in one call and returns one observation at the end.

    Each step is an act_on_element or window_action verb, addressed by `path` against the
    window the batch resolved. One frame for the whole batch instead of one per step is
    the point: eight steps cost one capture, not eight.

    Only Class B steps are accepted. Class A steps (mouse_action, keyboard_action,
    scroll_screen) are refused rather than run one at a time, because batching them
    properly needs a single input-channel acquisition for the whole batch, and that
    mechanism is unavailable from a non-elevated process. Running them per step inside
    something called a batch would be slower than calling them directly and would claim
    an atomicity it does not have.

    `stop_on` decides where the batch stops:
      'failure'   -- a step that did not verify
      'high_risk' -- a step classified as not batchable, stopped BEFORE it runs
      'both'      -- either (default)

    There is no 'never'. It would execute an irreversible step inside a batch with no
    chance to stop, which is the one thing the risk classification exists to prevent.

    A pre-flight check on a step reads the real target state before the step runs and
    compares it with what was declared:

        {"action": "invoke", "path": "3.1",
         "assert": {"path": "0.5", "name_contains": "Alice"}}

    A mismatch aborts the batch and returns both the declared and the actual value, so a
    stale path is distinguishable from a genuinely wrong recipient.

    Steps run through the same code path as single actions, so every step gets the same
    host-process guard, the same risk level and the same dry_run classification. The
    result reports the level each step resolved to, which is how a mis-bind becomes
    visible: a path that landed on Send instead of Cancel is reported as irreversible.

    Args:
        steps: Ordered list of steps. Each has `kind` ('element' or 'window'), the verb
            in `action`, a `path`, and any verb arguments (`text`, `value`, `x`, `y`).
        hwnd: Window the batch acts on. Takes priority over a title search.
        window_title: Substring of the window title.
        class_name: Win32 window class, narrows a title search.
        stop_on: Where to stop. Default 'both'.
        observe_at_end: Capture one frame after the batch (default True).
        monitor_index: Which monitor the final frame comes from.
    """
    resp = await _send_daemon_request(
        "execute_batch",
        {
            "steps": steps, "hwnd": hwnd, "window_title": window_title,
            "class_name": class_name, "stop_on": stop_on,
            "observe_at_end": observe_at_end, "monitor_index": monitor_index,
        },
    )
    if resp.get("status") != "ok":
        return [_text(f"ОШИБКА: {resp.get('message', 'Неизвестная ошибка')}")]

    d = resp.get("data", {})
    blocks: list[ContentBlock] = []
    shot = d.get("screenshot")
    if shot:
        blocks.append(ImageContent(type="image", data=shot, mime_type="image/webp"))

    lines = [d.get("message", ""),
             f"  исполнено {d.get('executed')} из {d.get('steps_total')}, "
             f"подтверждено {d.get('succeeded')}, "
             f"цель: handle={d.get('handle')} ({d.get('resolution')})"]
    if d.get("stabilization"):
        lines.append(f"  стабилизация: {d.get('stabilization')} "
                     f"за {d.get('stabilization_ms')} мс")
    if d.get("observation_error"):
        lines.append(f"  ВНИМАНИЕ: кадр после пакета не получен: "
                     f"{d.get('observation_error')}")

    for r in d.get("results", []):
        mark = {"ok": "+", "stopped_before": "!", "refused": "X",
                "preflight_mismatch": "?"}.get(r.get("status"),
                                              "-" if r.get("ok") else "x")
        if r.get("status") == "ok":
            mark = "+" if r.get("verified") else ("=" if r.get("verified") is None
                                                   else "x")
        detail = f"{r.get('index')}. [{mark}] {r.get('action')} -> {r.get('path')}"
        if r.get("resolved_name"):
            detail += f"  ({r.get('resolved_name')!r})"
        if r.get("risk_level"):
            detail += f"  риск={r.get('risk_level')}"
        lines.append(f"  {detail}")
        if r.get("message") and r.get("status") != "ok":
            lines.append(f"      {r.get('message')}")
        if r.get("actual") is not None or r.get("expected_contains") is not None:
            lines.append(f"      объявлено: {r.get('expected_equals') or r.get('expected_contains')!r}"
                         f"  прочитано: {r.get('actual')!r}")

    if d.get("stop_reason"):
        lines.append(f"  причина остановки: {d.get('stop_reason')}")
    blocks.append(_text("\n".join(lines)))
    return blocks


@mcp.tool()
async def execute_input_sequence(
    steps: list[dict],
    monitor_index: int | None = None,
    observe_at_end: bool = True,
    image_width: int | None = None,
    crop: list[int] | None = None,
) -> list[ContentBlock]:
    """Runs physical mouse/keyboard steps under one daemon input lock.

    This is a macro, not an atomic batch. BlockInput is unavailable to a non-elevated
    process (measured in S9), so the OS can still interleave other input. What is
    guaranteed: one input-lock acquisition for the whole sequence, no screenshot per
    step, and an immediate stop when the human physically takes over. Every step
    still passes through the same host-process guard as its single-action verb.

    Step kinds:
      - `mouse`: `action` (`click`, `drag`, `move`, ...), `x`, `y`, optional `end_x`,
        `end_y`, `modifiers`, `button`, `instant`.
      - `keyboard` (or `key`): `text` and/or `hotkey`, optional `text_mode`.
      - `scroll`: `direction`, `amount`, optional `x`, `y`.

    `dry_run` and per-step `capture` are rejected: a macro must not report success
    for steps the caller believed were dry runs, and capture is owned by the macro.
    Steps with a different `monitor_index` from the sequence are rejected rather
    than silently mixed into another coordinate space.

    Args:
        steps: Ordered step objects, up to 64.
        monitor_index: Monitor for all frame-space coordinates and the final frame.
        observe_at_end: Capture one frame after the sequence (default True).
        image_width: Frame width for coordinates and the final capture.
        crop: Final observation crop `[x0, y0, x1, y1]` in frame coordinates.
    """
    resp = await _send_daemon_request(
        "execute_input_sequence",
        {
            "steps": steps, "monitor_index": monitor_index,
            "observe_at_end": observe_at_end,
            "image_width": image_width, "crop": crop,
        },
    )
    if resp.get("status") != "ok":
        return [_text(f"ОШИБКА: {resp.get('message', 'Неизвестная ошибка')}")]

    d = resp.get("data", {})
    blocks: list[ContentBlock] = []
    shot = d.get("screenshot")
    if shot:
        blocks.append(ImageContent(type="image", data=shot, mime_type="image/webp"))

    lines = [
        str(d.get("message", "")),
        f"  атомарность: {d.get('atomic')}, захват очереди ввода: {d.get('lock_scope')}",
        f"  исполнено {d.get('executed')} из {d.get('steps_total')}, "
        f"отправлено {d.get('succeeded')}, состояние={d.get('state')}",
    ]
    for result in d.get("results") or []:
        mark = "+" if result.get("status") == "ok" else "x"
        line = (f"  {result.get('index')}. [{mark}] {result.get('action')} "
                f"-> {result.get('status')}")
        if result.get("risk_level"):
            line += f" риск={result['risk_level']}"
        if result.get("cursor_abs"):
            c = result["cursor_abs"]
            line += f" курсор=({c[0]}, {c[1]})"
        lines.append(line)
        if result.get("message") and result.get("status") != "ok":
            lines.append(f"      {result['message']}")
    if d.get("stopped_at") is not None:
        lines.append(f"  останов на шаге {d['stopped_at']}: {d.get('stop_reason')}")
    if d.get("observation"):
        lines.append(f"  кадр: {d['observation']}")
    blocks.append(_text("\n".join(lines)))
    return blocks


@mcp.tool()
async def get_cursor_state() -> str:
    """
    Read the pointer shape and the caret position without moving anything.

    Two facts no screenshot provides.

    The shape says what the thing under the pointer accepts: `ibeam` means the target
    takes text, `hand` means it is clickable, `no` means the action would be refused,
    `wait` or `appstarting` means the application is busy and any action now is
    unreliable. That is evidence about the target obtained *before* typing or clicking,
    which is when a wrong guess is still cheap.

    The caret rectangle says where typed text will actually land -- a different question
    from where the pointer is, since a field can hold focus and a blinking caret while the
    pointer sits anywhere else on screen. When no caret exists at all, no input field has
    focus and text typed now goes nowhere; that is worth knowing before blaming the
    application for swallowing it.

    Standard shapes are identified by comparing the pointer handle against the handles
    LoadCursor returns for each system cursor. Anything else is reported as `custom`,
    which is a real case (application-drawn cursors), not an error.

    The position is reported twice: `position` from GetCursorInfo, and `position_physical`
    from GetPhysicalCursorPos, which is unscaled by the thread's DPI context. They agree
    whenever process DPI awareness matches the monitor's and differ otherwise -- a
    `dpi_mismatch` of true means a click aimed at one of them lands somewhere other than
    the other. Reading only the first would look correct on a 100%-DPI machine and be
    wrong on a mixed-DPI one, so both are published rather than one being assumed.

    Observation only: it takes no input lock and works while a human has the machine.
    """
    resp = await _send_daemon_request("get_cursor_state", {})
    if resp.get("status") != "ok":
        return f"Ошибка чтения состояния курсора: {resp.get('message', 'Неизвестная ошибка')}"

    d = resp.get("data", {})
    cur = d.get("cursor") or {}
    car = d.get("caret") or {}
    lines = [d.get("message", "")]
    lines.append(f"  позиция: {cur.get('position')}  виден: {cur.get('showing')}  "
                 f"handle: {cur.get('handle')}")
    # Reported separately because the two agree at 100% DPI and differ otherwise. A
    # mismatch means the process DPI context does not match the monitor's, which is the
    # condition under which a click lands somewhere other than where it was aimed.
    lines.append(f"  физическая позиция: {cur.get('position_physical')}  "
                 f"расхождение DPI: {cur.get('dpi_mismatch')}")
    if car.get("available"):
        lines.append(f"  каретка: видна={car.get('caret_visible')} "
                     f"rect={car.get('caret_rect')} "
                     f"hwnd_caret={car.get('hwnd_caret')}")
        lines.append(f"  фокус:   hwnd={car.get('hwnd_focus')} "
                     f"класс={car.get('focus_class')!r} поток={car.get('thread_id')}")
    return "\n".join(lines)


@mcp.tool()
async def hold_key(
    hotkey: str,
    duration_ms: int = 500,
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
) -> list[ImageContent | TextContent]:
    """
    Press a key combination, hold it for a while, then release it.

    Use this when the target cares how long a key was down, which `keyboard_action` cannot
    express: it holds for a fixed 40 ms, enough for a shortcut read on key-down and not
    enough for anything that samples the keyboard over time -- a game, a media key, an
    application that distinguishes a tap from a hold.

    The keys are released even if something interrupts the hold. That matters more than it
    sounds: a key left down turns every later keystroke in the session into a shortcut, a
    fault that outlives this call by an unbounded time and is very hard to trace back to
    it.

    `duration_ms` is capped at `HOLD_KEY_MAX_MS`; the response says whether it was capped.

    Class A: this occupies the session keyboard, so a physical keypress switches the daemon
    to USER_OVERRIDE and aborts it.

    Args:
        hotkey: Combination such as 'w', 'shift+w', 'ctrl+alt+del', 'f5'.
        duration_ms: How long to hold, default 500.
        monitor_index: Which monitor the returned frame comes from.
        show_grid: Overlay a grid on the resulting frame. Off by default.
        image_width: Frame width in pixels for this capture, or None for the default.
            Bounds-checked against TARGET_IMAGE_WIDTH_MIN/MAX; out of range raises
            rather than clamping. The same value is used by the coordinate bounds
            check, so a coordinate valid for the frame you asked for is valid for
            the frame you get.
    """
    resp = await _send_daemon_request("hold_key", {
        "hotkey": hotkey,
        "duration_ms": duration_ms,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
    })
    return _format_image_and_text(resp)


@mcp.tool()
async def wait(
    duration_ms: int = 1000,
    monitor_index: int | None = None,
    show_grid: bool = False,
    image_width: int | None = None,
    crop: list[int] | None = None,
) -> list[ImageContent | TextContent]:
    """
    Wait a fixed time, then return a fresh frame of the screen.

    Reach for the condition-based waits first. `wait_for_event` waits on the interface's
    own change notifications, `wait_for_text` on text appearing or disappearing, and
    `wait_terminal` on a line in a console buffer; all three return as soon as the thing
    happens rather than after a guessed duration, and none of them can be wrong about how
    long an operation takes. A fixed sleep is the fallback for when there is no observable
    condition at all -- a known server-side delay, a rate limit, a fixed-length animation.

    `duration_ms` is capped at `WAIT_MAX_MS`, and the response reports both the requested
    and the actual wait so a cap is visible rather than silent.

    Takes no input lock: it holds nothing and moves nothing.

    `crop` returns the fresh frame as a native-resolution region, see get_screen_state.
    """
    resp = await _send_daemon_request("wait", {
        "duration_ms": duration_ms,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
        "crop": crop,
    })
    return _format_image_and_text(resp)


if __name__ == "__main__":
    main()
