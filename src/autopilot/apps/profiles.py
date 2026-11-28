"""Declarative application profiles for the autopilot.

This is a registry of *hints*, not a set of application-specific commands. A
profile says how to recognize a target, which observation tools suit it, which
semantic landmarks are worth searching for, and which traps have been measured.
The agent still uses the generic verbs; it just no longer has to rediscover the
same application facts on every task.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Landmark:
    name: str
    intent: str
    filters: dict[str, str]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "intent": self.intent,
            "filters": dict(self.filters),
        }


@dataclass(frozen=True)
class AppProfile:
    key: str
    label: str
    image_names: tuple[str, ...]
    class_names: tuple[str, ...]
    title_hints: tuple[str, ...]
    tree_class: str
    observation_tools: tuple[str, ...]
    verbs: tuple[str, ...]
    landmarks: tuple[Landmark, ...]
    focus_hints: tuple[str, ...]
    traps: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "match": {
                "image_names": list(self.image_names),
                "class_names": list(self.class_names),
                "title_hints": list(self.title_hints),
            },
            "tree_class": self.tree_class,
            "observation_tools": list(self.observation_tools),
            "verbs": list(self.verbs),
            "landmarks": [item.to_dict() for item in self.landmarks],
            "focus_hints": list(self.focus_hints),
            "traps": list(self.traps),
        }


PROFILES: tuple[AppProfile, ...] = (
    AppProfile(
        key="browser-firefox",
        label="Mozilla Firefox",
        image_names=("firefox.exe",),
        class_names=("MozillaWindowClass",),
        title_hints=("mozilla firefox",),
        tree_class="rich",
        observation_tools=("get_browser_landmarks", "get_browser_page_context",
                           "get_snapshot", "get_screen_state"),
        verbs=("act_on_element", "find_element", "execute_batch"),
        landmarks=(
            Landmark("address_bar", "Navigate to a URL", {"automation_id": "urlbar-input"}),
            Landmark("tab_strip", "Select an existing tab", {"automation_id": "tabbrowser-tabs"}),
            Landmark("bookmarks", "Open a bookmark", {"automation_id": "PersonalToolbar"}),
        ),
        focus_hints=(
            "Prefer UIA patterns; the browser need not be foreground.",
            "Read the selected tab through SelectionItem, not keyboard focus.",
            "Page context reports UIA elements; loading is unknown without a protocol.",
        ),
        traps=(
            "Do not close tabs: this profile never grants tab-closing permission.",
            "Snapshot paths are relative to one walk; re-read landmarks after navigation.",
            "Firefox chrome names are localized; AutomationIds are not.",
        ),
    ),
    AppProfile(
        key="browser-chromium",
        label="Chromium / Chrome / Edge",
        image_names=("chrome.exe", "msedge.exe", "chromium.exe"),
        class_names=("Chrome_WidgetWin_1",),
        title_hints=("google chrome", "microsoft edge", "opera"),
        tree_class="rich",
        observation_tools=("get_browser_landmarks", "get_browser_page_context",
                           "get_snapshot", "get_screen_state"),
        verbs=("act_on_element", "find_element", "execute_batch"),
        landmarks=(
            Landmark("address_bar", "Navigate to a URL",
                     {"role": "Edit", "name": "Address and search bar"}),
            Landmark("tab_strip", "Select an existing tab", {"role": "Tab"}),
        ),
        focus_hints=("Prefer UIA patterns; no CDP or debug port is required.",),
        traps=(
            "Do not close tabs: this profile never grants tab-closing permission.",
            "A page may expose its own TabItem widgets; browser chrome must be identified first.",
        ),
    ),
    AppProfile(
        key="notepad",
        label="Windows Notepad",
        image_names=("notepad.exe",),
        class_names=("Notepad",),
        title_hints=("блокнот", "notepad"),
        tree_class="partial",
        observation_tools=("get_snapshot", "find_element", "get_screen_state"),
        verbs=("act_on_element", "set_value", "window_action"),
        landmarks=(
            Landmark("editor", "Read or write document text",
                     {"role": "Document", "name": "Text editor"}),
            Landmark("editor_fallback", "Read or write document text",
                     {"role": "Edit"}),
        ),
        focus_hints=("Use UIA ValuePattern where exposed; fall back to keyboard only if needed.",),
        traps=(
            "Windows 11 puts the visible window on a child PID; match process trees, not only the launcher PID.",
            "Titles are localized; 'Без имени' means an unsaved document.",
        ),
    ),
    AppProfile(
        key="terminal",
        label="Windows console",
        image_names=("windowsterminal.exe", "conhost.exe", "cmd.exe", "powershell.exe", "pwsh.exe"),
        class_names=("Windows.UI.Core.CoreWindow", "ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"),
        title_hints=("terminal", "powershell", "command prompt"),
        tree_class="terminal",
        observation_tools=("read_terminal", "wait_terminal"),
        verbs=("write_terminal", "read_terminal", "wait_terminal"),
        landmarks=(
            Landmark("input_child", "Post characters to the real input window",
                     {"class_name": "Windows.UI.Core.CoreWindow"}),
        ),
        focus_hints=("Write through WM_CHAR to the input child; do not type into the top-level XAML island.",),
        traps=(
            "Terminal ValuePattern reports IsReadOnly=0, accepts SetValue and changes nothing.",
            "Always confirm a write by reading the buffer back.",
        ),
    ),
    AppProfile(
        key="explorer",
        label="File Explorer",
        image_names=("explorer.exe",),
        class_names=("CabinetWClass",),
        title_hints=("проводник", "explorer"),
        tree_class="partial",
        observation_tools=("get_snapshot", "find_element", "get_screen_state"),
        verbs=("act_on_element", "window_action"),
        landmarks=(
            Landmark("address_bar", "Navigate to a folder", {"role": "Edit", "name": "Address"}),
            Landmark("search", "Search inside the folder", {"role": "Edit", "name": "Search"}),
        ),
        focus_hints=("Content-pane items are often opaque to UIA; use OCR only for those.",),
        traps=(
            "explorer.exe is shell infrastructure and is excluded from the host tree; ordinary clicks there are allowed.",
            "A minimized Explorer window captures as black; restore it before a pixel observation.",
        ),
    ),
    AppProfile(
        key="generic-dialog",
        label="Native Windows dialog",
        image_names=(),
        class_names=("#32770",),
        title_hints=(),
        tree_class="rich",
        observation_tools=("get_snapshot", "find_element", "get_screen_state"),
        verbs=("act_on_element", "execute_batch"),
        landmarks=(
            Landmark("confirm", "Confirm the dialog", {"role": "Button", "name": "OK"}),
            Landmark("cancel", "Cancel the dialog", {"role": "Button", "name": "Cancel"}),
            Landmark("save", "Save a file", {"role": "Button", "name": "Save"}),
        ),
        focus_hints=("Dialog buttons are usually reachable through Invoke without focus.",),
        traps=("Button names are localized; match by role and AutomationId when available.",),
    ),
)


BY_KEY = {profile.key: profile for profile in PROFILES}


def list_profiles() -> list[dict]:
    return [profile.to_dict() for profile in PROFILES]


def match_profile(
    image_name: str | None = None,
    class_name: str | None = None,
    title: str | None = None,
) -> tuple[AppProfile | None, list[str]]:
    """Scores measured identity signals and returns the best profile.

    Image name and class name are stronger than a localized title. A title hint
    alone is only a weak signal and cannot beat an exact executable or class.
    The evidence list makes a wrong bind visible instead of presenting a guess
    as a fact.
    """
    image = (image_name or "").casefold()
    cls = (class_name or "").casefold()
    title_text = (title or "").casefold()
    best: AppProfile | None = None
    best_score = 0
    evidence: list[str] = []
    for profile in PROFILES:
        score = 0
        hits: list[str] = []
        if image and image in profile.image_names:
            score += 4
            hits.append(f"image={image}")
        if cls and cls in profile.class_names:
            score += 3
            hits.append(f"class={cls}")
        if title_text and any(hint in title_text for hint in profile.title_hints):
            score += 1
            hits.append(f"title~{title_text}")
        if score > best_score:
            best, best_score, evidence = profile, score, hits
    return (best if best_score >= 3 else None), evidence


def get_profile(key: str) -> AppProfile | None:
    return BY_KEY.get(key.casefold().strip())
