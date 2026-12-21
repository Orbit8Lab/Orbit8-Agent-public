"""Edit distance between two versions of a target — the core training
signal of post-editing ("how much did the human change the MT?")."""
from __future__ import annotations

from difflib import SequenceMatcher

# Exact Levenshtein is O(len(a) * len(b)); past this many cells (two
# ~2,000-character strings) fall back to difflib's ratio, which is close
# enough for a training feature and keeps a save fast.
_EXACT_LIMIT = 4_000_000


def edit_distance(a: str, b: str) -> float:
    """Normalized character edit distance: 0.0 identical … 1.0 nothing
    in common. Normalized by the longer string."""
    a, b = a or "", b or ""
    if a == b:
        return 0.0
    longest = max(len(a), len(b))
    if len(a) * len(b) > _EXACT_LIMIT:
        return round(1.0 - SequenceMatcher(None, a, b).ratio(), 4)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        previous = current
    return round(previous[-1] / longest, 4)
