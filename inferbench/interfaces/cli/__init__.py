"""CLI package for InferBench (lazy exports to avoid runpy RuntimeWarning)."""

__all__ = ["build_parser", "main"]


def __getattr__(name: str):
    if name in ("build_parser", "main"):
        from inferbench.interfaces.cli import main as _mod

        return getattr(_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
