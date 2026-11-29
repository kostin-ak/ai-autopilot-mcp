"""MCP tools for session."""
from typing import Literal

from mcp.types import ImageContent

from autopilot import config
from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    ContentBlock,
    _text,
    mcp,
)
from autopilot.gateway.tool_types import EVENT_CONDITIONS


@mcp.tool()
async def reset_user_override() -> str:
    """
    Returns the session to IDLE when no physical takeover is in force.

    Call this only after the user has explicitly agreed in chat to continue. A physical
    mouse movement or keypress puts the daemon into USER_OVERRIDE and aborts the running
    action; that is the human reclaiming the machine. The daemon refuses this tool
    while USER_OVERRIDE is active: chat agreement is not a substitute for the
    operator's physical gesture.

    The human clears a pause themselves with Ctrl+Alt+Space, or the idle timer does it.

    release_control also works during USER_OVERRIDE, but it only hides the HUD frame;
    it does not clear the pause.
    """
    resp = await runtime._send_daemon_request("reset_override", {})
    if resp.get("status") == "ok":
        return f"Режим паузы успешно сброшен. Текущее состояние: {resp.get('state', 'IDLE')}."
    return f"Не удалось сбросить режим: {resp.get('message', 'Неизвестная ошибка')}"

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
    resp = await runtime._send_daemon_request("hud_state", {})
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
    resp = await runtime._send_daemon_request(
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
    resp = await runtime._send_daemon_request(
        "execute_batch",
        {
            "steps": steps, "hwnd": hwnd, "window_title": window_title,
            "class_name": class_name, "stop_on": stop_on,
            "observe_at_end": observe_at_end, "monitor_index": monitor_index,
        },
        timeout=config.ws_timeout_for_steps("execute_batch", steps),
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
    resp = await runtime._send_daemon_request(
        "execute_input_sequence",
        {
            "steps": steps, "monitor_index": monitor_index,
            "observe_at_end": observe_at_end,
            "image_width": image_width, "crop": crop,
        },
        timeout=config.ws_timeout_for_steps("execute_input_sequence", steps),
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

