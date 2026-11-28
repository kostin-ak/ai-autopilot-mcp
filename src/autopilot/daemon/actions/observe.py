"""Read-only observation: screen, windows, UIA snapshots, OCR and HUD state."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from autopilot import config
from autopilot.daemon.filters import node_matches_filters, normalize_find_filters
from autopilot.platform import input_controller, virtual_desktop, vision_engine
from autopilot.platform.uia_client import (
    ACTIONABLE_PATTERNS,
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_NODES,
    DEFAULT_TIME_BUDGET_S,
)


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

class ObserveActionsMixin:
    """Read-only actions: they never move the cursor or change a window."""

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
