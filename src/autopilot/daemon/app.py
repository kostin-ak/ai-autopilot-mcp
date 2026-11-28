"""Autopilot Daemon: Combines PyQt6 HUD overlay, low-level hooks, and asyncio WebSocket server."""

import sys
from pathlib import Path

# Direct execution by path must resolve the package without editable metadata.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

if sys.platform == "win32":
    # Before PyQt6 is imported. Awareness can be set once per process and Qt sets its
    # own when it finds none, so doing this later would leave the process at whatever Qt
    # chose. The previous code called the V1 API directly here, which permanently blocked
    # the V2 upgrade the documentation promised -- measured 2026-11-06, the later V2 call
    # returned ok=False with GetLastError=5.
    from autopilot import config as _dpi_config

    _dpi_config.set_process_dpi_awareness()

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import qasync
import websockets
from PyQt6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
from websockets.asyncio.server import ServerConnection

from autopilot import config
from autopilot.apps import profiles as app_profiles
from autopilot.browser import targets as browser_targets
from autopilot.config import AutopilotState
from autopilot.memory import tasks as task_memory
from autopilot.platform import event_waiter, input_controller, virtual_desktop, vision_engine
from autopilot.platform.input_controller import (
    CLICK_MODIFIERS,
    MOUSE_BUTTONS,
    MOUSE_SUB_ACTIONS,
    SCROLL_DIRECTIONS,
    TEXT_MODES,
    InputController,
    InterruptedByUserError,
)
from autopilot.platform.ocr_engine import OcrReader
from autopilot.platform.overlay_ui import HUDOverlayWindow
from autopilot.platform.uia_client import (
    ACTIONABLE_PATTERNS,
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_NODES,
    DEFAULT_TIME_BUDGET_S,
    TERMINAL_BUFFER_ROWS,
    UIAClient,
)
from autopilot.platform.vision_engine import ScreenCaptureError, VisionEngine
from autopilot.safety import audit, host_guard, risk, session_state, single_instance

# Must run before logging.basicConfig: StreamHandler captures sys.stderr at
# construction time, so the encoding has to be correct first.
config.configure_stdio_encoding()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
)
logger = logging.getLogger("AutopilotDaemon")

# Actions that never touch the session input queue. They bypass the input lock
# and they also stay available while USER_OVERRIDE is active, so the agent can
# keep observing and -- critically -- can always give control back.
#
# release_control belongs here even though it mutates state. Blocking it during
# USER_OVERRIDE was a dead end: the override gate stopped the only action that
# clears the HUD frame, so a pause left the neon border lit with no way out
# except reset_override or killing the daemon.
# Actions that capture a frame in order to report on what they did. Each of them gets a
# screen_change block saying whether the screen actually moved, which is the cheapest
# available evidence about whether an action landed at all.
FRAME_CHANGE_ACTIONS: frozenset[str] = frozenset({
    "mouse_action", "keyboard_action", "scroll_screen", "take_control",
})

NON_INPUT_ACTIONS: frozenset[str] = frozenset({
    "get_screen_state",
    "list_windows_and_monitors",
    "get_ui_elements",
    "probe_target",
    "get_snapshot",
    # Semantic search over an existing bounded UIA snapshot. It never moves the
    # pointer, sends input, or restores a window, so it stays available during a
    # human pause -- exactly when finding the right control is most useful.
    "find_element",
    # Window binding is bookkeeping over an existing handle. It neither moves the
    # pointer nor changes the target application, so it stays available during a
    # human pause. `launch_app` is deliberately absent: starting a process changes
    # the desktop and must be serialized with input actions.
    "attach_window",
    "get_attached_window",
    "detach_window",
    # OCR and a bounded UIA tree are both observations. Linking their results
    # moves no cursor and restores no window, so a paused session can still read.
    "find_text_context",
    "list_app_profiles",
    "get_app_profile",
    # Named task memory is observation plus daemon-local bookkeeping. It does
    # not touch the desktop, so it stays available during a human pause.
    "remember_task",
    "recall_task",
    "forget_task",
    "list_tasks",
    "browser_landmarks",
    "browser_page_context",
    "resolve_clickable",
    # Reading a console buffer touches nothing. Writing to one does mutate the
    # target, so write_terminal is deliberately absent: it takes the input lock and
    # stays blocked while a human has taken over.
    "read_terminal",
    "wait_terminal",
    # OCR reads pixels; it changes nothing and touches no input queue.
    "read_screen_text",
    "find_text_on_screen",
    "wait_for_text",
    # Waiting on the UI's own event stream touches nothing and holds no input. It is
    # the cheapest observation in the set -- no capture, no tree walk -- so blocking it
    # behind the input lock would serialise waiting against acting for no reason.
    "wait_for_event",
    # Reading the pointer shape and the caret rect moves nothing and holds no input, so
    # it stays available during a pause. It is also the reading that tells the agent a
    # target accepts text before it types -- which is exactly when a paused session most
    # needs to be observable rather than blocked.
    "get_cursor_state",
    # Waiting holds no input and moves nothing. Serialising it against acting would block
    # a no-op behind the most expensive action, and a caller that wants to let the desktop
    # settle is doing the opposite of contending for the cursor.
    "wait",
    "reset_override",
    "release_control",
    "hud_state",
    # Re-acquiring control has to be possible from a pause, or the pause is a dead
    # end: the agent could observe but never act again without a human telling it to
    # reset. take_control touches no input queue -- it sets state and captures once --
    # and the human keeps the interrupt, since the next physical movement pauses it
    # again immediately. The response says control was re-taken, and the HUD changes
    # colour, so this is visible rather than silent.
    "take_control",
})

# Returned verbatim to the model whenever an action is refused because a human
# took the machine. This is agent-facing instruction, not a log line, so it has
# to describe how the pause actually ends.
#
# It used to say "ask the user in chat for permission to continue", which stopped
# being true once the daemon began releasing the pause on its own after
# config.IDLE_RESUME_SECONDS of stillness. Leaving the stale wording in place
# meant the model was told to stall on a conversation turn for a pause that had
# already cleared. One constant, referenced by both paths that can raise it,
# because a message duplicated in two places drifts -- and this one did.
# Class B element verbs: name -> (handler, required params).
#
# A table rather than an if/elif chain so that the set of accepted names and the
# set of handlers are the same object. The mouse_action chain kept them apart and
# grew a hole: an unrecognized action matched no branch, did nothing, and returned
# status "ok".
#
# Each handler takes (uia, handle, path, params) and returns an ActionResult, whose
# tri-state `verified` is what tells the caller whether the effect was read back or
# merely accepted.
ELEMENT_ACTIONS: dict[str, tuple[Any, tuple[str, ...]]] = {
    "invoke": (lambda uia, h, p, _pr: uia.invoke(h, p), ()),
    "set_value": (lambda uia, h, p, pr: uia.set_value(h, p, str(pr["text"])), ("text",)),
    "toggle": (lambda uia, h, p, _pr: uia.toggle(h, p), ()),
    "select": (lambda uia, h, p, _pr: uia.select_item(h, p), ()),
    "expand": (lambda uia, h, p, _pr: uia.expand_collapse(h, p, True), ()),
    "collapse": (lambda uia, h, p, _pr: uia.expand_collapse(h, p, False), ()),
    # Added by the Class B verb work. ScrollItem and RangeValue were already
    # published per node as actionable with no verb behind them, so an off-screen
    # element could only be reached by escalating to Class A and scrolling pixels.
    "scroll_into_view": (lambda uia, h, p, _pr: uia.scroll_into_view(h, p), ()),
    "focus": (lambda uia, h, p, _pr: uia.focus_element(h, p), ()),
    "set_range_value": (
        lambda uia, h, p, pr: uia.set_range_value(h, p, float(pr["value"])),
        ("value",),
    ),
}


# Window-level Class B verbs: name -> (handler, required params).
#
# Separate from ELEMENT_ACTIONS because the target is the window itself, addressed
# by handle, not a node inside it addressed by snapshot path. WindowPattern and
# TransformPattern both live on the window's root element.
WINDOW_ACTIONS: dict[str, tuple[Any, tuple[str, ...]]] = {
    "close": (lambda uia, h, _pr: uia.close_window(h), ()),
    "minimize": (lambda uia, h, _pr: uia.set_window_state(h, "minimize"), ()),
    "maximize": (lambda uia, h, _pr: uia.set_window_state(h, "maximize"), ()),
    "restore": (lambda uia, h, _pr: uia.set_window_state(h, "normal"), ()),
    "move": (lambda uia, h, pr: uia.move_window(h, int(pr["x"]), int(pr["y"])),
             ("x", "y")),
"resize": (lambda uia, h, pr: uia.resize_window(h, int(pr["width"]),
                                                     int(pr["height"])),
               ("width", "height")),
    "activate": (lambda uia, h, _pr: uia.activate_window(h), ()),
}

# Batch step kinds. Only Class B verbs are batchable.
#
# Class A steps need one input-channel acquisition for the whole batch rather than one
# per step (PLAN 4.1), and that transaction rests on the input-channel policy, which
# rests on BlockInput. S9 measured BlockInput as unavailable from a non-elevated
# process, so there is no transaction to build. Batching Class A steps without it would
# mean re-acquiring the cursor per step, which is exactly what batching exists to avoid,
# while still calling it a batch.
BATCH_STEP_KINDS: frozenset[str] = frozenset({"element", "window"})

# When a batch stops.
#   failure    -- a step did not verify
#   high_risk  -- a step classified as not batchable, stopped BEFORE it runs
#   both       -- either (default)
# "never" is deliberately absent: it would execute an irreversible step inside a batch
# with no chance to stop, which is the one thing the risk table exists to prevent.
BATCH_STOP_MODES: frozenset[str] = frozenset({"failure", "high_risk", "both"})

MAX_BATCH_STEPS = 64

# A stale snapshot path fails before a UIA pattern is called, so retrying the same
# semantic search is safe. It is still bounded: an unbounded retry loop around a
# changing tree would either act on the wrong control or spin forever.
STALE_PATH_MARKER = "Путь не разрешается: дерево изменилось."
DEFAULT_FIND_ACT_RETRIES = 2
MAX_FIND_ACT_RETRIES = 3
FIND_ACT_COMPARE_FIELDS = (
    "path", "role", "text", "automation_id", "class_name", "patterns",
    "enabled", "offscreen", "abs_point",
)

# Class A macro steps. This is deliberately not called a "batch": without BlockInput
# there is no OS-level transaction, only one daemon input lock held for the whole
# sequence. The response states that distinction explicitly.
INPUT_SEQUENCE_KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "mouse": ("mouse_action", ("action", "x", "y")),
    "keyboard": ("keyboard_action", ("text", "hotkey")),
    "key": ("keyboard_action", ("text", "hotkey")),
    "scroll": ("scroll_screen", ()),
}
MAX_INPUT_SEQUENCE_STEPS = 64

# How long `launch_app` waits for a new visible window, and how many launched
# processes are retained so a Popen object is never silently garbage-collected.
LAUNCH_WAIT_MAX_S = 30.0
MAX_TRACKED_PROCESSES = 64


def validate_launch_request(
    path: Any,
    arguments: Any,
    wait_s: Any,
    allow_host_launch: bool,
    host_names: frozenset[str] | set[str],
) -> tuple[tuple[str, list[str], float] | None, str]:
    """Validates a launch before creating any process.

    No shell is involved: a string is resolved to an executable, arguments must
    already be separate strings. Launching a host executable is refused by
    default because the newly started PID is not in the handshake-time host tree
    and would therefore escape the input guard.
    """
    if not isinstance(path, str) or not path.strip():
        return None, "Путь к приложению пуст или не является строкой."
    resolved = shutil.which(path) or path
    if not os.path.isfile(resolved):
        return None, f"Исполняемый файл не найден: {path!r}. Ничего не запущено."
    resolved = os.path.abspath(resolved)

    if arguments is None:
        args: list[str] = []
    elif isinstance(arguments, (list, tuple)) and all(
        isinstance(item, str) and "\x00" not in item for item in arguments
    ):
        args = list(arguments)
    else:
        return None, "arguments должен быть списком строк без NUL. Ничего не запущено."

    try:
        wait = float(wait_s)
    except (TypeError, ValueError):
        return None, f"wait_s={wait_s!r} не число."
    if not 0 <= wait <= LAUNCH_WAIT_MAX_S:
        return None, f"wait_s={wait} вне диапазона 0..{LAUNCH_WAIT_MAX_S:g}."

    name = Path(resolved).name.casefold()
    if not allow_host_launch and name in {n.casefold() for n in host_names}:
        return None, (
            f"Запуск {Path(resolved).name!r} запрещён: это исполняемый файл хоста, "
            "а новый PID не попал бы в дерево защиты ввода. "
            "Передайте allow_host_launch=True только если это действительно нужно."
        )
    return (resolved, args, wait), ""


def protected_host_names(host_tree: host_guard.HostTree | None) -> set[str]:
    """Image names of the protected host tree only, not of every live process.

    `HostTree.names` is the whole process table, because it is also used to
    label PIDs. Passing all of its values to the launch guard made any running
    executable -- including the one the agent legitimately wants to start --
    look like part of the host. Only PIDs in `tree.pids` are protected.
    """
    if host_tree is None:
        return set()
    return {
        host_tree.names[pid] for pid in host_tree.pids
        if pid in host_tree.names
    }


def descendant_pids(root_pid: int, table: dict[int, tuple[int, str]]) -> set[int]:
    """Root plus bounded descendants from one process table snapshot.

    Windows 11 Notepad is the measured case: the launcher pid owns no window, and
    the visible window belongs to its child. Matching only the launched pid would
    report a successful launch with no window.
    """
    found = {root_pid}
    for _ in range(32):
        children = {
            pid for pid, (parent, _name) in table.items()
            if parent in found and pid not in found
        }
        if not children:
            break
        found.update(children)
    return found


def normalize_find_filters(params: dict[str, Any]) -> dict[str, Any]:
    """Validates semantic-search filters without touching UIA.

    An empty filter set is an error rather than a full tree dump: "find" with no
    criterion has no answer, and returning the first N nodes would look like a
    match while actually being an arbitrary slice.
    """
    filters: dict[str, Any] = {}
    for key in ("name", "role", "automation_id", "element_class"):
        value = params.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} должен быть строкой")
        value = value.strip()
        if value:
            filters[key] = value
    if not filters:
        raise ValueError(
            "Нет критерия поиска: укажите name, role, automation_id или element_class."
        )
    raw_limit = params.get("max_results")
    limit = 10 if raw_limit is None else int(raw_limit)
    if not 1 <= limit <= 50:
        raise ValueError(
            f"max_results={limit} вне диапазона 1..50."
        )
    filters["exact"] = bool(params.get("exact", False))
    filters["enabled_only"] = bool(params.get("enabled_only", True))
    filters["max_results"] = limit
    return filters


def node_matches_filters(node: Any, filters: dict[str, Any]) -> bool:
    """Pure predicate shared by the daemon and its regression tests."""
    if filters["enabled_only"] and not getattr(node, "enabled", True):
        return False

    def matches(value: str, query: str | None) -> bool:
        if query is None:
            return True
        a = (value or "").casefold()
        b = query.casefold()
        return a == b if filters["exact"] else b in a

    name = getattr(node, "text", "") if getattr(node, "text_source", "") == "name" else ""
    return (
        matches(name, filters.get("name"))
        and matches(getattr(node, "role", ""), filters.get("role"))
        and matches(getattr(node, "automation_id", ""), filters.get("automation_id"))
        and matches(getattr(node, "class_name", ""), filters.get("element_class"))
    )


def is_stale_path_response(resp: dict[str, Any]) -> bool:
    """True only when the Class B call failed because its path no longer resolved.

    A generic failure must not be retried: `set_value` can be accepted and still
    fail verification, and repeating that would write twice. The stale-path
    message is emitted before the pattern call, so it is the one failure where a
    fresh search is safe.
    """
    if resp.get("status") != "ok":
        return False
    data = resp.get("data") or {}
    return (
        data.get("ok") is False
        and STALE_PATH_MARKER in str(data.get("message") or "")
    )


def summarize_found_match(match: dict[str, Any]) -> dict[str, Any]:
    """The part of a search hit that is worth comparing across snapshots."""
    return {field: match.get(field) for field in FIND_ACT_COMPARE_FIELDS}


def describe_find_change(before: dict[str, Any], after: dict[str, Any]) -> list[dict]:
    """Reports which observed fields moved, instead of only saying 'changed'."""
    changes = []
    for field in FIND_ACT_COMPARE_FIELDS:
        old, new = before.get(field), after.get(field)
        if old != new:
            changes.append({"field": field, "before": old, "after": new})
    return changes


def distance_to_frame_box(point: list[int] | tuple[int, int],
                          box: list[int] | tuple[int, int, int, int]) -> float:
    """Frame-pixel distance from a point to a box; zero when the point is inside.

    Center-to-center distance would rank a short label and a wide button badly:
    a clickable point at the edge of a box is still inside the thing OCR read.
    """
    x, y = point
    bx, by, bw, bh = box
    dx = max(bx - x, 0, x - (bx + bw - 1))
    dy = max(by - y, 0, y - (by + bh - 1))
    return (dx * dx + dy * dy) ** 0.5


def validate_input_sequence(
    steps: Any, monitor_index: int | None = None, image_width: int | None = None
) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    """Validates and prepares Class A steps without executing anything.

    The caller's `capture` and `dry_run` are rejected inside a sequence: a macro
    that silently ignored them would report success for steps the agent believed
    it had configured. `capture=False` is injected here, not accepted from outside.
    """
    if not isinstance(steps, list) or not steps:
        return None, "Пустой или некорректный steps: нужен непустой список."
    if len(steps) > MAX_INPUT_SEQUENCE_STEPS:
        return None, (f"Последовательность из {len(steps)} шагов превышает предел "
                      f"{MAX_INPUT_SEQUENCE_STEPS}. Разбейте её на несколько вызовов.")

    prepared: list[tuple[str, dict[str, Any]]] = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            return None, f"шаг {index} не является объектом"
        kind = str(step.get("kind") or "mouse")
        if kind not in INPUT_SEQUENCE_KINDS:
            return None, (f"шаг {index}: kind {kind!r} неизвестен. Допустимо: "
                          f"{', '.join(sorted(INPUT_SEQUENCE_KINDS))}.")
        if step.get("dry_run"):
            return None, f"шаг {index}: dry_run в последовательности не поддерживается"
        if "capture" in step:
            return None, f"шаг {index}: capture задаётся Последовательностью, не шагом"
        step_mon = step.get("monitor_index")
        if step_mon is not None and monitor_index is not None:
            try:
                if int(step_mon) != int(monitor_index):
                    return None, (f"шаг {index}: monitor_index={step_mon} отличается от "
                                  f"последовательности monitor_index={monitor_index}")
            except (TypeError, ValueError):
                return None, f"шаг {index}: некорректный monitor_index={step_mon!r}"

        action, required = INPUT_SEQUENCE_KINDS[kind]
        if kind in ("keyboard", "key"):
            missing = ([] if ("text" in step or "hotkey" in step)
                       else ["text или hotkey"])
        else:
            missing = [key for key in required if key not in step]
        if missing:
            return None, (f"шаг {index}: нет обязательных полей "
                          f"{', '.join(missing)} для kind={kind!r}")

        payload = {key: value for key, value in step.items() if key != "kind"}
        payload["capture"] = False
        if monitor_index is not None:
            payload["monitor_index"] = monitor_index
        if image_width is not None:
            # Frame-space coordinates are meaningful only with the frame width the
            # caller used. Without this, the final observation could be 1280 px wide
            # while the individual clicks were scaled against the default width.
            payload["image_width"] = image_width
        prepared.append((action, payload))
    return prepared, ""


def pause_message() -> str:
    """Text handed to the model when an action is refused by an active pause.

    Reads the threshold at call time rather than at import, so the message and the
    policy cannot disagree: a monkeypatched or reconfigured IDLE_RESUME_SECONDS is
    reflected in what the agent is told, and a disabled auto-release says so
    instead of promising a resume that will never come.
    """
    head = "PAUSE: Пользователь перехватил управление мышью/клавиатурой. Действие не исполнено. "
    tail = (
        " Наблюдательные инструменты доступны и во время паузы. Для немедленного "
        "возврата управления вызовите take_control или reset_user_override."
    )
    if config.IDLE_RESUME_SECONDS > 0:
        return (
            head
            + f"Пауза снимется сама, как только пользователь не будет трогать ввод "
              f"{config.IDLE_RESUME_SECONDS:g} с подряд: повторите вызов, если задача "
                "всё ещё актуальна."
            + " Любое новое физическое движение мыши или нажатие клавиши снова "
              "приостановит агента."
            + tail
        )
    return (
        head
        + "Авто-снятие отключено (IDLE_RESUME_SECONDS=0): управление возвращается "
          "только через take_control, reset_user_override или Ctrl+Alt+Space "
          "со стороны пользователя."
        + tail
    )


