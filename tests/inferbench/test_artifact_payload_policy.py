from __future__ import annotations

import pytest

from inferbench.adapters.packaging.payload_policy import is_pruned_payload_path


@pytest.mark.parametrize(
    "path",
    [
        "runtime/lib/python3.14/ensurepip/__init__.py",
        "runtime/lib/python3.14/site-packages/pip/__main__.py",
        "runtime/lib/python3.14/site-packages/pip-26.3.dist-info/METADATA",
        "runtime/lib/python3.14/idlelib/idle.py",
        "runtime/lib/python3.14/pydoc_data/topics.py",
        "runtime/lib/python3.14/tkinter/__init__.py",
        "runtime/lib/python3.14/turtle.py",
        "runtime/lib/tcl9.0/init.tcl",
        "runtime/lib/tcl9/encoding/utf-8.enc",
        "runtime/lib/tk9.0/tk.tcl",
        "runtime/lib/libtcl9.0.dylib",
        "runtime/lib/libtk9.0.dylib",
        "runtime/lib/python3.14/lib-dynload/_tkinter.cpython-314-x86_64-linux-gnu.so",
        "runtime/bin/pip",
        "runtime/bin/pip3",
        "runtime/bin/pip3.14",
        "toolchains/_runtime/lib/python3.13/site-packages/pip/_vendor/__init__.py",
        "toolchains/evalscope/numpy/tests/test_core.py",
        "toolchains/sglang_bench/sglang/test/test_utils.py",
        "pydeps/foo/tests/test_client.py",
    ],
)
def test_prunable_bundled_paths(path: str) -> None:
    assert is_pruned_payload_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "runtime/lib/python3.14/os.py",
        "runtime/lib/libpython3.14.dylib",
        "runtime/lib/libpython3.14.so.1.0",
        "toolchains/evalscope/evalscope/benchmarks/gpqa.py",
        "toolchains/evalscope/numpy/testing/_private/utils.py",
        "toolchains/evalscope/numpy/tests_helper.py",
        "toolchains/evalscope/pydantic/test_models.py",
        "inferbench/adapters/foo/tests/test_src.py",
        "docs/benchmarks.md",
        "pydeps/pydantic/fields.py",
        "toolchains/evalscope/README.md",
        "",
        "/runtime/lib/python3.14/os.py",
        "runtime/lib/python3.14/../../inferbench/x.py",
    ],
)
def test_production_and_out_of_scope_paths_are_preserved(path: str) -> None:
    assert is_pruned_payload_path(path) is False
