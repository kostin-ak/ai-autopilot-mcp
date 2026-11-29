"""Application launch, window attachment and declarative profile actions."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from autopilot.apps import profiles as app_profiles
from autopilot.safety import host_guard

logger = logging.getLogger(__name__)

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


class AppsActionsMixin:
    """Methods for launching, attaching and profiling applications."""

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
        executable_name = Path(executable).name
        level = self._risk_of("launch", verb=executable_name, app=executable_name)
        # A shell launcher with caller-supplied arguments is arbitrary code execution.
        # The gate has to fire before Popen, or the refusal is only a log line.
        gate = await self._require_physical_confirmation(
            level, f"запуск {executable_name!r}, аргументов={len(arguments)}")
        if gate is not None:
            gate["_risk"] = level
            return gate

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
            "_risk": level,
            "data": {
                "message": (
                    f"Запущено {executable_name} (pid={proc.pid}), "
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
