"""Class A input: cursor, keyboard, scroll, control transfer and sequences."""
from __future__ import annotations

import asyncio
from typing import Any

from autopilot import config
from autopilot.config import AutopilotState
from autopilot.daemon.pause import pause_message
from autopilot.platform import event_waiter
from autopilot.platform.input_controller import (
    CLICK_MODIFIERS,
    MOUSE_BUTTONS,
    MOUSE_SUB_ACTIONS,
    SCROLL_DIRECTIONS,
    TEXT_MODES,
)
from autopilot.safety import host_guard, risk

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


class InputActionsMixin:
    """Class A actions: they move the real cursor or send real keystrokes."""

    async def _point_context(
        self, abs_x: int, abs_y: int
    ) -> tuple[int | None, int | None, str]:
        """Resolves the window, owning PID and app label at a desktop point."""
        hwnd = await asyncio.to_thread(host_guard.hwnd_at_point, abs_x, abs_y)
        pid = await asyncio.to_thread(host_guard.pid_of_window, hwnd) if hwnd else None
        return hwnd, pid, self._app_context(pid, hwnd)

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
        """Releases session control and hides the HUD neon border.

        During USER_OVERRIDE this only hides the frame. Clearing the input state
        here would let an agent undo a physical takeover through the escape hatch
        that exists to hide the overlay; the pause is cleared by the operator's
        Ctrl+Alt+Space or by the idle timer.
        """
        paused = self.input_ctrl.state == AutopilotState.USER_OVERRIDE
        if not paused:
            self.input_ctrl.set_state(AutopilotState.IDLE)
        self.overlay.sig_set_state.emit(AutopilotState.IDLE.value)
        return {
            "status": "ok",
            "state": self.input_ctrl.state.value,
            "data": {
                "message": (
                    "Рамка HUD скрыта; пауза пользователя сохранена."
                    if paused else
                    "Управление освобождено. HUD рамка отключена."
                ),
            },
        }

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
        abs_end_x: int | None = None
        abs_end_y: int | None = None
        if sub_action == "drag":
            abs_end_x = left + int(round(int(params.get("end_x", x)) * sx))
            abs_end_y = top + int(round(int(params.get("end_y", y)) * sy))

        # Guarded before the state change and before the ripple, so a refusal leaves
        # no visible trace on the desktop. Coordinate actions get no override: unlike
        # a window-addressed verb, nothing in the request says what the point will
        # land on, so an "I meant to" from the caller is not evidence.
        _hwnd, pid, app = await self._point_context(abs_x, abs_y)
        guard = self._host_refusal(
            pid, False, f"точка ({abs_x}, {abs_y})", "mouse_action")
        if guard is not None:
            return guard

        levels = [self._risk_of("click", app=app)]
        end_app = ""
        if sub_action == "drag" and abs_end_x is not None and abs_end_y is not None:
            # A drag delivers input to both points. Checking only where it starts
            # allowed a file or text to be dropped into the host chat, a messenger,
            # or another protected window.
            _end_hwnd, end_pid, end_app = await self._point_context(abs_end_x, abs_end_y)
            end_guard = self._host_refusal(
                end_pid, False, f"конечная точка ({abs_end_x}, {abs_end_y})",
                "mouse_action")
            if end_guard is not None:
                return end_guard
            levels.append(self._risk_of("click", app=end_app))
        level = risk.stricter(*levels)
        committing_click = sub_action in (
            "click", "double_click", "right_click", "middle_click",
            "triple_click", "mouse_down", "drag",
        )
        if committing_click:
            gate = await self._require_physical_confirmation(
                level,
                (f"mouse {sub_action} из ({abs_x}, {abs_y}), приложение {app or '?'} "
                 f"в ({abs_end_x}, {abs_end_y}), приложение {end_app or '?'}"
                 if sub_action == "drag" else
                 f"mouse {sub_action} в ({abs_x}, {abs_y}), приложение {app or '?'}"))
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
            assert abs_end_x is not None and abs_end_y is not None
            await asyncio.to_thread(
                self.input_ctrl.drag, abs_x, abs_y, abs_end_x, abs_end_y)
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
        # A request may carry both. Classifying only the hotkey let a benign
        # combination such as "right" mask arbitrary text typed into a password
        # manager, so each payload contributes to one merged classification.
        levels: list[risk.Risk] = []
        if hotkey:
            levels.append(self._risk_of("hotkey", verb=str(hotkey), app=app))
        if text is not None:
            # Typing into a field is a write. Its level cannot come from a control
            # name, because keyboard input names no control -- only the focused
            # application, which is what makes a critical app matter here.
            levels.append(self._risk_of("element", verb="set_value", app=app))
        level = risk.stricter(*levels)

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
        geometry: tuple[int, int, float, float] | None = None
        probe_x: int
        probe_y: int
        if x is not None or y is not None:
            if x is None or y is None:
                return {
                    "status": "error",
                    "message": "Указана только одна координата: нужны x и y вместе; "
                               "прокрутка НЕ выполнена.",
                }
            frame_x, frame_y = int(x), int(y)
            # Without this check the point was scaled and used before the frame
            # boundary was enforced, so an impossible coordinate could still move
            # the real cursor to an arbitrary place.
            rejected = self._reject_out_of_frame(
                mon_idx, [("Координаты", frame_x, frame_y)],
                params.get("image_width"))
            if rejected is not None:
                return rejected
            geometry = self._update_overlay_target(mon_idx)
            left, top, sx, sy = geometry
            probe_x = left + int(round(frame_x * sx))
            probe_y = top + int(round(frame_y * sy))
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

        if geometry is not None and x is not None and y is not None:
            left, top, sx, sy = geometry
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
