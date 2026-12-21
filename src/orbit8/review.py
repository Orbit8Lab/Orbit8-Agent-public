"""The review pattern: a proposal a person confirms or corrects (#125).

Several steps work the same way: the system proposes something (an intake
script's reading, #64; a new source version's diff, #125; an LQA finding,
#103), a person checks it, and either confirms it or says what is wrong;
the system revises, and what was confirmed is remembered. This is the
record those steps share: who proposed, every correction in order, and
who confirmed or discarded it, so the decision can be audited later.

A step keeps its own proposal (the diff, the script) next to this record
and decides what a correction does to it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

PENDING, CONFIRMED, DISCARDED = "pending", "confirmed", "discarded"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ReviewError(ValueError):
    """A review action that cannot be done; the message says why."""


class Correction(BaseModel):
    by: Optional[str] = None
    at: str = Field(default_factory=_now)
    #: What the person said, in their words.
    note: str = ""
    #: The structured change, when there is one (step-specific).
    change: Dict[str, Any] = Field(default_factory=dict)


class Review(BaseModel):
    kind: str
    state: str = PENDING
    created_by: Optional[str] = None
    created_at: str = Field(default_factory=_now)
    corrections: List[Correction] = Field(default_factory=list)
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    #: Why it cannot be confirmed yet ([] when it can).
    blockers: List[str] = Field(default_factory=list)

    def _open(self) -> None:
        if self.state != PENDING:
            raise ReviewError(f"this {self.kind} was already {self.state}")

    def correct(self, *, by: Optional[str], note: str = "",
                change: Optional[Dict[str, Any]] = None) -> Correction:
        self._open()
        if not note.strip() and not change:
            raise ReviewError("say what is wrong")
        entry = Correction(by=by, note=note.strip()[:1000],
                           change=change or {})
        self.corrections.append(entry)
        return entry

    def confirm(self, *, by: Optional[str]) -> None:
        self._open()
        if self.blockers:
            raise ReviewError("cannot confirm yet: " + "; ".join(self.blockers))
        self.state, self.decided_by, self.decided_at = CONFIRMED, by, _now()

    def discard(self, *, by: Optional[str]) -> None:
        self._open()
        self.state, self.decided_by, self.decided_at = DISCARDED, by, _now()
