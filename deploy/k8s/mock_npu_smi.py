#!/usr/bin/env python3
"""Deterministic npu-smi stand-in for the local Kubernetes simulation only."""

from __future__ import annotations

import sys

CARD_COUNT = 8
CARD_TOTAL_MIB = 65536
CARD_MODEL = "910B3"


def _show_info() -> None:
    for index in range(CARD_COUNT):
        used_mib = 2048 + index * 256
        print(
            f"| {index}  {CARD_MODEL}  | OK      | {36 + index}  60.0 | "
            f"0000:C{index}:00.0 | 0  1000 / 15000  {used_mib} / {CARD_TOTAL_MIB} |"
        )


def _show_topo() -> None:
    print("        NPU0    NPU1    NPU2    NPU3    NPU4    NPU5    NPU6    NPU7")
    for index in range(CARD_COUNT):
        peers = "    ".join("X" if index == other else "HCCS" for other in range(CARD_COUNT))
        print(f"NPU{index}    {peers}    0-31")
    for index in range(CARD_COUNT):
        print(f"NPU{index} NUMA Node: {index % 2}")
    print("Legend: HCCS = simulated high-speed interconnect")


def main(argv: list[str]) -> int:
    if "--version" in argv:
        print("npu-smi mock 1.0.0 (local K8s simulation)")
        return 0
    if len(argv) >= 2 and argv[0] == "info" and argv[1] == "-l":
        print(f"Total Count : {CARD_COUNT}")
        return 0
    if len(argv) >= 2 and argv[0] == "info" and argv[1] == "-t":
        if len(argv) >= 3 and argv[2] == "topo":
            _show_topo()
        else:
            print(f"Board ID: 0  Chip Model: Ascend {CARD_MODEL}  Health: OK")
        return 0
    _show_info()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
