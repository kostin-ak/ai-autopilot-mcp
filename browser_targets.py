"""Browser landmarks from a bounded UIA snapshot, without a browser protocol.

This is the UIA/MSAA mode from ADR-0005: an already-running browser is used as it
is, with no debug port and no restart. Firefox publishes stable AutomationIds for
the browser chrome even when its localized labels change. Web content remains a
normal UIA tree; these addresses are only for the browser chrome around it.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable

# The browser chrome is excluded from page observations by identity, not by a
# localized label. A page can contain its own buttons and TabItems; without these
# roots they would be reported as browser controls, and a close button could be
# offered as something safe to invoke.
CHROME_AUTOMATION_IDS = frozenset({
    "nav-bar", "TabsToolbar", "PersonalToolbar", "tabbrowser-tabs",
})

# Roles that are useful to an agent without giving it browser chrome controls.
PAGE_ACTION_ROLES = frozenset({
    "Hyperlink", "Button", "Edit", "ComboBox", "ListItem", "MenuItem",
    "RadioButton", "CheckBox",
})

DEFAULT_PAGE_CONTEXT_LIMIT = 25


def _descends(path: str, prefix: str) -> bool:
    """True when a sibling-index path is inside another path's subtree."""
    if path == prefix:
        return True
    return path.startswith(prefix + ".")


def _node_summary(node) -> dict:
    """Keeps the stable identity separate from the snapshot-relative action path."""
    return {
        "path": node.path,
        "automation_id": node.automation_id,
        "text": node.text,
        "role": node.role,
        "offscreen": node.offscreen,
        "clickable": list(node.clickable) if node.clickable else None,
        "patterns": list(node.patterns),
    }


def _chrome_paths(snapshot, landmarks: dict) -> tuple[str, ...]:
    """Snapshot paths for the browser chrome roots we can identify reliably."""
    paths: list[str] = []
    for key in ("address_bar", "tab_strip", "bookmarks_toolbar"):
        summary = landmarks.get(key) or {}
        if summary.get("path"):
            paths.append(summary["path"])
    for node in snapshot.nodes:
        if getattr(node, "automation_id", "") in CHROME_AUTOMATION_IDS:
            paths.append(node.path)
    return tuple(dict.fromkeys(paths))


def find_page_context(snapshot, landmarks: dict,
                      limit: int = DEFAULT_PAGE_CONTEXT_LIMIT) -> dict:
    """Describes page content from one bounded UIA snapshot, without a protocol.

    Only descendants of a page Document count as page controls. UIA/MSAA exposes
    no navigation lifecycle, so loading is reported as unknown instead of being
    guessed from a screenshot or from the presence of a Document node. Paths are
    snapshot-relative and must be re-read before acting.
    """
    limit = max(1, int(limit))
    chrome = _chrome_paths(snapshot, landmarks)

    def is_chrome(path: str) -> bool:
        return any(_descends(path, root) for root in chrome)

    document_nodes = [
        node for node in snapshot.nodes
        if node.role == "Document" and not is_chrome(node.path)
    ]
    documents = [_node_summary(node) for node in document_nodes]

    # Only descendants of a page Document are page controls. Window captions,
    # system buttons and Firefox context menus also live outside the chrome roots
    # identified above; treating "not chrome" as "page" would offer them as safe
    # elements to act on.
    document_paths = tuple(node.path for node in document_nodes)

    def is_page_content(path: str) -> bool:
        return any(_descends(path, root) for root in document_paths)

    content = [node for node in snapshot.nodes if is_page_content(node.path)]
    actionable = [
        node for node in content
        if node.role in PAGE_ACTION_ROLES
        and node.text
        and not getattr(node, "offscreen", False)
        and getattr(node, "clickable", None)
    ]
    counts = Counter(node.role for node in actionable)

    focused_node = next(
        (node for node in snapshot.nodes if getattr(node, "has_focus", False)), None)
    selected_tab = landmarks.get("selected_tab") or {}
    warnings: list[str] = [
        "UIA/MSAA не сообщает состояние загрузки: network idle не доказан."
    ]
    if not documents:
        warnings.append("Узел Document страницы в этом снимке не найден.")
    if len(actionable) > limit:
        warnings.append(
            f"Показано {limit} из {len(actionable)} доступных элементов страницы.")

    return {
        "browser": landmarks.get("browser", "unknown"),
        "url": landmarks.get("address_value"),
        "page_title": selected_tab.get("text") or (
            documents[0]["text"] if documents else None),
        "selected_tab_path": selected_tab.get("path"),
        "documents": documents,
        "focused": _node_summary(focused_node) if focused_node is not None else None,
        "counts": {
            "documents": len(documents),
            "links": counts["Hyperlink"],
            "buttons": counts["Button"],
            "edits": counts["Edit"] + counts["ComboBox"],
            "all_actionable": len(actionable),
        },
        "elements": [_node_summary(node) for node in actionable[:limit]],
        "loading": "unknown",
        "warnings": warnings,
    }


