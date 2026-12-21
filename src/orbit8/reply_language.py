"""The language the assistant writes in, chosen by the person (web: the
console header). Without it the chat answers "in the operator's
language", and a Chinese message, or a tool result in Chinese, switches
the reply mid-conversation; with it every reply keeps one language.

Only languages the console's fixed text is also written in are offered,
so the opening, the suggested questions and the replies agree.
"""
from __future__ import annotations

from typing import Optional

from . import prompts

#: code -> how the model is told
LANGUAGES = {"en": "English", "zh": "Simplified Chinese (简体中文)"}


def normalize(code: Optional[str]) -> Optional[str]:
    """None or "auto" = match the operator's messages; else a known code.
    Raises ValueError for any other."""
    if code in (None, "", "auto"):
        return None
    if code not in LANGUAGES:
        raise ValueError(f"unknown reply language {code!r} (one of "
                         f"{', '.join(LANGUAGES)}, or auto)")
    return code


def rule(code: Optional[str]) -> str:
    """The system-prompt rule for `code`; "" when matching the operator."""
    if not code:
        return ""
    name = LANGUAGES[code]
    return "\n\n" + prompts.text("chat.reply_language", language=name)
