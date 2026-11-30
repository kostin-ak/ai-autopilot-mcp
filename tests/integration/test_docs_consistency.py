"""Docs contract: README and tools.md stay in step with the MCP tool registry."""
from __future__ import annotations

import ast
import re
from pathlib import Path


def _root() -> Path:
    return next(
        parent
        for parent in Path(__file__).resolve().parents
        if (parent / "pyproject.toml").is_file()
    )


def _registered_tools() -> set[str]:
    root = _root()
    names: set[str] = set()
    for source in (root / "src" / "autopilot" / "gateway" / "tools").glob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute) and target.attr == "tool":
                    names.add(node.name)
                    break
    return names


def test_tool_reference_covers_registry():
    root = _root()
    tools = _registered_tools()
    assert len(tools) == 42, f"registry changed: {sorted(tools)}"

    readme = (root / "README.md").read_text(encoding="utf-8")
    reference = (root / "docs" / "tools.md").read_text(encoding="utf-8")

    documented = set(re.findall(r"^### `([a-z_]+)\(", reference, re.MULTILINE))
    assert documented == tools, (
        f"missing: {sorted(tools - documented)}; stale: {sorted(documented - tools)}"
    )
    assert re.search(r"\b42 инструмент(?:а|ов)\b", readme), "tool count missing in README"
    assert "41 инструмент" not in readme
    for name in tools:
        assert f"`{name}`" in readme, f"{name} missing from README map"


def test_markdown_links_point_to_existing_files():
    root = _root()
    for relative in ("README.md", "docs/tools.md", "docs/README-REWRITE-PLAN.md"):
        text = (root / relative).read_text(encoding="utf-8")
        headings = re.findall(r"^#{1,6} (.+)$", text, re.MULTILINE)
        assert len(headings) == len(set(headings)), f"duplicate heading in {relative}"
        for target in re.findall(r"\]\(([^)]+)\)", text):
            if target.startswith(("http://", "https://", "#")):
                continue
            path = (root / relative).parent / target.split("#", 1)[0]
            assert path.exists(), f"{relative}: broken link {target}"
