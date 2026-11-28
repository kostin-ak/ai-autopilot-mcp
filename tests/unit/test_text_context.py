"""Tests for OCR text linked to nearby UIA nodes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from autopilot import config
from autopilot.daemon.app import AutopilotDaemon, distance_to_frame_box
from autopilot.platform.ocr_engine import OcrLine, OcrPage, OcrWord
from autopilot.platform.uia_client import NodeSnapshot, Snapshot


def node(path="0.0", *, point=(110, 110), text="", text_source="class"):
    return NodeSnapshot(
        depth=1, role="Button", text=text, text_source=text_source,
        automation_id="", class_name="Button", bounds=(100, 100, 140, 120),
        clickable=point, enabled=True, offscreen=False, focusable=True,
        has_focus=False, patterns=("Invoke",), path=path, text_usable=bool(text),
    )


def make_daemon(snapshot: Snapshot, *, has_window=True) -> AutopilotDaemon:
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    width = config.TARGET_IMAGE_WIDTH
    page = OcrPage(
        lines=[OcrLine(
            text="Save",
            words=(OcrWord("Save", 100, 100, 40, 20),),
            x=100, y=100, w=40, h=20,
        )],
        text="Save", language="en", elapsed_ms=12.0,
        width=width, height=720,
    )

    async def capture(_params):
        return page, width, 720, SimpleNamespace(index=1, name="primary")

    async def resolve(_params):
        return (42, "hwnd") if has_window else (None, "ни одно окно не подошло")

    d._ocr_capture = capture
    d._resolve_target = resolve
    d.vision = SimpleNamespace(
        get_monitor_bounds=lambda _index: (
            {"left": 0, "top": 0, "width": width, "height": 720},
            SimpleNamespace(index=1, name="primary"),
        )
    )
    d.uia = SimpleNamespace(snapshot=lambda *_a, **_kw: snapshot)
    d._containing_monitor_index = lambda _handle: 1
    return d


def test_distance_is_zero_inside_the_box_and_grows_outside():
    assert distance_to_frame_box((110, 110), (100, 100, 40, 20)) == 0
    assert distance_to_frame_box((150, 110), (100, 100, 40, 20)) == 11
    assert distance_to_frame_box((110, 130), (100, 100, 40, 20)) == 11


def test_an_unnamed_control_is_linked_to_the_recognized_label():
    d = make_daemon(Snapshot(
        nodes=[node(text="", text_source="class")], truncated=False,
        truncated_reason="", next_token=None, elapsed_ms=1.0,
        queries=1, failed_queries=0, warnings=[],
    ))

    out = asyncio.run(d._action_find_text_context({"text": "Save"}))

    assert out["status"] == "ok"
    data = out["data"]
    assert data["match_count"] == 1
    assert data["context"]["named_nodes"] == 0
    assert data["context"]["status"] == "linked"
    linked = data["matches"][0]["ui"][0]
    assert linked["path"] == "0.0" and linked["distance"] == 0
    assert linked["inside_box"] is True


def test_a_distant_control_is_filtered_by_radius():
    d = make_daemon(Snapshot(
        nodes=[node(path="1", point=(500, 500))], truncated=False,
        truncated_reason="", next_token=None, elapsed_ms=1.0,
        queries=1, failed_queries=0, warnings=[],
    ))

    out = asyncio.run(d._action_find_text_context(
        {"text": "Save", "radius": 20}
    ))

    assert out["data"]["context"]["status"] == "ocr_only"
    assert out["data"]["matches"][0]["ui"] == []


def test_without_a_window_the_tool_still_returns_the_pixel_address():
    d = make_daemon(Snapshot(
        nodes=[], truncated=False, truncated_reason="", next_token=None,
        elapsed_ms=1.0, queries=1, failed_queries=0, warnings=[],
    ), has_window=False)

    out = asyncio.run(d._action_find_text_context({"text": "Save"}))

    assert out["status"] == "ok"
    assert out["data"]["context"]["status"] == "ocr_only"
    assert "UIA" in out["data"]["context"]["message"]
    assert out["data"]["matches"][0]["center"] == [120, 110]


def test_empty_text_and_bad_radius_are_errors():
    d = make_daemon(Snapshot(
        nodes=[], truncated=False, truncated_reason="", next_token=None,
        elapsed_ms=1.0, queries=1, failed_queries=0, warnings=[],
    ))

    assert asyncio.run(d._action_find_text_context({}))["status"] == "error"
    assert asyncio.run(d._action_find_text_context(
        {"text": "Save", "radius": 999}
    ))["status"] == "error"
