r"""Reads a folder of PDFs as the catalog does, and compares two such readings.

A change to how PDFs are read (another extractor, a new guard) should leave
every reading as it was, or better. `dump` reads each PDF with
`star_ground.api.read_document`, as the catalog does but without OCR (OCR's
noise would hide a difference), and writes what the reading found to a JSON
file: each part's quantity, designators and counts, the warnings, the title,
the builds and the options, and any error. Run it once with each version
(from a checkout of each, with its own environment), then `compare` the two
files, which lists every document whose reading differs and how.

Usage:
    uv run python scripts/compare_readings.py dump OUT.json PDF [PDF ...]
    uv run python scripts/compare_readings.py compare BEFORE.json AFTER.json
"""

import argparse
import json
import logging
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, TypedDict

from star_ground.api import read_document
from star_ground.bom_lib import FileUpload, InputMethod
from star_ground.bom_lib.types import Inventory, ParseResult


class Reading(TypedDict):
    """What a document's reading found, in a form JSON keeps."""

    inventory: dict[str, Any]
    warnings: list[list[str]]
    title: str | None
    variants: list[list[Any]]
    options: list[str]
    errors: list[list[str]]
    seconds: float


def _parts(inventory: Inventory) -> dict[str, Any]:
    return {
        str(key): {
            "qty": part.qty,
            "refs": sorted(part.refs),
            "included": part.included,
            "counted": part.counted,
        }
        for key, part in inventory.items()
    }


def _reading(result: ParseResult | None, seconds: float) -> Reading:
    if result is None:
        return Reading(
            inventory={},
            warnings=[],
            title=None,
            variants=[],
            options=[],
            errors=[["none", "no reading"]],
            seconds=seconds,
        )
    return Reading(
        inventory=_parts(result.inventory),
        warnings=sorted(
            [w.kind.value, w.ref, w.message] for w in result.stats.warnings
        ),
        title=result.title,
        variants=[[v.name, _parts(v.inventory)] for v in result.variants],
        options=[str(o) for o in result.options],
        errors=[[e.kind.value, e.message] for e in result.stats.errors],
        seconds=seconds,
    )


def _read(path: str) -> tuple[str, Reading]:
    content = Path(path).read_bytes()
    start = time.perf_counter()
    result = read_document(
        InputMethod.UPLOAD_FILE, FileUpload(Path(path).name, content), ocr=False
    )
    return path, _reading(result, time.perf_counter() - start)


def dump(out: Path, paths: Iterable[str], processes: int) -> None:
    """Reads each PDF and writes the readings to `out`, keyed by path.

    Args:
        out: The JSON file to write.
        paths: The PDFs.
        processes: How many to read at once.
    """
    logging.disable(logging.CRITICAL)
    readings: dict[str, Reading] = {}
    # Not multiprocessing's Pool: its processes are daemons, which can't
    # start the worker that reads a PDF (`pdf.pdfium_worker`).
    with ProcessPoolExecutor(processes) as pool:
        futures = [pool.submit(_read, path) for path in sorted(paths)]
        for n, future in enumerate(as_completed(futures), start=1):
            path, reading = future.result()
            readings[path] = reading
            if n % 50 == 0:
                print(f"{n} read", file=sys.stderr)
    out.write_text(json.dumps(readings, indent=1, sort_keys=True))


def _differences(before: Reading, after: Reading) -> list[str]:
    """What differs between two readings of a document, field by field."""
    found = []
    for field in ("inventory", "warnings", "title", "variants", "options", "errors"):
        if before[field] != after[field]:
            found.append(field)
    return found


def compare(before_path: Path, after_path: Path) -> int:
    """Prints each document whose readings differ; how many did.

    Args:
        before_path: The first `dump`.
        after_path: The second.
    """
    before: dict[str, Reading] = json.loads(before_path.read_text())
    after: dict[str, Reading] = json.loads(after_path.read_text())
    differing = 0
    for path in sorted(before.keys() | after.keys()):
        if path not in before or path not in after:
            print(f"ONLY IN ONE  {path}")
            differing += 1
            continue
        fields = _differences(before[path], after[path])
        if not fields:
            continue
        differing += 1
        print(f"DIFFERS {path}: {', '.join(fields)}")
        for field in fields:
            b, a = before[path][field], after[path][field]  # type: ignore[literal-required]
            if isinstance(b, dict) and isinstance(a, dict):
                for key in sorted(b.keys() | a.keys()):
                    if b.get(key) != a.get(key):
                        print(f"    {field} {key}: {b.get(key)} -> {a.get(key)}")
            else:
                print(f"    {field}: {b} -> {a}")
    same = len(before.keys() & after.keys()) - differing
    print(f"{same} identical, {differing} differing, of {len(before)} documents")
    seconds = [
        (before[p]["seconds"], after[p]["seconds"])
        for p in before.keys() & after.keys()
    ]
    print(
        f"reading time: {sum(b for b, _ in seconds):.1f} s before, "
        f"{sum(a for _, a in seconds):.1f} s after"
    )
    return differing


def main() -> None:
    """Runs `dump` or `compare` from the command line."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    dumping = commands.add_parser("dump")
    dumping.add_argument("out", type=Path)
    dumping.add_argument("pdfs", nargs="+")
    dumping.add_argument("--processes", type=int, default=8)
    comparing = commands.add_parser("compare")
    comparing.add_argument("before", type=Path)
    comparing.add_argument("after", type=Path)
    args = parser.parse_args()
    if args.command == "dump":
        dump(args.out, args.pdfs, args.processes)
    else:
        sys.exit(1 if compare(args.before, args.after) else 0)


if __name__ == "__main__":
    main()
