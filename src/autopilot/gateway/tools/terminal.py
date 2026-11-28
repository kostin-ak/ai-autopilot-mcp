"""MCP tools for terminal."""


from autopilot import config
from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    _format_refusal,
    mcp,
)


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
    resp = await runtime._send_daemon_request("read_terminal", {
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
    resp = await runtime._send_daemon_request("write_terminal", {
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
    resp = await runtime._send_daemon_request(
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
    resp = await runtime._send_daemon_request("find_text_on_screen", {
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
    resp = await runtime._send_daemon_request("find_text_context", {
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
    resp = await runtime._send_daemon_request("read_screen_text", {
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
    resp = await runtime._send_daemon_request(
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

