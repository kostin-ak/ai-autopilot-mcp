"""Class B element actions: find-and-act retries and single verbs."""
from __future__ import annotations

import asyncio
from typing import Any

from autopilot.daemon.filters import normalize_find_filters
from autopilot.safety import host_guard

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


class ElementsActionsMixin:
    """Element verbs addressed by snapshot path, not by pixels."""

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
