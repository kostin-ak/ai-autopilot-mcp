"""Process-wide and apartment-wide state that must not leak between callers."""
from __future__ import annotations

import inspect
import sys
import threading
import types

from autopilot import config
from autopilot.platform import input_controller as ic
from autopilot.platform import virtual_desktop as vd


class TestDpiOwnership:
    def test_input_controller_does_not_set_process_dpi_at_import(self):
        """The V1 call here used to run before config's V2 call and win the race.

        Awareness can be set once per process, and the first call decides. The
        daemon now calls config.set_process_dpi_awareness() before PyQt6 exists;
        importing an input helper must not silently downgrade that decision.
        """
        source = inspect.getsource(ic)
        assert "SetProcessDpiAwareness(" not in source
        assert "set_process_dpi_awareness" in source

    def test_config_owns_the_v2_first_policy(self):
        source = inspect.getsource(config)
        assert "SetProcessDpiAwarenessContext" in source
        assert source.index("user32.SetProcessDpiAwarenessContext") < source.index(
            "shcore.SetProcessDpiAwareness(2)")


class TestVirtualDesktopApartments:
    def test_manager_is_created_per_thread(self, monkeypatch):
        """The old global STA object was called from every pool thread."""
        calls: list[tuple[str, int, object | None]] = []
        lock = threading.Lock()

        def fake_init():
            with lock:
                calls.append(("init", threading.get_ident(), None))

        class FakeComtypes(types.ModuleType):
            def __init__(self):
                super().__init__("comtypes")
                self.CoInitialize = fake_init

        client = types.ModuleType("comtypes.client")

        def fake_create(*_args, **_kwargs):
            obj = object()
            with lock:
                calls.append(("create", threading.get_ident(), obj))
            return obj

        client.CreateObject = fake_create
        fake = FakeComtypes()
        fake.client = client
        monkeypatch.setitem(sys.modules, "comtypes", fake)
        monkeypatch.setitem(sys.modules, "comtypes.client", client)
        monkeypatch.setattr(vd.sys, "platform", "win32")
        monkeypatch.setattr(vd, "_interface", None)
        monkeypatch.setattr(vd, "_build_interface", lambda: object())
        monkeypatch.setattr(vd, "_unavailable", False)
        monkeypatch.setattr(vd, "_local", threading.local())

        results: list[object] = []

        def worker():
            results.append(vd.manager())

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == 2
        assert results[0] is not results[1], "one COM object must not cross apartments"
        init_threads = {tid for kind, tid, _ in calls if kind == "init"}
        assert len(init_threads) == 2

        first = vd.manager()
        assert vd.manager() is first, "a thread reuses its own object"
        init_threads.add(threading.get_ident())
        assert len(init_threads) == 3
