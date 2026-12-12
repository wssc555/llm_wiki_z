"""LLM Wiki headless service — Python implementation.

Stage 0 of the Rust → Python migration (see
``docs/Rust-to-Python-重构评估文档.md``): the uv project skeleton plus the
Lance data-format compatibility layer. The service modules (``api``,
``agent``, ``commands``) land in later stages; nothing here imports FastAPI
yet, so the compatibility check can run against a bare environment.
"""

__version__ = "0.1.0"

#: Wire/disk contract version of the Lance layer. Must stay in sync with the
#: Rust ``commands/vectorstore.rs`` constants it replaces.
LANCE_CONTRACT_VERSION = 2

__all__ = ["__version__", "LANCE_CONTRACT_VERSION"]
