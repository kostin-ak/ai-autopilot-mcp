"""Bounded, named memory of verified desktop facts.

This is deliberately not a screenshot cache and not a scripting language. It
stores what an observation actually proved: which window was selected, which
UIA paths resolved to which controls, and which states were read back. A later
turn can recall those facts without re-reading the whole screen, while a path
that no longer resolves is reported as stale rather than trusted.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

MAX_TASKS = 32
MAX_LANDMARKS_PER_TASK = 32
MAX_EXPECTATIONS_PER_TASK = 32
MAX_TEXT_CHARS = 2000
MAX_NAME_CHARS = 80

EXPECTATION_OPS = frozenset({"equals", "contains", "exists", "not_exists"})


@dataclass(frozen=True)
class LandmarkFact:
    """One control whose path was resolved and observed at a point in time."""

    name: str
    path: str
    criteria: dict[str, Any]
    handle: int
    role: str
    text: str
    automation_id: str
    class_name: str
    patterns: tuple[str, ...]
    pid: int | None
    point: tuple[int, int] | None
    verified_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "criteria": dict(self.criteria),
            "handle": self.handle,
            "role": self.role,
            "text": self.text,
            "automation_id": self.automation_id,
            "class_name": self.class_name,
            "patterns": list(self.patterns),
            "pid": self.pid,
            "point": list(self.point) if self.point else None,
            "verified_at": self.verified_at,
        }


@dataclass(frozen=True)
class ExpectationFact:
    """A state that was read back, not a desired state the agent merely hopes for."""

    name: str
    path: str
    op: str
    value: str | None
    observed: str | None
    verified_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "op": self.op,
            "value": self.value,
            "observed": self.observed,
            "verified_at": self.verified_at,
        }


@dataclass
class Task:
    """Named facts about one multi-step task."""

    name: str
    goal: str = ""
    window: dict[str, Any] | None = None
    landmarks: dict[str, LandmarkFact] = field(default_factory=dict)
    expectations: dict[str, ExpectationFact] = field(default_factory=dict)
    notes: tuple[str, ...] = ()
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "goal": self.goal,
            "window": dict(self.window) if self.window else None,
            "landmarks": [item.to_dict() for item in self.landmarks.values()],
            "expectations": [item.to_dict() for item in self.expectations.values()],
            "notes": list(self.notes),
            "updated_at": self.updated_at,
        }


def normalize_name(name: Any) -> str:
    """Validates a task or fact name and returns its stripped original spelling."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Имя должно быть непустой строкой.")
    value = name.strip()
    if len(value) > MAX_NAME_CHARS:
        raise ValueError(f"Имя длиннее {MAX_NAME_CHARS} символов.")
    return value


def make_key(name: Any) -> str:
    return normalize_name(name).casefold()


class TaskStore:
    """In-memory, bounded store. Nothing here survives a daemon restart."""

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}

    def put(self, task: Task) -> None:
        key = make_key(task.name)
        if key not in self._tasks and len(self._tasks) >= MAX_TASKS:
            oldest = min(self._tasks.values(), key=lambda item: item.updated_at)
            del self._tasks[make_key(oldest.name)]
        self._tasks[key] = task

    def get(self, name: Any) -> Task | None:
        return self._tasks.get(make_key(name))

    def remove(self, name: Any) -> bool:
        return self._tasks.pop(make_key(name), None) is not None

    def names(self) -> list[dict[str, Any]]:
        return [
            {
                "name": task.name,
                "goal": task.goal,
                "landmarks": len(task.landmarks),
                "expectations": len(task.expectations),
                "updated_at": task.updated_at,
            }
            for task in sorted(self._tasks.values(),
                               key=lambda item: item.updated_at, reverse=True)
        ]
