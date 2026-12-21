"""Splitting a session into assignments (stage 7 — docs/POST_EDITING.md D20).

Pure planning: given a session's segments, return groups of segment ids.
The store records them; nothing here touches the database.

Modes:
* ``count`` — N parts of near-equal size, in "similar together" order,
  never splitting a family of similar strings across two people (they
  must be rendered alike, so one person should do all of them).
* ``range`` — explicit file-order ranges, e.g. rows 1–200, 201–400.
* ``type``  — one part per string type (the segment's domain: ui, dialogue,
  item…), for teams that split by skill.
"""
from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

MODES = ("count", "range", "type")


class SplitError(ValueError):
    pass


def _family_blocks(segments: Sequence[dict]) -> List[List[dict]]:
    """Segments in family order, each family one indivisible block."""
    ordered = sorted(segments, key=lambda s: (
        s.get("family_seq") if s.get("family_seq") is not None else s["seq"],
        s["seq"]))
    blocks: List[List[dict]] = []
    for seg in ordered:
        if blocks and seg.get("family") and blocks[-1][0].get("family") == seg["family"]:
            blocks[-1].append(seg)
        else:
            blocks.append([seg])
    return blocks


def by_count(segments: Sequence[dict], parts: int) -> List[List[int]]:
    if parts < 1:
        raise SplitError("split into at least one part")
    blocks = _family_blocks(segments)
    parts = min(parts, len(blocks)) or 1
    total = sum(len(b) for b in blocks)
    groups: List[List[int]] = [[] for _ in range(parts)]
    filled, index = 0, 0
    for block in blocks:
        # Move on once this part holds its share of what is left, as long
        # as later parts can still each get a block.
        remaining_parts = parts - index
        share = (total - filled) / remaining_parts
        if (groups[index] and len(groups[index]) + len(block) / 2 > share
                and index < parts - 1):
            filled += len(groups[index])
            index += 1
        groups[index].extend(s["id"] for s in block)
    return [g for g in groups if g]


def by_range(segments: Sequence[dict],
             ranges: Sequence[Tuple[int, int]]) -> List[List[int]]:
    """`ranges` are 1-based inclusive row numbers (what the editor shows)."""
    if not ranges:
        raise SplitError("give at least one range")
    by_row = {s["seq"] + 1: s["id"] for s in segments}
    taken: Dict[int, int] = {}
    groups = []
    for n, (start, end) in enumerate(ranges):
        if start < 1 or end < start:
            raise SplitError(f"range {start}–{end} is not valid")
        ids = []
        for row in range(start, end + 1):
            if row in by_row:
                if row in taken:
                    raise SplitError(f"row {row} is in two ranges")
                taken[row] = n
                ids.append(by_row[row])
        if not ids:
            raise SplitError(f"range {start}–{end} has no segments")
        groups.append(ids)
    return groups


def by_type(segments: Sequence[dict]) -> Tuple[List[str], List[List[int]]]:
    """(type names, groups) — one group per domain, in first-seen order."""
    groups: Dict[str, List[int]] = {}
    for seg in sorted(segments, key=lambda s: s["seq"]):
        groups.setdefault(seg.get("domain") or "other", []).append(seg["id"])
    return list(groups), list(groups.values())