def _describe_cursor(shape: dict[str, Any], caret: dict[str, Any]) -> str:
    """Turns the two readings into a sentence that says what they license.

    Naming the shape is not the useful part; saying what it permits is. "ibeam" on its
    own leaves the caller to know the convention, and the convention is the whole reason
    the reading was taken.
    """
    name = shape.get("shape", "unavailable")
    meaning = {
        "ibeam": "цель принимает текст",
        "hand": "цель кликабельна (ссылка или кнопка)",
        "no": "действие здесь будет отклонено",
        "wait": "приложение занято, действие сейчас ненадёжно",
        "appstarting": "приложение запускается, действие сейчас ненадёжно",
        "arrow": "обычный указатель",
        "sizeall": "цель можно перетаскивать",
        "sizewe": "цель можно тянуть по горизонтали",
        "sizens": "цель можно тянуть по вертикали",
        "sizenwse": "цель можно тянуть по диагонали",
        "sizenesw": "цель можно тянуть по диагонали",
        "custom": "курсор приложения; форма не опознана как системная",
        "unavailable": "форму курсора прочитать не удалось",
    }.get(name, name)
    if not shape.get("showing", True):
        meaning += "; указатель сейчас скрыт"

    text = f"Курсор: {name} — {meaning}."
    if caret.get("available"):
        if caret.get("caret_visible"):
            r = caret.get("caret_rect") or []
            text += (f" Каретка видна в {r}, фокус на "
                     f"{caret.get('focus_class') or 'неизвестном классе'} "
                     f"(hwnd={caret.get('hwnd_focus')}) — текст ляжет туда.")
        elif caret.get("hwnd_caret"):
            text += (" Каретка есть, но не мигает — обычно так бывает во время вставки "
                     "текста.")
        else:
            text += (" Каретки нет: ни одно поле ввода не держит фокус, поэтому вводимый "
                     "текст никуда не попадёт.")
    else:
        text += f" Состояние каретки недоступно ({caret.get('error')})."
    return text


