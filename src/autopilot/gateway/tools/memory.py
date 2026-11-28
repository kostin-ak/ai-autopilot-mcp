"""MCP tools for memory."""
from typing import Any

from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    mcp,
)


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
    resp = await runtime._send_daemon_request("remember_task", {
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
    resp = await runtime._send_daemon_request("recall_task", {"name": name, "verify": verify})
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
    resp = await runtime._send_daemon_request("forget_task", {"name": name})
    if resp.get("status") != "ok":
        return f"Память не обновлена: {resp.get('message', 'Неизвестная ошибка')}"
    return str(resp.get("data", {}).get("message", ""))

@mcp.tool(structured_output=False)
async def list_tasks() -> str:
    """Lists named tasks with their fact counts, newest first."""
    resp = await runtime._send_daemon_request("list_tasks", {})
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

