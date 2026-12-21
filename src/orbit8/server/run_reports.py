"""Reports in the job's chat when background work ends.

An action started from the chat (or a button) runs in the background, and
the conversation used to fall silent: the operator had to go and look.
Now the runner tells this module when a task or a pipeline run ends, and
a message from the assistant goes into the job's shared conversation:
what finished, how long it took, what it found.

The message is written here, from the result, without a model call: it
must be right, immediate and free, and the numbers are already in hand.
The live chat session (if any) gets it too, so a follow-up question
("which ones are doubtful?") has it in context.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, Optional

from . import chat_history

log = logging.getLogger(__name__)

#: How the report is marked in the history; the console can style it.
KIND = "run_report"


def post(app, job, event: Dict) -> Optional[Dict]:
    """Write the report for `event` into the job's chat. Returns the entry."""
    text = message(job, event)
    if not text:
        return None
    entry = chat_history.append(job.store.job_dir, role="assistant",
                                content=text, kind=KIND)
    sessions = getattr(app.state, "chat_sessions", None)
    session = sessions.peek(job.job_id) if sessions else None
    if session is not None:
        session.orchestrator.history.append(("orbit8", text))
    return entry


def message(job, event: Dict) -> str:
    took = _took(event.get("started_at"))
    if event.get("kind") == "task":
        label = event.get("label") or "The task"
        if event.get("status") == "error":
            return (f"**{label}** failed{took}: {event.get('error')}\n\n"
                    f"Nothing after the failure was written; you can run it "
                    f"again.")
        return f"**{label}** finished{took}.\n\n" + _result(
            job, event.get("result"))
    text = _pipeline(event, took)
    if event.get("status") != "error":
        # #125: a later version's run says how far its strings are
        try:
            from ..drop_apply import progress_line
            line = progress_line(job)
        except Exception:                               # noqa: BLE001
            log.exception("run report: could not read the round")
            line = None
        if line:
            text += "\n\n" + line
    if event.get("gate") == "SA":
        # #165: say why the AI, not a folder rule, typed strings
        try:
            from ..source_analysis import switch_lines
            lines = switch_lines(job)
        except Exception:                               # noqa: BLE001
            log.exception("run report: could not read the labels")
            lines = []
        if lines:
            text += "\n\n" + "\n".join(lines)
    return text


# ------------------------------------------------------------ results

def _result(job, result) -> str:
    if not isinstance(result, dict):
        return "Done." if result is None else str(result)[:600]
    if "relabelled" in result:
        return _reclassify(job, result)
    if "findings_total" in result:
        return _lqa(result)
    if "revised" in result and "file" in result:
        return _intake_script(result)
    pairs = [f"{k.replace('_', ' ')}: {v}" for k, v in result.items()
             if isinstance(v, (int, float, str, bool)) and len(str(v)) < 80]
    return "; ".join(pairs) + "." if pairs else "Done."


def _reclassify(job, result: Dict) -> str:
    lines = [f"Asked about {result['asked']} strings: "
             f"{result['relabelled']} got a new label"
             + (f", {result['still_unclassified']} are still unclassified"
                if result.get("still_unclassified") else "")
             + (f", {result['kept']} corrections people made were kept"
                if result.get("kept") else "") + "."]
    try:
        from .. import source_analysis as sa
        from ..classify import MIN_TRUSTED_CONFIDENCE
        rows = sa.strings(job)
        types = Counter(r["type"] for r in rows if r["type"])
        if types:
            lines.append("String types now: " + ", ".join(
                f"{t} {n}" for t, n in types.most_common()) + ".")
        doubtful = [r for r in rows if r.get("confidence") is not None
                    and r["confidence"] < MIN_TRUSTED_CONFIDENCE]
        if doubtful:
            lines.append(f"{len(doubtful)} label(s) are uncertain and go to "
                         f"review: check them on Source analysis.")
        # the dropped path rules were told at the SA review (#165)
        lines.extend(sa.label_warnings(job, switches=False))
    except Exception:                                   # noqa: BLE001
        log.exception("reclassify report: could not read the labels")
    return "\n".join(lines)


def _intake_script(result: Dict) -> str:
    tries = result.get("attempts") or 1
    return (f"The {'revised ' if result.get('revised') else ''}script reads "
            f"{result.get('count')} strings from {result.get('file')} and "
            f"passed every check ({tries} attempt{'s' if tries != 1 else ''})."
            f" Check what it reads on Source files, then confirm it or say "
            f"what is wrong.")


def _lqa(result: Dict) -> str:
    severities = ", ".join(f"{k} {v}" for k, v in
                           (result.get("by_severity") or {}).items() if v)
    lines = [f"LQA attempt {result.get('attempt')} for "
             f"{result.get('locale')}: checked {result.get('checked')} "
             f"strings, {result.get('flagged_strings')} flagged, "
             f"{result.get('findings_total')} findings"
             + (f" ({severities})" if severities else "") + "."]
    if result.get("block_ship"):
        lines.append("It blocks shipping: at least one finding must be "
                     "fixed first.")
    if result.get("deterministic_only"):
        lines.append("Only the rule-based checks ran (no AI review).")
    lines.append("The bug report is on the job page.")
    return "\n".join(lines)


def _pipeline(event: Dict, took: str) -> str:
    steps = event.get("steps") or 0
    did = f" after {steps} step{'s' if steps != 1 else ''}" if steps else ""
    if event.get("status") == "error":
        return (f"The run stopped with an error{did}{took}: "
                f"{event.get('error')}\n\nWhat was written before it is "
                f"kept; resume the job to try that step again.")
    if event.get("gate"):
        return (f"The run reached gate **{event['gate']}**{did}{took}: "
                f"{event.get('action') or 'it needs a review'}. It waits "
                f"for your approval.")
    detail = event.get("detail") or event.get("action")
    return (f"The run finished{did}{took}"
            + (f": {detail}." if detail else "."))


def _took(started_at: Optional[str]) -> str:
    if not started_at:
        return ""
    try:
        start = datetime.fromisoformat(started_at)
    except ValueError:
        return ""
    seconds = int((datetime.now(timezone.utc) - start).total_seconds())
    if seconds < 1:
        return ""
    minutes, secs = divmod(seconds, 60)
    return f" in {minutes}m {secs}s" if minutes else f" in {secs}s"
