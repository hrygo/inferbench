#!/usr/bin/env python3
"""Deterministic hy-smi stand-in for the local Kubernetes simulation only."""

from __future__ import annotations

import json
import sys

CARD_COUNT = 8
CARD_TOTAL_BYTES = 154_618_822_656  # 144 GiB per simulated DCU
CARD_MODEL = "BW1100"


def _cards() -> list[dict[str, str]]:
    cards: list[dict[str, str]] = []
    for index in range(CARD_COUNT):
        cards.append(
            {
                "Device ID": f"0x55b7{index:02d}",
                "Card Series": CARD_MODEL,
                "VRAM Total Memory (B)": str(CARD_TOTAL_BYTES),
                "VRAM Total Used Memory (B)": str(CARD_TOTAL_BYTES * (6 + index) // 100),
                "DCU use (%)": "0.0",
                "Temperature (Sensor edge) (C)": str(36 + index),
                "Power (W)": f"{34.0 + index * 0.5:.1f}",
                "sclk clock level (MHz)": "1500",
            }
        )
    return cards


def _show_topo() -> None:
    print("        DCU0    DCU1    DCU2    DCU3    DCU4    DCU5    DCU6    DCU7")
    for index in range(CARD_COUNT):
        peers = "    ".join("X" if index == other else "XGMI" for other in range(CARD_COUNT))
        print(f"DCU{index}    {peers}")
    print("Legend: XGMI = simulated high-speed interconnect")


def main(argv: list[str]) -> int:
    if "--version" in argv:
        print("hy-smi mock 1.0.0 (local K8s simulation)")
        return 0
    if "--showtopo" in argv:
        _show_topo()
        return 0
    if "--showtoponuma" in argv:
        for index in range(CARD_COUNT):
            print(f"HCU[{index}] : NUMA Node: {index % 2}")
        return 0
    if "--showpids" in argv:
        print("PID     PROCESS NAME    GPU")
        return 0
    if "-L" in argv:
        for index in range(CARD_COUNT):
            print(f"DCU[{index}] : Hygon {CARD_MODEL}")
        return 0
    print(json.dumps({"cards": _cards()}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