class AutopilotDaemon:
    """Core daemon managing GUI overlay, input executor, and local WebSocket bridge."""

    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.auth_token = self._init_auth_token()

        self.vision = VisionEngine(quiescence=self._event_quiescence)
        # The UIA-first path from ADR-0007. Kept separate from VisionEngine so the
        # snapshot layer stays free of pywinauto, which ADR-0007 rules out of the
        # hot path.
        self.uia = UIAClient()
        # OCR is the fallback for targets with no accessibility tree. Created once:
        # engine construction does a language lookup not worth repeating per frame.
        self.ocr = OcrReader()
        self.overlay = HUDOverlayWindow()
        self.input_ctrl = InputController(on_state_change=self._on_input_state_changed)

        # Serializes every action that can touch the input queue. The host is free
        # to issue tool calls in parallel; without this, two worker threads end up
        # driving the same cursor at the same time.
        self._input_lock = asyncio.Lock()

        self._active_monitor_index: int | None = None

        # Explicitly bound target. It is used only when a caller supplies no
        # hwnd/title/class, so an existing call cannot silently start acting on a
        # different window just because some earlier call attached one.
        self._attached_target: dict[str, Any] | None = None
        # Keep Popen objects alive and bounded; a collected Popen is still a child
        # of this process on Windows, but losing the handle loses all diagnostics.
        self._launched_processes: dict[int, Any] = {}
        # Named facts from verified observations, bounded in memory. Never pixels.
        self.task_memory = task_memory.TaskStore()

        # --- safety layer (ADR-0004) -------------------------------------
        # Append-only trace of every action, its target and its verification.
        # Created here rather than per action: rotation state and the record
        # sequence have to survive across calls or the log is not a timeline.
        self.audit = audit.AuditTrail(
            config.TRACE_PATH,
            max_bytes=config.TRACE_MAX_BYTES,
            keep=config.TRACE_KEEP,
            enabled=config.TRACE_ENABLED,
        )
        # Resolved from the gateway's PID at handshake, never carried as a list:
        # the PIDs recorded in PLAN.md were already stale when read back. None
        # means "not yet told", and the guard fails closed on that.
        self.host_tree: host_guard.HostTree | None = None

        self._init_tray_icon()
        self.overlay.show()

    def _init_auth_token(self) -> str:
        """Generates session token and writes it to disk for the local MCP client."""
        token = secrets.token_hex(24)
        try:
            config.TOKEN_FILE_PATH.write_text(token, encoding="utf-8")
            logger.info(f"Session token generated at {config.TOKEN_FILE_PATH}")
        except Exception as exc:
            logger.warning(f"Could not write auth token file: {exc}")
        return token

    def _create_tray_pixmap(self, color_name: str) -> QPixmap:
        """Generates a color dot pixmap for the system tray icon."""
        pixmap = QPixmap(16, 16)
        pixmap.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QColor(color_name))
        painter.setPen(QColor(0, 0, 0, 160))
        painter.drawEllipse(1, 1, 13, 13)
        painter.end()
        return pixmap

    def _init_tray_icon(self) -> None:
        """Initializes system tray icon with quick actions and override reset."""
        self.tray = QSystemTrayIcon(self.overlay)
        self.tray.setIcon(QIcon(self._create_tray_pixmap("#3A86FF")))

        menu = QMenu()
        self.action_status = QAction("Статус: IDLE", menu)
        self.action_status.setEnabled(False)
        menu.addAction(self.action_status)

        action_reset = QAction("Сбросить паузу (Ctrl+Alt+Space)", menu)
        action_reset.triggered.connect(self._reset_override)
        menu.addAction(action_reset)

        menu.addSeparator()
        action_quit = QAction("Завершить работу", menu)
        action_quit.triggered.connect(self.shutdown)
        menu.addAction(action_quit)

        self.tray.setContextMenu(menu)
        self.tray.show()

    def _reset_override(self) -> None:
        """Resets user override state."""
        self.input_ctrl.reset_override()

    def _on_input_state_changed(self, new_state: AutopilotState) -> None:
        """Synchronizes GUI overlay and tray icon with input controller state."""
        self.overlay.sig_set_state.emit(new_state.value)

        status_text = f"Статус: {new_state.value}"
        self.action_status.setText(status_text)

        if new_state == AutopilotState.USER_OVERRIDE:
            self.tray.setIcon(QIcon(self._create_tray_pixmap("#FFB703")))
            self.tray.showMessage(
                "AI Autopilot приостановлен",
                "Обнаружен физический ввод пользователя. Нажмите Ctrl+Alt+Space для возобновления.",
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
        elif new_state == AutopilotState.AI_ACTIVE:
            self.tray.setIcon(QIcon(self._create_tray_pixmap("#7B2CBF")))
        else:
            self.tray.setIcon(QIcon(self._create_tray_pixmap("#3A86FF")))

    def _update_overlay_target(self, monitor_index: int | None) -> tuple[int, int, float, float]:
        """Aligns HUD frame geometry with target monitor bounds and computes coordinate scale."""
        # The MonitorInfo half of the return is discarded: bbox already carries
        # left/top/width/height, and binding a name nobody reads hides that fact
        # from F841, which does not report unused tuple unpacking.
        bbox, _ = self.vision.get_monitor_bounds(monitor_index)
        # Through the overlay's public entry point rather than emitting its signal
        # directly. Both reach the same slot, but having two ways to set the frame
        # means the one nobody calls rots -- and it was already the only caller-less
        # member of the overlay's public surface.
        self.overlay.set_target_geometry(
            bbox["left"], bbox["top"], bbox["width"], bbox["height"]
        )

        scaled_w = config.TARGET_IMAGE_WIDTH
        scaled_h = int(round(bbox["height"] * (scaled_w / float(bbox["width"]))))
        scale_x = bbox["width"] / float(scaled_w)
        scale_y = bbox["height"] / float(scaled_h)

        return bbox["left"], bbox["top"], scale_x, scale_y

    @staticmethod
    def _cursor_in_frame(
        cursor_abs: tuple[int, int], mon: Any, sx: float, sy: float
    ) -> list[int] | None:
        """Maps the desktop cursor into frame coordinates, or None if off-frame.

        Returning an out-of-frame position as though it were valid is worse than
        returning nothing. With a secondary monitor to the left of the primary,
        a cursor sitting on the secondary maps to a negative x on the primary's
        frame, and the agent then aims at coordinates that do not exist in the
        image it is looking at.
        """
        cx, cy = cursor_abs
        if not (mon.left <= cx < mon.left + mon.width):
            return None
        if not (mon.top <= cy < mon.top + mon.height):
            return None
        return [int(round((cx - mon.left) / sx)), int(round((cy - mon.top) / sy))]

    async def handle_client(self, websocket: ServerConnection) -> None:
        """Handles incoming commands from the MCP gateway over WebSocket."""
        logger.info(f"Client connected from {websocket.remote_address}")

        try:
            async for raw_message in websocket:
                try:
                    payload = json.loads(raw_message)
                except Exception:
                    await websocket.send(
                        json.dumps({"status": "error", "message": "Malformed JSON payload"})
                    )
                    continue

                req_id = payload.get("id", "none")
                token = payload.get("token")
                action = payload.get("action")
                params = payload.get("params", {})

                # Validate session token
                if token != self.auth_token:
                    await websocket.send(
                        json.dumps({
                            "id": req_id,
                            "status": "unauthorized",
                            "message": "Invalid authentication token.",
                        })
                    )
                    continue

                self._learn_host_pid(payload.get("host_pid"))

                response = await self.dispatch_action(action, params)
                response["id"] = req_id
                await websocket.send(json.dumps(response))

        except websockets.exceptions.ConnectionClosed:
            logger.info("Client disconnected.")
        except Exception as exc:
            logger.error(f"Unexpected connection handler error: {exc}")

    async def dispatch_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        """Serializes input-queue actions, then dispatches.

        Read-only actions bypass the lock: a host may legitimately want a fresh
        screenshot or a tree inspection while a click is still in flight, and
        blocking that would make the observer blind exactly when it matters.

        Every action is traced, including read-only ones and including refusals. A
        trace that only recorded mutations would hide the observations that led to
        them, which is the part an investigation actually needs.
        """
        started = time.monotonic()
        if action in NON_INPUT_ACTIONS:
            resp = await self._dispatch(action, params)
        else:
            async with self._input_lock:
                resp = await self._dispatch(action, params)
        level = resp.pop("_risk", None) if isinstance(resp, dict) else None
        # PLAN 3.6: whether the screen changed, attached to every action that captured a
        # frame in order to report on one. Added here rather than in three response
        # builders so the three cannot drift apart, which is how a field ends up present
        # in one action's answer and missing from the other two.
        if action in FRAME_CHANGE_ACTIONS and isinstance(resp, dict) \
                and resp.get("status") == "ok":
            resp.setdefault("data", {})["screen_change"] = self._change_signal()
        resp = self._annotate_session(resp)
        try:
            self._record_trace(action, params, resp, time.monotonic() - started, level)
        except Exception as exc:  # pragma: no cover - tracing must never break an action
            logger.debug("trace record failed: %s", exc)
        return resp

    def _change_signal(self) -> dict[str, Any]:
        """Whether the screen changed, from whichever stabilisation path ran.

        The two paths report differently and both are honest about it. The event path
        counts content changes and has no pixel figure; the frame path has a perceptual
        difference and no event count. Publishing one shape with the other's field
        silently null would hide which measurement the caller is actually looking at.

        ``changed=None`` means the screen was not compared at all, which is a different
        claim from ``changed=False``.
        """
        v = getattr(self, "vision", None)
        if v is None:
            # A missing field must not break the response it decorates. The action
            # already happened and its own result is the important part; losing a
            # diagnostic to an AttributeError would be the worse failure.
            return {"changed": None, "source": "unavailable", "diff": None,
                    "events": None, "stabilization_ms": 0.0}
        return {
            "changed": v.last_changed,
            "source": v.last_change_source or v.last_stabilization,
            "diff": v.last_diff,
            "events": v.last_events_seen,
            "stabilization_ms": round(v.last_stabilization_ms, 1),
        }

    @staticmethod
    def _annotate_session(resp: dict[str, Any]) -> dict[str, Any]:
        """Attaches workstation lock state to every successful response.

        A locked workstation is the single most misleading state to hide: screen
        capture still succeeds and returns the lock screen, so the agent sees a
        PIN prompt with no indication that it is not looking at the target
        application at all. It then either reports the app closed or tries to
        interact with a session that is not accepting input.

        Measured live: with the session locked, get_screen_state returned a
        normal-looking frame of the lock screen and nothing else was different.
        """
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            return resp

        info = session_state.session_state()
        data = resp.setdefault("data", {})
        data["session"] = {"locked": info["locked"], "state": info["state"]}
        # describe takes the dict rather than re-querying: describe_state would run
        # the same WTS call a second time on every successful response.
        note = session_state.describe(info)
        if note:
            data["session_warning"] = note
        return resp

    async def _action_get_cursor_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pointer shape plus caret position, read without touching the cursor.

        Two facts no screenshot provides. The shape says what the thing under the pointer
        accepts -- an I-beam means text, a hand means clickable, "no" means the action
        would be refused -- and it says so before anything is typed or clicked. The caret
        rectangle says where text will actually land, which is a different question from
        where the pointer is: a field can hold focus and a blinking caret while the
        pointer sits anywhere else on screen.

        Observation only, so it holds no input lock and works while a human has the
        machine.
        """
        shape = await asyncio.to_thread(input_controller.get_cursor_shape)
        caret = await asyncio.to_thread(input_controller.get_caret_info)
        return {
            "status": "ok",
            "data": {
                "cursor": shape,
                "caret": caret,
                "message": _describe_cursor(shape, caret),
            },
        }

    async def _action_hold_key(self, params: dict[str, Any]) -> dict[str, Any]:
        """Holds a key combination down for a given duration, then releases it.

        Class A: it occupies the session keyboard, so physical input interrupts it. The
        release happens either way -- see InputController.hold_key.
        """
        hotkey = params.get("hotkey")
        duration = params.get("duration_ms", 500)
        if not hotkey or not isinstance(hotkey, str):
            return {"status": "error",
                    "message": "hold_key требует строку 'hotkey'; клавиши НЕ отправлены."}
        try:
            duration_ms = int(duration)
        except (TypeError, ValueError):
            return {"status": "error",
                    "message": (f"duration_ms должно быть целым числом, получено "
                                f"{duration!r}; клавиши НЕ отправлены.")}

        fg_hwnd = await asyncio.to_thread(host_guard.foreground_window)
        fg_pid = (await asyncio.to_thread(host_guard.pid_of_window, fg_hwnd)
                  if fg_hwnd else None)
        app = self._app_context(fg_pid, fg_hwnd)
        # Classified as a hotkey rather than as an unknown verb, and against the focused
        # application: holding Enter for a second in a messenger is the send action, and
        # the level has to say so or the batch policy would treat it as reversible.
        level = self._risk_of("hotkey", verb=str(hotkey), app=app)
        if (refusal := self._host_refusal(fg_pid, bool(params.get("allow_host_input")),
                                          f"клавиши {hotkey!r} в {app or 'фокусе'}",
                                          "hold_key")) is not None:
            return refusal

        gate = await self._require_physical_confirmation(
            level, f"удержание {hotkey!r} в приложении {app or '(не определено)'}")
        if gate is not None:
            gate["_risk"] = level
            return gate

        since_tick = event_waiter.tick_now()
        self.input_ctrl.set_state(AutopilotState.AI_ACTIVE)
        await asyncio.to_thread(self.input_ctrl.hold_key, hotkey, duration_ms)
        await self._flash_foreground(level.level, "hold_key")

        cursor_abs = self.input_ctrl.get_cursor_pos()
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=params.get("monitor_index"),
            cursor_pos=cursor_abs,
            wait_stabilization=True,
            show_grid=params.get("show_grid", False),
            image_width=params.get("image_width"),
            since_tick=since_tick,
        )
        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "_risk": level,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                risk_level=level.level,
                risk_reason=level.reason,
                hotkey=hotkey,
                held_ms=min(duration_ms, config.HOLD_KEY_MAX_MS),
                capped=duration_ms > config.HOLD_KEY_MAX_MS,
                message=(f"Клавиши {hotkey!r} удержаны "
                         f"{min(duration_ms, config.HOLD_KEY_MAX_MS)} мс и отпущены."),
            ),
        }

    async def _action_wait(self, params: dict[str, Any]) -> dict[str, Any]:
        """Waits a bounded time and returns a fresh frame.

        Deliberately capped and deliberately dull. The condition-based waits
        (wait_for_event, wait_for_text, wait_terminal) are cheaper and more reliable,
        because they return as soon as the thing happens instead of after a guessed
        duration; this exists for the case where there is no observable condition -- a
        known server-side delay, a rate limit, a fixed animation.
        """
        raw = params.get("duration_ms", 1000)
        try:
            duration_ms = int(raw)
        except (TypeError, ValueError):
            return {"status": "error",
                    "message": f"duration_ms должно быть целым числом, получено {raw!r}."}
        if duration_ms < 0:
            return {"status": "error",
                    "message": f"Длительность ожидания не может быть отрицательной "
                               f"(получено {duration_ms})."}
        capped = min(duration_ms, config.WAIT_MAX_MS)
        if capped:
            await asyncio.sleep(capped / 1000.0)

        crop, err, meta = self._resolve_crop(
            params.get("monitor_index"), params.get("crop"), params.get("image_width"))
        if err is not None:
            return err

        cursor_abs = self.input_ctrl.get_cursor_pos()
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=params.get("monitor_index"),
            cursor_pos=cursor_abs,
            # No stabilization wait on top of an explicit wait: the caller asked for a
            # duration, and adding an unbounded quiet-window search to it would make the
            # result depend on desktop activity the caller did not ask about.
            wait_stabilization=False,
            show_grid=params.get("show_grid", False),
            image_width=params.get("image_width"),
            crop=crop,
        )
        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                waited_ms=capped,
                requested_ms=duration_ms,
                capped=duration_ms > capped,
                **({"crop": meta} if meta else {}),
                message=(f"Ожидание {capped} мс завершено."
                         + (f" Запрошено {duration_ms} мс, ограничено до {capped} мс "
                            f"(предел WAIT_MAX_MS)."
                            if duration_ms > capped else "")),
            ),
        }

    # ------------------------------------------------------ event waiting
    def _event_quiescence(self, since_tick: int, quiet_ms: float,
                          timeout_s: float) -> Any:
        """Blocks until the UI's event stream has been quiet, for capture_screen.

        Called from a worker thread inside ``asyncio.to_thread``, so blocking here does
        not stall the event loop. Starts the watcher lazily: importing this module must
        not spawn a thread, and a daemon that only ever reads the tree should not pay
        for a system-wide hook.

        Returns None when the watcher cannot be used. VisionEngine treats that as
        "fall back to frame differencing", which is the required behaviour: a silent
        event stream must degrade to the path that was working, not to a frame captured
        mid-animation.
        """
        if not config.EVENT_WATCHER_ENABLED:
            return None
        w = event_waiter.watcher()
        if not w.running:
            err = w.start()
            if err:
                logger.warning("event watcher unavailable (%s); stabilising by frames",
                               err)
                return None
        try:
            # QUIESCENT_EVENTS rather than every ingested kind: LOCATIONCHANGE fires on
            # pointer movement, so counting it means a live desktop is never quiet and
            # the wait runs to its timeout. Measured at 2359 ms for quiet_ms=200 against
            # 406 ms for frame differencing on the same screen.
            return w.wait_for_quiescence(since_tick=since_tick, quiet_ms=quiet_ms,
                                         timeout_s=timeout_s,
                                         events=event_waiter.QUIESCENT_EVENTS)
        except Exception as exc:
            logger.warning("event quiescence failed (%s); stabilising by frames", exc)
            return None

    async def _action_wait_for_event(self, params: dict[str, Any]) -> dict[str, Any]:
        """Waits for a UI event instead of polling frames or sleeping.

        Two modes, and they answer different questions. ``condition`` or ``events``
        waits for something to happen; ``quiet_ms`` waits for the interface to stop
        changing. Asking for the wrong one is a design error rather than a runtime one,
        so both are reported distinctly.

        The wait is anchored to a tick, not to "now". Defaulting to the current time
        would make every call return immediately on whatever is already buffered, which
        is the stale-backlog failure the watcher exists to prevent.
        """
        timeout_s = float(params.get("timeout_s") or 30.0)
        quiet_ms = params.get("quiet_ms")
        handle = params.get("hwnd")
        if not handle and (params.get("window_title") or params.get("class_name")):
            handle, _how = await self._resolve_target(params)
            if handle is None:
                return {"status": "error",
                        "message": "Цель для wait_for_event не разрешилась."}

        if not config.EVENT_WATCHER_ENABLED:
            return {
                "status": "error",
                "message": ("Наблюдатель событий отключён (EVENT_WATCHER_ENABLED). "
                            "Ожидание по событию недоступно; используйте wait_for_text "
                            "или повторное наблюдение."),
            }
        w = event_waiter.watcher()
        if not w.running:
            err = w.start()
            if err:
                return {"status": "error",
                        "message": f"Наблюдатель событий не запустился: {err}"}

        # Anchor: an explicit tick, or "just before this call". Both are chosen by the
        # caller or by this function; neither reaches into the buffer unfiltered.
        since = params.get("since_tick")
        since = int(since) if since is not None else event_waiter.tick_now()

        events: frozenset[int] | None = None
        condition = params.get("condition")
        if condition:
            if condition not in event_waiter.CONDITIONS:
                return {
                    "status": "error",
                    "message": (f"Неизвестное условие {condition!r}. Допустимо: "
                                f"{', '.join(sorted(event_waiter.CONDITIONS))}."),
                }
            events = event_waiter.CONDITIONS[condition]
        elif params.get("events"):
            events = frozenset(int(e) for e in params["events"])

        if quiet_ms is not None:
            mode = "quiescence"
            waiter = w.wait_for_quiescence
            args = (since, handle or 0, float(quiet_ms), timeout_s)
        else:
            mode = "event"
            waiter = w.wait_for_event
            args = (since, handle or 0, events, timeout_s)

        try:
            res = await asyncio.to_thread(waiter, *args)
        except Exception as exc:
            # A broken pump must not take the action down with it. The caller asked to
            # wait, not to have the daemon fail, and "the watcher died" is a different
            # thing to report from "the condition was not met".
            logger.warning("wait_for_event failed: %s", exc)
            return {
                "status": "error",
                "message": (f"Наблюдатель событий не смог выполнить ожидание: {exc}. "
                            "Повторите как wait_for_text или повторное наблюдение."),
            }

        stats = w.snapshot_stats()
        data = {
            "mode": mode,
            "matched": res.matched,
            "elapsed_ms": round(res.elapsed_ms, 1),
            "events_seen": res.waited_events,
            "discarded_stale": res.discarded_stale,
            "quiescent_ms": res.quiescent_ms,
            "since_tick": since,
            "watcher": {"delivered": stats.delivered, "buffer": stats.buffer_len,
                        "hook": stats.hook},
        }
        if res.event is not None:
            data["event"] = {"kind": res.event.name, "code": res.event.event,
                             "hwnd": res.event.hwnd, "tick": res.event.tick}
        if res.matched:
            data["message"] = (
                f"Событие наступило через {res.elapsed_ms:.0f} мс"
                if mode == "event" else
                f"Интерфейс успокоился через {res.elapsed_ms:.0f} мс "
                f"(тишина {res.quiescent_ms:.0f} мс)")
            return {"status": "ok", "data": data}

        data["message"] = res.error or (
            f"Событие не наступило за {timeout_s:.1f} с; "
            f"увидено {res.waited_events}, отброшено устаревших {res.discarded_stale}")
        # A timeout is a normal outcome of waiting, not a daemon fault, so it stays
        # status "ok" with matched=false. Returning "error" would push the caller to
        # treat an ordinary "nothing happened" as a broken tool.
        return {"status": "ok", "data": data}

    # ------------------------------------------------------------- batching
    async def _action_execute_batch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Runs a sequence of Class B steps and returns one observation at the end.

        Steps go through `_action_element_action` and `_action_window_action` rather than
        through the verb tables directly, so every step gets the same host guard, the
        same risk classification and the same dry_run path a single action would. A
        batch that re-implemented any of those would be a second, weaker copy of the
        safety layer, and the gap between the two is where the harm in ADR-0004 lives.

        Classification happens *before* execution when the stop mode allows stopping on
        risk. That costs a second path walk per step, which is why it is skipped when
        the caller only asked to stop on failure: reading the level off the result is
        free, but by then the step has already run.

        Returns the full state either way -- which steps ran, which stopped the batch,
        what each element resolved to -- because a batch that only reports the failure
        leaves the caller unable to tell how far it got.
        """
        steps = params.get("steps")
        if not isinstance(steps, list) or not steps:
            return {"status": "error",
                    "message": "Пустой или некорректный steps: нужен непустой список."}
        if len(steps) > MAX_BATCH_STEPS:
            return {
                "status": "error",
                "message": (f"Пакет из {len(steps)} шагов превышает предел "
                            f"{MAX_BATCH_STEPS}. Разбейте на несколько вызовов."),
            }
        stop_on = str(params.get("stop_on") or "both")
        if stop_on not in BATCH_STOP_MODES:
            return {
                "status": "error",
                "message": (f"Неизвестный stop_on {stop_on!r}. Допустимо: "
                            f"{', '.join(sorted(BATCH_STOP_MODES))}. Значения 'never' "
                            f"нет намеренно: оно исполнило бы необратимый шаг внутри "
                            f"пакета без возможности остановиться."),
            }

        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        stop_on_failure = stop_on in ("failure", "both")
        stop_on_risk = stop_on in ("high_risk", "both")
        # Tick before the first step, so the single observation at the end stabilises
        # against changes the batch caused rather than against whatever was already
        # happening when the frame was captured.
        since_tick = event_waiter.tick_now()

        results: list[dict[str, Any]] = []
        stopped_at: int | None = None
        stop_reason = ""
        # Counted separately from len(results): a step that ran and failed to verify is
        # still a step that ran, and a step stopped before execution is not. One counter
        # for both would make "executed" ambiguous in exactly the case the caller needs
        # to reason about -- how much of the batch actually happened.
        dispatched = 0
        succeeded = 0

        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                stopped_at, stop_reason = index, f"шаг {index} не является объектом"
                break
            kind = str(step.get("kind") or "element")
            if kind not in BATCH_STEP_KINDS:
                stopped_at = index
                stop_reason = (
                    f"шаг {index}: kind {kind!r} не пакетируется. Допустимо "
                    f"{', '.join(sorted(BATCH_STEP_KINDS))}. Действия Класса A "
                    f"(mouse_action, keyboard_action, scroll_screen) требуют одной "
                    f"транзакции захвата канала ввода на пакет, а она опирается на "
                    f"BlockInput, который по замеру S9 недоступен из неповышенного "
                    f"процесса.")
                break

            # --- pre-flight assertion (PLAN 4.2)
            check = step.get("assert")
            if check is not None:
                bad = await self._batch_preflight(handle, check, index)
                if bad is not None:
                    results.append(bad)
                    stopped_at = index
                    stop_reason = (f"шаг {index}: предполётная проверка не совпала с "
                                   f"объявленным; пакет прерван до исполнения")
                    break

            base = {"hwnd": handle, "window_title": None, "class_name": None,
                    "allow_host_input": bool(step.get("allow_host_input", False))}

            # --- classify before executing, but only when it can still stop the batch
            level = None
            if stop_on_risk:
                dry = await self._run_batch_step(kind, step, base, dry_run=True)
                level = dry.get("_risk")
                if dry.get("status") == "refused":
                    results.append({"index": index, "kind": kind, "status": "refused",
                                    "message": dry.get("message", "")})
                    stopped_at = index
                    stop_reason = f"шаг {index}: отказ слоя безопасности"
                    break
                if level is not None and not level.batchable:
                    results.append({
                        "index": index, "kind": kind, "status": "stopped_before",
                        "risk_level": level.level, "risk_reason": level.reason,
                        "resolved_name": (dry.get("data") or {}).get("resolved_name", ""),
                        "message": (f"шаг не исполнен: уровень {level.level} "
                                    f"({level.reason}) не пакетируется"),
                    })
                    stopped_at = index
                    stop_reason = (f"шаг {index}: уровень риска {level.level} "
                                   f"остановил пакет до исполнения")
                    break

            res = await self._run_batch_step(kind, step, base, dry_run=False)
            dispatched += 1
            if level is None:
                level = res.pop("_risk", None)
            data = res.get("data") or {}
            ok = bool(data.get("ok"))
            verified = data.get("verified")
            entry = {
                "index": index, "kind": kind,
                "action": data.get("action") or step.get("action"),
                "path": data.get("path") or step.get("path"),
                "status": res.get("status"),
                "ok": ok,
                "verified": verified,
                "risk_level": getattr(level, "level", ""),
                "resolved_name": data.get("resolved_name", ""),
                "message": res.get("message") or data.get("message", ""),
            }
            if res.get("status") == "refused":
                entry["status"] = "refused"
                entry["guard"] = res.get("guard", "")
            results.append(entry)
            if ok and verified is not False and res.get("status") != "refused":
                succeeded += 1

            if res.get("status") == "refused":
                stopped_at = index
                stop_reason = f"шаг {index}: отказ слоя безопасности"
                break
            if stop_on_failure and (not ok or verified is False):
                stopped_at = index
                stop_reason = (f"шаг {index} не подтверждён"
                               if verified is False else
                               f"шаг {index} не выполнен")
                break

        out: dict[str, Any] = {
            "status": "ok",
            "data": {
                "steps_total": len(steps),
                "steps_reported": len(results),
                "executed": dispatched,
                "succeeded": succeeded,
                "stopped_at": stopped_at,
                "stop_reason": stop_reason,
                "complete": stopped_at is None,
                "handle": handle,
                "resolution": how,
                "stop_on": stop_on,
                "results": results,
                "message": (
                    f"Пакет исполнен полностью: {dispatched} из {len(steps)} шагов, "
                    f"подтверждено {succeeded}."
                    if stopped_at is None else
                    f"Пакет остановлен на шаге {stopped_at} из {len(steps)}: "
                    f"{stop_reason}. Исполнено {dispatched}, подтверждено {succeeded}."),
            },
        }
        if params.get("observe_at_end", True):
            frame = await self._batch_observation(params, since_tick)
            out["data"].update(frame)
        return out

    async def _run_batch_step(self, kind: str, step: dict[str, Any],
                              base: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        """Dispatches one step through the same handler a single action would use."""
        payload = {**base, **{k: v for k, v in step.items()
                              if k not in ("kind", "assert")}, "dry_run": dry_run}
        if kind == "window":
            return await self._action_window_action(payload)
        return await self._action_element_action(payload)

    async def _batch_preflight(self, handle: int, check: Any,
                               index: int) -> dict[str, Any] | None:
        """Reads the actual target state and compares it with what was declared.

        Returns a result entry when the check fails, None when it passes. Both the
        declared and the actual value come back, because "the assertion failed" without
        the two strings leaves the caller unable to tell a stale path from a genuinely
        wrong recipient -- and those need opposite responses.
        """
        if not isinstance(check, dict):
            return {"index": index, "status": "preflight_error", "ok": False,
                    "message": "assert должен быть объектом с path и ожиданием"}
        path = check.get("path")
        if not path:
            return {"index": index, "status": "preflight_error", "ok": False,
                    "message": "assert.path обязателен: сверять нечего без адреса"}
        identity = await asyncio.to_thread(self.uia.node_identity, handle, str(path))
        actual = str((identity or {}).get("name", ""))
        role = str((identity or {}).get("role", ""))
        expected = check.get("name_contains")
        want_exact = check.get("name_equals")
        want_role = check.get("role")
        failures = []
        if expected is not None and str(expected).lower() not in actual.lower():
            failures.append(f"имя не содержит {expected!r}")
        if want_exact is not None and actual != str(want_exact):
            failures.append(f"имя не равно {want_exact!r}")
        if want_role and str(want_role).lower() not in role.lower():
            failures.append(f"роль не содержит {want_role!r}")
        if not failures:
            return None
        return {
            "index": index, "status": "preflight_mismatch", "ok": False, "verified": False,
            "path": str(path), "actual": actual,
            "expected_contains": expected, "expected_equals": want_exact,
            "role": role,
            "message": (f"Предполётная проверка: {'; '.join(failures)}. "
                        f"Прочитано имя {actual!r}, роль {role or '?'}. Шаг не исполнен."),
        }

    async def _batch_observation(self, params: dict[str, Any],
                                 since_tick: int) -> dict[str, Any]:
        """One frame for the whole batch, not one per step."""
        try:
            cursor_abs = self.input_ctrl.get_cursor_pos()
            encoded, w, h, sx, sy, mon = await asyncio.to_thread(
                self.vision.capture_screen,
                monitor_index=params.get("monitor_index"),
                cursor_pos=cursor_abs,
                wait_stabilization=True,
                image_width=params.get("image_width"),
                since_tick=since_tick,
            )
            return self._frame_block(
                encoded, w, h, sx, sy, mon, cursor_abs,
                stabilization=self.vision.last_stabilization,
                stabilization_ms=round(self.vision.last_stabilization_ms, 1),
            )
        except Exception as exc:
            # A failed observation must not erase the record of what the batch did. The
            # steps already ran; losing their outcomes would be worse than losing a
            # frame, and the caller can re-observe.
            logger.warning("batch observation failed: %s", exc)
            return {"screenshot": None, "observation_error": str(exc)}

    # ------------------------------------------------------ safety layer
    # ADR-0004. Three things that must happen around every mutating action:
    # refuse input into the host's own process tree, classify the resolved target
    # rather than the stated intent, and record both outcomes in the trace.

    def _learn_host_pid(self, pid: Any) -> None:
        """Builds the protected process set from the gateway's own PID.

        Done here rather than trusting a PID list from the client: the client says
        who it is, the daemon walks the tree itself. A list could be incomplete, and
        an incomplete list is a guard with holes that looks like a guard.
        """
        if self.host_tree is not None:
            return
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return
        if pid <= 0:
            return
        self.host_tree = host_guard.build_host_tree(pid)
        logger.info(
            "Host process tree armed: pid=%s ancestors=%s protected=%d%s",
            pid, [self.host_tree.names.get(p, p) for p in self.host_tree.ancestors],
            len(self.host_tree.pids),
            " (TRUNCATED)" if self.host_tree.truncated else "",
        )
        if self.host_tree.error:
            logger.warning("Host tree unusable, guard fails closed: %s",
                           self.host_tree.error)

    def _host_refusal(self, pid: int | None, allow: bool, what: str,
                      action: str) -> dict[str, Any] | None:
        """Refuses input into the host's own process tree, or returns None to allow.

        Fails closed in every direction, including the one that is easy to get
        wrong: a gateway that never sent its PID gets a refusal, not a permissive
        guard. Refusing is diagnosable; silently allowing input into the window that
        renders the conversation is not, and the result is text the agent then reads
        back as user input.
        """
        if not config.HOST_GUARD_ENABLED:
            return None
        if allow:
            # Only tools that address a window explicitly can pass this. Coordinate
            # actions never do: nothing in such a request says what it will land on.
            self.audit.record(audit.TraceRecord(
                action=action, kind="host_override", target=what,
                message="ввод в дерево процессов хоста разрешён явно",
                klass=audit.CLASS_B, ok=True, verified=None))
            return None
        if self.host_tree is None:
            return {
                "status": "refused",
                "guard": "host_process_tree",
                "message": (
                    "Защита дерева процессов хоста не вооружена: шлюз не передал "
                    "host_pid. Действие не выполнено. Отказ намеренный -- разрешить "
                    "ввод, не зная, какое окно принадлежит хосту, значило бы открыть "
                    "ровно тот путь, которым агент печатает в собственный чат."
                ),
            }
        if not self.host_tree.blocks(pid):
            return None
        return {
            "status": "refused",
            "guard": "host_process_tree",
            "message": (
                f"Отказано: цель ({self.host_tree.describe(pid)}) принадлежит дереву "
                "процессов хоста, который управляет этой сессией. Ввод туда не "
                f"выполнен. Защищённые PID: {len(self.host_tree.pids)}."
            ),
            "protected": sorted(self.host_tree.pids)[:32],
        }

    @staticmethod
    def _risk_of(kind: str, verb: str = "", control_name: str = "",
                 app: str = "") -> risk.Risk:
        """Classifies one action against config.CRITICAL_APPS."""
        if kind == "element":
            return risk.classify_action(verb, control_name=control_name, app=app,
                                        critical_apps=config.CRITICAL_APPS)
        if kind == "hotkey":
            return risk.classify_hotkey(verb, app=app,
                                        critical_apps=config.CRITICAL_APPS)
        return risk.classify_click(app=app, critical_apps=config.CRITICAL_APPS)

    def _app_context(self, pid: int | None, hwnd: int | None = None) -> str:
        """Process name plus window caption used for sensitive-app matching."""
        name = ""
        if self.host_tree is not None and pid:
            name = self.host_tree.names.get(pid, "")
        title = host_guard.window_title(hwnd) if hwnd else ""
        if name and title:
            return title if name.casefold() in title.casefold() else f"{name} — {title}"
        return name or title

    async def _require_physical_confirmation(self, level: risk.Risk,
                                             description: str) -> dict[str, Any] | None:
        """Holds a sensitive action until the operator presses Ctrl+Alt+Enter.

        The approval is not inferred from the conversation, from a tool parameter or
        from the agent's own injected keystrokes. It comes from the low-level keyboard
        hook, is bound to this one request, and is cleared in ``finally`` so a timeout
        cannot leave an armed approval for the next action.

        Returns a refusal/interruption envelope when the action must not run, or None
        when the operator approved it. A timeout is `refused`, not `error`: no action
        failed, the policy simply did not receive its separate approval.
        """
        if not config.SENSITIVE_CONFIRMATION_ENABLED:
            return None
        if not level.critical_app:
            return None

        timeout_s = max(0.1, float(config.SENSITIVE_CONFIRMATION_TIMEOUT_S))
        hotkey = config.SENSITIVE_CONFIRMATION_HOTKEY
        shown = f"{description}; {hotkey}, {timeout_s:g} с"
        try:
            request = self.input_ctrl.request_physical_confirmation(shown)
        except Exception as exc:
            logger.error("Cannot arm physical confirmation: %s", exc)
            return {
                "status": "refused",
                "guard": "physical_confirmation",
                "sensitive_app": level.app,
                "message": (
                    "Не удалось включить физическое подтверждение; чувствительное "
                    f"действие не выполнено. Причина: {exc}"
                ),
            }

        try:
            try:
                self.overlay.sig_confirmation_request.emit(shown, int(timeout_s + 0.999))
            except Exception as exc:  # presentation must not approve or refuse by itself
                logger.debug("confirmation prompt failed: %s", exc)
            self.audit.record(audit.TraceRecord(
                action="physical_confirmation", kind="request", target=description,
                level=level.level, status="pending",
                message=f"ожидается {hotkey} в течение {timeout_s:g} с"))

            approved = await asyncio.to_thread(request.event.wait, timeout_s)
            state = getattr(self.input_ctrl, "state", None)
            if approved and state == AutopilotState.USER_OVERRIDE:
                outcome = "interrupted"
            else:
                outcome = "confirmed" if approved else "timeout"
        finally:
            self.input_ctrl.cancel_physical_confirmation(request)
            try:
                self.overlay.sig_confirmation_clear.emit()
            except Exception as exc:  # pragma: no cover - presentation must not fail actions
                logger.debug("confirmation clear failed: %s", exc)

        self.audit.record(audit.TraceRecord(
            action="physical_confirmation", kind=outcome, target=description,
            level=level.level, ok=(outcome == "confirmed"), status=outcome))
        if outcome == "confirmed":
            return None
        if outcome == "interrupted":
            return {"status": "interrupted", "state": AutopilotState.USER_OVERRIDE.value,
                    "message": pause_message()}
        return {
            "status": "refused",
            "guard": "physical_confirmation",
            "sensitive_app": level.app,
            "message": (
                f"Физическое подтверждение не получено за {timeout_s:g} с. "
                f"Чувствительное действие не выполнено: нажмите {hotkey}, "
                "когда демон покажет запрос на HUD, и повторите вызов."
            ),
        }

    def _record_trace(self, action: str, params: dict[str, Any],
                      resp: dict[str, Any], elapsed_s: float,
                      level: risk.Risk | None = None) -> None:
        """Writes one trace record from whatever the response actually carries.

        Reads fields rather than requiring each action to build a record: the
        response envelope already holds ok/verified/status/message, and a second
        source of truth for the same facts is how a trace starts disagreeing with
        what was returned.
        """
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        target = params.get("path") or params.get("hwnd") or ""
        if not target:
            x, y = params.get("x"), params.get("y")
            if x is not None and y is not None:
                target = f"{x},{y}"
        frame_after = data.get("screenshot")
        rec = audit.TraceRecord(
            action=action,
            klass=(audit.CLASS_B if action in ("element_action", "window_action",
                                               "write_terminal", "read_terminal")
                   else audit.CLASS_A if action in ("mouse_action", "keyboard_action",
                                                    "scroll_screen") else ""),
            target=str(target),
            element=str(data.get("path") or ""),
            level=(level.level if level else ""),
            ok=resp.get("ok", data.get("ok")),
            verified=data.get("verified", resp.get("verified")),
            status=str(resp.get("status", "")),
            message=str(resp.get("message") or data.get("message") or ""),
            # Hashed from the base64 the response already carries, not from decoded
            # bytes: decoding every frame just to hash it would cost more than the
            # record is worth, and the digest only has to correlate records.
            frame_after=(audit.frame_hash(frame_after.encode("utf-8"))
                         if isinstance(frame_after, str) else None),
            elapsed_ms=elapsed_s * 1000.0,
            extra=({"guard": resp["guard"]} if resp.get("guard") else {}),
        )
        self.audit.record(rec)

    async def _dispatch(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        """Dispatches and executes requested tool action."""
        current_state = self.input_ctrl.state

        # Immediate return if user override is active. Read-only actions stay
        # available so the agent can still observe and re-plan while paused.
        if current_state == AutopilotState.USER_OVERRIDE and action not in NON_INPUT_ACTIONS:
            return {
                "status": "interrupted",
                "state": current_state.value,
                "message": pause_message(),
            }

        try:
            if action == "take_control":
                return await self._action_take_control(params)
            elif action == "release_control":
                return await self._action_release_control()
            elif action == "get_screen_state":
                return await self._action_get_screen_state(params)
            elif action == "mouse_action":
                return await self._action_mouse_action(params)
            elif action == "keyboard_action":
                return await self._action_keyboard_action(params)
            elif action == "scroll_screen":
                return await self._action_scroll_screen(params)
            elif action == "list_windows_and_monitors":
                return await self._action_list_windows_and_monitors()
            elif action == "get_ui_elements":
                return await self._action_get_ui_elements(params)
            elif action == "probe_target":
                return await self._action_probe_target(params)
            elif action == "get_snapshot":
                return await self._action_get_snapshot(params)
            elif action == "find_element":
                return await self._action_find_element(params)
            elif action == "find_and_act":
                return await self._action_find_and_act(params)
            elif action == "launch_app":
                return await self._action_launch_app(params)
            elif action == "attach_window":
                return await self._action_attach_window(params)
            elif action == "get_attached_window":
                return self._action_get_attached_window()
            elif action == "detach_window":
                return self._action_detach_window()
            elif action == "list_app_profiles":
                return self._action_list_app_profiles()
            elif action == "get_app_profile":
                return await self._action_get_app_profile(params)
            elif action == "remember_task":
                return await self._action_remember_task(params)
            elif action == "recall_task":
                return await self._action_recall_task(params)
            elif action == "forget_task":
                return self._action_forget_task(params)
            elif action == "list_tasks":
                return self._action_list_tasks()
            elif action == "browser_landmarks":
                return await self._action_browser_landmarks(params)
            elif action == "browser_page_context":
                return await self._action_browser_page_context(params)
            elif action == "resolve_clickable":
                return await self._action_resolve_clickable(params)
            elif action == "element_action":
                return await self._action_element_action(params)
            elif action == "window_action":
                return await self._action_window_action(params)
            elif action == "read_terminal":
                return await self._action_read_terminal(params)
            elif action == "write_terminal":
                return await self._action_write_terminal(params)
            elif action == "wait_terminal":
                return await self._action_wait_terminal(params)
            elif action == "read_screen_text":
                return await self._action_read_screen_text(params)
            elif action == "find_text_on_screen":
                return await self._action_find_text_on_screen(params)
            elif action == "find_text_context":
                return await self._action_find_text_context(params)
            elif action == "wait_for_text":
                return await self._action_wait_for_text(params)
            elif action == "wait_for_event":
                return await self._action_wait_for_event(params)
            elif action == "get_cursor_state":
                return await self._action_get_cursor_state(params)
            elif action == "hold_key":
                return await self._action_hold_key(params)
            elif action == "wait":
                return await self._action_wait(params)
            elif action == "execute_batch":
                # Mutates application state, so it is deliberately absent from
                # NON_INPUT_ACTIONS: it takes the input lock and stays blocked during
                # USER_OVERRIDE, exactly like the single-step verbs it batches.
                return await self._action_execute_batch(params)
            elif action == "execute_input_sequence":
                # One input lock for the whole sequence, but no OS-level transaction:
                # the response says so. Each step still goes through the same guard as
                # its single-action counterpart.
                return await self._action_execute_input_sequence(params)
            elif action == "hud_state":
                return await self._action_hud_state()
            elif action == "reset_override":
                self.input_ctrl.reset_override()
                return {"status": "ok", "state": self.input_ctrl.state.value}
            else:
                return {"status": "error", "message": f"Unknown action: {action}"}

        except InterruptedByUserError as exc:
            logger.warning(f"Operation interrupted by user activity: {exc}")
            return {
                "status": "interrupted",
                "state": AutopilotState.USER_OVERRIDE.value,
                "message": pause_message(),
            }
        except ScreenCaptureError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception as exc:
            logger.error(f"Error while dispatching action {action}: {exc}", exc_info=True)
            return {"status": "error", "message": str(exc)}

    async def idle_resume_loop(self) -> None:
        """Polls for user stillness and releases USER_OVERRIDE on its own.

        Runs for the daemon's lifetime. The check is cheap -- one GetLastInputInfo
        call -- and only acts while paused, so the steady-state cost is a timer tick
        every half second.

        Released here rather than inside the hook callback, because the hook only
        fires on input: a human who stops touching the machine produces no event at
        all, so nothing inside the hook could ever notice the stillness.
        """
        if config.IDLE_RESUME_SECONDS <= 0:
            logger.info("USER_OVERRIDE auto-release disabled (IDLE_RESUME_SECONDS=0); "
                        "only an explicit reset or Ctrl+Alt+Space resumes.")
            return
        logger.info(
            f"USER_OVERRIDE auto-release armed at {config.IDLE_RESUME_SECONDS:g} s "
            f"of user inactivity (poll every {config.IDLE_RESUME_POLL_SECONDS:g} s)."
        )
        while True:
            await asyncio.sleep(config.IDLE_RESUME_POLL_SECONDS)
            try:
                # No manual overlay or tray update here: set_state invokes the
                # _on_input_state_changed callback, which already synchronizes both.
                await asyncio.to_thread(self.input_ctrl.maybe_auto_resume)
            except Exception as exc:  # a failed poll must not kill the loop
                logger.debug(f"idle-resume poll failed: {exc}")
                continue

    async def _action_execute_input_sequence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Runs Class A steps under one input lock and returns one final observation.

        This is not an atomic transaction. S9 measured BlockInput as unavailable from
        a non-elevated process, so the OS can still interleave other input. What is
        guaranteed here is narrower and real: one daemon input-lock acquisition for
        the whole sequence, no screenshot per step, and an immediate stop when a
        human physically takes over.

        Steps go through `_dispatch`, not `dispatch_action`: the latter would try to
        re-acquire the same non-reentrant lock the sequence already holds. `_dispatch`
        still applies the USER_OVERRIDE gate and each verb's own host guard, so the
        safety layer is not bypassed.
        """
        prepared, error = validate_input_sequence(
            params.get("steps"), params.get("monitor_index"), params.get("image_width")
        )
        if error:
            return {"status": "error", "message": error}

        observe = bool(params.get("observe_at_end", True))
        mon_idx = params.get("monitor_index")
        crop, crop_err, crop_meta = self._resolve_crop(
            mon_idx, params.get("crop"), params.get("image_width")
        )
        if crop_err is not None:
            return crop_err

        since_tick = event_waiter.tick_now()
        results: list[dict[str, Any]] = []
        executed = 0
        succeeded = 0
        stopped_at: int | None = None
        stop_reason = ""

        for index, (action, payload) in enumerate(prepared or []):
            # Check between steps as well as inside `_dispatch`: an override that
            # arrives while a previous step is running must stop the rest of the
            # sequence, not merely be reported at the end.
            if self.input_ctrl.state == AutopilotState.USER_OVERRIDE:
                stopped_at = index
                stop_reason = pause_message()
                break

            resp = await self._dispatch(action, payload)
            risk = resp.pop("_risk", None)
            level = getattr(risk, "level", None)
            status = resp.get("status")
            if status != "ok":
                executed += 1
                results.append({
                    "index": index,
                    "kind": payload.get("kind", action),
                    "action": action,
                    "status": status,
                    "risk_level": level,
                    "message": resp.get("message", ""),
                })
                stopped_at = index
                stop_reason = str(resp.get("message") or status)
                break

            executed += 1
            succeeded += 1
            data = resp.get("data") or {}
            results.append({
                "index": index,
                "action": action,
                "status": "ok",
                "risk_level": level,
                "message": data.get("message", ""),
                "cursor_abs": data.get("cursor_abs"),
            })

        if self.input_ctrl.state == AutopilotState.USER_OVERRIDE and stopped_at is None:
            stopped_at = len(prepared or [])
            stop_reason = pause_message()

        data: dict[str, Any] = {
            "message": (f"Последовательность Class A: исполнено {executed} из "
                        f"{len(prepared or [])}, подтверждено отправкой {succeeded}. "
                        "Атомарности нет: BlockInput недоступен, только один захват "
                        "очереди ввода демона."),
            "atomic": False,
            "lock_scope": "sequence",
            "steps_total": len(prepared or []),
            "executed": executed,
            "succeeded": succeeded,
            "stopped_at": stopped_at,
            "stop_reason": stop_reason,
            "results": results,
            "state": self.input_ctrl.state.value,
        }

        if observe:
            cursor_abs = self.input_ctrl.get_cursor_pos()
            encoded, w, h, sx, sy, mon = await asyncio.to_thread(
                self.vision.capture_screen,
                monitor_index=mon_idx,
                cursor_pos=cursor_abs,
                wait_stabilization=True,
                image_width=params.get("image_width"),
                since_tick=since_tick,
                crop=crop,
            )
            data.update(self._frame_block(
                encoded, w, h, sx, sy, mon, cursor_abs,
                **({"crop": crop_meta} if crop_meta else {}),
            ))
        else:
            data["observation"] = "не запрашивалась (observe_at_end=False)"
        return {"status": "ok", "data": data}

    async def _action_take_control(self, params: dict[str, Any]) -> dict[str, Any]:
        """Locks session control to AI, activates persistent HUD neon frame, and returns initial screenshot."""
        mon_idx = params.get("monitor_index")
        show_grid = params.get("show_grid", False)
        # Record whether this re-acquires control from a pause, so the response says
        # so. Taking control back after a human intervened is visible by design --
        # the HUD changes colour and the caller is told -- rather than happening
        # silently under an ordinary "control acquired" message.
        was_paused = self.input_ctrl.state == AutopilotState.USER_OVERRIDE
        self._update_overlay_target(mon_idx)
        # set_state drives the overlay and tray through _on_input_state_changed, so
        # no separate emit is needed here.
        self.input_ctrl.set_state(AutopilotState.AI_ACTIVE)

        cursor_abs = self.input_ctrl.get_cursor_pos()
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=mon_idx,
            cursor_pos=cursor_abs,
            wait_stabilization=False,
            show_grid=show_grid,
            image_width=params.get("image_width"),
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                message=(
                    "Управление возвращено агенту после перехвата пользователем. "
                    f"Рамка HUD снова активна на мониторе {mon.index} ('{mon.name}'). "
                    "Любое физическое движение мыши или нажатие клавиши снова "
                    "приостановит агента."
                    if was_paused else
                    f"Управление захвачено. Рамка HUD активна на мониторе "
                    f"{mon.index} ('{mon.name}')."
                ),
            ),
        }

    async def _action_release_control(self) -> dict[str, Any]:
        """Releases session control back to idle and hides the HUD neon border."""
        self.input_ctrl.set_state(AutopilotState.IDLE)
        self.overlay.sig_set_state.emit(AutopilotState.IDLE.value)
        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": {
                "message": "Управление освобождено. HUD рамка отключена.",
            },
        }

    async def _action_get_screen_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """Captures screen and reports cursor coordinates."""
        mon_idx = params.get("monitor_index")
        show_grid = params.get("show_grid", False)
        self._update_overlay_target(mon_idx)

        crop, err, meta = self._resolve_crop(
            mon_idx, params.get("crop"), params.get("image_width"))
        if err is not None:
            return err

        cursor_abs = self.input_ctrl.get_cursor_pos()
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=mon_idx,
            cursor_pos=cursor_abs,
            wait_stabilization=False,
            show_grid=show_grid,
            image_width=params.get("image_width"),
            crop=crop,
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": self._frame_block(encoded_webp, w, h, sx, sy, mon, cursor_abs,
                                      **({"crop": meta} if meta else {})),
        }

    def _resolve_crop(self, mon_idx: int | None, crop: Any,
                      image_width: int | None) -> tuple[Any, dict[str, Any] | None, Any]:
        """Validates a crop against the frame the capture will produce.

        Returns (normalized crop, error response, metadata for the answer). The
        metadata carries the crop origin in frame coordinates and the full-frame
        scale, because a cropped frame comes back at native resolution with scale
        factors of 1.0: without the origin and the scale the caller cannot convert a
        pixel of the crop into a coordinate mouse_action accepts.
        """
        if crop is None:
            return None, None, None
        frame_w, frame_h = self._frame_size(mon_idx, image_width)
        try:
            norm = vision_engine.validate_crop(crop, frame_w, frame_h)
        except ValueError as exc:
            return None, {"status": "error", "message": str(exc)}, None
        bbox, _mon = self.vision.get_monitor_bounds(mon_idx)
        meta = {
            "frame": list(norm),
            "full_scale": [
                round(bbox["width"] / float(frame_w), 6),
                round(bbox["height"] / float(frame_h), 6),
            ],
            "note": ("кадр возвращён в нативном разрешении области; координата кадра "
                     "= frame[x0,y0] + local / full_scale"),
        }
        return norm, None, meta

    def _frame_block(self, encoded: str, w: int, h: int, sx: float, sy: float,
                     mon: Any, cursor_abs: tuple[int, int],
                     **extra: Any) -> dict[str, Any]:
        """The one shape every frame-returning action answers with.

        Four actions each built this dict by hand and they drifted: `take_control` had no
        `monitor` block, and `keyboard_action` and `scroll_screen` dropped `cursor`,
        `cursor_desktop`, `scale_x` and `scale_y`. That is not cosmetics. Without the
        scale a caller cannot convert a frame coordinate into a physical one on its own,
        and without the cursor it cannot tell whether a keystroke landed where it
        expected.

        A single builder makes the fields impossible to drop by accident in one action
        and present in another. `extra` carries the genuinely action-specific parts, such
        as the coordinates a mouse action was asked to hit.
        """
        block: dict[str, Any] = {
            "screenshot": encoded,
            "scaled_width": w,
            "scaled_height": h,
            "scale_x": sx,
            "scale_y": sy,
            "cursor": self._cursor_in_frame(cursor_abs, mon, sx, sy),
            "cursor_desktop": list(cursor_abs),
            "monitor": {
                "index": mon.index,
                "name": mon.name,
                "bounds": [mon.left, mon.top, mon.width, mon.height],
            },
        }
        block.update(extra)
        return block

    def _frame_size(self, monitor_index: int | None,
                    image_width: int | None = None) -> tuple[int, int]:
        """Frame dimensions in the coordinate space callers must use.

        Callers give coordinates relative to the scaled frame, not to the desktop.
        Without knowing the frame size the daemon cannot tell a coordinate that
        belongs to another monitor from one that is simply wrong.

        Takes the requested width because this runs BEFORE the capture: the bounds check
        has to predict the frame the capture is about to produce. Both go through
        vision_engine.resolve_image_width, so they cannot disagree about the size.
        """
        bbox, _mon = self.vision.get_monitor_bounds(monitor_index)
        width = vision_engine.resolve_image_width(image_width)
        height = int(round(bbox["height"] * (width / float(bbox["width"]))))
        return width, height

    def _reject_out_of_frame(
        self, mon_idx: int | None, points: list[tuple[str, int | None, int | None]],
        image_width: int | None = None,
    ) -> dict[str, Any] | None:
        """Returns an error response if any point falls outside the frame.

        Coordinates outside the frame used to be scaled, then clamped by the move
        itself, and the click landed anyway. A live check with (-99999, -99999)
        reported "cursor now at (0, 0)" -- the corner of the monitor was clicked.
        Silent clamping is the worst outcome available here: the action succeeds, the
        cursor ends up somewhere predictable but unrelated to the request, and nothing
        tells the caller that its coordinates were wrong. Stale or miscomputed
        coordinates are exactly what a bounds check should stop.
        """
        frame_w, frame_h = self._frame_size(mon_idx, image_width)
        for label, px, py in points:
            if px is None or py is None:
                continue
            if not (0 <= px <= frame_w and 0 <= py <= frame_h):
                return {
                    "status": "error",
                    "message": (
                        f"{label} ({px}, {py}) вне кадра {frame_w}x{frame_h} этого "
                        f"монитора. Действие не выполнено. Обрезание координат "
                        f"привело бы к клику в непредсказуемой точке: в замере "
                        f"(-99999, -99999) завершилось кликом в углу монитора. "
                        f"Проверьте monitor_index и координаты; если окно на другом "
                        f"мониторе, укажите его индекс."
                    ),
                    "frame": [frame_w, frame_h],
                    "point": [px, py],
                }
        return None

    async def _action_mouse_action(self, params: dict[str, Any]) -> dict[str, Any]:
        """Executes mouse move, click, or drag with HUD ripple notification."""
        sub_action = params.get("action", "click")
        x = int(params.get("x", 0))
        y = int(params.get("y", 0))
        mon_idx = params.get("monitor_index")
        show_grid = params.get("show_grid", False)
        instant = bool(params.get("instant", False))
        crop, err, meta = self._resolve_crop(
            mon_idx, params.get("crop"), params.get("image_width"))
        if err is not None:
            return err

        # Rejected here rather than left to the dispatch chain below, because the
        # chain has no else branch: an unrecognized sub_action used to fall through
        # every elif, do nothing at all, and still return status "ok" with a fresh
        # screenshot. That is the most damaging silent acceptance in the daemon --
        # the caller sees a successful mouse action that never happened, on a frame
        # that looks like evidence it did. Validating first also keeps the rejection
        # ahead of the ripple and the cursor move, so a bad request changes nothing.
        if sub_action not in MOUSE_SUB_ACTIONS:
            return {
                "status": "error",
                "message": (
                    f"Неизвестное действие мыши {sub_action!r}; ничего не выполнено. "
                    f"Допустимые значения: {', '.join(sorted(MOUSE_SUB_ACTIONS))}."
                ),
            }

        points = [("Координаты", x, y)]
        if sub_action == "drag":
            points.append(("Конечные координаты", params.get("end_x"),
                           params.get("end_y")))
        rejected = self._reject_out_of_frame(
            mon_idx, points, params.get("image_width"))
        if rejected is not None:
            return rejected

        left, top, sx, sy = self._update_overlay_target(mon_idx)
        abs_x = left + int(round(x * sx))
        abs_y = top + int(round(y * sy))

        # Guarded before the state change and before the ripple, so a refusal leaves
        # no visible trace on the desktop. Coordinate actions get no override: unlike
        # a window-addressed verb, nothing in the request says what the point will
        # land on, so an "I meant to" from the caller is not evidence.
        hwnd = await asyncio.to_thread(host_guard.hwnd_at_point, abs_x, abs_y)
        pid = await asyncio.to_thread(host_guard.pid_of_window, hwnd) if hwnd else None
        app = self._app_context(pid, hwnd)
        guard = self._host_refusal(
            pid, False, f"точка ({abs_x}, {abs_y})", "mouse_action")
        if guard is not None:
            return guard

        level = self._risk_of("click", app=app)
        committing_click = sub_action in (
            "click", "double_click", "right_click", "middle_click",
            "triple_click", "mouse_down", "drag",
        )
        if committing_click:
            gate = await self._require_physical_confirmation(
                level, f"mouse {sub_action} в ({abs_x}, {abs_y}), приложение {app or '?'}")
            if gate is not None:
                gate["_risk"] = level
                return gate

        # Tick taken before anything happens, so the event path can tell a change
        # caused by this action from one that was already in flight. Taken after the
        # guard: a refused action must not produce a frame at all.
        since_tick = event_waiter.tick_now()

        # Post-check observation: a small native region around the target before the
        # click, compared with the same region after. A click that changed nothing is
        # the commonest silent failure on transient UI (menus, hover popups), and the
        # response used to have no way to say so.
        region_box = None
        pre_img = None
        pre_cursor = (0, 0)
        if sub_action in ("click", "double_click", "right_click",
                          "middle_click", "triple_click"):
            bbox, _mon = self.vision.get_monitor_bounds(mon_idx)
            half = config.CLICK_CHECK_REGION_HALF
            r_left = max(bbox["left"], abs_x - half)
            r_top = max(bbox["top"], abs_y - half)
            r_right = min(bbox["left"] + bbox["width"], abs_x + half)
            r_bottom = min(bbox["top"] + bbox["height"], abs_y + half)
            region_box = (r_left, r_top, r_right - r_left, r_bottom - r_top)
            pre_img = await asyncio.to_thread(
                self.vision.grab_native_region, *region_box)
            pre_cursor = self.input_ctrl.get_cursor_pos()

        self.input_ctrl.set_state(AutopilotState.AI_ACTIVE)

        # Trigger 250ms predictive ripple at target location. Skipped in instant mode:
        # the whole point of instant is to act on transient UI before it disappears.
        if not instant:
            self.overlay.sig_show_target.emit(abs_x, abs_y)
            await asyncio.sleep(config.TARGET_RIPPLE_DURATION_MS / 1000.0)

        move_fn = self.input_ctrl.instant_move if instant else self.input_ctrl.smooth_move

        # Execute smooth move and click in worker thread
        if sub_action == "move":
            await asyncio.to_thread(move_fn, abs_x, abs_y)
        elif sub_action in ("click", "middle_click", "right_click"):
            button = {"click": "left", "middle_click": "middle",
                      "right_click": "right"}[sub_action]
            mods = params.get("modifiers") or []
            if not isinstance(mods, (list, tuple)):
                mods = [mods]
            bad = [m for m in mods if m not in CLICK_MODIFIERS]
            if bad:
                return {
                    "status": "error",
                    "message": (f"Неизвестный модификатор {bad[0]!r}; клик НЕ отправлен. "
                                f"Допустимые значения: "
                                f"{', '.join(sorted(CLICK_MODIFIERS))}."),
                }
            await asyncio.to_thread(move_fn, abs_x, abs_y)
            await asyncio.to_thread(self.input_ctrl.click, button, list(mods))
        elif sub_action == "double_click":
            await asyncio.to_thread(move_fn, abs_x, abs_y)
            await asyncio.to_thread(self.input_ctrl.double_click)
        elif sub_action == "triple_click":
            await asyncio.to_thread(move_fn, abs_x, abs_y)
            await asyncio.to_thread(self.input_ctrl.triple_click)
        elif sub_action in ("mouse_down", "mouse_up"):
            button = str(params.get("button") or "left")
            if button not in MOUSE_BUTTONS:
                return {
                    "status": "error",
                    "message": (f"Неизвестная кнопка {button!r}; событие НЕ отправлено. "
                                f"Допустимые значения: "
                                f"{', '.join(sorted(MOUSE_BUTTONS))}."),
                }
            await asyncio.to_thread(move_fn, abs_x, abs_y)
            fn = (self.input_ctrl.mouse_down if sub_action == "mouse_down"
                  else self.input_ctrl.mouse_up)
            await asyncio.to_thread(fn, button)
        elif sub_action == "drag":
            end_x = int(params.get("end_x", x))
            end_y = int(params.get("end_y", y))
            abs_end_x = left + int(round(end_x * sx))
            abs_end_y = top + int(round(end_y * sy))
            await asyncio.to_thread(self.input_ctrl.drag, abs_x, abs_y, abs_end_x, abs_end_y)
        else:
            # Unreachable while MOUSE_SUB_ACTIONS and this chain agree, which is
            # precisely why it is spelled out: the accepted set is a literal above
            # and the handlers are literals here, and two literals drift. Falling
            # through silently is what it did before.
            return {
                "status": "error",
                "message": (
                    f"Действие мыши {sub_action!r} принято, но не обработано. "
                    "Список MOUSE_SUB_ACTIONS и цепочка обработчиков разошлись."
                ),
            }

        # Capture stabilized post-action screen
        cursor_abs = self.input_ctrl.get_cursor_pos()
        if params.get("capture", True) is False:
            # Internal path for execute_input_sequence. No frame, no region diff: the
            # macro captures once at the end. `screen_changed` stays absent rather
            # than False, because no comparison was made.
            return {
                "status": "ok",
                "state": self.input_ctrl.state.value,
                "_risk": level,
                "data": {
                    "message": f"Mouse {sub_action} at ({x}, {y}); "
                               f"cursor desktop ({cursor_abs[0]}, {cursor_abs[1]}).",
                    "cursor_abs": list(cursor_abs),
                    "capture": False,
                },
            }
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=mon_idx,
            cursor_pos=cursor_abs,
            wait_stabilization=True,
            show_grid=show_grid,
            image_width=params.get("image_width"),
            since_tick=since_tick,
            crop=crop,
        )

        screen_changed: bool | None = None
        diff_score: float | None = None
        if pre_img is not None and region_box is not None:
            post_img = await asyncio.to_thread(
                self.vision.grab_native_region, *region_box)
            if post_img is not None:
                masks = []
                for cur in (pre_cursor, cursor_abs):
                    lx = cur[0] - region_box[0]
                    ly = cur[1] - region_box[1]
                    if 0 <= lx < region_box[2] and 0 <= ly < region_box[3]:
                        masks.append((lx, ly))
                diff_score = self.vision.region_diff_score(pre_img, post_img, masks)
                screen_changed = diff_score > config.CLICK_CHANGED_DIFF_THRESHOLD

        # Report where the cursor actually ended up, not where the caller asked it to
        # go. The two differ whenever a move was clipped, interrupted, or the
        # application moved the pointer itself -- and the difference is exactly
        # the signal the agent needs in order to notice a failed click.
        # None means the cursor is not on this monitor at all, which is reported
        # as such rather than as a bogus negative coordinate.
        actual = self._cursor_in_frame(cursor_abs, mon, sx, sy)
        actual_desc = (
            f"({actual[0]}, {actual[1]})"
            if actual
            else f"off-frame (desktop {cursor_abs[0]}, {cursor_abs[1]})"
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "_risk": level,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                requested=[x, y],
                **({"crop": meta} if meta else {}),
                **(
                    {"screen_changed": screen_changed,
                     "region_diff": round(diff_score, 2)}
                    if diff_score is not None else {}
                ),
                message=(
                    f"Mouse {sub_action} at ({x}, {y}); cursor now at {actual_desc}."
                    + (
                        " Область вокруг цели НЕ изменилась после клика "
                        f"(region_diff={diff_score:.2f}): клик мог не сработать -- "
                        "снимите новый кадр или повторите действие."
                        if screen_changed is False else
                        " Область вокруг цели изменилась после клика."
                        if screen_changed is True else ""
                    )
                ),
            ),
        }

    async def _action_keyboard_action(self, params: dict[str, Any]) -> dict[str, Any]:
        """Executes text typing or key combination."""
        text = params.get("text")
        hotkey = params.get("hotkey")
        mon_idx = params.get("monitor_index")
        show_grid = params.get("show_grid", False)
        text_mode = params.get("text_mode", "unicode")
        if text is not None and text_mode not in TEXT_MODES:
            return {
                "status": "error",
                "message": (
                    f"Неизвестный режим ввода текста {text_mode!r}; ничего не "
                    f"отправлено. Допустимые значения: "
                    f"{', '.join(sorted(TEXT_MODES))}."
                ),
            }
        crop, err, meta = self._resolve_crop(
            mon_idx, params.get("crop"), params.get("image_width"))
        if err is not None:
            return err

        # A request with neither payload used to return status "ok" plus a
        # screenshot, having typed nothing. Same defect as the mouse chain above:
        # success reported for an action that never happened. Rejected before the
        # state change so a malformed request cannot flip the session to AI_ACTIVE.
        if text is None and hotkey is None:
            return {
                "status": "error",
                "message": (
                    "Ни text, ни hotkey не переданы; ничего не отправлено. "
                    "Укажите хотя бы одно из двух."
                ),
            }

        # Keyboard input carries no target of its own -- it lands on whatever holds
        # focus -- so the guard has to resolve the focused window first. Text and a
        # hotkey are classified separately: typing into a field is a write, while
        # Enter in a messenger is the send action.
        fg_hwnd = await asyncio.to_thread(host_guard.foreground_window)
        fg_pid = (await asyncio.to_thread(host_guard.pid_of_window, fg_hwnd)
                  if fg_hwnd else None)
        app = self._app_context(fg_pid, fg_hwnd)
        guard = self._host_refusal(fg_pid, False,
                                   f"активное окно (pid {fg_pid})", "keyboard_action")
        if guard is not None:
            # The refusal is correct but not actionable on its own: the usual cause is
            # that the chat window itself still holds focus, and the way out is to focus
            # the target window first. Measured live: win+r was refused while the host
            # chat was foreground, and worked right after a click on the desktop.
            guard["message"] = (
                str(guard.get("message", ""))
                + " Активируйте целевое окно перед вводом: клик по нему или "
                "window_action(activate), затем повторите действие."
            )
            return guard
        if hotkey:
            level = self._risk_of("hotkey", verb=str(hotkey), app=app)
        else:
            # Typing into a field is a write. Its level cannot come from a control
            # name, because keyboard input names no control -- only the focused
            # application, which is what makes a critical app matter here.
            level = self._risk_of("element", verb="set_value", app=app)

        # Tick before any input is sent, for the same reason as in mouse_action.
        since_tick = event_waiter.tick_now()

        if params.get("dry_run"):
            return {
                "status": "ok",
                "dry_run": True,
                "_risk": level,
                "data": {
                    "resolved_pid": fg_pid, "app": app,
                    "risk_level": level.level, "risk_reason": level.reason,
                    "batchable": level.batchable,
                    "message": (
                        f"DRY RUN: ввод {'hotkey ' + str(hotkey) if hotkey else 'text'} "
                        f"в приложение {app or '(не определено)'}; уровень риска "
                        f"{level.level}. Ничего не отправлено."
                    ),
                },
            }

        gate = await self._require_physical_confirmation(
            level, f"keyboard {'hotkey ' + str(hotkey) if hotkey else 'text'} "
                   f"в приложение {app or '(не определено)'}")
        if gate is not None:
            gate["_risk"] = level
            return gate

        self.input_ctrl.set_state(AutopilotState.AI_ACTIVE)

        if text:
            await asyncio.to_thread(self.input_ctrl.type_text, text, text_mode)
        if hotkey:
            await asyncio.to_thread(self.input_ctrl.press_hotkey, hotkey)

        await self._flash_foreground(level.level, "hotkey" if hotkey else "type")

        # Capture stabilized screen
        cursor_abs = self.input_ctrl.get_cursor_pos()
        if params.get("capture", True) is False:
            return {
                "status": "ok",
                "state": self.input_ctrl.state.value,
                "_risk": level,
                "data": {
                    "message": (f"Keyboard action sent (text={bool(text)}, "
                                f"hotkey={hotkey}); ввод не верифицируется."),
                    "cursor_abs": list(cursor_abs),
                    "capture": False,
                },
            }
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=mon_idx,
            cursor_pos=cursor_abs,
            wait_stabilization=True,
            show_grid=show_grid,
            image_width=params.get("image_width"),
            since_tick=since_tick,
            crop=crop,
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "_risk": level,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                risk_level=level.level,
                risk_reason=level.reason,
                **({"crop": meta} if meta else {}),
                message=(
                    f"Keyboard action completed (text={bool(text)}, hotkey={hotkey})."
                    + (
                        f" Режим ввода {text_mode}; ввод текста не верифицируется: "
                        "цель может игнорировать события клавиатуры, и ответ этого "
                        "не заметит."
                        if text else ""
                    )
                ),
            ),
        }

    async def _action_scroll_screen(self, params: dict[str, Any]) -> dict[str, Any]:
        """Moves cursor to optional coordinates and scrolls mouse wheel."""
        direction = params.get("direction", "down")
        amount = int(params.get("amount", 3))
        x = params.get("x")
        y = params.get("y")
        mon_idx = params.get("monitor_index")
        show_grid = params.get("show_grid", False)

        # InputController.scroll raises on the same two conditions, and that stays
        # the authority. Checking here as well is not duplication of the rule but of
        # its timing: without it a bad direction is discovered after the cursor has
        # already been moved to (x, y), so a rejected request still leaves a visible
        # side effect.
        if direction not in SCROLL_DIRECTIONS:
            return {
                "status": "error",
                "message": (
                    f"Неизвестное направление прокрутки {direction!r}; ничего не "
                    f"выполнено. Допустимые значения: "
                    f"{', '.join(sorted(SCROLL_DIRECTIONS))}."
                ),
            }
        if amount < 0:
            return {
                "status": "error",
                "message": (
                    f"Количество шагов прокрутки не может быть отрицательным "
                    f"(получено {amount}); ничего не выполнено."
                ),
            }

        # A wheel event goes to whatever is under the cursor, so the guard resolves
        # the point being scrolled over. Without coordinates that is the cursor's
        # current position, which is what will actually receive the event.
        if x is not None and y is not None:
            probe_x, probe_y = int(x), int(y)
            left, top, sx, sy = self._update_overlay_target(mon_idx)
            probe_x = left + int(round(probe_x * sx))
            probe_y = top + int(round(probe_y * sy))
        else:
            probe_x, probe_y = self.input_ctrl.get_cursor_pos()
        guard = self._host_refusal(
            await asyncio.to_thread(host_guard.pid_at_point, probe_x, probe_y),
            False, f"точка прокрутки ({probe_x}, {probe_y})", "scroll_screen")
        if guard is not None:
            return guard

        # Tick before the wheel event, for the same reason as in mouse_action.
        since_tick = event_waiter.tick_now()

        self.input_ctrl.set_state(AutopilotState.AI_ACTIVE)

        if x is not None and y is not None:
            left, top, sx, sy = self._update_overlay_target(mon_idx)
            abs_x = left + int(round(int(x) * sx))
            abs_y = top + int(round(int(y) * sy))
            await asyncio.to_thread(self.input_ctrl.smooth_move, abs_x, abs_y)

        await asyncio.to_thread(self.input_ctrl.scroll, direction, amount)
        await self._flash_monitor(mon_idx, "reversible", f"scroll {direction}")

        cursor_abs = self.input_ctrl.get_cursor_pos()
        if params.get("capture", True) is False:
            # Internal path for execute_input_sequence. No frame, no region diff: the
            # macro captures once at the end. `screen_changed` stays absent rather
            # than False, because no comparison was made.
            return {
                "status": "ok",
                "state": self.input_ctrl.state.value,
                "data": {
                    "message": f"Scrolled {direction} by {amount} clicks.",
                    "cursor_abs": list(cursor_abs),
                    "capture": False,
                },
            }
        encoded_webp, w, h, sx, sy, mon = await asyncio.to_thread(
            self.vision.capture_screen,
            monitor_index=mon_idx,
            cursor_pos=cursor_abs,
            wait_stabilization=True,
            show_grid=show_grid,
            image_width=params.get("image_width"),
            since_tick=since_tick,
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": self._frame_block(
                encoded_webp, w, h, sx, sy, mon, cursor_abs,
                message=f"Scrolled {direction} by {amount} clicks.",
            ),
        }

    async def _action_list_windows_and_monitors(self) -> dict[str, Any]:
        """Returns metadata for all displays and open program windows."""
        monitors = self.vision.list_monitors()
        windows = await asyncio.to_thread(self.vision.list_windows)
        # Which desktop each window lives on. A window on another virtual desktop is
        # visible, has a valid handle and a sane rectangle, and yet does not appear in a
        # capture of that monitor while clicks aimed at its coordinates land on whatever
        # occupies the spot on the current desktop. Without this the symptom is
        # indistinguishable from a rendering fault, and the attempts go to the wrong
        # hypothesis. Unknown results are omitted rather than reported as false.
        virtual_desktop.annotate(windows)

        return {
            "status": "ok",
            "data": {
                "monitors": [
                    {
                        "index": m.index,
                        "name": m.name,
                        "bounds": [m.left, m.top, m.width, m.height],
                        "is_primary": m.is_primary,
                    }
                    for m in monitors
                ],
                "windows": [
                    {
                        "handle": w.handle,
                        "title": w.title,
                        "bounds": list(w.rect),
                        "monitor_index": w.monitor_index,
                        "on_monitor": w.on_monitor,
                        "class_name": w.class_name,
                        "pid": w.pid,
                        "is_active": w.is_active,
                        # Spread only when determined, because this dict is built from a
                        # fixed field list: an attribute set on the WindowInfo object does
                        # not reach the response on its own. Without these two lines the
                        # annotate() call above computed the desktop and then threw it away
                        # at serialization -- a feature that was dead while every test that
                        # exercised annotate still passed.
                        #
                        # Conditional rather than always-present-and-null: unknown must not
                        # read as "elsewhere", which is what a false default would say.
                        **({"on_current_desktop": w.on_current_desktop}
                           if getattr(w, "on_current_desktop", None) is not None else {}),
                        **({"desktop_id": w.desktop_id}
                           if getattr(w, "desktop_id", None) else {}),
                    }
                    for w in windows[:25]
                ],
            },
        }

    async def _action_get_ui_elements(self, params: dict[str, Any]) -> dict[str, Any]:
        """Returns interactive UI control elements with pre-computed scaled click targets."""
        win_title = params.get("window_title")
        mon_idx = params.get("monitor_index")
        hwnd = params.get("hwnd")
        cls = params.get("class_name")

        result = await asyncio.to_thread(
            self.vision.inspect_ui_elements,
            window_title=win_title,
            monitor_index=mon_idx,
            hwnd=hwnd,
            class_name=cls,
        )
        bbox, mon = await asyncio.to_thread(self.vision.get_monitor_bounds, mon_idx)
        monitor_info = {
            "index": mon.index,
            "name": mon.name,
            "bounds": [bbox["left"], bbox["top"], bbox["width"], bbox["height"]],
        }

        tgt = result.target
        if tgt is None:
            # No window resolved at all. Returning an empty element list here
            # would be indistinguishable from a window that exposes nothing.
            return {
                "status": "error",
                "message": result.error or "No window matched the given criteria.",
                "data": {"monitor": monitor_info},
            }

        data: dict[str, Any] = {
            "count": len(result.elements),
            "monitor": monitor_info,
            "frame": [
                config.TARGET_IMAGE_WIDTH,
                round(bbox["height"] / (bbox["width"] / config.TARGET_IMAGE_WIDTH)),
            ],
            "target": {
                "handle": tgt.handle,
                "title": tgt.title,
                "class_name": tgt.class_name,
                "pid": tgt.pid,
                "bounds": list(tgt.rect),
                "resolution": tgt.resolution,
            },
            "elements": [
                {
                    "control_type": e.control_type,
                    "title": e.title,
                    "automation_id": e.automation_id,
                    "click_target": [e.scaled_center_x, e.scaled_center_y],
                    "bounds": list(e.rect),
                }
                for e in result.elements[:60]
            ],
        }

        if tgt.resolution.startswith("largest-of-"):
            # Several top-level windows share this title. The largest was chosen,
            # but the caller should not have to guess: an exact handle removes the
            # doubt entirely.
            data["ambiguous_title"] = True
            data["hint_ambiguous"] = (
                "Несколько окон имеют одинаковый заголовок; выбрано наибольшее по "
                "площади. Передайте точный handle из list_windows_and_monitors, "
                "чтобы исключить неоднозначность."
            )
        if result.skipped_off_monitor:
            # Tells the agent that the window straddles or sits outside the
            # captured monitor, so it can re-target with a different monitor_index
            # instead of concluding the window has no controls.
            data["skipped_off_monitor"] = result.skipped_off_monitor
            data["hint"] = (
                f"{result.skipped_off_monitor} элемент(ов) лежат вне монитора "
                f"{mon.index} и не имеют корректного click_target. Повторите "
                "запрос с monitor_index того монитора, на котором находится "
                "окно, используя указанные границы."
            )
        if result.error:
            data["warning"] = result.error

        return {"status": "ok", "data": data}

    # ------------------------------------------------------- UIA-first path
    async def _resolve_target(self, params: dict[str, Any]) -> tuple[int | None, str]:
        """Resolves a target handle, or returns a reason the caller can act on.

        A title alone does not identify a window, so the reason string distinguishes
        a dead handle from nothing matching. Sending both back as one generic
        message would make the agent try both remedies at once.

        An explicitly attached window is consulted only when the caller supplied
        no criteria of its own. Explicit hwnd/title/class always wins.
        """
        if (params.get("use_attached", True)
                and not any(params.get(key) for key in ("hwnd", "window_title", "class_name"))):
            attached = self._attached_target
            if attached is not None:
                handle = int(attached["handle"])
                if not self.uia.is_window(handle):
                    self._attached_target = None
                    return None, (
                        f"Привязанное окно handle={handle} закрылось. Вызовите "
                        "list_windows_and_monitors и attach_window с новым handle."
                    )
                return handle, "attached"

        handle, how, _candidates = await asyncio.to_thread(
            self.uia.resolve_handle,
            params.get("hwnd"),
            params.get("window_title"),
            params.get("class_name"),
        )
        if handle is not None:
            return handle, how
        if how == "hwnd-invalid":
            return None, (
                f"Дескриптор окна {params.get('hwnd')} недействителен "
                "(IsWindow вернул false) — окно могло быть закрыто. Запросите "
                "list_windows_and_monitors для получения актуальных дескрипторов."
            )
        return None, (
            "Ни одно видимое окно не подошло под заданные критерии. Запросите "
            "list_windows_and_monitors и передайте точный handle."
        )

    @staticmethod
    def _path_recommendation(classification: str, iconic: bool) -> str:
        """Which control path a target actually supports, from its classification.

        Derived from measurement, not from guesswork: ADR-0007/0008 for the
        tree-based classes and ADR-0009 for terminals.
        """
        base = {
            "terminal": (
                "Терминал. Читается через TextPattern и пишется WM_CHAR в дочернее "
                "окно ввода — обе операции Класса B, курсор не требуется. "
                "ValuePattern принимать запись не будет, несмотря на IsReadOnly=0."
            ),
            "rich": (
                "Семантический путь. Снимок дерева и действия через паттерны "
                "(Invoke, Value, Toggle) — Класс B, курсор и фокус не требуются."
            ),
            "partial": (
                "Смешанный путь. Имена заполнены частично: сверяйте элементы по "
                "роли, позиции и доступным паттернам, а не только по тексту."
            ),
            "opaque": (
                "Пиксельный путь. Дерево недоступно или пусто — используйте снимок "
                "экрана и координаты. Это действия Класса A: они занимают курсор."
            ),
            "expensive": (
                "Цель патологически дорогая для обхода. Снимок будет заведомо "
                "неполным; задайте малый max_nodes и работайте по токенам."
            ),
        }.get(classification, "Классификация неизвестна; начните с probe_target.")
        if iconic:
            base += (
                " Окно свёрнуто: координаты недействительны, а захват вернёт чёрный "
                "кадр. Разверните его перед наблюдением по пикселям."
            )
        return base

    async def _action_probe_target(self, params: dict[str, Any]) -> dict[str, Any]:
        """Classifies a target and reports which control path it supports."""
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        probe = await asyncio.to_thread(self.uia.probe_target, handle)
        return {
            "status": "ok",
            "data": {
                "handle": probe.handle,
                "title": probe.title,
                "class_name": probe.class_name,
                "pid": probe.pid,
                "resolution": how,
                "iconic": probe.iconic,
                "child_count": probe.child_count,
                "tree_sample": probe.tree_sample,
                "useful_nodes": probe.useful,
                "area": probe.area,
                "us_per_node": (
                    round(probe.us_per_node, 1) if probe.us_per_node else None
                ),
                "classification": probe.classification,
                "patterns": list(probe.patterns),
                "notes": list(probe.notes),
                "recommendation": self._path_recommendation(
                    probe.classification, probe.iconic
                ),
            },
        }

    def _frame_point(self, bbox: dict[str, int], x: int, y: int) -> list[int] | None:
        """Absolute desktop point -> frame coordinate, or None if off this monitor.

        Off-monitor elements get no frame coordinate rather than a negative one:
        a point outside the captured frame is not a place the agent can aim at in
        the image it is looking at.
        """
        if not (bbox["left"] <= x < bbox["left"] + bbox["width"]
                and bbox["top"] <= y < bbox["top"] + bbox["height"]):
            return None
        scale_x = bbox["width"] / float(config.TARGET_IMAGE_WIDTH)
        scaled_h = round(bbox["height"] / scale_x)
        scale_y = bbox["height"] / float(scaled_h)
        return [round((x - bbox["left"]) / scale_x), round((y - bbox["top"]) / scale_y)]

    def _containing_monitor_index(self, handle: int) -> int | None:
        """Index of the monitor holding the window's centre, or None.

        Index 0 is skipped: the virtual desktop contains every window, so it can
        never answer "which screen is this on".
        """
        bounds = self.uia.window_bounds(handle)
        if not bounds:
            return None
        cx, cy = (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2
        for m in self.vision.list_monitors():
            if m.index == 0:
                continue
            if m.left <= cx < m.left + m.width and m.top <= cy < m.top + m.height:
                return m.index
        return None

    async def _action_get_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        """Bounded UIA snapshot with frame-space coordinates and a continuation token."""
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        budget_ms = params.get("time_budget_ms")
        snap = await asyncio.to_thread(
            lambda: self.uia.snapshot(
                handle,
                max_depth=int(params.get("max_depth") or DEFAULT_MAX_DEPTH),
                max_nodes=int(params.get("max_nodes") or DEFAULT_MAX_NODES),
                time_budget_s=(float(budget_ms) / 1000.0 if budget_ms
                               else DEFAULT_TIME_BUDGET_S),
                token=params.get("token"),
                auto_restore=bool(params.get("auto_restore")),
            )
        )
        mon_idx = params.get("monitor_index")
        bbox, mon = await asyncio.to_thread(self.vision.get_monitor_bounds, mon_idx)

        # A target that does not lie on the requested monitor produces no usable
        # coordinate at all. Saying so, with the index that would work, beats
        # returning a tree where every element reads "outside the frame".
        containing = await asyncio.to_thread(self._containing_monitor_index, handle)
        if containing is not None and containing != mon.index:
            snap_hint = (
                f"Окно находится на мониторе {containing}, а снимок запрошен для "
                f"монитора {mon.index}: координаты недействительны. Повторите с "
                f"monitor_index={containing}."
            )
        else:
            snap_hint = None

        # Frame coordinates must be in the text the model reads, not only in the
        # structured payload, or the model has to convert them itself and will
        # occasionally get it wrong.
        def to_frame(point):
            if point is None:
                return None
            return self._frame_point(bbox, point[0], point[1])

        nodes = []
        for n in snap.nodes:
            fp = to_frame(n.clickable)
            if not (fp or (set(n.patterns) & ACTIONABLE_PATTERNS)):
                continue
            nodes.append({
                "path": n.path,
                "depth": n.depth,
                "role": n.role,
                "text": n.text,
                "text_source": n.text_source,
                "text_usable": n.text_usable,
                "patterns": list(n.patterns),
                "enabled": n.enabled,
                "offscreen": n.offscreen,
                "abs_point": list(n.clickable) if n.clickable else None,
                "frame_point": fp,
            })

        data: dict[str, Any] = {
            "handle": handle,
            "resolution": how,
            "monitor": {
                "index": mon.index, "name": mon.name,
                "bounds": [bbox["left"], bbox["top"], bbox["width"], bbox["height"]],
            },
            "frame": [config.TARGET_IMAGE_WIDTH,
                      round(bbox["height"] / (bbox["width"] / config.TARGET_IMAGE_WIDTH))],
            "node_count": len(snap.nodes),
            "actionable_count": len(nodes),
            "truncated": snap.truncated,
            "truncated_reason": snap.truncated_reason,
            "next_token": snap.next_token,
            "elapsed_ms": round(snap.elapsed_ms, 1),
            "queries": snap.queries,
            "failed_queries": snap.failed_queries,
            "minimized": snap.minimized,
            "auto_restored": snap.auto_restored,
            "monitor_hint": snap_hint,
            "warnings": snap.warnings,
            "tree": self.uia.format_snapshot(snap, to_frame=to_frame),
            "nodes": nodes[:150],
        }
        return {"status": "ok", "data": data}

    async def _action_find_element(self, params: dict[str, Any]) -> dict[str, Any]:
        """Finds controls by name/role/id inside one bounded UIA snapshot.

        This is a search layer, not a new accessibility backend: it walks the same
        bounded tree as `get_snapshot` and applies the same continuation semantics.
        The point is to turn "find the button called Овал" into one call that returns
        a usable `path` and a frame-space target, instead of dumping 150 nodes at the
        model and hoping it spots the right line.
        """
        try:
            filters = normalize_find_filters(params)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}

        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        snap, matches, error, matched_total, hint, bbox, mon = await self._search_nodes(
            handle, filters, params
        )
        if error is not None:
            return error
        assert snap is not None and bbox is not None and mon is not None

        return {
            "status": "ok",
            "data": {
                "handle": handle,
                "resolution": how,
                "monitor": {
                    "index": mon.index, "name": mon.name,
                    "bounds": [bbox["left"], bbox["top"], bbox["width"], bbox["height"]],
                },
                "filters": {key: value for key, value in filters.items()},
                "matched_total": matched_total,
                "returned": len(matches),
                "truncated": snap.truncated,
                "truncated_reason": snap.truncated_reason,
                "next_token": snap.next_token,
                "elapsed_ms": round(snap.elapsed_ms, 1),
                "queries": snap.queries,
                "failed_queries": snap.failed_queries,
                "minimized": snap.minimized,
                "monitor_hint": hint,
                "warnings": snap.warnings,
                "matches": matches,
            },
        }

    async def _search_nodes(
        self, handle: int, filters: dict[str, Any], params: dict[str, Any]
    ) -> tuple[Any, list[dict[str, Any]], dict[str, Any] | None, int,
               str | None, Any, Any]:
        """One bounded walk shared by `find_element` and `find_and_act`.

        Two callers with slightly different search loops would eventually disagree
        on what "one match" means, which is the exact ambiguity a recovery tool
        must not have.
        """
        try:
            budget_ms = params.get("time_budget_ms")
            max_nodes = int(params.get("max_nodes") or DEFAULT_MAX_NODES)
            max_depth = int(params.get("max_depth") or DEFAULT_MAX_DEPTH)
            if not 1 <= max_nodes <= 2000:
                raise ValueError("max_nodes должен быть в диапазоне 1..2000.")
            if not 1 <= max_depth <= 40:
                raise ValueError("max_depth должен быть в диапазоне 1..40.")
            budget_s = float(budget_ms) / 1000.0 if budget_ms else DEFAULT_TIME_BUDGET_S
            if not 0.01 <= budget_s <= 10.0:
                raise ValueError("time_budget_ms должен быть в диапазоне 10..10000.")
        except (TypeError, ValueError) as exc:
            return None, [], {"status": "error", "message": str(exc)}, 0, None, None, None

        snap = await asyncio.to_thread(
            lambda: self.uia.snapshot(
                handle,
                max_depth=max_depth,
                max_nodes=max_nodes,
                time_budget_s=budget_s,
            )
        )
        mon_idx = params.get("monitor_index")
        bbox, mon = await asyncio.to_thread(self.vision.get_monitor_bounds, mon_idx)
        containing = await asyncio.to_thread(self._containing_monitor_index, handle)
        hint = None
        if containing is not None and containing != mon.index:
            hint = (f"Окно находится на мониторе {containing}, а поиск запрошен для "
                    f"монитора {mon.index}: координаты недействительны. Повторите с "
                    f"monitor_index={containing}.")

        matches: list[dict[str, Any]] = []
        matched_total = 0
        for node in snap.nodes:
            if not node_matches_filters(node, filters):
                continue
            matched_total += 1
            if len(matches) >= filters["max_results"]:
                continue
            point = (bbox, node.clickable[0], node.clickable[1]) if node.clickable else None
            fp = self._frame_point(*point) if point else None
            matches.append({
                "path": node.path,
                "role": node.role,
                "text": node.text,
                "text_source": node.text_source,
                "automation_id": node.automation_id,
                "class_name": node.class_name,
                "patterns": list(node.patterns),
                "enabled": node.enabled,
                "offscreen": node.offscreen,
                "abs_point": list(node.clickable) if node.clickable else None,
                "frame_point": fp,
            })
        return snap, matches, None, matched_total, hint, bbox, mon

    async def _action_find_and_act(self, params: dict[str, Any]) -> dict[str, Any]:
        """Finds one semantic match, acts on it, then re-finds it and reports the delta.

        A long task normally dies on the first re-rendered tree: the saved `path`
        no longer resolves, and the agent has to dump the tree, spot the control
        again and rebuild the call by hand. This verb keeps the same bounded search
        loop around a Class B action and retries only the one failure known to
        happen *before* the pattern call: an unresolved path.

        Retrying any other failure would be unsafe. `set_value` can be accepted
        without changing the value, and an ambiguous match must never be resolved
        by guessing which control the agent meant.
        """
        if params.get("task") or params.get("landmark"):
            if not (params.get("task") and params.get("landmark")):
                return {
                    "status": "error",
                    "message": (
                        "Для поиска по памяти нужны task и landmark одновременно."
                    ),
                }
            fact = self._task_store().get(params["task"])
            if fact is None:
                return {
                    "status": "error",
                    "message": f"Задача {params['task']!r} не найдена в памяти.",
                }
            landmark = fact.landmarks.get(str(params["landmark"]).casefold())
            if landmark is None:
                return {
                    "status": "error",
                    "message": (
                        f"Ориентир {params['landmark']!r} не найден в задаче "
                        f"{fact.name!r}."
                    ),
                }
            params = dict(params)
            if not any(params.get(key) for key in
                       ("name", "role", "automation_id", "element_class")):
                params.update(landmark.criteria)
            if not any(params.get(key) for key in
                       ("hwnd", "window_title", "class_name")):
                params["hwnd"] = landmark.handle

        try:
            filters = normalize_find_filters(params)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}

        kind = params.get("action")
        entry = ELEMENT_ACTIONS.get(kind)
        if entry is None:
            return {
                "status": "error",
                "message": f"Неизвестное действие {kind!r}. Допустимо: "
                           f"{', '.join(sorted(ELEMENT_ACTIONS))}.",
            }
        _handler, required = entry
        missing = [name for name in required if params.get(name) is None]
        if missing:
            return {
                "status": "error",
                "message": f"Для действия {kind!r} требуются параметры: "
                           f"{', '.join(missing)}.",
            }

        raw_retries = params.get("max_retries")
        if raw_retries is None:
            retries = DEFAULT_FIND_ACT_RETRIES
        else:
            try:
                retries = int(raw_retries)
            except (TypeError, ValueError):
                return {"status": "error", "message": "max_retries должен быть целым."}
            if not 0 <= retries <= MAX_FIND_ACT_RETRIES:
                return {
                    "status": "error",
                    "message": (
                        f"max_retries={retries} вне диапазона "
                        f"0..{MAX_FIND_ACT_RETRIES}."
                    ),
                }

        attempts: list[dict[str, Any]] = []
        final_resp: dict[str, Any] | None = None
        before: dict[str, Any] | None = None
        matched_total_before = 0
        for attempt in range(retries + 1):
            handle, how = await self._resolve_target(params)
            if handle is None:
                return {"status": "error", "message": how}

            snap, matches, error, matched_total, hint, _bbox, _mon = (
                await self._search_nodes(handle, filters, params)
            )
            if error is not None:
                return error
            assert snap is not None
            if matched_total == 0:
                tail = ""
                if snap.truncated and snap.next_token:
                    tail = (f" Дерево усечено; token={snap.next_token} "
                            "для продолжения поиска.")
                return {
                    "status": "error",
                    "message": (
                        "По критерию поиска совпадений нет; действие не выполнялось. "
                        f"Проверьте name/role/id и enabled_only.{tail}"
                    ),
                }
            if matched_total > 1:
                paths = [match["path"] for match in matches]
                return {
                    "status": "error",
                    "message": (
                        f"Критерий не однозначен: {matched_total} совпадений, "
                        f"paths={paths}. Уточните поиск; действовать по первому "
                        "совпадению нельзя."
                    ),
                }

            before = summarize_found_match(matches[0])
            matched_total_before = matched_total
            action_params = dict(params)
            action_params["path"] = before["path"]
            final_resp = await self._action_element_action(action_params)
            data = final_resp.get("data") or {}
            stale = is_stale_path_response(final_resp)
            attempts.append({
                "attempt": attempt + 1,
                "path": before["path"],
                "resolution": how,
                "ok": data.get("ok"),
                "verified": data.get("verified"),
                "stale_path": stale,
                "message": data.get("message") or final_resp.get("message", ""),
                "monitor_hint": hint,
            })
            if not stale:
                break

        assert final_resp is not None and before is not None
        after = await self._re_find_after_action(params, filters)
        changes = (
            describe_find_change(before, after["match"])
            if after.get("status") == "unique" else []
        )
        final_resp.setdefault("data", {})["recovery"] = {
            "criteria": {
                key: value for key, value in filters.items()
                if key != "max_results"
            },
            "max_retries": retries,
            "attempts": attempts,
            "before": before,
            "matched_total_before": matched_total_before,
            "after": after,
            "changes": changes,
            "changed": bool(changes),
            "note": (
                "Повторный поиск показывает, что стало с самим ориентиром. "
                "Он не подтверждает эффект действия: для этого нужно наблюдение "
                "за целевым состоянием приложения."
            ),
        }
        return final_resp

    async def _re_find_after_action(
        self, params: dict[str, Any], filters: dict[str, Any]
    ) -> dict[str, Any]:
        """Repeats the same bounded search after an action, without acting again."""
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "unavailable", "message": how}
        snap, matches, error, matched_total, hint, _bbox, _mon = (
            await self._search_nodes(handle, filters, params)
        )
        if error is not None:
            return {"status": "unavailable", "message": error.get("message", "")}
        assert snap is not None
        common: dict[str, Any] = {
            "resolution": how,
            "matched_total": matched_total,
            "returned": len(matches),
            "truncated": snap.truncated,
            "truncated_reason": snap.truncated_reason,
            "next_token": snap.next_token,
            "monitor_hint": hint,
        }
        if matched_total == 0:
            return {"status": "no_match", **common}
        if matched_total > 1:
            return {
                "status": "ambiguous",
                "paths": [match["path"] for match in matches],
                **common,
            }
        return {"status": "unique", "match": summarize_found_match(matches[0]), **common}

    # ---------------------------------------------------------- named task memory
    def _task_store(self) -> task_memory.TaskStore:
        """Lazily creates the store so test doubles need no constructor work."""
        store = getattr(self, "task_memory", None)
        if store is None:
            store = task_memory.TaskStore()
            self.task_memory = store
        return store

    @staticmethod
    def _stored_fact_path(raw: dict[str, Any], landmarks: dict,
                          previous: task_memory.Task | None) -> str:
        """Accepts either an explicit path or the name of a remembered landmark."""
        path = raw.get("path")
        if path is not None:
            path = str(path).strip()
            if path:
                return path
        name = raw.get("landmark")
        if name is not None:
            key = str(name).casefold()
            fact = landmarks.get(key) or (previous.landmarks.get(key) if previous else None)
            if fact is not None:
                return fact.path
        raise ValueError("Нужен path или имя уже сохранённого ориентира `landmark`.")

    async def _read_expectation(
        self, handle: int, path: str, op: str, value: str | None
    ) -> tuple[bool, str | None]:
        """Reads a claimed state now; never accepts the caller's word for it."""
        identity = await asyncio.to_thread(self.uia.node_identity, handle, path)
        if op == "exists":
            return identity is not None, "exists" if identity else "absent"
        if op == "not_exists":
            return identity is None, "absent" if identity is None else "exists"
        if identity is None:
            return False, None
        text = await asyncio.to_thread(self.uia.read_text_value, handle, path)
        if text is None:
            return False, None
        if op == "equals":
            return text == value, text
        return bool(value is not None and value in text), text

    async def _action_remember_task(self, params: dict[str, Any]) -> dict[str, Any]:
        """Stores verified facts about a target, not screenshots or raw frames.

        Every landmark path must resolve now, and every expectation must be read
        back now. An unverified claim is an error rather than a fact with a
        hopeful label, because recall is meant to save a re-read on the next turn.
        """
        try:
            name = task_memory.normalize_name(params.get("name"))
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        goal = params.get("goal") or ""
        if not isinstance(goal, str) or len(goal) > task_memory.MAX_TEXT_CHARS:
            return {
                "status": "error",
                "message": f"goal должен быть строкой до {task_memory.MAX_TEXT_CHARS} символов.",
            }

        raw_notes = params.get("notes")
        if raw_notes is None:
            notes: list[str] = []
        elif isinstance(raw_notes, list) and all(isinstance(item, str) for item in raw_notes):
            notes = [item[:task_memory.MAX_TEXT_CHARS] for item in raw_notes]
        else:
            return {"status": "error", "message": "notes должен быть списком строк."}

        store = self._task_store()
        previous = store.get(name)
        replace = bool(params.get("replace", False))
        landmarks = {} if replace or previous is None else dict(previous.landmarks)
        expectations = {} if replace or previous is None else dict(previous.expectations)

        raw_landmarks = params.get("landmarks") or []
        raw_expectations = params.get("expectations") or []
        if not isinstance(raw_landmarks, list) or not isinstance(raw_expectations, list):
            return {"status": "error", "message": "landmarks и expectations должны быть списками."}
        if len(raw_landmarks) > task_memory.MAX_LANDMARKS_PER_TASK:
            return {
                "status": "error",
                "message": (
                    f"Слишком много ориентиров: предел "
                    f"{task_memory.MAX_LANDMARKS_PER_TASK}."
                ),
            }
        if len(raw_expectations) > task_memory.MAX_EXPECTATIONS_PER_TASK:
            return {
                "status": "error",
                "message": (
                    f"Слишком много ожиданий: предел "
                    f"{task_memory.MAX_EXPECTATIONS_PER_TASK}."
                ),
            }

        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        info = await asyncio.to_thread(self.uia.target_info, handle)
        window = {
            "handle": int(handle), "resolution": how,
            "title": str(info.get("title") or ""),
            "class_name": str(info.get("class_name") or ""),
            "pid": info.get("pid"),
        }

        try:
            for raw in raw_landmarks:
                if not isinstance(raw, dict):
                    raise ValueError("Каждый ориентир должен быть объектом.")
                fact_name = task_memory.normalize_name(raw.get("name"))
                path = str(raw.get("path") or "").strip()
                if not path:
                    raise ValueError(f"Ориентир {fact_name!r} не указал path.")
                criteria_raw = raw.get("criteria")
                if not isinstance(criteria_raw, dict):
                    raise ValueError(f"Ориентир {fact_name!r} не указал criteria.")
                normalized = normalize_find_filters(criteria_raw)
                criteria = {
                    key: value for key, value in normalized.items()
                    if key in ("name", "role", "automation_id", "element_class",
                               "exact", "enabled_only")
                }
                identity = await asyncio.to_thread(self.uia.node_identity, handle, path)
                if identity is None:
                    raise ValueError(
                        f"Путь {path!r} ориентира {fact_name!r} не разрешается; "
                        "несостоявшийся факт сохранять нельзя."
                    )
                point = await asyncio.to_thread(self.uia.clickable_point, handle, path)
                landmarks[fact_name.casefold()] = task_memory.LandmarkFact(
                    name=fact_name, path=path, criteria=criteria, handle=int(handle),
                    role=str(identity.get("role") or ""),
                    text=str(identity.get("name") or ""),
                    automation_id="", class_name="", patterns=(),
                    pid=identity.get("pid"), point=point,
                    verified_at=time.time(),
                )

            for raw in raw_expectations:
                if not isinstance(raw, dict):
                    raise ValueError("Каждое ожидание должно быть объектом.")
                exp_name = task_memory.normalize_name(raw.get("name"))
                op = str(raw.get("op") or "exists").casefold()
                if op not in task_memory.EXPECTATION_OPS:
                    raise ValueError(
                        f"Операция {op!r} неизвестна. Допустимо: "
                        f"{', '.join(sorted(task_memory.EXPECTATION_OPS))}."
                    )
                value = raw.get("value")
                if op in ("equals", "contains"):
                    if not isinstance(value, str):
                        raise ValueError(f"Для {op!r} нужна строка value.")
                    if len(value) > task_memory.MAX_TEXT_CHARS:
                        raise ValueError("value слишком длинное.")
                path = self._stored_fact_path(raw, landmarks, previous)
                holds, observed = await self._read_expectation(handle, path, op, value)
                if not holds:
                    raise ValueError(
                        f"Ожидание {exp_name!r} не подтвердилось: op={op}, "
                        f"value={value!r}, сейчас {observed!r}."
                    )
                expectations[exp_name.casefold()] = task_memory.ExpectationFact(
                    name=exp_name, path=path, op=op, value=value,
                    observed=observed, verified_at=time.time(),
                )
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}

        task = task_memory.Task(
            name=name, goal=goal, window=window,
            landmarks=landmarks, expectations=expectations,
            notes=tuple(notes), updated_at=time.time(),
        )
        store.put(task)
        return {
            "status": "ok",
            "data": {
                "message": (
                    f"Задача {name!r} сохранена: {len(landmarks)} ориентиров, "
                    f"{len(expectations)} подтверждённых состояний. "
                    "Скриншоты и сырые кадры не сохраняются."
                ),
                "task": task.to_dict(),
            },
        }

    async def _action_recall_task(self, params: dict[str, Any]) -> dict[str, Any]:
        """Returns remembered facts, re-checking them against the live desktop."""
        name = params.get("name")
        task = self._task_store().get(name) if isinstance(name, str) else None
        if task is None:
            return {
                "status": "error",
                "message": f"Задача {name!r} не найдена. Вызовите list_tasks.",
            }
        data = task.to_dict()
        verify = bool(params.get("verify", True))
        if verify:
            handle = int((task.window or {}).get("handle", 0))
            alive = bool(handle and await asyncio.to_thread(self.uia.is_window, handle))
            if not alive:
                window_check = {"status": "stale", "message": "Окно больше не существует."}
            else:
                info = await asyncio.to_thread(self.uia.target_info, handle)
                changed = [
                    field for field in ("title", "class_name", "pid")
                    if (task.window or {}).get(field) != info.get(field)
                ]
                window_check = {
                    "status": "changed" if changed else "valid",
                    "changed_fields": changed,
                    "observed": info,
                }

            landmark_checks: list[dict[str, Any]] = []
            for fact in task.landmarks.values():
                check: dict[str, Any] = {"name": fact.name, "path": fact.path}
                if not alive:
                    check["status"] = "unavailable"
                else:
                    identity = await asyncio.to_thread(
                        self.uia.node_identity, handle, fact.path
                    )
                    if identity is None:
                        check["status"] = "stale"
                    else:
                        mismatches = []
                        if str(identity.get("role") or "") != fact.role:
                            mismatches.append("role")
                        if str(identity.get("name") or "") != fact.text:
                            mismatches.append("text")
                        if identity.get("pid") != fact.pid:
                            mismatches.append("pid")
                        point = await asyncio.to_thread(
                            self.uia.clickable_point, handle, fact.path
                        )
                        current_point = list(point) if point else None
                        stored_point = list(fact.point) if fact.point else None
                        if current_point != stored_point:
                            mismatches.append("point")
                        check["status"] = "drifted" if mismatches else "valid"
                        check["changed_fields"] = mismatches
                        check["observed"] = identity
                landmark_checks.append(check)

            expectation_checks: list[dict[str, Any]] = []
            for fact in task.expectations.values():
                if alive:
                    holds, observed = await self._read_expectation(
                        handle, fact.path, fact.op, fact.value
                    )
                    status = "holds" if holds else "broken"
                else:
                    observed, status = None, "unavailable"
                expectation_checks.append({
                    "name": fact.name, "path": fact.path, "op": fact.op,
                    "expected": fact.value, "observed": observed, "status": status,
                })

            counts: dict[str, int] = {}
            for item in [*landmark_checks, *expectation_checks]:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            data["verification"] = {
                "window": window_check,
                "landmarks": landmark_checks,
                "expectations": expectation_checks,
                "counts": counts,
                "note": (
                    "stale/drifted/broken означает, что факт пора перечитать: "
                    "повторите поиск, не используйте сохранённый path вслепую."
                ),
            }
        else:
            data["verification"] = None

        return {
            "status": "ok",
            "data": {
                "message": (
                    f"Задача {task.name!r}: {len(task.landmarks)} ориентиров, "
                    f"{len(task.expectations)} ожиданий. "
                    + ("Проверено на текущем desktop." if verify
                       else "Возвращены только сохранённые факты.")
                ),
                "task": data,
            },
        }

    def _action_forget_task(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not self._task_store().remove(name):
            return {
                "status": "error",
                "message": f"Задача {name!r} не найдена; удалять нечего.",
            }
        return {"status": "ok", "data": {"message": f"Задача {name!r} удалена."}}

    def _action_list_tasks(self) -> dict[str, Any]:
        tasks = self._task_store().names()
        return {
            "status": "ok",
            "data": {
                "message": f"В памяти {len(tasks)} задач.",
                "tasks": tasks,
            },
        }

    async def _action_launch_app(self, params: dict[str, Any]) -> dict[str, Any]:
        """Starts a local executable without a shell and reports the window it created.

        This is a desktop mutation, so `dispatch_action` holds the input lock and
        USER_OVERRIDE refuses it. A process started while a human has taken over
        would be an unpredictable change under their hands.
        """
        host_names = protected_host_names(self.host_tree)
        prepared, error = validate_launch_request(
            params.get("path"),
            params.get("arguments"),
            params.get("wait_s", 5.0),
            bool(params.get("allow_host_launch", False)),
            host_names,
        )
        if error:
            return {"status": "error", "message": error}
        if prepared is None:
            return {"status": "error", "message": "Некорректный запрос на запуск."}
        executable, arguments, wait_s = prepared

        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            proc = await asyncio.to_thread(
                lambda: subprocess.Popen(
                    [executable, *arguments],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True,
                )
            )
        except OSError as exc:
            return {"status": "error", "message": f"Запуск не удался: {exc}"}

        self._launched_processes[proc.pid] = proc
        if len(self._launched_processes) > MAX_TRACKED_PROCESSES:
            oldest = next(iter(self._launched_processes))
            self._launched_processes.pop(oldest, None)

        candidates: list[dict[str, Any]] = []
        deadline = time.monotonic() + wait_s
        while True:
            try:
                table = await asyncio.to_thread(host_guard.process_table)
                pids = descendant_pids(proc.pid, table)
            except OSError as exc:
                logger.warning("launch process table unavailable: %s", exc)
                pids = {proc.pid}
            rows = await asyncio.to_thread(self.vision.list_windows)
            candidates = [
                asdict(row) for row in rows
                if row.pid in pids and row.on_monitor
            ]
            if candidates or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.15)

        attached = None
        note = ""
        if bool(params.get("attach", True)) and len(candidates) == 1:
            resp = await self._action_attach_window({"hwnd": candidates[0]["handle"]})
            attached = resp.get("data") if resp.get("status") == "ok" else None
        elif bool(params.get("attach", True)) and len(candidates) > 1:
            note = ("Создано несколько окон; привязка не выполнена, чтобы не выбрать "
                    "произвольное. Вызовите attach_window с нужным handle.")

        return {
            "status": "ok",
            "data": {
                "message": (
                    f"Запущено {Path(executable).name} (pid={proc.pid}), "
                    f"аргументов={len(arguments)}, ожидание={wait_s:g} с."
                ),
                "executable": executable,
                "arguments": arguments,
                "pid": proc.pid,
                "windows": candidates,
                "attached": attached,
                "note": note,
            },
        }

    async def _action_attach_window(self, params: dict[str, Any]) -> dict[str, Any]:
        """Binds one resolved window as the default target for later calls without criteria."""
        handle, how = await self._resolve_target({**params, "use_attached": False})
        if handle is None:
            return {"status": "error", "message": how}
        probe = await asyncio.to_thread(self.uia.probe_target, handle)
        containing = await asyncio.to_thread(self._containing_monitor_index, handle)
        self._attached_target = {
            "handle": handle,
            "resolution": how,
            "title": probe.title,
            "class_name": probe.class_name,
            "pid": probe.pid,
            "iconic": probe.iconic,
            "monitor_index": containing,
            "attached_at": time.time(),
        }
        return {
            "status": "ok",
            "data": {
                "message": (
                    f"Окно handle={handle} ({probe.title or 'без заголовка'}) привязано; "
                    "вызовы без hwnd/title/class теперь используют его."
                ),
                **self._attached_target,
                "warnings": list(probe.notes),
            },
        }

    def _action_get_attached_window(self) -> dict[str, Any]:
        attached = dict(self._attached_target) if self._attached_target else None
        if attached is not None and not self.uia.is_window(int(attached["handle"])):
            self._attached_target = None
            attached = None
        return {
            "status": "ok",
            "data": {
                "attached": attached,
                "message": (
                    "Привязанное окно отсутствует; вызовы без критериев используют "
                    "активное окно."
                    if attached is None else
                    f"Привязано окно handle={attached['handle']}."
                ),
            },
        }

    def _action_detach_window(self) -> dict[str, Any]:
        had = self._attached_target is not None
        self._attached_target = None
        return {
            "status": "ok",
            "data": {
                "message": (
                    "Привязка снята; вызовы без критериев снова используют активное окно."
                    if had else "Привязанного окна не было."
                ),
                "detached": had,
            },
        }

    def _action_list_app_profiles(self) -> dict[str, Any]:
        profiles = app_profiles.list_profiles()
        return {
            "status": "ok",
            "data": {
                "message": f"Доступно {len(profiles)} декларативных профилей приложений.",
                "profiles": profiles,
            },
        }

    async def _action_get_app_profile(self, params: dict[str, Any]) -> dict[str, Any]:
        """Resolves an application profile by key or by observed window identity."""
        name = params.get("name")
        if name is not None:
            profile = app_profiles.get_profile(str(name))
            if profile is None:
                return {
                    "status": "error",
                    "message": (
                        f"Неизвестный профиль {name!r}. Доступные ключи: "
                        f"{', '.join(sorted(app_profiles.BY_KEY))}."
                    ),
                }
            return {
                "status": "ok",
                "data": {
                    "message": f"Профиль {profile.key} выбран по имени.",
                    "source": "name",
                    "evidence": [],
                    "profile": profile.to_dict(),
                },
            }

        if not any(params.get(key) for key in ("hwnd", "window_title", "class_name")):
            return {
                "status": "error",
                "message": (
                    "Нет критерия: укажите name профиля или hwnd/window_title/class_name "
                    "целевого окна. Пустой запрос не должен выглядеть как совпадение."
                ),
            }

        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        probe = await asyncio.to_thread(self.uia.probe_target, handle)
        table = await asyncio.to_thread(host_guard.process_table)
        image_name = table.get(probe.pid, (0, ""))[1]
        profile, evidence = app_profiles.match_profile(
            image_name, probe.class_name, probe.title
        )
        if profile is None:
            return {
                "status": "error",
                "message": (
                    "Подходящий профиль не найден. Наблюдаемые признаки: "
                    f"image={image_name!r}, class={probe.class_name!r}, "
                    f"title={probe.title!r}. "
                    f"Доступные ключи: {', '.join(sorted(app_profiles.BY_KEY))}."
                ),
            }
        return {
            "status": "ok",
            "data": {
                "message": (
                    f"Профиль {profile.key} выбран по окну handle={handle} ({how})."
                ),
                "source": "target",
                "resolution": how,
                "evidence": evidence,
                "target": {
                    "handle": handle,
                    "pid": probe.pid,
                    "image_name": image_name,
                    "class_name": probe.class_name,
                    "title": probe.title,
                },
                "profile": profile.to_dict(),
            },
        }

    async def _action_browser_landmarks(self, params: dict[str, Any]) -> dict[str, Any]:
        """Finds browser chrome addresses in the existing UIA tree, without CDP/BiDi.

        This is observation only. The returned paths can be passed to act_on_element;
        selected tabs are read through SelectionItem rather than inferred from focus.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        budget_ms = float(params.get("time_budget_ms") or 1500)

        def inspect():
            snap = self.uia.snapshot(
                handle,
                max_depth=int(params.get("max_depth") or DEFAULT_MAX_DEPTH),
                max_nodes=int(params.get("max_nodes") or 500),
                time_budget_s=budget_ms / 1000.0,
            )
            landmarks = browser_targets.find_browser_landmarks(
                snap, selected_reader=lambda path: self.uia.is_selected(handle, path)
            )
            address_path = (landmarks.get("address_bar") or {}).get("path")
            if address_path:
                landmarks["address_value"] = self.uia.read_text_value(
                    handle, address_path
                )
            return snap, landmarks

        snap, landmarks = await asyncio.to_thread(inspect)
        landmarks.update({
            "handle": handle,
            "resolution": how,
            "snapshot": {
                "nodes": len(snap.nodes),
                "elapsed_ms": round(snap.elapsed_ms, 1),
                "truncated": snap.truncated,
                "truncated_reason": snap.truncated_reason,
            },
        })
        landmarks["warnings"] = [*landmarks["warnings"], *snap.warnings]
        return {"status": "ok", "data": landmarks}

    async def _action_browser_page_context(self, params: dict[str, Any]) -> dict[str, Any]:
        """Reads current page content from one bounded UIA/MSAA snapshot.

        Observation only: no protocol, no profile access, no tab close and no
        navigation. Chrome controls are excluded by identity, so a tab's close
        button cannot be offered as a page element to invoke.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        try:
            limit = int(params.get("max_elements")
                        or browser_targets.DEFAULT_PAGE_CONTEXT_LIMIT)
        except (TypeError, ValueError):
            return {"status": "error",
                    "message": "max_elements должно быть целым числом; observation не выполнено."}
        if not 1 <= limit <= 100:
            return {"status": "error",
                    "message": "max_elements должно быть от 1 до 100; observation не выполнено."}
        budget_ms = float(params.get("time_budget_ms") or 1500)

        def inspect():
            snap = self.uia.snapshot(
                handle,
                max_depth=int(params.get("max_depth") or DEFAULT_MAX_DEPTH),
                max_nodes=int(params.get("max_nodes") or 500),
                time_budget_s=budget_ms / 1000.0,
            )
            landmarks = browser_targets.find_browser_landmarks(
                snap, selected_reader=lambda path: self.uia.is_selected(handle, path)
            )
            address_path = (landmarks.get("address_bar") or {}).get("path")
            if address_path:
                landmarks["address_value"] = self.uia.read_text_value(
                    handle, address_path
                )
            return snap, browser_targets.find_page_context(snap, landmarks, limit=limit)

        snap, context = await asyncio.to_thread(inspect)
        context.update({
            "handle": handle,
            "resolution": how,
            "snapshot": {
                "nodes": len(snap.nodes),
                "elapsed_ms": round(snap.elapsed_ms, 1),
                "truncated": snap.truncated,
                "truncated_reason": snap.truncated_reason,
            },
        })
        context["warnings"] = [*context["warnings"], *snap.warnings]
        return {"status": "ok", "data": context}

    async def _action_resolve_clickable(self, params: dict[str, Any]) -> dict[str, Any]:
        """Resolves one node's precise clickable point, in frame coordinates.

        The snapshot carries a rect centre because UIA's own clickable point is a
        live round trip that costs 162 us per node. This resolves the precise one
        for the single element about to be acted on, which is also fresher.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        path = params.get("path")
        if not path:
            return {"status": "error", "message": "Не указан path узла из снимка."}

        point = await asyncio.to_thread(self.uia.clickable_point, handle, str(path))
        bbox, mon = await asyncio.to_thread(
            self.vision.get_monitor_bounds, params.get("monitor_index")
        )
        if point is None:
            return {
                "status": "error",
                "message": (
                    f"Узел {path} не имеет точки клика: элемент вне экрана, свёрнут "
                    "или путь больше не разрешается (дерево изменилось). Сделайте "
                    "новый снимок вместо клика по устаревшей координате."
                ),
            }
        fp = self._frame_point(bbox, point[0], point[1])
        containing = None
        if fp is None:
            # Without this the caller only learns that the point is not on the
            # requested monitor, and has to enumerate monitors to find the right one.
            containing = await asyncio.to_thread(self._containing_monitor_index, handle)
        return {
            "status": "ok",
            "data": {
                "handle": handle, "resolution": how, "path": str(path),
                "abs_point": list(point),
                "frame_point": fp,
                "monitor_index": mon.index,
                "on_monitor": fp is not None,
                "containing_monitor": containing,
            },
        }

    async def _action_element_action(self, params: dict[str, Any]) -> dict[str, Any]:
        """Performs one Class B pattern action and reports whether it verified.

        Pattern actions do not touch the input queue, so they need no cursor. They do
        mutate application state, so they take the input lock (serializing against
        any in-flight input) and they stay blocked during USER_OVERRIDE: a human who
        has taken over is also manipulating that application.

        Dispatch goes through ELEMENT_ACTIONS rather than an if/elif chain, because
        a chain needs a separate list of accepted names and the two drift. The
        mouse_action chain had exactly that gap: an unrecognized action fell through
        every branch and reported success.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        path = params.get("path")
        kind = params.get("action")
        if not path:
            return {"status": "error", "message": "Не указан path узла из снимка."}

        entry = ELEMENT_ACTIONS.get(kind)
        if entry is None:
            return {
                "status": "error",
                "message": f"Неизвестное действие {kind!r}. Допустимо: "
                           f"{', '.join(sorted(ELEMENT_ACTIONS))}.",
            }
        handler, required = entry
        missing = [name for name in required if params.get(name) is None]
        if missing:
            return {
                "status": "error",
                "message": f"Для действия {kind!r} требуются параметры: "
                           f"{', '.join(missing)}.",
            }

        # Classification reads the element the path resolved to, not the verb the
        # caller named. That is the whole point: a mis-bind is the likeliest way this
        # system does damage, and it is invisible to every check that trusts the
        # request.
        identity = await asyncio.to_thread(self.uia.node_identity, handle, str(path))
        control_name = (identity or {}).get("name", "")
        pid = (identity or {}).get("pid")
        if pid is None:
            pid = await asyncio.to_thread(host_guard.pid_of_window, handle)
        app = self._app_context(pid, handle)
        level = self._risk_of("element", verb=str(kind), control_name=control_name,
                              app=app)

        refusal = self._host_refusal(pid, bool(params.get("allow_host_input")),
                                     f"узел {path} окна {handle}", "element_action")
        if refusal is not None:
            refusal["_risk"] = level
            return refusal

        if params.get("dry_run"):
            return {
                "status": "ok",
                "dry_run": True,
                "_risk": level,
                "data": {
                    "handle": handle, "resolution": how, "path": str(path),
                    "resolved_name": control_name,
                    "resolved_role": (identity or {}).get("role", ""),
                    "resolved_pid": pid,
                    "app": app,
                    "risk_level": level.level,
                    "risk_reason": level.reason,
                    "batchable": level.batchable,
                    "host_pid": pid,
                    "message": (
                        f"DRY RUN: действие {kind!r} разрешено на элементе "
                        f"{control_name!r} ({(identity or {}).get('role', '?')}); "
                        f"уровень риска {level.level}. Ничего не выполнено."
                    ),
                },
            }

        gate = await self._require_physical_confirmation(
            level, f"{kind} на элементе {control_name!r} в приложении {app or '(не определено)'}")
        if gate is not None:
            gate["_risk"] = level
            return gate

        res = await asyncio.to_thread(handler, self.uia, handle, str(path), params)
        await self._flash_element(handle, str(path), level.level, str(kind))
        env = self._action_envelope(handle, how, res)
        env["_risk"] = level
        env["data"]["risk_level"] = level.level
        env["data"]["risk_reason"] = level.reason
        env["data"]["resolved_name"] = control_name
        return env

    # ------------------------------------------------- action highlighting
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

    @staticmethod
    def _action_envelope(handle: int, how: str, res: Any) -> dict[str, Any]:
        """One response shape for every Class B action.

        Shared between element and window verbs so the two cannot drift in what they
        report. `verified` is passed through as the tri-state it is: None means the
        action has no readable state and success is only "the call was accepted",
        which the gateway renders as a distinctly weaker claim.
        """
        return {
            "status": "ok",
            "data": {
                "handle": handle,
                "resolution": how,
                "action": res.action,
                "path": res.path,
                "ok": res.ok,
                "verified": res.verified,
                "before": res.before,
                "after": res.after,
                "message": res.message,
            },
        }

    async def _action_window_action(self, params: dict[str, Any]) -> dict[str, Any]:
        """Performs one window-level Class B verb and reports whether it verified.

        Same gating as element actions: these change application state, so they take
        the input lock and stay blocked during USER_OVERRIDE. A human who just took
        the machine may be arranging those windows.

        Closing and minimizing are the two that matter most for observation: a
        minimized window captures as a black frame, and a window left open by a
        failed close usually has a modal on it that the agent has to answer.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        kind = params.get("action")

        entry = WINDOW_ACTIONS.get(kind)
        if entry is None:
            return {
                "status": "error",
                "message": f"Неизвестное действие окна {kind!r}. Допустимо: "
                           f"{', '.join(sorted(WINDOW_ACTIONS))}.",
            }
        handler, required = entry
        missing = [name for name in required if params.get(name) is None]
        if missing:
            return {
                "status": "error",
                "message": f"Для действия {kind!r} требуются параметры: "
                           f"{', '.join(missing)}.",
            }

        info = await asyncio.to_thread(self._safe_target_info, handle)
        pid = info.get("pid") or await asyncio.to_thread(host_guard.pid_of_window,
                                                          handle)
        app = self._app_context(pid, handle)
        # The window title stands in for a control name: these verbs act on the
        # window itself, so the title is the only semantics the target carries.
        level = self._risk_of("element", verb=str(kind),
                              control_name=str(info.get("title", "")), app=app)

        refusal = self._host_refusal(pid, bool(params.get("allow_host_input")),
                                     f"окно {handle} {info.get('title', '')!r}",
                                     "window_action")
        if refusal is not None:
            refusal["_risk"] = level
            return refusal

        if params.get("dry_run"):
            return {
                "status": "ok",
                "dry_run": True,
                "_risk": level,
                "data": {
                    "handle": handle, "resolution": how, "path": f"window:{handle}",
                    "resolved_name": str(info.get("title", "")),
                    "resolved_pid": pid, "app": app,
                    "risk_level": level.level, "risk_reason": level.reason,
                    "batchable": level.batchable,
                    "message": (
                        f"DRY RUN: {kind!r} над окном {info.get('title', '')!r}; "
                        f"уровень риска {level.level}. Ничего не выполнено."
                    ),
                },
            }

        gate = await self._require_physical_confirmation(
            level, f"{kind} окна {info.get('title', '')!r} "
                   f"в приложении {app or '(не определено)'}")
        if gate is not None:
            gate["_risk"] = level
            return gate

        res = await asyncio.to_thread(handler, self.uia, handle, params)
        await self._flash_window(handle, level.level, str(kind))
        env = self._action_envelope(handle, how, res)
        env["_risk"] = level
        env["data"]["risk_level"] = level.level
        env["data"]["risk_reason"] = level.reason
        return env

    def _safe_target_info(self, handle: int) -> dict[str, Any]:
        """target_info that degrades to an empty dict instead of raising.

        A window can close between resolution and the call, and the guard and the
        classifier both run on every mutation. Losing the title there must not lose
        the action.
        """
        try:
            return self.uia.target_info(handle) or {}
        except Exception as exc:
            logger.debug("target_info(%s) failed: %s", handle, exc)
            return {}

    async def _action_read_terminal(self, params: dict[str, Any]) -> dict[str, Any]:
        """Reads a console buffer through TextPattern and returns a slice of it.

        The whole buffer is reachable in one read -- measured at 9000 rows, about
        1.1 MB, in 30 ms -- which is far too much to hand back, so a slice is
        selected here. The default is the tail, because that is where the result of
        the last command is.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}

        buf = await asyncio.to_thread(self.uia.read_terminal, handle)
        if buf.error:
            return {"status": "error", "message": buf.error}

        lines = buf.lines
        contains = params.get("contains")
        matched = None
        if contains:
            matched = sum(1 for ln in lines if str(contains) in ln)
            lines = [ln for ln in lines if str(contains) in ln]

        head = params.get("head")
        start = params.get("start")
        count = params.get("count")
        tail = params.get("tail")
        if head:
            selected, mode = lines[: int(head)], "head"
        elif start is not None or count:
            s = int(start or 0)
            n = int(count or 200)
            selected, mode = lines[s:s + n], "range"
        else:
            n = int(tail or 200)
            selected, mode = lines[-n:] if n else [], "tail"

        warnings: list[str] = []
        if buf.buffer_full:
            warnings.append(
                f"Буфер консоли полон ({TERMINAL_BUFFER_ROWS} строк): самый старый "
                "вывод уже потерян безвозвратно. Для длинных команд читайте буфер "
                "по мере поступления, а не один раз в конце."
            )
        if matched == 0:
            warnings.append(
                f"Строка {contains!r} в буфере не найдена. Это не то же самое, что "
                "пустой буфер: прочитано строк — "
                f"{buf.row_count}."
            )

        return {
            "status": "ok",
            "data": {
                "handle": handle,
                "resolution": how,
                "host": buf.host,
                "row_count": buf.row_count,
                "char_count": buf.char_count,
                "buffer_full": buf.buffer_full,
                "read_ms": round(buf.read_ms, 1),
                "mode": mode,
                "selected_count": len(selected),
                "matched_count": matched,
                "lines": selected,
                "warnings": warnings,
            },
        }

    async def _action_write_terminal(self, params: dict[str, Any]) -> dict[str, Any]:
        """Types into a console through posted WM_CHAR. Class B: no cursor.

        Mutating, so it takes the input lock and stays blocked during USER_OVERRIDE.
        """
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        text = params.get("text")
        if text is None:
            return {"status": "error", "message": "Не указан text для записи."}

        expect = params.get("expect")

        # Guarded like every other mutation. A terminal owned by the host is the
        # agent's own tool channel: typing into it does not fail visibly, it changes
        # what the agent's next command does.
        pid = await asyncio.to_thread(host_guard.pid_of_window, handle)
        guard = self._host_refusal(pid, bool(params.get("allow_host_input")),
                                   f"терминал окна {handle}", "write_terminal")
        if guard is not None:
            return guard

        res = await asyncio.to_thread(
            lambda: self.uia.write_terminal(
                handle, str(text),
                enter=bool(params.get("enter", True)),
                expect=None if expect is None else str(expect),
                timeout_s=float(params.get("timeout_s") or 3.0),
            )
        )
        # Typing into a terminal can execute a command on Enter; medium is the honest
        # level, and the window rect is the only target a posted WM_CHAR has.
        await self._flash_window(handle, "medium", "terminal")
        return {
            "status": "ok",
            "data": {
                "handle": handle, "resolution": how, "ok": res.ok,
                "verified": res.verified, "weak_verification": res.weak_verification,
                "input_hwnd": res.input_hwnd, "posted": res.posted,
                "chars": res.chars, "host": res.host, "message": res.message,
                "tail": res.tail,
            },
        }

    async def _action_wait_terminal(self, params: dict[str, Any]) -> dict[str, Any]:
        """Waits for text in a console buffer instead of sleeping a fixed time."""
        handle, how = await self._resolve_target(params)
        if handle is None:
            return {"status": "error", "message": how}
        expect = params.get("expect")
        if not expect:
            return {"status": "error",
                    "message": "Не указан expect — строка, которую нужно дождаться."}

        res = await asyncio.to_thread(
            lambda: self.uia.wait_terminal(
                handle, str(expect),
                timeout_s=float(params.get("timeout_s") or 30.0),
                interval_s=float(params.get("interval_s") or 0.25),
                after_text=params.get("after_text"),
            )
        )
        return {
            "status": "ok",
            "data": {
                "handle": handle, "resolution": how, "found": res.found,
                "elapsed_s": round(res.elapsed_s, 2), "polls": res.polls,
                "tail": res.tail, "message": res.message,
            },
        }

    # --------------------------------------------------------------- OCR path
    async def _ocr_capture(self, params: dict[str, Any]):
        """Recognizes a native-resolution capture, returning frame-space coordinates.

        Two concerns that must not be conflated. Recognition runs on the native
        capture, because the model-facing frame is scaled to a fixed width and that
        costs OCR roughly half its characters: measured at 76 lines and 2555
        characters natively versus 51 lines and 1358 at 1280 wide on the same screen,
        and zero lines on the 4480-wide virtual desktop. But the caller acts in frame
        space, so the recognized boxes are converted to it here rather than being
        handed back in native pixels.

        The grid overlay and cursor marker are off, since both draw over the text.
        """
        image, bbox, mon = await asyncio.to_thread(
            self.vision.capture_for_ocr, params.get("monitor_index")
        )
        page = await self.ocr.recognize_image(image)
        frame_w = config.TARGET_IMAGE_WIDTH
        if page.error:
            return page, frame_w, 0, mon
        scale_x = frame_w / float(bbox["width"])
        frame_h = round(bbox["height"] * scale_x)
        scale_y = frame_h / float(bbox["height"])
        # Origin is (0, 0), not the monitor's desktop offset. capture_for_ocr grabs
        # just this monitor, so the recognized boxes are already relative to its own
        # top-left corner; subtracting bbox left/top shifts them off the frame and
        # produces coordinates outside 0..frame_w. Caught by a bounds check, not by
        # comparing against read_screen_text, which used the same wrong offset and so
        # agreed with itself.
        page = page.scaled(0, 0, scale_x, scale_y)
        return page, frame_w, frame_h, mon

    @staticmethod
    def _ocr_envelope(mon, width: int, height: int, page) -> dict[str, Any]:
        return {
            "monitor": {"index": mon.index, "name": mon.name},
            "frame": [width, height],
            "language": page.language,
            "ocr_ms": round(page.elapsed_ms, 1),
            "line_count": len(page.lines),
        }

    async def _action_read_screen_text(self, params: dict[str, Any]) -> dict[str, Any]:
        """Reads all recognized text on a monitor, with boxes, for opaque targets."""
        page, width, height, mon = await self._ocr_capture(params)
        if page.error:
            return {"status": "error", "message": page.error}

        limit = int(params.get("limit") or 120)
        with_words = bool(params.get("with_words"))
        selected = page.lines[:limit]
        data = self._ocr_envelope(mon, width, height, page)
        data["truncated"] = len(page.lines) > limit
        data["lines"] = [
            {
                "text": ln.text,
                "box": [ln.x, ln.y, ln.w, ln.h],
                "center": list(ln.center),
                **({"words": [{"text": w.text, "box": [w.x, w.y, w.w, w.h]}
                              for w in ln.words[:16]]} if with_words else {}),
            }
            for ln in selected
        ]
        return {"status": "ok", "data": data}

    async def _action_find_text_on_screen(
        self, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Locates recognized text and returns frame coordinates to click."""
        needle = params.get("text")
        if not needle or not str(needle).strip():
            return {"status": "error", "message": "Не указан text для поиска."}

        page, width, height, mon = await self._ocr_capture(params)
        if page.error:
            return {"status": "error", "message": page.error}

        fuzzy = bool(params.get("fuzzy", True))
        matches = page.find(str(needle), fuzzy=fuzzy)
        data = self._ocr_envelope(mon, width, height, page)
        data.update({
            "needle": str(needle),
            "fuzzy": fuzzy,
            "match_count": len(matches),
            "matches": [
                {"text": m.text, "kind": m.kind, "box": [m.x, m.y, m.w, m.h],
                 "center": list(m.center), "line_text": m.line_text}
                for m in matches[:40]
            ],
        })
        if not matches:
            # A miss here is evidence about the recognizer, not about the screen.
            data["hint"] = (
                "Совпадений нет, но это не доказательство отсутствия текста. "
                "Распознаватель ошибается в отдельных буквах: в замере латинское "
                "ALPHA было прочитано как кириллическое АЕРНА, а подчёркивания "
                "теряются. Нормализация уже сводит регистр, омоглифы и пунктуацию, "
                "но не исправляет подмену букв. Попробуйте более короткую строку, "
                "либо прочитайте экран целиком через read_screen_text и посмотрите, "
                "что распозналось на самом деле."
            )
        return {"status": "ok", "data": data}

    async def _action_find_text_context(
        self, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Links OCR text to nearby UIA nodes from one bounded tree walk.

        On partially opaque targets the tree exists but names are empty or
        unreliable. Pixel OCR can read the label while UIA can still supply the
        control path -- but proximity is only evidence of neighbourhood, never
        proof of identity. The response keeps the two observations separate and
        says so, so an agent cannot mistake a nearby node for the text's owner
        without confirming it.
        """
        needle = params.get("text")
        if not needle or not str(needle).strip():
            return {"status": "error", "message": "Не указан text для поиска."}
        try:
            max_matches = int(params.get("max_matches") or 8)
            max_results = int(params.get("max_results") or 5)
            radius = float(params.get("radius") if params.get("radius") is not None else 60)
            max_nodes = int(params.get("max_nodes") or DEFAULT_MAX_NODES)
            max_depth = int(params.get("max_depth") or DEFAULT_MAX_DEPTH)
            budget_ms = params.get("time_budget_ms")
            budget_s = (float(budget_ms) / 1000.0 if budget_ms
                        else DEFAULT_TIME_BUDGET_S)
        except (TypeError, ValueError) as exc:
            return {"status": "error", "message": f"Некорректный параметр: {exc}"}
        if not 1 <= max_matches <= 40:
            return {"status": "error", "message": "max_matches должен быть 1..40."}
        if not 1 <= max_results <= 20:
            return {"status": "error", "message": "max_results должен быть 1..20."}
        if not 0 <= radius <= 500:
            return {"status": "error", "message": "radius должен быть 0..500."}
        if not 1 <= max_nodes <= 2000:
            return {"status": "error", "message": "max_nodes должен быть 1..2000."}
        if not 1 <= max_depth <= 40:
            return {"status": "error", "message": "max_depth должен быть 1..40."}
        if not 0.01 <= budget_s <= 10.0:
            return {"status": "error", "message": "time_budget_ms должен быть 10..10000."}

        page, width, height, mon = await self._ocr_capture(params)
        if page.error:
            return {"status": "error", "message": page.error}
        matches = page.find(str(needle), fuzzy=bool(params.get("fuzzy", True)))
        data = self._ocr_envelope(mon, width, height, page)
        data.update({
            "needle": str(needle),
            "match_count": len(matches),
            "matches": [
                {
                    "text": match.text, "kind": match.kind,
                    "box": [match.x, match.y, match.w, match.h],
                    "center": list(match.center), "line_text": match.line_text,
                    "ui": [],
                }
                for match in matches[:max_matches]
            ],
        })
        if not matches:
            data["hint"] = (
                "Совпадений нет, но это не доказательство отсутствия текста: "
                "OCR ошибается в отдельных буквах. Прочитайте экран целиком "
                "через read_screen_text и сверьте распознанную строку."
            )

        handle, how = await self._resolve_target(params)
        if handle is None:
            data["context"] = {
                "status": "ocr_only",
                "message": f"UIA-контекст недоступен: {how}",
            }
            return {"status": "ok", "data": data}

        snap = await asyncio.to_thread(
            lambda: self.uia.snapshot(
                handle, max_depth=max_depth, max_nodes=max_nodes,
                time_budget_s=budget_s,
            )
        )
        bbox, _snap_mon = await asyncio.to_thread(
            self.vision.get_monitor_bounds, params.get("monitor_index")
        )
        containing = await asyncio.to_thread(self._containing_monitor_index, handle)
        hint = None
        if containing is not None and containing != mon.index:
            hint = (
                f"Окно находится на мониторе {containing}, а OCR читал монитор "
                f"{mon.index}: привязка к UIA недостоверна."
            )

        nodes: list[dict[str, Any]] = []
        for node in snap.nodes:
            if not node.clickable:
                continue
            point = self._frame_point(bbox, node.clickable[0], node.clickable[1])
            if point is None:
                continue
            rect = None
            if node.bounds:
                top_left = self._frame_point(bbox, node.bounds[0], node.bounds[1])
                bottom_right = self._frame_point(
                    bbox, node.bounds[2] - 1, node.bounds[3] - 1
                )
                if top_left and bottom_right:
                    rect = [
                        top_left[0], top_left[1],
                        bottom_right[0] - top_left[0] + 1,
                        bottom_right[1] - top_left[1] + 1,
                    ]
            nodes.append({
                "path": node.path,
                "role": node.role,
                "text": node.text,
                "text_source": node.text_source,
                "automation_id": node.automation_id,
                "class_name": node.class_name,
                "patterns": list(node.patterns),
                "enabled": node.enabled,
                "offscreen": node.offscreen,
                "frame_point": point,
                "frame_rect": rect,
            })

        linked_total = 0
        for match_data in data["matches"]:
            ranked = []
            for node in nodes:
                distance = distance_to_frame_box(
                    node["frame_point"], match_data["box"]
                )
                if distance <= radius:
                    ranked.append({
                        **node, "distance": round(distance, 1),
                        "inside_box": distance == 0,
                    })
            ranked.sort(key=lambda item: (item["distance"], item["path"]))
            linked_total += len(ranked)
            match_data["ui"] = ranked[:max_results]

        named = sum(
            1 for node in nodes if node["text_source"] == "name" and node["text"]
        )
        status = "linked" if linked_total else "ocr_only"
        data["context"] = {
            "status": status,
            "handle": handle,
            "resolution": how,
            "node_count": len(snap.nodes),
            "localized_nodes": len(nodes),
            "named_nodes": named,
            "radius": radius,
            "linked_total": linked_total,
            "truncated": snap.truncated,
            "truncated_reason": snap.truncated_reason,
            "next_token": snap.next_token,
            "monitor_hint": hint,
            "warnings": snap.warnings[:3],
            "note": (
                "Близость — не тождество: UIA-путь описывает соседний элемент "
                "кадра, а не обязательно владельца распознанного текста. "
                "Подтвердите связь наблюдением перед действием."
            ),
        }
        return {"status": "ok", "data": data}

    async def _action_wait_for_text(self, params: dict[str, Any]) -> dict[str, Any]:
        """Waits for text to appear on (or disappear from) screen, instead of sleeping.

        Polling is coarser than the terminal equivalent because each pass captures
        and recognizes a frame rather than reading a buffer.
        """
        needle = params.get("text")
        if not needle or not str(needle).strip():
            return {"status": "error", "message": "Не указан text для ожидания."}

        timeout_s = float(params.get("timeout_s") or 20.0)
        interval_s = max(float(params.get("interval_s") or 0.75), 0.15)
        appear = bool(params.get("appear", True))
        fuzzy = bool(params.get("fuzzy", True))

        started = time.monotonic()
        polls = 0
        matches: list = []
        envelope: dict[str, Any] = {}
        error = None
        while True:
            polls += 1
            page, width, height, mon = await self._ocr_capture(params)
            envelope = self._ocr_envelope(mon, width, height, page)
            if page.error:
                error = page.error
            else:
                error = None
                matches = page.find(str(needle), fuzzy=fuzzy)
                if bool(matches) == appear:
                    envelope.update({
                        "found": True, "elapsed_s": round(time.monotonic() - started, 2),
                        "polls": polls, "needle": str(needle), "appear": appear,
                        "match_count": len(matches),
                        "matches": [{"text": m.text, "box": [m.x, m.y, m.w, m.h],
                                     "center": list(m.center)}
                                    for m in matches[:10]],
                    })
                    return {"status": "ok", "data": envelope}
            if time.monotonic() - started >= timeout_s:
                break
            await asyncio.sleep(interval_s)

        envelope.update({
            "found": False, "elapsed_s": round(time.monotonic() - started, 2),
            "polls": polls, "needle": str(needle), "appear": appear,
            "match_count": 0, "error": error,
            "message": (
                f"За {timeout_s:.0f} с текст {str(needle)!r} "
                + ("не появился" if appear else "не исчез")
                + f" ({polls} опросов)."
                + (f" Последняя ошибка распознавания: {error}" if error else "")
            ),
        })
        return {"status": "ok", "data": envelope}

    async def _action_hud_state(self) -> dict[str, Any]:
        """Reports live overlay geometry so frame placement is checkable, not assumed.

        The overlay carries WDA_EXCLUDEFROMCAPTURE, so a mis-placed frame never
        appears in any captured screenshot. These numbers are the only
        machine-checkable evidence that the border is where it should be:
        window origin plus target_local must equal target_global.
        """
        diag = self.overlay.diagnostics()
        window = diag["window"]
        local = diag["target_local"]
        target_global = diag["target_global"]

        painted_at = None
        if local is not None:
            painted_at = [window[0] + local[0], window[1] + local[1]]

        placement_correct = (
            painted_at is not None
            and target_global is not None
            and painted_at[0] == target_global[0]
            and painted_at[1] == target_global[1]
        )

        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": {
                **diag,
                "painted_at_global": painted_at,
                "placement_correct": placement_correct,
            },
        }

    def shutdown(self) -> None:
        """Cleans up hooks, tokens, and terminates application."""
        logger.info("Shutting down Autopilot Daemon...")
        self.input_ctrl.stop()
        if config.TOKEN_FILE_PATH.exists():
            with contextlib.suppress(Exception):
                config.TOKEN_FILE_PATH.unlink()
        self.app.quit()


