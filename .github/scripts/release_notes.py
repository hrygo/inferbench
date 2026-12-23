#!/usr/bin/env python3
"""Render and publish the per-asset platform and purpose table in release notes.

The release workflow uploads artifacts after the GitHub Release is published.
This helper derives the asset inventory from the verified upload set, so every
release gets one explicit row per package while keeping human-written release
notes intact. Re-running the workflow replaces the generated block in place.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

INVENTORY_START = "<!-- inferbench-release-assets:start -->"
INVENTORY_END = "<!-- inferbench-release-assets:end -->"

_KIT_PATTERN = re.compile(
    r"^inferbench-offline-kit-(?P<arch>x86_64|aarch64)-\d{8}\.tar\.gz$"
)
_ROLE_TAR_PATTERN = re.compile(
    r"^inferbench-(?P<role>installer|control|agent)-(?P<arch>x86_64|aarch64)-\d{8}\.tar\.gz$"
)
_RUN_PATTERN = re.compile(
    r"^inferbench-(?P<role>installer|control|agent)-(?P<arch>x86_64|aarch64)-\d{8}\.run$"
)
_MACOS_PATTERN = re.compile(r"^inferbench-analysis-macos-arm64-\d{8}\.tar\.gz$")

_ARCH_ORDER = {"x86_64": 0, "aarch64": 1}
_ROLE_ORDER = {"installer": 0, "control": 1, "agent": 2}

_LINUX_PLATFORM = {
    "x86_64": "Linux x86_64（glibc / manylinux2014；Hygon BW1100 适用）",
    "aarch64": "Linux aarch64（glibc / manylinux2014；Ascend 910B3 适用）",
}
_RUN_PLATFORM = {
    "x86_64": "Linux x86_64（glibc；Hygon BW1100 适用）",
    "aarch64": "Linux aarch64（glibc；Ascend 910B3 适用）",
}


@dataclass(frozen=True)
class AssetDescription:
    order: int
    platform: str
    purpose: str


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def describe_asset(name: str, version: str) -> AssetDescription:
    """Return the documented platform and purpose for one release asset."""

    if name == f"inferbench-{version}-py3-none-any.whl":
        return AssetDescription(
            order=10,
            platform="跨平台纯 Python（`py3-none-any`），Python >= 3.12",
            purpose=(
                "完整 Python 发行包，提供 `control`、`agent`、`analysis`、`dev` 四个 extras；"
                "用于 pip 安装、开发集成，或已有受管 Python 环境的按需部署。"
            ),
        )
    if name == f"inferbench-{version}.tar.gz":
        return AssetDescription(
            order=20,
            platform="跨平台源码，Python >= 3.12",
            purpose=(
                "源码发行包，用于源码审计、可复现构建与再打包；"
                "需要宿主 Python、pip 和构建依赖，不包含离线运行时。"
            ),
        )

    kit_match = _KIT_PATTERN.fullmatch(name)
    if kit_match is not None:
        arch = kit_match.group("arch")
        return AssetDescription(
            order=30 + _ARCH_ORDER[arch],
            platform=_LINUX_PLATFORM[arch],
            purpose=(
                "自包含离线工具包（`.tar.gz`），含完整控制面（Web UI、migrations 001-004、"
                "dsh_skills）、节点 Agent、拓扑/可观测、离线分析、证据仓、"
                "10 个 Agent Skills、AGENTS.md、便携 Python 运行时与外部压测工具；"
                "附完整 `QUICKSTART.md` 与 `kit_manifest.json`。"
            ),
        )

    role_tar_match = _ROLE_TAR_PATTERN.fullmatch(name)
    if role_tar_match is not None:
        arch = role_tar_match.group("arch")
        role = role_tar_match.group("role")
        purposes = {
            "installer": (
                "一体安装自包含压缩包（`.tar.gz`），内含完整平台文件与专属 `QUICKSTART.md`、"
                "`README.md`、`kit_manifest.json`；解压后执行 `deploy/install-inferbench.sh` "
                "完成安装与配置闭环。"
            ),
            "control": (
                "控制面独立自包含压缩包（`.tar.gz`），完整承载控制面（Web UI 全部静态资源、"
                "migrations 001-004、10 个 Skills、dsh_skills、runtime/pydeps/toolchains）"
                "及控制面专属 `QUICKSTART.md`；解压后执行 `deploy/install-control.sh` 即可开箱即用。"
            ),
            "agent": (
                "计算节点 Agent 独立自包含压缩包（`.tar.gz`），含运行时、依赖、便携压测工具链"
                "及 Agent 专属 `QUICKSTART.md`；解压后执行 `deploy/bootstrap-agent.sh` 完成节点接入。"
            ),
        }
        return AssetDescription(
            order=35 + _ARCH_ORDER[arch] * 10 + _ROLE_ORDER[role],
            platform=_LINUX_PLATFORM[arch],
            purpose=purposes[role],
        )

    run_match = _RUN_PATTERN.fullmatch(name)
    if run_match is not None:
        arch = run_match.group("arch")
        role = run_match.group("role")
        purposes = {
            "installer": (
                "可选的自解压便捷安装器（内嵌对应离线压缩包并通过 SHA-256 自校验）。默认 `--mode all` "
                "安装控制面与本机 Agent，也支持 `--mode control` 或 `--mode agent`；"
                "`--verify-only` 仅校验收件。"
            ),
            "control": (
                "可选的控制面自解压安装器（内嵌同一离线压缩包），调用 `install-control.sh`，"
                "仅安装或升级 Control Plane，不安装本机 Agent。"
            ),
            "agent": (
                "可选的 Agent 自解压安装器（内嵌同一离线压缩包），调用 `bootstrap-agent.sh`，"
                "用于计算节点加入已有控制面；需要提供 `--control-url` 与 cluster token。"
            ),
        }
        return AssetDescription(
            order=55 + _ARCH_ORDER[arch] * 10 + _ROLE_ORDER[role],
            platform=_RUN_PLATFORM[arch],
            purpose=purposes[role],
        )

    if _MACOS_PATTERN.fullmatch(name) is not None:
        return AssetDescription(
            order=60,
            platform="macOS ARM64 / Apple Silicon（`aarch64-apple-darwin`；`macos-15` runner 构建验证）",
            purpose=(
                "离线分析与本机 K8s 仿真包：内嵌 Python 3.14 运行时、`pydantic`/`jinja2`、"
                "`bin/inferbench`、离线分析与 warehouse 代码、两个分析 Skills 及 `deploy/k8s`；"
                "仅用于离线分析、证据入仓和 Docker Desktop Kubernetes 仿真，不含原生控制面、"
                "`.run` 安装器或 systemd/launchd 服务。"
            ),
        )

    if name == "SHA256SUMS":
        return AssetDescription(
            order=70,
            platform="跨平台文本（SHA-256 校验清单）",
            purpose=(
                "列出全部发行资产的 SHA-256；Linux 使用 `sha256sum -c SHA256SUMS`，"
                "macOS 使用 `shasum -a 256 -c SHA256SUMS` 校验下载完整性。"
            ),
        )

    raise ValueError(f"No release-note description registered for asset: {name}")


def render_inventory(asset_names: Sequence[str], version: str) -> str:
    """Render one Markdown table row for every release asset."""

    names = list(asset_names)
    if not names:
        raise ValueError("Cannot render release inventory without assets")
    if len(names) != len(set(names)):
        raise ValueError("Duplicate release asset names are not allowed")

    described = sorted(
        ((name, describe_asset(name, version)) for name in names),
        key=lambda item: (item[1].order, item[0]),
    )
    rows = [
        f"| `{_escape_cell(name)}` | {_escape_cell(item.platform)} | {_escape_cell(item.purpose)} |"
        for name, item in described
    ]
    return "\n".join(
        [
            INVENTORY_START,
            "### 发行包平台与用途",
            "",
            "按目标平台选择：Linux 控制面/Agent 使用 `.run` 安装器或离线 kit；"
            "Apple Silicon macOS 使用离线分析包；wheel/sdist 用于 Python 集成与源码构建。"
            "本发行版不包含 Windows 原生包或 macOS 原生控制面安装器。",
            "",
            "| 文件 | 平台 / 架构 | 用途 |",
            "| --- | --- | --- |",
            *rows,
            "",
            INVENTORY_END,
        ]
    )


def merge_inventory(body: str, inventory: str) -> str:
    """Insert or replace the generated inventory while preserving human notes."""

    starts = body.count(INVENTORY_START)
    ends = body.count(INVENTORY_END)
    if starts == 0 and ends == 0:
        prefix = body.rstrip()
        return f"{prefix}\n\n{inventory}\n" if prefix else f"{inventory}\n"
    if starts != 1 or ends != 1:
        raise ValueError("Release notes contain malformed generated-inventory markers")

    start = body.index(INVENTORY_START)
    end_marker = body.index(INVENTORY_END, start)
    end = end_marker + len(INVENTORY_END)
    return f"{body[:start]}{inventory}{body[end:]}"


def _gh_json(*args: str) -> Any:
    completed = subprocess.run(
        ["gh", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout or "{}")


def fetch_release(repo: str, tag: str) -> dict[str, Any]:
    encoded_tag = urllib.parse.quote(tag, safe="")
    payload = _gh_json("api", f"repos/{repo}/releases/tags/{encoded_tag}")
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected GitHub Release payload for {tag}")
    return payload


def _asset_names_from_directory(directory: Path) -> list[str]:
    if not directory.is_dir():
        raise ValueError(f"Asset directory does not exist: {directory}")
    names = sorted(path.name for path in directory.iterdir() if path.is_file())
    if not names:
        raise ValueError(f"No release assets found under {directory}")
    return names


def _asset_names_from_release(release: dict[str, Any]) -> list[str]:
    names = sorted(str(asset["name"]) for asset in release.get("assets", []))
    if not names:
        raise ValueError("The GitHub Release has no uploaded assets")
    return names


def _edit_release_body(repo: str, tag: str, body: str) -> None:
    with tempfile.TemporaryDirectory(prefix="inferbench-release-notes-") as temporary:
        notes_file = Path(temporary) / "notes.md"
        notes_file.write_text(body, encoding="utf-8")
        subprocess.run(
            [
                "gh",
                "release",
                "edit",
                tag,
                "--repo",
                repo,
                "--notes-file",
                str(notes_file),
            ],
            check=True,
        )


def update_release_notes(
    repo: str,
    tag: str,
    *,
    version: str | None = None,
    directory: Path | None = None,
) -> str:
    """Merge the generated inventory into the published release body."""

    release = fetch_release(repo, tag)
    resolved_version = version or tag.removeprefix("v")
    asset_names = (
        _asset_names_from_directory(directory)
        if directory is not None
        else _asset_names_from_release(release)
    )
    body = merge_inventory(
        str(release.get("body") or ""),
        render_inventory(asset_names, resolved_version),
    )
    _edit_release_body(repo, tag, body)
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub repository in OWNER/REPO form")
    parser.add_argument("--tag", required=True, help="Published GitHub Release tag")
    parser.add_argument("--version", help="Package version (defaults to the tag without leading v)")
    parser.add_argument(
        "--directory",
        type=Path,
        help="Verified local asset directory; defaults to assets already attached to the Release",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Write the generated inventory into the GitHub Release body",
    )
    args = parser.parse_args(argv)

    try:
        if not args.update:
            release = fetch_release(args.repo, args.tag)
            asset_names = (
                _asset_names_from_directory(args.directory)
                if args.directory is not None
                else _asset_names_from_release(release)
            )
            print(render_inventory(asset_names, args.version or args.tag.removeprefix("v")))
            return 0
        update_release_notes(
            args.repo,
            args.tag,
            version=args.version,
            directory=args.directory,
        )
    except (RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"updated release notes inventory for {args.tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
