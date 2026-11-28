"""Window-level Class B verbs and the shared action envelope."""
from __future__ import annotations

import asyncio
from typing import Any

from autopilot.safety import host_guard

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


class WindowsActionsMixin:
    """Window verbs: the same gating and envelope as element actions."""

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
