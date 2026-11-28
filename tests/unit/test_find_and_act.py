"""Tests for semantic find -> act -> re-find recovery.

The dangerous part is not the search: it is knowing which failures may be
retried. A stale path fails before a pattern is called; an unverified write may
already have changed state. Treating those alike would double-apply actions.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from autopilot import config
from autopilot.daemon import app as daemon
from autopilot.daemon.app import (
    AutopilotDaemon,
    describe_find_change,
    is_stale_path_response,
    summarize_found_match,
)
from autopilot.platform.uia_client import ActionResult, NodeSnapshot, Snapshot
from autopilot.safety import host_guard as hg


class RecordingAudit:
    def __init__(self):
        self.records = []

    def record(self, rec):
        self.records.append(rec)


def node(path: str, name: str = "Target", *, enabled: bool = True) -> NodeSnapshot:
    return NodeSnapshot(
        depth=1, role="Button", text=name, text_source="name",
        automation_id="target-id", class_name="Button", bounds=(10, 10, 50, 30),
        clickable=(30, 20), enabled=enabled, offscreen=False, focusable=True,
        has_focus=False, patterns=("Invoke",), path=path, text_usable=True,
    )


def snapshot(*nodes: NodeSnapshot) -> Snapshot:
    return Snapshot(
        nodes=list(nodes), truncated=False, truncated_reason="", next_token=None,
        elapsed_ms=1.0, queries=1, failed_queries=0, warnings=[],
    )


class FakeUIA:
    def __init__(self, snapshots: list[Snapshot], results: list[ActionResult]):
        self._snapshots = snapshots
        self._results = results
        self.invoked: list[str] = []
        self.values: list[str] = []

    def snapshot(self, _hwnd, **_kwargs):
        return self._snapshots.pop(0)

    def invoke(self, _hwnd, path):
        self.invoked.append(path)
        return self._results.pop(0)

    def set_value(self, _hwnd, path, text):
        self.values.append(text)
        return self._results.pop(0)

    def node_identity(self, _hwnd, path):
        return {"name": "Target", "role": "Button", "pid": 600, "path": path}

    def element_bounds(self, _hwnd, _path):
        return (10, 10, 40, 20)


def make_daemon(uia: FakeUIA) -> AutopilotDaemon:
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    d.uia = uia
    d.audit = RecordingAudit()
    d.host_tree = hg.HostTree(root_pid=500, pids=frozenset({500}),
                              names={500: "host.exe"})
    d._input_lock = asyncio.Lock()

    async def resolve(_params):
        return 42, "hwnd"

    def bounds(_index):
        return {"left": 0, "top": 0, "width": 1920, "height": 1080}, \
            SimpleNamespace(index=0, name="primary")

    d._resolve_target = resolve
    d.vision = SimpleNamespace(get_monitor_bounds=bounds)
    d._containing_monitor_index = lambda _handle: 0
    return d


@pytest.fixture(autouse=True)
def no_highlights(monkeypatch):
    monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)


def stale(path: str = "0") -> ActionResult:
    return ActionResult(False, "invoke", path, None,
                        message="Путь не разрешается: дерево изменилось.")


def accepted(path: str) -> ActionResult:
    return ActionResult(True, "invoke", path, None,
                        message="Вызов принят. Эффект не проверяем.")


def params(**overrides):
    base = {"action": "invoke", "name": "Target", "role": "Button", "hwnd": 42}
    base.update(overrides)
    return base


class TestFailureClassification:
    def test_only_a_stale_path_is_retryable(self):
        stale_resp = {"status": "ok", "data": {"ok": False,
                      "message": "Путь не разрешается: дерево изменилось."}}
        assert is_stale_path_response(stale_resp)
        assert not is_stale_path_response({
            "status": "ok",
            "data": {"ok": False, "message": "Значение НЕ подтверждено"},
        })
        assert not is_stale_path_response({"status": "refused", "data": {}})

    def test_change_report_names_the_fields_that_moved(self):
        before = summarize_found_match({
            "path": "0", "role": "Button", "text": "Save", "patterns": ["Invoke"],
        })
        after = summarize_found_match({
            "path": "1", "role": "Button", "text": "Save", "patterns": ["Invoke"],
        })
        changes = describe_find_change(before, after)
        assert [item["field"] for item in changes] == ["path"]
        assert changes[0]["before"] == "0" and changes[0]["after"] == "1"


class TestFindAndAct:
    def test_retries_only_the_stale_path_then_reports_the_new_path(self):
        uia = FakeUIA(
            [snapshot(node("0")), snapshot(node("1")), snapshot(node("2"))],
            [stale("0"), accepted("1")],
        )
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params()))

        assert out["status"] == "ok"
        assert out["data"]["ok"] is True
        assert uia.invoked == ["0", "1"]
        recovery = out["data"]["recovery"]
        assert [a["attempt"] for a in recovery["attempts"]] == [1, 2]
        assert [a["stale_path"] for a in recovery["attempts"]] == [True, False]
        assert recovery["before"]["path"] == "1"
        assert recovery["after"]["match"]["path"] == "2"
        assert [c["field"] for c in recovery["changes"]] == ["path"]

    def test_ambiguous_criteria_act_on_nothing(self):
        uia = FakeUIA([snapshot(node("0"), node("1"))], [accepted("0")])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params()))

        assert out["status"] == "error"
        assert "не однозначен" in out["message"]
        assert uia.invoked == []

    def test_failed_verification_is_not_retried(self):
        uia = FakeUIA(
            [snapshot(node("0")), snapshot(node("1"))],
            [ActionResult(True, "set_value", "0", False,
                          message="Значение НЕ подтверждено")],
        )
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(
            params(action="set_value", text="hello")
        ))

        assert out["status"] == "ok"
        assert uia.values == ["hello"]
        assert len(out["data"]["recovery"]["attempts"]) == 1

    def test_zero_retries_stops_after_the_first_stale_path(self):
        uia = FakeUIA([snapshot(node("0")), snapshot(node("1"))], [stale("0")])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params(max_retries=0)))

        assert out["data"]["ok"] is False
        assert len(out["data"]["recovery"]["attempts"]) == 1

    def test_empty_search_is_an_error_before_any_action(self):
        uia = FakeUIA([], [])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act({"action": "invoke"}))

        assert out["status"] == "error"
        assert "Нет критерия поиска" in out["message"]

    def test_unknown_verb_is_rejected_before_a_tree_walk(self):
        uia = FakeUIA([], [])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params(action="explode")))

        assert out["status"] == "error"
        assert "Неизвестное действие" in out["message"]
        assert uia._snapshots == []

    def test_max_retries_is_bounded(self):
        uia = FakeUIA([], [])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params(max_retries=99)))

        assert out["status"] == "error"
        assert "вне диапазона" in out["message"]

    def test_disappeared_landmark_is_reported_not_treated_as_failure(self):
        uia = FakeUIA([snapshot(node("0")), snapshot()], [accepted("0")])
        d = make_daemon(uia)

        out = asyncio.run(d._action_find_and_act(params()))

        assert out["data"]["ok"] is True
        assert out["data"]["recovery"]["after"]["status"] == "no_match"
        assert out["data"]["recovery"]["changes"] == []


def test_find_and_act_is_registered_and_mutating():
    from autopilot.gateway import server as mcp_server

    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert "find_and_act" in tools
    assert "find_and_act" not in daemon.NON_INPUT_ACTIONS
