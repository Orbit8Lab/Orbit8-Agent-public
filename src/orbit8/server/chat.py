"""The job assistant: the CLI orchestrator, over HTTP.

This is deliberately NOT a second agent. `ChatOrchestrator` already has
21 tools, a step loop, a circuit breaker, and evidence tiering; building
a parallel one for the browser would guarantee the two drift. The web
endpoint constructs the same orchestrator and calls `turn()`.

Three things the browser adds that a terminal does not need:

1. **Confirmation on consequential tools.** Full parity with the CLI
   including `approve`, but a browser reader may be a producer who does
   not know what a glossary lock is. Consequential tools return a
   description and a token; the action runs when the human confirms.
   See `consent.py` — the model cannot mint a token.
2. **A per-turn spend ceiling.** The CLI operator watches a trace and
   can Ctrl-C. Nobody is watching a browser tab, and the per-finding
   verifier is ~80% of LLM calls.
3. **Session continuity across stateless requests.** The orchestrator
   keeps history in memory; HTTP does not. Sessions are held per job so
   a follow-up ("yes, do that") lands in the same conversation.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, Field

from ..controller import Job
from ..episodic import EpisodicMemory
from ..llm import build_provider
from ..orchestrator import ChatOrchestrator
from ..skill_docs import SkillLibrary, default_skills_dir
from .. import reply_language
from . import chat_history, explain
from .consent import CONFIRMS, ConsentLedger

log = logging.getLogger(__name__)

MAX_CHARS = 2000
SESSION_TTL_SECONDS = 3600
# Per turn, not per session: a runaway loop is bounded even if the user
# keeps talking. Roughly a few cents at current prices.
DEFAULT_TURN_TOKEN_CAP = 120_000


class ChatIn(BaseModel):
    message: str
    #: Returned by a previous reply; carries the human's assent for one
    #: specific action. Absent on an ordinary message.
    confirm_token: Optional[str] = None
    #: The reply language the operator chose (reply_language.LANGUAGES);
    #: None or "auto" answers in the operator's own language.
    language: Optional[str] = None


class ActionOut(BaseModel):
    """A tool the assistant actually ran, surfaced so the UI can show
    what changed rather than only the prose about it."""
    tool: str
    summary: str


class PendingOut(BaseModel):
    token: str
    tool: str
    description: str


class ChatOut(BaseModel):
    reply: str
    model: Optional[str] = None
    actions: List[ActionOut] = Field(default_factory=list)
    #: Set when the assistant wants to do something consequential. The UI
    #: renders a confirm button; nothing has happened yet.
    pending: Optional[PendingOut] = None
    tokens_spent: Optional[float] = None
    #: True when the job's stage may have moved, so the page should refetch.
    job_changed: bool = False


class HistoryMessage(BaseModel):
    """One entry of the job's shared conversation. `role` is user |
    assistant | error; `operator` is who sent a user message."""
    id: str
    ts: str
    role: str
    content: str
    operator: Optional[str] = None
    actions: List[ActionOut] = Field(default_factory=list)
    pending: Optional[PendingOut] = None
    model: Optional[str] = None
    confirm: bool = False
    #: "run_report": written when background work ended, not a reply to
    #: a message (run_reports.py).
    kind: Optional[str] = None


class HistoryOut(BaseModel):
    messages: List[HistoryMessage]


class ToolRun(BaseModel):
    tool: str
    seconds: float


class ActivityOut(BaseModel):
    """What the assistant is doing right now, while a reply is pending.
    `tool` is None while the model itself is thinking."""
    operator: Optional[str] = None
    message: str
    started_at: str
    tool: Optional[str] = None
    tool_started_at: Optional[str] = None
    tools_done: List[ToolRun] = Field(default_factory=list)


class _Activity:
    """Mutable, in-memory: a turn in flight. One uvicorn worker (see
    Dockerfile), so the polling request and the working request share it."""

    def __init__(self, operator: Optional[str], message: str) -> None:
        self.operator = operator
        self.message = message
        self.started_at = _iso()
        self.tool: Optional[str] = None
        self.tool_started_at: Optional[str] = None
        self._tool_t0 = 0.0
        self.tools_done: List[ToolRun] = []

    def start(self, tool: str) -> None:
        self._finish()
        if tool == "(thinking)":
            return
        self.tool, self.tool_started_at = tool, _iso()
        self._tool_t0 = time.monotonic()

    def _finish(self) -> None:
        if self.tool:
            self.tools_done.append(ToolRun(
                tool=self.tool,
                seconds=round(time.monotonic() - self._tool_t0, 1)))
        self.tool = self.tool_started_at = None

    def out(self) -> ActivityOut:
        return ActivityOut(operator=self.operator, message=self.message,
                           started_at=self.started_at, tool=self.tool,
                           tool_started_at=self.tool_started_at,
                           tools_done=list(self.tools_done))


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StopOut(BaseModel):
    #: False when no turn was running, so there was nothing to stop.
    stopping: bool


class OpeningOut(BaseModel):
    message: str
    pending_gate: Optional[str] = None
    suggestions: List[str] = Field(default_factory=list)


class _Session:
    """One orchestrator plus its consent ledger, kept between requests."""

    def __init__(self, orchestrator: ChatOrchestrator) -> None:
        self.orchestrator = orchestrator
        self.ledger = ConsentLedger()
        self.touched = time.time()
        self.lock = threading.Lock()
        #: Set by the console's Stop; the running turn ends at its next step.
        self.stop = threading.Event()


class SessionStore:
    """Per-job orchestrator sessions.

    Not persisted: conversational context is cheap to rebuild (the
    orchestrator reads the job on every tool call) and a stale session
    surviving a restart would answer from a conversation the user no
    longer remembers having.
    """

    def __init__(self) -> None:
        self._sessions: Dict[str, _Session] = {}
        self._lock = threading.Lock()

    def get(self, job: Job, factory) -> _Session:
        key = job.job_id
        with self._lock:
            self._prune()
            session = self._sessions.get(key)
            if session is None:
                session = _Session(factory())
                self._sessions[key] = session
            session.touched = time.time()
            return session

    def peek(self, job_id: str) -> Optional["_Session"]:
        with self._lock:
            return self._sessions.get(job_id)

    def drop(self, job_id: str) -> None:
        with self._lock:
            self._sessions.pop(job_id, None)

    def _prune(self) -> None:
        now = time.time()
        for key in [k for k, s in self._sessions.items()
                    if now - s.touched > SESSION_TTL_SECONDS]:
            self._sessions.pop(key, None)


def _language(code: Optional[str]) -> Optional[str]:
    try:
        return reply_language.normalize(code)
    except ValueError as err:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(err))


def _suggestions(context: Dict, language: Optional[str] = None) -> List[str]:
    gate = context.get("gate_explainer")
    zh = language == "zh"
    if gate:
        out = ([f"{gate['id']} 是什么意思？",
                f"批准 {gate['id']} 之后会怎样？"] if zh else
               [f"What does {gate['id']} mean?",
                f"What happens if I approve {gate['id']}?"])
        if context.get("glossary_health"):
            out.append("术语表检查发现了什么？" if zh
                       else "What did the glossary check find?")
        return out
    if zh:
        return ["这个项目现在在做什么？", "接下来会怎样？", "它生成了哪些文件？"]
    return ["What is this job doing right now?",
            "What happens next?",
            "What files has it produced?"]


def _run_confirmed(ledger: ConsentLedger, job_id: str, token: str,
                   tools, ran: Dict[str, str], actions: List["ActionOut"],
                   turn: "_Activity", trace=None) -> str:
    """Run the action a Confirm press approved, before the model is asked
    anything, and return a note telling the model what happened.

    The model only reports the result. If the token cannot be redeemed
    (used, expired, or issued before a restart) nothing runs and the
    model is told to ask again, so a fresh Confirm button appears.
    """
    try:
        record = ledger.redeem(token, job_id)
    except KeyError as err:
        return (f"[system] The operator pressed Confirm, but nothing ran: "
                f"{err.args[0]}. Call the action again so a new Confirm "
                f"button is shown, and tell them to press it.")
    handler = tools().get(record.tool)
    if handler is None:
        return (f"[system] The operator confirmed `{record.tool}`, but "
                f"that tool is not available; tell them it did not run.")
    turn.start(record.tool)
    try:
        observation = str(handler(record.args))
    except Exception as err:                        # noqa: BLE001
        observation = f"error: {err}"
    ran[record.tool] = observation
    if trace is not None:
        # In the trace like any other call, so the job's later sessions
        # recall that it ran, not only that it asked for confirmation.
        trace("tool", tool=record.tool, args=record.args,
              result=observation, error=None, confirmed=True)
    actions.append(ActionOut(tool=record.tool, summary=observation[:280]))
    return (f"[system] The operator pressed Confirm for: "
            f"{record.description} The system has already run "
            f"`{record.tool}`; do not call it again. Its result: "
            f"{observation[:2000]}\nTell them in a sentence or two what "
            f"happened or started.")


def register(app, get_job, require_user) -> None:
    sessions = SessionStore()
    app.state.chat_sessions = sessions
    activity: Dict[str, _Activity] = {}
    app.state.chat_activity = activity

    # Stage playbooks, loaded once. Non-strict like the CLI: a malformed
    # doc must not take the chat down (the test suite loads strictly).
    # Before #55 the web chat was built without them at all.
    skills = SkillLibrary.load(
        default_skills_dir(),
        known_tools=set(ChatOrchestrator.tool_names()), strict=False)
    if not skills.skills:
        log.warning("no stage playbooks loaded from %s — the chat agent "
                    "runs without them", default_skills_dir())
    app.state.chat_skills = skills

    def _build(job: Job) -> ChatOrchestrator:
        provider_name = (os.environ.get("ORBIT8_CHAT_PROVIDER")
                         or os.environ.get("ORBIT8_PROVIDER", "deepseek"))
        model = os.environ.get("ORBIT8_CHAT_MODEL") or None
        provider = build_provider(provider_name, model=model)
        traces = job.store.job_dir / "chat-traces"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        agent = ChatOrchestrator(
            job, provider, operator="console",
            provider_factory=lambda locale: build_provider(
                os.environ.get("ORBIT8_PROVIDER", "deepseek"),
                model=os.environ.get("ORBIT8_MODEL") or None),
            skills=skills,
            # Episodic memory reads this job's earlier sessions' tool
            # calls; the trace is what the NEXT session will recall, so
            # web sessions now write one too (the CLI always did).
            episodic=EpisodicMemory(traces, job_id=job.job_id),
            trace_path=traces / f"web-{stamp}.jsonl")
        # A new session (first message, expiry, or a restart) continues
        # the saved conversation instead of starting from nothing.
        agent.history = chat_history.replay(job.store.job_dir)
        return agent
    app.state.chat_build = _build          # how a session's agent is made

    @app.get("/jobs/{job_id}/chat/history", response_model=HistoryOut,
             dependencies=[Depends(require_user)])
    def history(limit: int = 200,
                job: Job = Depends(get_job)) -> HistoryOut:
        """The job's shared conversation, oldest first."""
        limit = max(1, min(limit, 1000))
        return HistoryOut(messages=[
            HistoryMessage(**e) for e in
            chat_history.read(job.store.job_dir, limit=limit)])

    @app.post("/jobs/{job_id}/chat/stop", response_model=StopOut,
              dependencies=[Depends(require_user)])
    def stop(job: Job = Depends(get_job)) -> StopOut:
        """Stop the assistant's current turn. It ends after the step in
        progress: a model call or tool already running finishes first, and
        an action already started in the background keeps running."""
        session = sessions.peek(job.job_id)
        running = bool(session and session.lock.locked())
        if running:
            session.stop.set()
        return StopOut(stopping=running)

    @app.get("/jobs/{job_id}/chat/activity",
             response_model=Optional[ActivityOut],
             dependencies=[Depends(require_user)])
    def current_activity(job: Job = Depends(get_job)) -> Optional[ActivityOut]:
        """What the assistant is doing for a pending reply, or null when
        it is idle. Polled by the page while it waits."""
        current = activity.get(job.job_id)
        return current.out() if current else None

    @app.get("/jobs/{job_id}/chat/opening", response_model=OpeningOut,
             dependencies=[Depends(require_user)])
    def opening(language: Optional[str] = None,
                job: Job = Depends(get_job)) -> OpeningOut:
        """Server-rendered, no model call: the panel speaks the moment it
        mounts. A spinner before the first word defeats the point for a
        reader who does not know what they are looking at. In the reply
        language chosen, so the opening and the replies agree."""
        lang = _language(language)
        context = explain.collect(job)
        return OpeningOut(message=explain.opening_message(context, lang),
                          pending_gate=context.get("pending_gate"),
                          suggestions=_suggestions(context, lang))

    @app.post("/jobs/{job_id}/chat", response_model=ChatOut,
              dependencies=[Depends(require_user)])
    def chat(body: ChatIn, job: Job = Depends(get_job),
             operator: Optional[str] = Depends(require_user)) -> ChatOut:
        message = body.message.strip()
        if not message:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty message")
        if len(message) > MAX_CHARS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"message over {MAX_CHARS} characters")
        _language(body.language)            # 422 before any work

        try:
            session = sessions.get(job, lambda: _build(job))
        except Exception as err:                        # noqa: BLE001
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"chat is not configured on this deployment: {err}")

        if session.lock.locked():
            # One turn at a time per job: two concurrent turns would
            # interleave tool calls against one artifact tree.
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "the assistant is still working on the "
                                "previous message")

        with session.lock:
            job_dir = job.store.job_dir
            chat_history.append(job_dir, role="user", content=message,
                                operator=operator,
                                confirm=True if body.confirm_token else None)
            turn = _Activity(operator, message)
            activity[job.job_id] = turn
            try:
                out = _turn(session, job, body, message, operator, turn)
            except HTTPException as err:
                chat_history.append(job_dir, role="error",
                                    content=str(err.detail))
                raise
            finally:
                activity.pop(job.job_id, None)
            chat_history.append(
                job_dir, role="assistant", content=out.reply,
                model=out.model,
                actions=[a.model_dump() for a in out.actions] or None,
                pending=out.pending.model_dump() if out.pending else None)
            return out

    def _turn(session: _Session, job: Job, body: ChatIn, message: str,
              operator: Optional[str], turn: _Activity) -> ChatOut:
        agent = session.orchestrator
        # Attribute gate signatures to the authenticated user, not to
        # a generic console identity: an approval carries a name.
        agent.operator = operator or "console"
        # Per turn: the session is shared by everyone on the job, and each
        # person reads replies in the language they chose.
        agent.reply_language = reply_language.normalize(body.language)

        before = job.derive()
        actions: List[ActionOut] = []
        pending: Optional[PendingOut] = None

        original_tools = agent._tools
        from .consent import wrap_tools

        from .. import actions as job_actions

        # A press of Confirm runs the confirmed action here, not when the
        # model chooses to call it again: on 2026-11-17 the model read its
        # own "confirm it in the console" from the turn before, replied
        # that it could not be confirmed from the chat, and nothing ran.
        ran: Dict[str, str] = {}

        def tools_with_consent():
            return wrap_tools(
                original_tools(), job_id=job.job_id, ledger=session.ledger,
                describers={name: (lambda args, _n=name:
                                   job_actions.describe(
                                       _n, job, args,
                                       getattr(app.state, "pe_store", None)))
                            for name in job_actions.ACTIONS},
                ran=ran)

        def on_action(tool: str, observation: str) -> None:
            nonlocal pending
            if observation.startswith("CONFIRMATION_REQUIRED"):
                token = observation.split("[token=")[-1].rstrip("]")
                record = session.ledger.peek(token)
                if record:
                    pending = PendingOut(token=token, tool=record.tool,
                                         description=record.description)
                return
            if observation.startswith("already done this turn"):
                return                      # shown once, by _run_confirmed
            actions.append(ActionOut(tool=tool,
                                     summary=observation[:280]))

        from . import action_http
        runner = getattr(app.state, "runner", None)
        if runner is not None:
            agent.action_context = (lambda: action_http.context(
                app, runner, job, operator))
        agent.on_start = lambda tool, args: turn.start(tool)
        session.stop.clear()
        agent.stop_requested = session.stop.is_set
        note = (_run_confirmed(session.ledger, job.job_id, body.confirm_token,
                               original_tools, ran, actions, turn,
                               getattr(agent, "_trace", None))
                if body.confirm_token else None)
        agent._tools = tools_with_consent            # type: ignore[method-assign]
        agent.on_action = on_action
        start_tokens = getattr(agent.provider, "tokens_spent", 0.0) or 0.0
        cap = int(os.environ.get("ORBIT8_CHAT_TURN_TOKEN_CAP",
                                 DEFAULT_TURN_TOKEN_CAP))
        try:
            reply = agent.turn(f"{message}\n\n{note}" if note else message)
        except Exception as err:                    # noqa: BLE001
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"the assistant could not answer: {err}")
        finally:
            agent._tools = original_tools            # type: ignore[method-assign]

        spent = (getattr(agent.provider, "tokens_spent", 0.0) or 0.0)
        turn_tokens = spent - start_tokens
        if turn_tokens > cap:
            # Reported, not silently absorbed: a turn that blew the
            # ceiling is the signal that something looped.
            reply += (f"\n\n_(This turn used {turn_tokens:,.0f} tokens, "
                      f"over the {cap:,} ceiling. Later turns are "
                      f"unaffected, but check what it was doing.)_")

        # The live session's history gets the same marks a replay gives,
        # so "[ran: reclassify]" is there in the next turn too.
        if len(agent.history) >= 2 and agent.history[-1][0] == "orbit8":
            agent.history[-1] = ("orbit8", chat_history.assistant_text({
                "content": agent.history[-1][1],
                "actions": [a.model_dump() for a in actions],
                "pending": pending.model_dump() if pending else None}))
            if body.confirm_token and agent.history[-2][0] == "operator":
                agent.history[-2] = ("operator", "[pressed Confirm] "
                                     + agent.history[-2][1])

        after = job.derive()
        changed = (before.phase, before.action, before.gate) != (
            after.phase, after.action, after.gate)

        return ChatOut(reply=reply,
                       model=f"{agent.provider.name}/{agent.provider.model}",
                       actions=actions, pending=pending,
                       tokens_spent=round(turn_tokens, 1),
                       job_changed=changed)
