"""Module runner enabling `python -m prism_v2.handoff_cli`."""

from __future__ import annotations

from prism_v2.handoff_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
