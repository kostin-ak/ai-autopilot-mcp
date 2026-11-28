"""Stdio entry point for OpenCode.

Running this file directly puts `src/` on sys.path before importing the gateway,
so OpenCode does not depend on editable-install metadata being fresh.
"""

# ruff: noqa: E402, I001

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autopilot.gateway.server import main


if __name__ == "__main__":
    main()