def find_browser_landmarks(
    snapshot,
    selected_reader: Callable[[str], bool | None] | None = None,
    address_value: str | None = None,
) -> dict:
    """Finds browser chrome landmarks and lists tabs without exposing close buttons.

    The returned ``path`` values are valid only for this snapshot, exactly like any
    other snapshot path. ``automation_id`` is the stable hint used to find them again.
    A selected tab is read through SelectionItem, not inferred from text or focus.
    """
    nodes = list(snapshot.nodes)
    by_id = {node.automation_id: node for node in nodes if node.automation_id}

    address = (
        by_id.get("urlbar-input")
        or by_id.get("address and search bar")
        or by_id.get("Address and search bar")
    )
    tab_strip = by_id.get("tabbrowser-tabs")
    if tab_strip is not None:
        tabs = [node for node in nodes
                if node.role == "TabItem" and _descends(node.path, tab_strip.path)]
    else:
        # A page can expose its own TabItem widgets. Without the browser chrome's
        # tab-strip identity those are not browser tabs, so absence is the honest answer.
        tabs = []

    firefox = bool(by_id.get("TabsToolbar") or by_id.get("nav-bar")
                   or by_id.get("urlbar-input"))
    browser_kind = "firefox" if firefox else ("chromium" if address else "unknown")
    warnings: list[str] = []
    if address is None:
        warnings.append("Адресная строка не найдена в этом снимке.")
    if tab_strip is None and not tabs:
        warnings.append("Полоса вкладок не найдена в этом снимке.")

    tab_items = []
    selected = None
    for tab in tabs:
        is_selected = selected_reader(tab.path) if selected_reader else None
        item = _node_summary(tab)
        item["selected"] = is_selected
        tab_items.append(item)
        if is_selected:
            selected = item

    bookmarks_toolbar = by_id.get("PersonalToolbar")
    if bookmarks_toolbar is None:
        bookmarks = []
        warnings.append("Панель закладок не найдена в этом снимке: она может быть скрыта.")
    else:
        bookmarks = [
            _node_summary(node) for node in nodes
            if _descends(node.path, bookmarks_toolbar.path)
            and node.role in {"Hyperlink", "Button", "MenuItem"}
            and node.text
        ]

    result = {
        "browser": browser_kind,
        "address_bar": _node_summary(address) if address else None,
        "address_value": address_value,
        "tab_strip": _node_summary(tab_strip) if tab_strip else None,
        "selected_tab": selected,
        "tabs": tab_items,
        "bookmarks_toolbar": _node_summary(bookmarks_toolbar) if bookmarks_toolbar else None,
        "bookmarks": bookmarks,
        "warnings": warnings,
    }
    return result


def format_browser_landmarks(data: dict) -> str:
    """Compact text for the MCP response; paths are directly usable with act_on_element."""
    lines = [f"Браузер: {data.get('browser', 'unknown')}"]
    address = data.get("address_bar")
    if address:
        lines.append(f"Адресная строка: path={address['path']} id={address['automation_id']}")
        if data.get("address_value"):
            lines.append(f"Адрес: {data['address_value']}")
    else:
        lines.append("Адресная строка: не найдена")
    tabs = data.get("tabs") or []
    lines.append(f"Вкладок: {len(tabs)}")
    for tab in tabs:
        selected = " [ТЕКУЩАЯ]" if tab.get("selected") else ""
        offscreen = " [ВНЕ ВИДИМОЙ ОБЛАСТИ]" if tab.get("offscreen") else ""
        patterns = ",".join(tab.get("patterns") or [])
        lines.append(f"  path={tab['path']} {tab['text']!r}{selected}{offscreen} "
                     f"{{{patterns}}}")
    selected_tab = data.get("selected_tab")
    if selected_tab:
        lines.append(f"Текущая вкладка: {selected_tab['text']!r}")
    bookmarks = data.get("bookmarks") or []
    if bookmarks:
        lines.append("Закладки:")
        for bookmark in bookmarks:
            lines.append(f"  path={bookmark['path']} {bookmark['text']!r}")
    else:
        lines.append("Закладки: не найдены в этом снимке (панель может быть скрыта).")
    for warning in data.get("warnings") or []:
        lines.append(f"Внимание: {warning}")
    return "\n".join(lines)


def format_browser_page_context(data: dict) -> str:
    """Compact text; paths are directly usable with act_on_element in this snapshot."""
    lines = [
        f"Браузер: {data.get('browser', 'unknown')}",
        f"Страница: {data.get('page_title') or '(заголовок не прочитан)'}",
        f"Адрес: {data.get('url') or '(не прочитан)'}",
        f"Загрузка: {data.get('loading', 'unknown')}",
    ]
    counts = data.get("counts") or {}
    lines.append(
        f"Документов: {counts.get('documents', 0)}, "
        f"ссылок: {counts.get('links', 0)}, кнопок: {counts.get('buttons', 0)}, "
        f"полей: {counts.get('edits', 0)}"
    )
    focused = data.get("focused")
    if focused:
        lines.append(
            f"Фокус: path={focused['path']} [{focused['role']}] "
            f"{focused['text']!r}")
    lines.append("Элементы страницы:")
    elements = data.get("elements") or []
    if not elements:
        lines.append("  (в этом снимке пригодных элементов нет)")
    for item in elements:
        automation_id = f" id={item['automation_id']}" if item["automation_id"] else ""
        lines.append(
            f"  path={item['path']} [{item['role']}] {item['text']!r}{automation_id}")
    for warning in data.get("warnings") or []:
        lines.append(f"ВНИМАНИЕ: {warning}")
    return "\n".join(lines)
