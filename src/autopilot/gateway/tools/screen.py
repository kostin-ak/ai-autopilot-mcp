"""MCP tools for screen."""
from typing import Literal

from mcp.types import ImageContent, TextContent

from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    ContentBlock,
    _format_image_and_text,
    mcp,
)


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

    Not available during USER_OVERRIDE: a physical takeover stays in force until the
    operator clears it with Ctrl+Alt+Space or the idle timer releases it.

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
    resp = await runtime._send_daemon_request("take_control", params)
    return _format_image_and_text(resp, "Управление рабочим столом успешно захвачено агентом.")

@mcp.tool()
async def release_control() -> str:
    """
    Releases desktop control and turns the persistent HUD frame off.

    Always available, including while USER_OVERRIDE is active. During a pause this
    only hides the neon frame; it does not clear the pause, so the human keeps the
    machine and the agent stays blocked.

    Call it at the end of the whole composite task, not between steps.
    """
    resp = await runtime._send_daemon_request("release_control", {})
    if resp.get("status") == "ok":
        return (resp.get("data", {}).get("message")
                or "Управление освобождено. Неоновый оверлей выключен.")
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
    resp = await runtime._send_daemon_request(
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
    resp = await runtime._send_daemon_request("mouse_action", params)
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
    resp = await runtime._send_daemon_request("keyboard_action", params)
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
    resp = await runtime._send_daemon_request("scroll_screen", params)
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
    resp = await runtime._send_daemon_request("list_windows_and_monitors", {})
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
    resp = await runtime._send_daemon_request("get_cursor_state", {})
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
    resp = await runtime._send_daemon_request("hold_key", {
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
    resp = await runtime._send_daemon_request("wait", {
        "duration_ms": duration_ms,
        "monitor_index": monitor_index,
        "show_grid": show_grid,
        "image_width": image_width,
        "crop": crop,
    })
    return _format_image_and_text(resp)


