#!/usr/bin/env python3
"""Compare two crawl outputs of the same Omni org, asset by asset.

Use it to check a new connector version against the previous one before
releasing: crawl the same org with both and compare. The outputs are the
NDJSON files `scripts/local_crawl.py` writes.

    git checkout main && uv sync
    OMNI_OUTPUT=before.ndjson OMNI_CONNECTION_EPOCH_MS=1700000000000 \\
        uv run scripts/local_crawl.py
    git checkout v3 && uv sync
    OMNI_OUTPUT=after.ndjson OMNI_CONNECTION_EPOCH_MS=1700000000000 \\
        uv run scripts/local_crawl.py
    python3 scripts/compare_outputs.py before.ndjson after.ndjson

Use the same OMNI_CONNECTION_EPOCH_MS for both runs: it is part of every
qualifiedName, so different values make every asset look new.

Assets are matched by typeName and qualifiedName. The report lists, per type,
the counts on each side, the assets only one side has, and every attribute or
relationship whose value differs. Org content that changed between the two
crawls shows up as differences too, so crawl both close together.

Exit status is 0 when the outputs match and 1 when they differ, so it can gate
a script.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

Key = tuple[str, str]


def load(path: Path) -> dict[Key, dict[str, Any]]:
    entities: dict[Key, dict[str, Any]] = {}
    duplicates = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            entity = json.loads(line)
            key = (
                str(entity.get("typeName")),
                str((entity.get("attributes") or {}).get("qualifiedName")),
            )
            if key in entities:
                duplicates += 1
            entities[key] = entity
    if duplicates:
        print(f"note: {path} has {duplicates} duplicate typeName/qualifiedName rows; the last is used")
    return entities


def _normalise(value: Any) -> Any:
    """Order-insensitive form of a value, so a reordered list is not a change."""
    if isinstance(value, dict):
        return {k: _normalise(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return sorted((_normalise(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def field_diffs(before: dict[str, Any], after: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    diffs = []
    for section in ("attributes", "relationshipAttributes"):
        old = before.get(section) or {}
        new = after.get(section) or {}
        for name in sorted(set(old) | set(new)):
            a, b = old.get(name), new.get(name)
            if _normalise(a) != _normalise(b):
                diffs.append((f"{section}.{name}", a, b))
    return diffs


def _short(value: Any, width: int) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return text if len(text) <= width else text[: width - 3] + "..."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--examples", type=int, default=3, help="examples shown per difference (default 3)")
    parser.add_argument("--ignore", action="append", default=[], metavar="FIELD",
                        help="attribute to leave out, e.g. --ignore attributes.sourceUpdatedAt (repeatable)")
    args = parser.parse_args()

    before, after = load(args.before), load(args.after)
    types = sorted({t for t, _ in before} | {t for t, _ in after})
    count_before = Counter(t for t, _ in before)
    count_after = Counter(t for t, _ in after)

    print(f"{'typeName':<28}{'before':>8}{'after':>8}")
    for t in types:
        marker = "" if count_before[t] == count_after[t] else "   <- differs"
        print(f"{t:<28}{count_before[t]:>8}{count_after[t]:>8}{marker}")

    only_before = sorted(set(before) - set(after))
    only_after = sorted(set(after) - set(before))
    for label, keys in (("only in before", only_before), ("only in after", only_after)):
        if keys:
            print(f"\n{label}: {len(keys)}")
            for t, qn in keys[: args.examples * 5]:
                print(f"  {t}  {qn}")
            if len(keys) > args.examples * 5:
                print(f"  ... {len(keys) - args.examples * 5} more")

    changed: dict[tuple[str, str], list[tuple[str, Any, Any]]] = defaultdict(list)
    for key in sorted(set(before) & set(after)):
        for name, a, b in field_diffs(before[key], after[key]):
            if name in args.ignore:
                continue
            changed[(key[0], name)].append((key[1], a, b))

    if changed:
        print(f"\nchanged values: {sum(len(v) for v in changed.values())} across {len(changed)} type/field pairs")
        for (t, name), rows in sorted(changed.items()):
            print(f"\n  {t}  {name}  ({len(rows)} assets)")
            for qn, a, b in rows[: args.examples]:
                print(f"    {qn}")
                print(f"      before: {_short(a, 160)}")
                print(f"      after:  {_short(b, 160)}")

    same = not only_before and not only_after and not changed
    print("\nresult:", "outputs match" if same else "outputs differ")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