def main() -> int:
    import concurrent.futures

    # Acquired before QApplication, before the HUD overlay and before any hook is
    # installed. Checking afterwards would mean two processes briefly both owned a HUD
    # frame and a set of low-level input hooks, which is the exact state the guard
    # exists to prevent.
    guard = single_instance.InstanceGuard(config.INSTANCE_MUTEX_NAME)
    if not guard.acquire():
        print(
            "Демон Desktop Autopilot уже запущен.\n"
            f"  мьютекс: {config.INSTANCE_MUTEX_NAME}\n"
            "  порт:   ws://{}:{}".format(config.WS_HOST, config.WS_PORT),
            file=sys.stderr,
        )
        logger.error("another instance holds %s; refusing to start a second set of "
                     "input hooks", config.INSTANCE_MUTEX_NAME)
        return config.EXIT_ALREADY_RUNNING

    config.ensure_thread_dpi_context()
    config.ensure_thread_interactive_desktop()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    loop.set_default_executor(executor)

    daemon = AutopilotDaemon(app)

    async def run_server() -> None:
        server = await websockets.serve(
            daemon.handle_client,
            config.WS_HOST,
            config.WS_PORT,
            ping_interval=config.WS_HEARTBEAT_INTERVAL,
        )
        logger.info(f"WebSocket server listening on ws://{config.WS_HOST}:{config.WS_PORT}")
        await server.wait_closed()

    loop.create_task(run_server())
    loop.create_task(daemon.idle_resume_loop())

    try:
        loop.run_forever()
    finally:
        daemon.shutdown()
        # Not strictly required -- the kernel closes the handle on exit, which is why a
        # crash leaves nothing behind -- but releasing here makes the intent explicit and
        # keeps the guard testable in-process.
        guard.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
