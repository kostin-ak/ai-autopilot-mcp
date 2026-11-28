"""MCP tools for apps."""


from autopilot.gateway import runtime
from autopilot.gateway.runtime import (
    mcp,
)


@mcp.tool(structured_output=False)
async def launch_app(
    path: str,
    arguments: list[str] | None = None,
    wait_s: float = 5.0,
    attach: bool = True,
    allow_host_launch: bool = False,
) -> str:
    """Starts a local executable and reports the window it created.

    No shell is involved: `path` must resolve to an executable and `arguments`
    must already be separate strings. A unique new window is attached
    automatically so later calls without `hwnd` act on it; when several windows
    appear, the tool reports all handles and leaves the choice to `attach_window`.

    This is a desktop mutation: it is serialized with input actions and refused
    while USER_OVERRIDE is active. Launching an executable that belongs to the
    host process is refused by default, because its new PID is outside the
    handshake-time host tree and would escape the input guard.

    Args:
        path: Executable name from PATH or an absolute path.
        arguments: Separate argument strings, no shell parsing.
        wait_s: How long to wait for a visible window, 0..30 seconds.
        attach: Attach the unique new window, if there is exactly one.
        allow_host_launch: Explicit override for launching a host executable.
    """
    resp = await runtime._send_daemon_request(
        "launch_app",
        {
            "path": path, "arguments": arguments, "wait_s": wait_s,
            "attach": attach, "allow_host_launch": allow_host_launch,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [d.get("message", ""), f"  executable: {d.get('executable')}",
             f"  arguments: {d.get('arguments')}", f"  pid: {d.get('pid')}"]
    for window in d.get("windows") or []:
        lines.append(
            f"  window: hwnd={window.get('handle')} pid={window.get('pid')} "
            f"{window.get('title')!r} [{window.get('class_name')}]"
        )
    if not d.get("windows"):
        lines.append("  no visible window for this process tree within the wait window")
    attached = d.get("attached")
    if attached:
        lines.append(
            f"  attached: hwnd={attached.get('handle')} "
            f"({attached.get('title') or 'untitled'})"
        )
    if d.get("note"):
        lines.append(f"  note: {d['note']}")
    return "\n".join(lines)

@mcp.tool(structured_output=False)
async def attach_window(
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
) -> str:
    """Binds one window as the default target for calls that supply no criteria.

    Binding is bookkeeping only: it does not focus, restore, activate or move the
    window, and it works while a human has taken over. Explicit `hwnd` or
    `window_title` arguments on a later call still override the binding. A dead
    handle is detected on use and reported instead of silently retargeting the
    foreground window.

    Args:
        hwnd: Exact handle from list_windows_and_monitors. Takes priority.
        window_title: Substring of a window title.
        window_class: Win32 class, narrows a title search.
    """
    resp = await runtime._send_daemon_request(
        "attach_window",
        {
            "hwnd": hwnd, "window_title": window_title,
            "class_name": window_class,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [
        d.get("message", ""),
        f"  hwnd={d.get('handle')} pid={d.get('pid')} "
        f"class={d.get('class_name')!r} title={d.get('title')!r}",
        f"  resolution={d.get('resolution')} "
        f"monitor={d.get('monitor_index')} minimized={d.get('iconic')}",
    ]
    for warning in (d.get("warnings") or [])[:3]:
        lines.append(f"  note: {warning}")
    return "\n".join(lines)

@mcp.tool(structured_output=False)
async def get_attached_window() -> str:
    """Returns the currently bound window, or says that none is bound."""
    resp = await runtime._send_daemon_request("get_attached_window", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    attached = d.get("attached")
    if not attached:
        return str(d.get("message", "No window is attached."))
    return (
        f"{d.get('message', '')} hwnd={attached.get('handle')} "
        f"pid={attached.get('pid')} title={attached.get('title')!r} "
        f"resolution={attached.get('resolution')}"
    )

@mcp.tool(structured_output=False)
async def detach_window() -> str:
    """Clears the bound window so later calls without criteria use the foreground window."""
    resp = await runtime._send_daemon_request("detach_window", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    return str(resp.get("data", {}).get("message", ""))


def _format_app_profile(profile: dict) -> list[str]:
    lines = [
        f"Profile: {profile.get('key')} - {profile.get('label')}",
        f"  tree: {profile.get('tree_class')}",
        f"  observe: {', '.join(profile.get('observation_tools') or [])}",
        f"  verbs: {', '.join(profile.get('verbs') or [])}",
    ]
    for landmark in profile.get("landmarks") or []:
        filters = ", ".join(
            f"{key}={value!r}" for key, value in (landmark.get("filters") or {}).items()
        )
        lines.append(
            f"  landmark {landmark.get('name')}: {filters} "
            f"({landmark.get('intent')})"
        )
    for hint in (profile.get("focus_hints") or [])[:3]:
        lines.append(f"  focus: {hint}")
    for trap in (profile.get("traps") or [])[:3]:
        lines.append(f"  trap: {trap}")
    return lines

@mcp.tool(structured_output=False)
async def list_app_profiles() -> str:
    """Lists declarative application profiles available to the agent.

    A profile is a set of reusable hints: how to recognize an application, which
    observation tools fit it, which semantic landmarks are worth searching for,
    and which traps were measured. It never grants application-specific commands;
    the generic verbs remain the only way to act.
    """
    resp = await runtime._send_daemon_request("list_app_profiles", {})
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [str(d.get("message", ""))]
    for profile in d.get("profiles") or []:
        lines.extend(_format_app_profile(profile))
    return "\n".join(lines)

@mcp.tool(structured_output=False)
async def get_app_profile(
    name: str | None = None,
    hwnd: int | None = None,
    window_title: str | None = None,
    window_class: str | None = None,
) -> str:
    """Returns an application profile by key, or recognizes one from a target window.

    Recognition uses executable name and window class before localized title text.
    It reports the evidence, so a weak title-only guess is never presented as a
    fact. An empty request is an error, not a successful match against the first
    profile. Explicit `name` wins and skips target resolution.

    Args:
        name: Profile key such as `browser-firefox`, `terminal` or `generic-dialog`.
        hwnd: Exact window handle for recognition. Takes priority.
        window_title: Substring of a window title.
        window_class: Win32 window class for recognition.
    """
    resp = await runtime._send_daemon_request(
        "get_app_profile",
        {
            "name": name, "hwnd": hwnd, "window_title": window_title,
            "class_name": window_class,
        },
    )
    if resp.get("status") != "ok":
        return f"ERROR: {resp.get('message', 'Unknown error')}"
    d = resp.get("data", {})
    lines = [str(d.get("message", ""))]
    if d.get("evidence"):
        lines.append(f"  evidence: {', '.join(d['evidence'])}")
    if d.get("target"):
        target = d["target"]
        lines.append(
            f"  target: hwnd={target.get('handle')} pid={target.get('pid')} "
            f"image={target.get('image_name')!r} class={target.get('class_name')!r} "
            f"title={target.get('title')!r}"
        )
    lines.extend(_format_app_profile(d.get("profile") or {}))
    return "\n".join(lines)

