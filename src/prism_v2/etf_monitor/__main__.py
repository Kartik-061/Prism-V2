"""Module entrypoint enabling `python -m prism_v2.etf_monitor` without runpy warnings."""

from __future__ import annotations

from prism_v2.etf_monitor.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
