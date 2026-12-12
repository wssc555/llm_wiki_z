"""``python -m llm_wiki_server`` → same entry point as the console script."""

from __future__ import annotations

from .main import main

if __name__ == "__main__":
    raise SystemExit(main())
