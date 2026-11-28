"""Named task memory: verified facts, not screenshots or unverified claims."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from autopilot.daemon.filters import normalize_find_filters
from autopilot.memory import tasks as task_memory


class MemoryActionsMixin:
    """Remember, recall, forget and list task-scoped facts."""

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
