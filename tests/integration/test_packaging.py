"""Packaging contract: runtime code lives under src/ and is discovered as a package.

The old flat list hid missing modules from the suite; package discovery plus the
absence of root modules makes the layout itself part of the contract.
"""
from __future__ import annotations

import tomllib
from pathlib import Path


def test_src_layout_is_declared_for_packaging():
    root = next(
        parent
        for parent in Path(__file__).resolve().parents
        if (parent / "pyproject.toml").is_file()
    )
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    find = config["tool"]["setuptools"]["packages"]["find"]
    assert find["where"] == ["src"]
    assert find["include"] == ["autopilot*"]
    assert (root / "src" / "autopilot" / "__init__.py").is_file()
    assert not list(root.glob("*.py")), "runtime modules must live under src/"
