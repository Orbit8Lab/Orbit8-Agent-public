"""Making free text safe to use as part of a filename.

Game names, audit names, tags and dates all end up in paths. Any of them
can hold "/" (a date like "11/11/2026" in a game name did, issue #25), and
"/" or "../" in a path component either breaks the write or escapes the
folder it was meant for.
"""
from __future__ import annotations

import re
from typing import Any, Dict

# Characters no filename may hold on Windows or macOS, plus controls.
_UNSAFE_FILENAME = re.compile(r'[/\\:*?"<>|\x00-\x1f]+')

# A BCP-47-shaped locale: "zh", "zh-CN", "zh-Hans", "pt_BR", "es-419".
_LOCALE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$")

# Chat tool arguments that become (part of) a filename or an artifact
# name. Cleaned once at dispatch, so every tool and every later lookup
# sees the same value — `lqa_run name=x` and `lqa_report name=x` agree.
IDENTIFIER_ARGS = ("name", "out_name", "tag", "timestamp")


def safe_filename_part(text: str, *, fallback: str = "") -> str:
    """`text` made safe to embed in ONE path component. Unsafe runs become
    "-"; everything else, CJK included, is kept. A name with nothing
    unsafe comes back unchanged — existing deliverable names must not
    move, or the reviewer columns preserved across rewrites are lost.
    Leading dots are stripped too, so ".." cannot survive."""
    cleaned = _UNSAFE_FILENAME.sub("-", text).strip(" .-")
    return cleaned or fallback


def is_locale(code: str) -> bool:
    return bool(_LOCALE.fullmatch(code or ""))


def sanitize_tool_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a chat tool's args with identifier values made safe.
    Non-string values are left alone; an empty result drops the key so
    the tool's own default applies."""
    out = dict(args)
    for key in IDENTIFIER_ARGS:
        value = out.get(key)
        if isinstance(value, str):
            safe = safe_filename_part(value)
            if safe:
                out[key] = safe
            else:
                out.pop(key)
    return out
