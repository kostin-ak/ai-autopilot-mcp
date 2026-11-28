"""Regression tests for generic autonomy additions.

`find_element` and `execute_input_sequence` are not Paint helpers. They remove two
agent-wide costs: dumping an accessibility tree to locate one control, and paying
one screenshot per physical input step. These tests cover the pure validation and
matching layer; live behaviour is checked separately on a real desktop target.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from autopilot_daemon import (
    node_matches_filters,
    normalize_find_filters,
    validate_input_sequence,
)
from mcp_server import _format_image_and_text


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
