"""Tests for named memory of verified desktop facts."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from autopilot import config
from autopilot.daemon import app as daemon
from autopilot.daemon.app import AutopilotDaemon
from autopilot.memory import tasks as task_memory
from autopilot.platform.uia_client import ActionResult, NodeSnapshot, Snapshot
from autopilot.safety import host_guard as hg


class RecordingAudit:
    def record(self, _rec):
        pass


class FakeUIA:
    def __init__(self, *, text="ready", identity_name="Target", alive=True):
        self.text = text
        self.identity_name = identity_name
        self.alive = alive
        self.invoked: list[str] = []
        self.snapshots: list[Snapshot] = []
        self.results: list[ActionResult] = []

    def target_info(self, handle):
        return {"handle": handle, "title": "Test window", "class_name": "Notepad",
                "pid": 500}

    def is_window(self, _handle):
        return self.alive

    def node_identity(self, _handle, path):
        if path == "missing":
            return None
        return {"name": self.identity_name, "role": "Button", "pid": 500}

    def clickable_point(self, _handle, _path):
        return (30, 20)

    def read_text_value(self, _handle, _path):
        return self.text

    def element_bounds(self, _handle, _path):
        return (10, 10, 40, 20)

    def snapshot(self, _handle, **_kwargs):
        return self.snapshots.pop(0)

    def invoke(self, _handle, path):
        self.invoked.append(path)
        return self.results.pop(0)


@pytest.fixture(autouse=True)
def no_highlights(monkeypatch):
    monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)


def make_daemon(uia: FakeUIA) -> AutopilotDaemon:
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    d.uia = uia
    d.audit = RecordingAudit()
    d.host_tree = hg.HostTree(root_pid=999, pids=frozenset({999}),
                              names={999: "host.exe"})
    d.task_memory = task_memory.TaskStore()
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


def remember_params(**overrides):
    base = {
        "name": "Write report", "goal": "Fill and save the report",
        "hwnd": 42,
        "landmarks": [{
            "name": "save", "path": "0.0",
            "criteria": {"name": "Target", "role": "Button"},
        }],
        "expectations": [{
            "name": "editor", "path": "0.0", "op": "equals", "value": "ready",
        }],
    }
    base.update(overrides)
    return base


def node(path="0.0", name="Target"):
    return NodeSnapshot(
        depth=1, role="Button", text=name, text_source="name",
        automation_id="", class_name="Button", bounds=(10, 10, 50, 30),
        clickable=(30, 20), enabled=True, offscreen=False, focusable=True,
        has_focus=False, patterns=("Invoke",), path=path, text_usable=True,
    )


def snapshot(*nodes):
    return Snapshot(nodes=list(nodes), truncated=False, truncated_reason="",
                    next_token=None, elapsed_ms=1.0, queries=1,
                    failed_queries=0, warnings=[])


class TestStore:
    def test_lookup_is_case_insensitive_but_keeps_the_original_name(self):
        store = task_memory.TaskStore()
        store.put(task_memory.Task(name="Write Report", goal="g"))
        assert store.get("write report").name == "Write Report"
        assert store.remove("WRITE REPORT")
        assert store.get("Write Report") is None

    def test_store_is_bounded_and_drops_the_oldest_task(self):
        store = task_memory.TaskStore()
        for index in range(task_memory.MAX_TASKS + 1):
            task = task_memory.Task(name=f"task {index}", updated_at=index)
            task.name = f"task {index}"
            store.put(task)
        assert len(store.names()) == task_memory.MAX_TASKS
        assert store.get("task 0") is None
        assert store.get(f"task {task_memory.MAX_TASKS}") is not None


class TestRememberAndRecall:
    def test_only_verified_facts_are_stored(self):
        d = make_daemon(FakeUIA())

        out = asyncio.run(d._action_remember_task(remember_params()))

        assert out["status"] == "ok"
        task = out["data"]["task"]
        assert task["window"]["handle"] == 42
        assert task["landmarks"][0]["criteria"]["role"] == "Button"
        assert task["expectations"][0]["observed"] == "ready"

    def test_an_unverified_expectation_is_an_error_not_a_fact(self):
        d = make_daemon(FakeUIA(text="not ready"))

        out = asyncio.run(d._action_remember_task(remember_params()))

        assert out["status"] == "error"
        assert "не подтвердилось" in out["message"]
        assert d.task_memory.get("Write report") is None

    def test_a_path_that_does_not_resolve_cannot_be_remembered(self):
        d = make_daemon(FakeUIA())
        params = remember_params(
            landmarks=[{"name": "save", "path": "missing",
                        "criteria": {"name": "Target"}}],
            expectations=[],
        )

        out = asyncio.run(d._action_remember_task(params))

        assert out["status"] == "error"
        assert "не разрешается" in out["message"]

    def test_recall_marks_a_stale_path_instead_of_trusting_it(self):
        d = make_daemon(FakeUIA())
        asyncio.run(d._action_remember_task(remember_params()))
        d.uia.node_identity = lambda _handle, _path: None

        out = asyncio.run(d._action_recall_task({"name": "write REPORT"}))

        assert out["status"] == "ok"
        verification = out["data"]["task"]["verification"]
        assert verification["landmarks"][0]["status"] == "stale"
        assert verification["expectations"][0]["status"] == "broken"
        assert verification["window"]["status"] == "valid"

    def test_recall_reports_a_drifted_control_by_field(self):
        d = make_daemon(FakeUIA())
        asyncio.run(d._action_remember_task(remember_params()))
        d.uia.identity_name = "Something else"

        out = asyncio.run(d._action_recall_task({"name": "Write report"}))

        check = out["data"]["task"]["verification"]["landmarks"][0]
        assert check["status"] == "drifted"
        assert "text" in check["changed_fields"]

    def test_recall_without_verification_returns_stored_facts_only(self):
        d = make_daemon(FakeUIA())
        asyncio.run(d._action_remember_task(remember_params()))

        out = asyncio.run(d._action_recall_task(
            {"name": "Write report", "verify": False}
        ))

        assert out["data"]["task"]["verification"] is None

    def test_merge_keeps_old_facts_and_replace_clears_them(self):
        d = make_daemon(FakeUIA())
        asyncio.run(d._action_remember_task(remember_params()))
        merged = asyncio.run(d._action_remember_task({
            "name": "Write report", "notes": ["checked once"],
        }))
        assert len(merged["data"]["task"]["landmarks"]) == 1
        assert merged["data"]["task"]["notes"] == ["checked once"]

        replaced = asyncio.run(d._action_remember_task({
            "name": "Write report", "replace": True, "notes": ["fresh start"],
        }))
        assert replaced["data"]["task"]["landmarks"] == []
        assert replaced["data"]["task"]["expectations"] == []

    def test_forget_and_list_are_explicit(self):
        d = make_daemon(FakeUIA())
        asyncio.run(d._action_remember_task(remember_params()))

        listed = d._action_list_tasks()
        assert listed["data"]["tasks"][0]["name"] == "Write report"
        assert d._action_forget_task({"name": "write report"})["status"] == "ok"
        assert d._action_forget_task({"name": "write report"})["status"] == "error"


class TestMemoryDrivenAction:
    def test_find_and_act_uses_saved_criteria_and_window(self):
        uia = FakeUIA()
        uia.snapshots = [snapshot(node()), snapshot(node(path="1"))]
        uia.results = [ActionResult(True, "invoke", "0.0", None,
                                    message="Вызов принят.")]
        d = make_daemon(uia)
        asyncio.run(d._action_remember_task(remember_params()))

        out = asyncio.run(d._action_find_and_act({
            "action": "invoke", "task": "Write report", "landmark": "save",
        }))

        assert out["data"]["ok"] is True
        assert uia.invoked == ["0.0"]
        assert out["data"]["recovery"]["criteria"]["name"] == "Target"

    def test_partial_memory_reference_is_an_error(self):
        d = make_daemon(FakeUIA())

        out = asyncio.run(d._action_find_and_act({
            "action": "invoke", "task": "Write report",
        }))

        assert out["status"] == "error"
        assert "одновременно" in out["message"]


def test_task_memory_tools_are_registered_and_read_only():
    from autopilot.gateway import server as mcp_server

    tools = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"remember_task", "recall_task", "forget_task", "list_tasks"} <= tools
    for name in ("remember_task", "recall_task", "forget_task", "list_tasks"):
        assert name in daemon.NON_INPUT_ACTIONS
