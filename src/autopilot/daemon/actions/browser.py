"""Browser mode B observations over the existing UIA/MSAA tree."""
from __future__ import annotations

import asyncio
from typing import Any

from autopilot.browser import targets as browser_targets
from autopilot.platform.uia_client import DEFAULT_MAX_DEPTH


class BrowserActionsMixin:
    """Read-only browser chrome and page-context actions."""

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
