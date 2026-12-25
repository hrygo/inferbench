#!/usr/bin/env python3
"""Extract workflow artifact ZIPs without unzip-stream's data-descriptor bug.

download-artifact v8 streams ZIP entries through unzip-stream, whose scanner
can end a stored entry early when compressed payload bytes happen to contain a
data-descriptor signature. Keep the raw ZIP downloads instead
(skip-decompress: true) and extract the trusted workflow artifacts here.
"""

from __future__ import annotations

import argparse
import shutil
import zipfile
from pathlib import Path


def extract_downloaded_artifacts(
    source: Path,
    destination: Path,
    *,
    expected: int,
) -> int:
    archives = sorted(path for path in source.glob("*.zip") if path.is_file())
    if len(archives) != expected:
        raise RuntimeError(
            f"Expected {expected} downloaded artifact ZIPs under {source}, "
            f"found {len(archives)}: {[path.name for path in archives]}"
        )

    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    extracted = 0
    for archive in archives:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                if info.is_dir():
                    continue
                target = (root / info.filename).resolve()
                try:
                    target.relative_to(root)
                except ValueError as error:
                    raise RuntimeError(
                        f"Unsafe member path {info.filename!r} in {archive.name}"
                    ) from error
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                extracted += 1
    return extracted


def format_extracted_files(destination: Path) -> str:
    entries = sorted(
        (path.relative_to(destination).as_posix(), path.stat().st_size)
        for path in destination.rglob("*")
        if path.is_file()
    )
    details = ", ".join(f"{name} ({size} bytes)" for name, size in entries)
    return f"Extracted files: {details}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--expected", type=int, required=True)
    args = parser.parse_args()
    count = extract_downloaded_artifacts(
        args.source, args.destination, expected=args.expected
    )
    print(f"Extracted {count} files from downloaded artifact ZIPs")
    print(format_extracted_files(args.destination))


if __name__ == "__main__":
    main()
