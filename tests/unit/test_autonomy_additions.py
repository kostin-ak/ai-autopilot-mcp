"""Regression tests for generic autonomy additions.

The additions are not Paint helpers. They remove agent-wide costs: dumping an
accessibility tree to locate one control, paying one screenshot per input step,
and re-specifying a window handle on every call. These tests cover the pure
validation and matching layer; live behaviour is checked on a real desktop.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from autopilot.daemon import app as daemon
from autopilot.daemon.actions import apps as app_actions
from autopilot.daemon.actions.apps import (
    descendant_pids,
    protected_host_names,
    validate_launch_request,
)
from autopilot.daemon.app import (
    AutopilotDaemon,
    node_matches_filters,
    normalize_find_filters,
    validate_input_sequence,
)
from autopilot.gateway.server import _format_image_and_text


def node(**kwargs):
    base = {
        "text": "Овал",
        "text_source": "name",
        "role": "Button",
        "automation_id": "",
        "class_name": "Button",
        "enabled": True,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_find_filters_require_a_criterion():
    with pytest.raises(ValueError, match="Нет критерия поиска"):
        normalize_find_filters({})


@pytest.mark.parametrize("limit", [0, 51, -1])
def test_find_filters_reject_out_of_range_limit(limit):
    with pytest.raises(ValueError, match="max_results"):
        normalize_find_filters({"name": "Овал", "max_results": limit})


def test_find_filters_match_name_case_insensitively_but_not_class_hint():
    filters = normalize_find_filters({"name": "овал", "role": "button"})
    assert node_matches_filters(node(), filters)
    assert not node_matches_filters(node(text_source="class"), filters)


def test_find_filters_exact_disables_substring():
    exact = normalize_find_filters({"name": "вал", "exact": True})
    substring = normalize_find_filters({"name": "вал"})
    assert not node_matches_filters(node(), exact)
    assert node_matches_filters(node(), substring)


def test_find_filters_skip_disabled_when_requested():
    filters = normalize_find_filters({"name": "Овал"})
    assert not node_matches_filters(node(enabled=False), filters)
    filters = normalize_find_filters({"name": "Овал", "enabled_only": False})
    assert node_matches_filters(node(enabled=False), filters)


def test_input_sequence_rejects_empty_and_unknown_kind():
    prepared, error = validate_input_sequence([])
    assert prepared is None and error
    prepared, error = validate_input_sequence([{"kind": "element", "action": "invoke"}])
    assert prepared is None and "kind" in error


def test_input_sequence_rejects_mixed_monitor_space():
    prepared, error = validate_input_sequence(
        [{"kind": "mouse", "action": "click", "x": 1, "y": 2, "monitor_index": 2}],
        monitor_index=1,
    )
    assert prepared is None and "monitor_index" in error


@pytest.mark.parametrize(
    "step",
    [
        {"kind": "mouse", "action": "click", "y": 1},
        {"kind": "keyboard", "text": "hello", "dry_run": True},
        {"kind": "mouse", "action": "click", "x": 1, "y": 2, "capture": True},
        {"kind": "keyboard", "text_mode": "unicode"},
    ],
)
def test_input_sequence_rejects_bad_steps_before_execution(step):
    prepared, error = validate_input_sequence([step])
    assert prepared is None and error


def test_input_sequence_prepares_single_lock_scope():
    steps = [
        {"kind": "mouse", "action": "drag", "x": 1, "y": 2,
         "end_x": 3, "end_y": 4, "instant": True},
        {"kind": "keyboard", "hotkey": "ctrl+s"},
        {"kind": "scroll", "direction": "down", "amount": 2},
    ]
    prepared, error = validate_input_sequence(
        steps, monitor_index=1, image_width=1600
    )
    assert not error
    assert [action for action, _ in prepared] == [
        "mouse_action", "keyboard_action", "scroll_screen"
    ]
    assert all(payload["capture"] is False for _, payload in prepared)
    assert all("kind" not in payload for _, payload in prepared)
    assert all(payload["monitor_index"] == 1 for _, payload in prepared)
    assert all(payload["image_width"] == 1600 for _, payload in prepared)
    assert prepared[0][1]["end_x"] == 3


def test_frame_text_reports_crop_scale():
    resp = {
        "status": "ok",
        "data": {
            "crop": {
                "frame": [380, 25, 580, 85],
                "full_scale": [2.0, 2.0],
                "note": "кадр возвращён в нативном разрешении области",
            }
        },
    }
    text = "".join(
        getattr(block, "text", "") for block in _format_image_and_text(resp)
    )
    assert "Кроп: frame=[380, 25, 580, 85]" in text
    assert "full_scale=[2.0, 2.0]" in text
    assert "нативном разрешении" in text


def test_launch_request_resolves_without_a_shell(tmp_path, monkeypatch):
    exe = tmp_path / "automation_app.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(app_actions.shutil, "which", lambda value: str(exe))
    prepared, error = validate_launch_request(
        "automation_app", ["--mode", "safe"], 1.5, False, {"notepad.exe"}
    )
    assert not error
    assert prepared == (str(exe), ["--mode", "safe"], 1.5)


def test_launch_window_lookup_includes_child_processes():
    table = {
        10: (1, "launcher.exe"),
        11: (10, "app.exe"),
        12: (11, "renderer.exe"),
        99: (1, "other.exe"),
    }
    assert descendant_pids(10, table) == {10, 11, 12}


def test_launch_guard_names_only_the_protected_tree():
    """A process merely running elsewhere must not become a forbidden host app.

    `names` is the whole process table; `pids` is the handshake-time host tree.
    Conflating them refused an ordinary notepad launch once that process was
    running anywhere on the machine.
    """
    tree = daemon.host_guard.HostTree(
        root_pid=10, pids=frozenset({10, 11}),
        names={10: "opencode.exe", 11: "python.exe", 99: "notepad.exe"},
    )
    assert protected_host_names(tree) == {"opencode.exe", "python.exe"}
    assert protected_host_names(None) == set()


def test_launch_request_refuses_a_host_executable(tmp_path, monkeypatch):
    exe = tmp_path / "app.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(app_actions.shutil, "which", lambda value: str(exe))
    prepared, error = validate_launch_request("app", [], 1, False, {"APP.EXE"})
    assert prepared is None and "запрещён" in error
    prepared, error = validate_launch_request("app", [], 1, True, {"APP.EXE"})
    assert prepared is not None and not error


@pytest.mark.parametrize(
    "arguments, wait_s",
    [(["--flag", 3], 1), (["bad\x00arg"], 1), ([], 31), ([], -1), ([], "soon")],
)
def test_launch_request_rejects_bad_arguments_and_waits(arguments, wait_s):
    prepared, error = validate_launch_request(__file__, arguments, wait_s, False, set())
    assert prepared is None and error


def test_resolve_target_uses_attached_handle_only_without_criteria():
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    d._attached_target = {"handle": 42}
    d.uia = SimpleNamespace(is_window=lambda _h: True)
    assert asyncio.run(d._resolve_target({})) == (42, "attached")

    d.uia.resolve_handle = lambda hwnd, title, cls: (77, "hwnd", 1)
    assert asyncio.run(d._resolve_target({"hwnd": 77})) == (77, "hwnd")


def test_resolve_target_clears_a_dead_attached_handle():
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    d._attached_target = {"handle": 42}
    d.uia = SimpleNamespace(is_window=lambda _h: False)
    handle, reason = asyncio.run(d._resolve_target({}))
    assert handle is None and "закрылось" in reason
    assert d._attached_target is None
