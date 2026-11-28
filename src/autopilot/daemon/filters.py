"""Pure semantic-search filters shared by find and memory actions."""
from __future__ import annotations

from typing import Any


def normalize_find_filters(params: dict[str, Any]) -> dict[str, Any]:
    """Validates semantic-search filters without touching UIA.

    An empty filter set is an error rather than a full tree dump: "find" with no
    criterion has no answer, and returning the first N nodes would look like a
    match while actually being an arbitrary slice.
    """
    filters: dict[str, Any] = {}
    for key in ("name", "role", "automation_id", "element_class"):
        value = params.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} должен быть строкой")
        value = value.strip()
        if value:
            filters[key] = value
    if not filters:
        raise ValueError(
            "Нет критерия поиска: укажите name, role, automation_id или element_class."
        )
    raw_limit = params.get("max_results")
    limit = 10 if raw_limit is None else int(raw_limit)
    if not 1 <= limit <= 50:
        raise ValueError(
            f"max_results={limit} вне диапазона 1..50."
        )
    filters["exact"] = bool(params.get("exact", False))
    filters["enabled_only"] = bool(params.get("enabled_only", True))
    filters["max_results"] = limit
    return filters


def node_matches_filters(node: Any, filters: dict[str, Any]) -> bool:
    """Pure predicate shared by the daemon and its regression tests."""
    if filters["enabled_only"] and not getattr(node, "enabled", True):
        return False

    def matches(value: str, query: str | None) -> bool:
        if query is None:
            return True
        a = (value or "").casefold()
        b = query.casefold()
        return a == b if filters["exact"] else b in a

    name = getattr(node, "text", "") if getattr(node, "text_source", "") == "name" else ""
    return (
        matches(name, filters.get("name"))
        and matches(getattr(node, "role", ""), filters.get("role"))
        and matches(getattr(node, "automation_id", ""), filters.get("automation_id"))
        and matches(getattr(node, "class_name", ""), filters.get("element_class"))
    )
