"""Frozen glossary versions: `s3/glossary.v<N>.<locale>.json`.

G1 writes v1. After G1 the glossary only changes through a reviewed,
approved change — today an approved post-editing glossary session — which
writes v<N+1> beside the old file and never edits it, so every earlier
translation can still name the exact glossary it was made with. Everything
that reads "the" frozen glossary reads the NEWEST version through here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Tuple


def frozen_path(stage_dir: Path, locale: str, version: int) -> Path:
    return Path(stage_dir) / f"glossary.v{version}.{locale}.json"


def latest_version(stage_dir: Path, locale: str) -> int:
    """The newest frozen version for `locale`; 0 before G1."""
    best = 0
    pattern = re.compile(rf"glossary\.v(\d+)\.{re.escape(locale)}\.json")
    for path in Path(stage_dir).glob(f"glossary.v*.{locale}.json"):
        match = pattern.fullmatch(path.name)
        if match:
            best = max(best, int(match.group(1)))
    return best


def load_latest(stage_dir: Path, locale: str) -> Tuple[int, Dict[str, dict]]:
    """(version, terms) of the newest frozen glossary; (0, {}) before G1."""
    version = latest_version(stage_dir, locale)
    if not version:
        return 0, {}
    data = json.loads(frozen_path(stage_dir, locale, version)
                      .read_text(encoding="utf-8"))
    return version, data.get("payload", {}).get("terms", {})
