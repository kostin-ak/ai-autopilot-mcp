"""Browser chrome is addressed by stable AutomationIds, not localized labels."""
from __future__ import annotations

from types import SimpleNamespace

from autopilot.browser import targets as browser_targets


def node(path, role, *, automation_id="", text="", patterns=(), offscreen=False,
         clickable=(10, 10)):
    return SimpleNamespace(
        path=path, role=role, automation_id=automation_id, text=text,
        class_name="", offscreen=offscreen, clickable=clickable,
        patterns=tuple(patterns),
    )


def firefox_snapshot():
    return SimpleNamespace(nodes=[
        node("28", "ToolBar", automation_id="TabsToolbar"),
        node("28.1", "Tab", automation_id="tabbrowser-tabs"),
        node("28.1.1", "TabItem", text="First", patterns=("SelectionItem", "ScrollItem"),
             clickable=(20, 20)),
        node("28.1.1.0", "Button", text="Close tab", patterns=("Invoke",)),
        node("28.1.5", "TabItem", text="Second", patterns=("SelectionItem", "ScrollItem"),
             clickable=(80, 20)),
        node("30", "ToolBar", automation_id="nav-bar"),
        node("30.5.1", "ComboBox", automation_id="urlbar-input",
             patterns=("Value", "Text", "ExpandCollapse")),
    ])


def page_snapshot():
    snap = firefox_snapshot()
    # These live outside both the browser chrome and the page: a system window
    # button and a Firefox context menu. Neither may be offered as a page control.
    snap.nodes.extend([
        node("1.3", "Button", text="Закрыть", clickable=(5, 5)),
        node("17.0", "MenuItem", text="Обновить", clickable=(7, 7)),
    ])
    snap.nodes.extend([
        node("40", "Document", text="Example page", clickable=None),
        node("40.1", "Hyperlink", text="Docs", clickable=(100, 100)),
        node("40.2", "Button", text="Send", clickable=(110, 110)),
        node("40.3", "Edit", text="Search", clickable=(120, 120)),
    ])
    return snap


class TestBrowserLandmarks:
    def test_firefox_addresses_are_found_by_automation_id(self):
        data = browser_targets.find_browser_landmarks(
            firefox_snapshot(), address_value="vk.ru/kostin_ak")
        assert data["browser"] == "firefox"
        assert data["address_bar"]["path"] == "30.5.1"
        assert data["address_bar"]["automation_id"] == "urlbar-input"
        assert data["address_value"] == "vk.ru/kostin_ak"
        assert data["tab_strip"]["automation_id"] == "tabbrowser-tabs"

    def test_close_buttons_are_not_tabs_even_inside_the_tab_subtree(self):
        data = browser_targets.find_browser_landmarks(firefox_snapshot())
        assert [tab["path"] for tab in data["tabs"]] == ["28.1.1", "28.1.5"]
        assert "Close tab" not in [tab["text"] for tab in data["tabs"]]

    def test_selected_tab_is_read_not_inferred(self):
        reads = []

        def selected(path):
            reads.append(path)
            return path == "28.1.5"

        data = browser_targets.find_browser_landmarks(firefox_snapshot(), selected)
        assert reads == ["28.1.1", "28.1.5"]
        assert data["selected_tab"]["path"] == "28.1.5"

    def test_a_bookmark_toolbar_is_listed_but_the_hidden_one_is_a_warning(self):
        snap = firefox_snapshot()
        snap.nodes.append(node("31", "ToolBar", automation_id="PersonalToolbar"))
        snap.nodes.extend([
            node("31.0", "Hyperlink", text="Docs"),
            node("32.0", "Hyperlink", text="Not in the toolbar"),
        ])
        data = browser_targets.find_browser_landmarks(snap)
        assert [item["text"] for item in data["bookmarks"]] == ["Docs"]

        hidden = browser_targets.find_browser_landmarks(firefox_snapshot())
        assert hidden["bookmarks"] == []
        assert any("Панель закладок" in warning for warning in hidden["warnings"])

    def test_an_unknown_tree_is_not_claimed_as_a_browser(self):
        snap = SimpleNamespace(nodes=[node("0", "Edit", automation_id="message",
                                           patterns=("Value",))])
        data = browser_targets.find_browser_landmarks(snap)
        assert data["browser"] == "unknown"
        assert data["address_bar"] is None
        assert data["tabs"] == []
        assert any("Адресная строка" in warning for warning in data["warnings"])

    def test_page_tab_widgets_are_not_misidentified_as_browser_tabs(self):
        snap = firefox_snapshot()
        snap.nodes = [n for n in snap.nodes if n.automation_id != "tabbrowser-tabs"]
        snap.nodes.extend([
            node("29.0.0", "Document", text="Page"),
            node("29.0.0.0", "TabItem", text="Page widget",
                 patterns=("SelectionItem",)),
        ])
        data = browser_targets.find_browser_landmarks(snap)
        assert data["tabs"] == []
        assert data["selected_tab"] is None

    def test_formatter_keeps_action_paths_and_selection_state(self):
        data = browser_targets.find_browser_landmarks(
            firefox_snapshot(), selected_reader=lambda path: path == "28.1.1",
            address_value="vk.ru/kostin_ak",
        )
        text = browser_targets.format_browser_landmarks(data)
        assert "path=30.5.1" in text
        assert "vk.ru/kostin_ak" in text
        assert "path=28.1.1 'First' [ТЕКУЩАЯ]" in text
        assert "path=28.1.1.0" not in text


class TestPageContext:
    def _landmarks(self, snap):
        return browser_targets.find_browser_landmarks(
            snap, selected_reader=lambda path: path == "28.1.5",
            address_value="example.org/page",
        )

    def test_chrome_and_tab_close_buttons_are_not_page_elements(self):
        snap = page_snapshot()
        data = browser_targets.find_page_context(snap, self._landmarks(snap))
        paths = [item["path"] for item in data["elements"]]
        assert paths == ["40.1", "40.2", "40.3"]
        assert "28.1.1.0" not in paths
        assert "1.3" not in paths
        assert "17.0" not in paths
        assert data["url"] == "example.org/page"
        assert data["page_title"] == "Second"
        assert data["counts"] == {
            "documents": 1, "links": 1, "buttons": 1,
            "edits": 1, "all_actionable": 3,
        }

    def test_focus_is_reported_and_loading_is_never_guessed(self):
        snap = page_snapshot()
        snap.nodes[-1].has_focus = True
        data = browser_targets.find_page_context(snap, self._landmarks(snap))
        assert data["focused"]["path"] == "40.3"
        assert data["loading"] == "unknown"
        assert any("network idle" in warning for warning in data["warnings"])

    def test_element_limit_is_explicit_not_silent(self):
        snap = page_snapshot()
        data = browser_targets.find_page_context(
            snap, self._landmarks(snap), limit=1)
        assert len(data["elements"]) == 1
        assert data["counts"]["all_actionable"] == 3
        assert any("Показано 1 из 3" in warning for warning in data["warnings"])

    def test_formatter_keeps_action_paths_and_warnings(self):
        snap = page_snapshot()
        data = browser_targets.find_page_context(snap, self._landmarks(snap))
        text = browser_targets.format_browser_page_context(data)
        assert "path=40.1 [Hyperlink] 'Docs'" in text
        assert "example.org/page" in text
        assert "Загрузка: unknown" in text
        assert "path=28.1.1.0" not in text
        assert "Закрыть" not in text
        assert "Обновить" not in text
