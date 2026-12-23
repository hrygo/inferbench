"""Pure path policy for pruning non-runtime files from bundled payloads.

The policy is intentionally scoped to the runtime, dependency and toolchain
trees.  First-party source, documentation, deployment assets and skills are
never matched.  It performs no filesystem I/O so builders can apply the same
decision before adding a member to a tar archive and keep manifest counts in
sync with the archive.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_BUNDLED_ROOTS = frozenset({"runtime", "pydeps", "toolchains"})
_PRUNED_PYTHON_DIRS = frozenset(
    {"ensurepip", "idlelib", "lib2to3", "pydoc_data", "tkinter", "turtledemo"}
)
_PYTHON_LIB_RE = re.compile(r"python\d+\.\d+")


def _is_pip_entrypoint(name: str) -> bool:
    if name in {"pip", "pip3"}:
        return True
    return name.startswith("pip3.") and name[5:].replace(".", "").isdigit()


def _is_pruned_runtime_path(rest: tuple[str, ...]) -> bool:
    if not rest:
        return False
    if rest[0] == "bin" and len(rest) > 1 and _is_pip_entrypoint(rest[1]):
        return True
    if rest[0] != "lib" or len(rest) < 2:
        return False

    top = rest[1]
    if top.startswith(("tcl", "tk", "itcl", "thread")):
        return True
    if top.startswith(("libtcl", "libtk", "libitcl", "libthread")):
        return True
    if not _PYTHON_LIB_RE.fullmatch(top) or len(rest) < 3:
        return False

    first = rest[2]
    if first in _PRUNED_PYTHON_DIRS:
        return True
    if first == "turtle.py" or first.startswith("turtle.py."):
        return True
    if first == "site-packages" and len(rest) >= 4:
        package = rest[3]
        if package == "pip" or (
            package.startswith("pip-") and package.endswith(".dist-info")
        ):
            return True
    if first == "lib-dynload" and len(rest) >= 4:
        return rest[3].startswith("_tkinter")
    return False


def is_pruned_payload_path(relative_path: str) -> bool:
    """Return whether a bundled archived path is P1-prunable payload.

    Test/tests are matched only as an exact directory component inside a
    bundled dependency tree.  ``testing``, ``benchmarks`` and files such as
    ``test_models.py`` are production content and must be preserved.
    """

    if not relative_path or "\x00" in relative_path or relative_path.startswith("/"):
        return False
    path = PurePosixPath(relative_path)
    parts = path.parts
    if not parts or ".." in parts or parts[0] not in _BUNDLED_ROOTS:
        return False

    if parts[0] == "runtime":
        if _is_pruned_runtime_path(parts[1:]):
            return True
    elif len(parts) >= 2 and parts[:2] == ("toolchains", "_runtime"):
        if _is_pruned_runtime_path(parts[2:]):
            return True

    return any(part in {"test", "tests"} for part in parts[:-1])


__all__ = ["is_pruned_payload_path"]
