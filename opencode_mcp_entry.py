"""Stdio entry point for OpenCode.

The installed console-script wrapper can pick up stale editable-install metadata
after the flat module list changes. Running this file puts the project root on
sys.path explicitly before importing the MCP server.
"""

# ruff: noqa: E402, I001

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_server import main


if __name__ == "__main__":
    main()
