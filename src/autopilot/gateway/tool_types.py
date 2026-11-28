"""Literal schemas shared by tool modules and by the daemon's accepted names."""
from typing import Literal

ELEMENT_ACTIONS = Literal[
    "invoke", "set_value", "toggle", "select", "expand", "collapse",
    "scroll_into_view", "focus", "set_range_value",
]
WINDOW_ACTIONS = Literal[
    "close", "minimize", "maximize", "restore", "move", "resize", "activate",
]
# Named event sets for wait_for_event. Kept in step with event_waiter.CONDITIONS by a
# test, because the two live in different modules with no import linking them: a name
# the gateway offers but the daemon does not know returns "unknown condition", and one
# the daemon accepts but the gateway does not offer is simply unreachable.
EVENT_CONDITIONS = Literal[
    "opened", "closed", "focused", "value_changed", "tree_changed", "appeared",
]
