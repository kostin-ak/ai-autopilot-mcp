"""Physical confirmation gate for sensitive applications.

What is tested here is the part a tool parameter cannot fake: the approval is bound
to one pending request, comes from the low-level hook's physical-only path, and is
gone by the time the handler is allowed to mutate anything.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from autopilot import config
from autopilot.config import AutopilotState
from autopilot.daemon.actions import apps as app_actions
from autopilot.daemon.app import AutopilotDaemon
from autopilot.platform import input_controller as ic
from autopilot.platform.input_controller import ConfirmationRequest
from autopilot.platform.uia_client import ActionResult
from autopilot.safety import confirmation, host_guard
from autopilot.safety import risk as rk


class RecordingAudit:
    def __init__(self):
        self.records = []

    def record(self, rec):
        self.records.append(rec)

    @property
    def last(self):
        return self.records[-1] if self.records else None


class FakeSignal:
    def __init__(self):
        self.calls = []

    def emit(self, *args):
        self.calls.append(args)


class FakeOverlay:
    def __init__(self):
        self.sig_confirmation_request = FakeSignal()
        self.sig_confirmation_clear = FakeSignal()
        self.sig_flash_action = FakeSignal()


class FakeInput:
    def __init__(self, approve=True, state=AutopilotState.AI_ACTIVE):
        self.approve = approve
        self.state = state
        self.requests: list[ConfirmationRequest] = []
        self.cancelled: list[ConfirmationRequest] = []

    def request_physical_confirmation(self, description):
        req = ConfirmationRequest(description, threading.Event())
        if self.approve:
            req.event.set()
        self.requests.append(req)
        return req

    def cancel_physical_confirmation(self, request):
        self.cancelled.append(request)

    def set_state(self, state):
        self.state = state

    def get_cursor_pos(self):
        return 0, 0


class FakeUIA:
    def __init__(self, name="Отправить", pid=999):
        self.name = name
        self.pid = pid
        self.calls = []

    def node_identity(self, hwnd, path):
        return {"name": self.name, "role": "Button", "pid": self.pid}

    def element_bounds(self, hwnd, path):
        return 10, 10, 40, 20

    def invoke(self, hwnd, path):
        self.calls.append(("invoke", hwnd, path))
        return ActionResult(True, "invoke", path, None,
                            message="Вызов принят. Эффект не проверяем.")

    def write_terminal(self, hwnd, text, **_kwargs):
        self.calls.append(("write_terminal", hwnd, text))
        return SimpleNamespace(
            ok=True, verified=True, weak_verification=False, input_hwnd=hwnd,
            posted=len(text), chars=len(text), host="conhost",
            message="ok", tail="")


def tree_protecting(*pids):
    return host_guard.HostTree(root_pid=min(pids) if pids else 0,
                               pids=frozenset(pids),
                               names={p: f"proc{p}.exe" for p in pids})


def make_daemon(*, input_ctrl=None, uia=None):
    d = AutopilotDaemon.__new__(AutopilotDaemon)
    d.uia = uia or FakeUIA()
    d.audit = RecordingAudit()
    d.host_tree = tree_protecting(500)
    d._input_lock = asyncio.Lock()
    d._active_monitor_index = None
    d.input_ctrl = input_ctrl or FakeInput()
    d.overlay = FakeOverlay()

    async def resolve(_params):
        return 42, "hwnd"

    d._resolve_target = resolve
    return d


class TestSensitiveClassification:
    @pytest.mark.parametrize("app", [
        "Telegram", "Outlook", "Почта Mail.ru", "Gmail — Firefox",
        "KeePass", "Битwarden пароли", "Bank of X", "Оплата — Сбербанк",
    ])
    def test_password_mail_and_finance_apps_are_critical(self, app):
        level = rk.classify_action("set_value", app=app,
                                   critical_apps=config.CRITICAL_APPS)
        assert level.critical_app is True

    def test_an_ordinary_app_is_not_critical(self):
        level = rk.classify_action("set_value", app="Notepad",
                                   critical_apps=config.CRITICAL_APPS)
        assert level.critical_app is False


class TestConfirmationRequest:
    def test_only_one_request_can_be_armed_at_a_time(self):
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        first = ctrl.request_physical_confirmation("first")
        with pytest.raises(RuntimeError):
            ctrl.request_physical_confirmation("second")
        ctrl.cancel_physical_confirmation(first)
        assert ctrl.request_physical_confirmation("third").description == "third"

    def test_cancelling_a_stale_request_cannot_disarm_a_new_one(self):
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        first = ctrl.request_physical_confirmation("first")
        ctrl.cancel_physical_confirmation(first)
        second = ctrl.request_physical_confirmation("second")
        ctrl.cancel_physical_confirmation(first)
        assert ctrl._consume_physical_confirmation() is second

    def test_hotkey_requires_a_pending_physical_request(self):
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, True, True, True) is False
        request = ctrl.request_physical_confirmation("send")
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, False, True, True) is False
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, True, False, True) is False
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, True, True, False) is False
        assert ctrl._is_confirmation_key(config.VK_RETURN, True, True, True, True) is False
        assert request.event.is_set() is False
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, True, True, True) is True
        assert request.event.is_set() is True
        assert ctrl._is_confirmation_key(config.VK_RETURN, False, True, True, True) is False

    def test_key_release_does_not_confirm(self):
        """A key-up while Ctrl/Alt are still tracked is not a deliberate gesture."""
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        request = ctrl.request_physical_confirmation("send")
        assert ctrl._is_confirmation_key(
            config.VK_RETURN, False, False, True, True) is False
        assert request.event.is_set() is False

    @pytest.mark.skipif(sys.platform != "win32", reason="Win32 low-level hook")
    def test_confirmation_modifiers_do_not_pause_the_agent(self, monkeypatch):
        """Ctrl/Alt keydowns are part of the approval, not a human interruption."""
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        ctrl._state = AutopilotState.AI_ACTIVE
        ctrl._state_lock = threading.Lock()
        ctrl._on_state_change = None
        ctrl._keyboard_hook = None
        ctrl.is_injecting = False
        ctrl._ctrl_down = False
        ctrl._alt_down = False
        ctrl._physical_ctrl_down = False
        ctrl._physical_alt_down = False
        request = ctrl.request_physical_confirmation("send")

        def fake_cast(*_args):
            return SimpleNamespace(contents=SimpleNamespace(
                dwExtraInfo=0, flags=0, vkCode=fake_cast.vk))

        monkeypatch.setattr(ic.ctypes, "cast", fake_cast)
        monkeypatch.setattr(ic.ctypes.windll.user32, "CallNextHookEx", lambda *_: 0)

        fake_cast.vk = 0xA2  # left Ctrl
        assert ctrl._low_level_keyboard_proc(0, 0x0100, 0) == 0
        assert ctrl.state == AutopilotState.AI_ACTIVE
        assert ctrl._physical_ctrl_down is True

        fake_cast.vk = 0xA4  # left Alt
        assert ctrl._low_level_keyboard_proc(0, 0x0100, 0) == 0
        assert ctrl.state == AutopilotState.AI_ACTIVE
        assert ctrl._physical_alt_down is True

        fake_cast.vk = config.VK_RETURN
        assert ctrl._low_level_keyboard_proc(0, 0x0100, 0) == 1
        assert request.event.is_set() is True
        assert ctrl.state == AutopilotState.AI_ACTIVE

    @pytest.mark.skipif(sys.platform != "win32", reason="Win32 low-level hook")
    def test_other_keys_still_interrupt_while_confirmation_pending(self, monkeypatch):
        """Exempting approval modifiers must not disable human override."""
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        ctrl._state = AutopilotState.AI_ACTIVE
        ctrl._state_lock = threading.Lock()
        ctrl._on_state_change = None
        ctrl._keyboard_hook = None
        ctrl.is_injecting = False
        ctrl._physical_ctrl_down = False
        ctrl._physical_alt_down = False
        request = ctrl.request_physical_confirmation("send")

        def fake_cast(*_args):
            return SimpleNamespace(contents=SimpleNamespace(
                dwExtraInfo=0, flags=0, vkCode=0x41))

        monkeypatch.setattr(ic.ctypes, "cast", fake_cast)
        monkeypatch.setattr(ic.ctypes.windll.user32, "CallNextHookEx", lambda *_: 0)

        assert ctrl._low_level_keyboard_proc(0, 0x0100, 0) == 0
        assert ctrl.state == AutopilotState.USER_OVERRIDE
        assert request.event.is_set() is False

    @pytest.mark.skipif(sys.platform != "win32", reason="Win32 low-level hook")
    def test_hook_consumes_the_combo_without_triggering_user_override(self, monkeypatch):
        ctrl = object.__new__(ic.InputController)
        ctrl._confirm_lock = threading.Lock()
        ctrl._confirmation = None
        ctrl._state = AutopilotState.AI_ACTIVE
        ctrl._state_lock = threading.Lock()
        ctrl._on_state_change = None
        ctrl._keyboard_hook = None
        ctrl.is_injecting = False
        ctrl._ctrl_down = True
        ctrl._alt_down = True
        ctrl._physical_ctrl_down = True
        ctrl._physical_alt_down = True
        request = ctrl.request_physical_confirmation("send")

        fake_struct = SimpleNamespace(dwExtraInfo=0, flags=0, vkCode=config.VK_RETURN)
        monkeypatch.setattr(ic.ctypes, "cast",
                            lambda *_: SimpleNamespace(contents=fake_struct))
        monkeypatch.setattr(ic.ctypes.windll.user32, "CallNextHookEx",
                            lambda *_: 0)

        assert ctrl._low_level_keyboard_proc(0, 0x0100, 0) == 1
        assert request.event.is_set() is True
        assert ctrl.state == AutopilotState.AI_ACTIVE
        assert ctrl._physical_ctrl_down is False
        assert ctrl._physical_alt_down is False


class TestDaemonGate:
    def test_approval_releases_a_sensitive_element_action(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        uia = FakeUIA()
        ctrl = FakeInput()
        d = make_daemon(input_ctrl=ctrl, uia=uia)
        d.host_tree.names[999] = "telegram.exe"
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42,
             "window_title": "Telegram", "allow_host_input": True}))
        assert out["status"] == "ok"
        assert uia.calls, "the approved action must still reach the element"
        assert len(ctrl.requests) == 1
        assert "Отправить" in ctrl.requests[0].description
        assert len(d.overlay.sig_confirmation_request.calls) == 1
        assert len(d.overlay.sig_confirmation_clear.calls) == 1

    def test_timeout_refuses_before_the_pattern_call(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        uia = FakeUIA()
        d = make_daemon(input_ctrl=FakeInput(approve=False), uia=uia)
        d.host_tree.names[999] = "telegram.exe"
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42,
             "window_title": "Telegram", "allow_host_input": True}))
        assert out["status"] == "refused"
        assert out["guard"] == "physical_confirmation"
        assert uia.calls == []
        assert config.SENSITIVE_CONFIRMATION_HOTKEY in out["message"]
        assert d.audit.last.status == "timeout"

    def test_human_override_during_the_wait_interrupts(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        ctrl = FakeInput(state=AutopilotState.USER_OVERRIDE)
        d = make_daemon(input_ctrl=ctrl)
        d.host_tree.names[999] = "telegram.exe"
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42,
             "window_title": "Telegram", "allow_host_input": True}))
        assert out["status"] == "interrupted"
        assert d.uia.calls == []

    def test_non_sensitive_app_needs_no_confirmation(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        uia = FakeUIA(pid=999)
        ctrl = FakeInput()
        d = make_daemon(input_ctrl=ctrl, uia=uia)
        d.host_tree.names[999] = "notepad.exe"
        monkeypatch.setattr(host_guard, "window_title", lambda _hwnd: "Блокнот")
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42}))
        assert out["status"] == "ok"
        assert ctrl.requests == []

    def test_disabled_gate_does_not_change_the_existing_path(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_ENABLED", False)
        ctrl = FakeInput(approve=False)
        d = make_daemon(input_ctrl=ctrl)
        d.host_tree.names[999] = "telegram.exe"
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42,
             "window_title": "Telegram", "allow_host_input": True}))
        assert out["status"] == "ok"
        assert ctrl.requests == []

    def test_dry_run_does_not_arm_the_hotkey(self, monkeypatch):
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        ctrl = FakeInput(approve=False)
        d = make_daemon(input_ctrl=ctrl)
        out = asyncio.run(d._action_element_action(
            {"action": "invoke", "path": "0.1", "hwnd": 42,
             "window_title": "Telegram", "dry_run": True,
             "allow_host_input": True}))
        assert out["status"] == "ok" and out["dry_run"] is True
        assert ctrl.requests == []

    def test_keyboard_action_uses_the_focused_window_title(self, monkeypatch):
        """A webmail page is not recognised from `firefox.exe` alone."""
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        monkeypatch.setattr(host_guard, "foreground_window", lambda: 42)
        monkeypatch.setattr(host_guard, "pid_of_window", lambda _hwnd: 999)
        monkeypatch.setattr(host_guard, "window_title", lambda _hwnd: "Gmail — Firefox")
        ctrl = FakeInput(approve=False)
        sent = []
        ctrl.type_text = lambda *_: sent.append("text")
        ctrl.press_hotkey = lambda *_: sent.append("hotkey")
        d = make_daemon(input_ctrl=ctrl)

        out = asyncio.run(d._action_keyboard_action(
            {"hotkey": "enter", "capture": False}))
        assert out["status"] == "refused"
        assert out["guard"] == "physical_confirmation"
        assert sent == [], "no keystroke may reach the sensitive app"
        assert "Gmail" in ctrl.requests[0].description

    def test_text_plus_benign_hotkey_cannot_bypass_the_gate(self, monkeypatch):
        """`hotkey="right"` used to select the classification branch and let the
        text be typed into a critical application without any physical approval."""
        monkeypatch.setattr(config, "ACTION_HIGHLIGHTS", False)
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        monkeypatch.setattr(host_guard, "foreground_window", lambda: 42)
        monkeypatch.setattr(host_guard, "pid_of_window", lambda _hwnd: 999)
        monkeypatch.setattr(host_guard, "window_title", lambda _hwnd: "KeePass")
        ctrl = FakeInput(approve=False)
        sent = []
        ctrl.type_text = lambda *_: sent.append("text")
        ctrl.press_hotkey = lambda *_: sent.append("hotkey")
        d = make_daemon(input_ctrl=ctrl)

        out = asyncio.run(d._action_keyboard_action(
            {"text": "master-password", "hotkey": "right", "capture": False}))
        assert out["status"] == "refused"
        assert out["guard"] == "physical_confirmation"
        assert sent == []

    def test_confirmation_required_is_independent_of_the_app(self, monkeypatch):
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        ctrl = FakeInput(approve=False)
        d = make_daemon(input_ctrl=ctrl)
        level = rk.Risk(rk.IRREVERSIBLE, "shell", confirmation_required=True)
        out = asyncio.run(confirmation.require_physical_confirmation(
            input_ctrl=ctrl, overlay=d.overlay, trail=d.audit, level=level,
            description="запуск cmd.exe", paused_message="пауза"))
        assert out["status"] == "refused"
        assert len(ctrl.requests) == 1

    def test_shell_launch_is_gated_before_popen(self, monkeypatch):
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        monkeypatch.setattr(
            app_actions, "validate_launch_request",
            lambda *_args: (("C:\\Windows\\System32\\cmd.exe", [], 0.0), ""))
        spawned = []
        monkeypatch.setattr(
            subprocess, "Popen", lambda *args, **_kwargs: spawned.append(args))
        ctrl = FakeInput(approve=False)
        d = make_daemon(input_ctrl=ctrl)

        out = asyncio.run(d._action_launch_app({"path": "cmd.exe"}))
        assert out["status"] == "refused"
        assert spawned == [], "a refused launch must not create a process"
        assert len(ctrl.requests) == 1

    def test_destructive_terminal_command_is_gated_before_typing(self, monkeypatch):
        monkeypatch.setattr(config, "SENSITIVE_CONFIRMATION_TIMEOUT_S", 0.05)
        monkeypatch.setattr(host_guard, "pid_of_window", lambda _hwnd: 999)
        monkeypatch.setattr(host_guard, "window_title", lambda _hwnd: "cmd")
        uia = FakeUIA(pid=999)
        ctrl = FakeInput(approve=False)
        d = make_daemon(input_ctrl=ctrl, uia=uia)
        d.host_tree.names[999] = "WindowsTerminal.exe"

        out = asyncio.run(d._action_write_terminal({"text": "del secret.txt"}))
        assert out["status"] == "refused"
        assert not any(call[0] == "write_terminal" for call in uia.calls)
        assert len(ctrl.requests) == 1


class TestConfirmationTimeoutBudget:
    """A gate of 20 s inside a 25 s transport deadline used to time out first."""

    def test_confirmable_actions_include_the_gate(self):
        for action in ("mouse_action", "keyboard_action", "scroll_screen",
                       "write_terminal", "launch_app"):
            timeout = config.ws_timeout_for(action)
            assert timeout >= (config.WS_ACTION_TIMEOUTS.get(action)
                               or config.WS_DEFAULT_TIMEOUT)
            assert timeout - config.SENSITIVE_CONFIRMATION_TIMEOUT_S >= 10.0

    def test_multi_step_budget_scales_with_steps(self):
        assert config.ws_timeout_for_steps("execute_batch", [1] * 4) > \
            config.ws_timeout_for_steps("execute_batch", [1])

    def test_non_confirmable_actions_keep_their_table_timeout(self):
        assert config.ws_timeout_for("get_screen_state") == \
            config.WS_ACTION_TIMEOUTS["get_screen_state"]
