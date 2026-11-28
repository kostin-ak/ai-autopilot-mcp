"""Shared MCP runtime: server object, transport to the daemon, response shaping.

Tool definitions live in ``gateway.server`` and its tool modules; this module must
not import them, so registration stays a one-way dependency.
"""
import asyncio
import json
import logging
import os
import uuid
from typing import Any

import websockets
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent

from autopilot import config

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
