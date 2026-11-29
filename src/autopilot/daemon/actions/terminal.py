"""Console buffer actions: read, write and wait through UIA TextPattern."""
from __future__ import annotations

import asyncio
from typing import Any

from autopilot.platform.uia_client import TERMINAL_BUFFER_ROWS
from autopilot.safety import host_guard


class TerminalActionsMixin:
    """Class B console actions; no cursor is moved."""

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

        app = self._app_context(pid, handle)
        level = self._risk_of("terminal", verb=str(text), app=app)
        gate = await self._require_physical_confirmation(
            level, f"ввод в терминал окна {handle} ({app or '?'})")
        if gate is not None:
            gate["_risk"] = level
            return gate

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
            "_risk": level,
            "data": {
                "handle": handle, "resolution": how, "ok": res.ok,
                "verified": res.verified, "weak_verification": res.weak_verification,
                "input_hwnd": res.input_hwnd, "posted": res.posted,
                "chars": res.chars, "host": res.host, "message": res.message,
                "tail": res.tail,
                "app": app, "risk_level": level.level, "risk_reason": level.reason,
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
