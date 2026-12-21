"""Source issues: problems in the client's source text, not in the
translation, sent to the client as queries and answered there.

The shape follows the query lists clients actually return (#171; the
绯月杀 list for job-20261208-14abd70d): one **query** — "the faction's old
name is still used", "the infection-score thresholds disagree" — covers
many **instances** (the strings where it shows), with a priority, the
question the client must answer and the handling we propose.

    jobs/<id>/source_issues.json
      {"version": 2, "next_ref": 3,
       "queries": [{id, ref, category, priority, title, question, handling,
                    status, origin, group, evidence, term, locale, by, at,
                    answer, answered_by, answered_at, updated_by,
                    updated_at,
                    instances: [{id, uid, keys, source, asset, where,
                                 excerpt, suggested_fix, choice, reply}]}]}

A version-1 file (a list of one-string issues) loads as one-instance
queries with their ids kept.

Status: suggested (found by detection, waiting for a person) → open (on
the client's sheet) → answered → resolved; dismissed (a suggestion that
was wrong) and withdrawn (raised by mistake). Nothing is deleted. Only
open/answered/resolved queries reach the client, and only they carry a
client-facing `ref` (CQ-01, CQ-02, …), given when they first go out.

A query can be anchored to a glossary term (`term`): raised from glossary
post-editing, its instances are the strings that use the term.
"""
from __future__ import annotations

import io
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

FILENAME = "source_issues.json"
CATEGORIES = {
    "rule_conflict": "game rule stated differently",
    "terminology": "named differently or by an old name",
    "scope": "test, dev or placeholder text",
    "concatenation": "sentence assembled in code",
    "layout": "spacing or hard-coded value",
    "typo": "typo or spelling",
    "punctuation": "punctuation",
    "grammar": "grammar",
    "ambiguous": "meaning unclear without context",
    "markup": "broken placeholder, tag or line break",
    "other": "other",
}
#: version-1 names that now have another
LEGACY_CATEGORIES = {"inconsistent": "terminology"}
CATEGORY_ZH = {
    "rule_conflict": "游戏规则冲突", "terminology": "术语不一致",
    "scope": "上线范围", "concatenation": "动态拼接",
    "layout": "排版空格及数值", "typo": "错字及拼写", "punctuation": "标点",
    "grammar": "语法", "ambiguous": "语义不明", "markup": "标记及换行",
    "other": "其他",
}
PRIORITIES = ("P0", "P1", "P2")
#: what a category is worth when nobody said: a contradiction blocks
#: translation, a stray comma does not
DEFAULT_PRIORITY = {
    "rule_conflict": "P0", "terminology": "P1", "scope": "P1",
    "concatenation": "P1", "layout": "P1", "ambiguous": "P1",
    "typo": "P2", "punctuation": "P2", "grammar": "P2", "markup": "P2",
    "other": "P2",
}
STATUSES = ("suggested", "open", "answered", "resolved", "withdrawn",
            "dismissed")
#: the client sees these
CLIENT_STATUSES = ("open", "answered", "resolved")
#: per-string choices on the release-scope sheet
SCOPE_CHOICES = ("ship", "translate", "replace", "remove")
#: per-string answers on the source-revision sheet
REVISION_CHOICES = ("agree", "disagree")
MAX_TEXT = 2000
#: a term-anchored query lists at most this many strings
MAX_TERM_INSTANCES = 200

_LOCK = threading.Lock()


class IssueError(ValueError):
    """An issue that cannot be raised or changed; the message says why."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(job) -> Path:
    return job.store.job_dir / FILENAME


# ----------------------------------------------------------- the file

def _from_v1(issue: Dict[str, Any]) -> Dict[str, Any]:
    category = LEGACY_CATEGORIES.get(issue.get("category"),
                                     issue.get("category") or "other")
    return {
        "id": issue["id"], "ref": None, "category": category,
        "priority": DEFAULT_PRIORITY.get(category, "P2"),
        "title": CATEGORIES.get(category, category),
        "question": issue.get("note") or "", "handling": "",
        "status": issue.get("status") or "open", "origin": "human",
        "group": None, "evidence": "", "term": None,
        "locale": issue.get("locale"), "by": issue.get("by"),
        "at": issue.get("at"), "answer": issue.get("answer") or "",
        "answered_by": issue.get("answered_by"),
        "answered_at": issue.get("answered_at"),
        "updated_by": issue.get("updated_by"),
        "updated_at": issue.get("updated_at"),
        "instances": [{
            "id": f"{issue['id']}-1", "uid": issue.get("uid"),
            "keys": issue.get("keys") or [], "source": issue.get("source", ""),
            "asset": "", "where": "", "excerpt": "",
            "suggested_fix": issue.get("suggested_fix") or "",
            "choice": None, "reply": ""}],
    }


def _read(job) -> Dict[str, Any]:
    path = _path(job)
    if not path.exists():
        return {"version": 2, "next_ref": 1, "queries": []}
    data = json.loads(path.read_text("utf-8"))
    if isinstance(data, list):              # version 1
        queries = [_from_v1(i) for i in data]
        data = {"version": 2, "next_ref": 1, "queries": queries}
        for query in queries:
            if query["status"] in CLIENT_STATUSES:
                _give_ref(data, query)
    return data


def _write(job, data: Dict[str, Any]) -> None:
    path = _path(job)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def _give_ref(data: Dict[str, Any], query: Dict[str, Any]) -> None:
    if not query.get("ref"):
        query["ref"] = f"CQ-{data['next_ref']:02d}"
        data["next_ref"] += 1


def load(job) -> List[Dict[str, Any]]:
    """Every query, oldest first."""
    return _read(job)["queries"]


# ---------------------------------------------------------- the strings

def asset_of(location: Optional[str], key: str = "") -> str:
    """The game asset a string lives in: `DT_Wiki_Mode` from a UE path
    (`/Game/…/DT_Wiki_Mode.DT_Wiki_Mode.0.Text`), else a string table's
    namespace from its key (`ST_UI_Common,Common_Werewolf`)."""
    if location:
        last = location.replace("\\", "/").rsplit("/", 1)[-1]
        name = last.split(".", 1)[0].split(":", 1)[0]
        if name:
            return name
    if "," in key:
        namespace = key.split(",", 1)[0].strip()
        if namespace:
            return namespace
    return ""


def _strings(job) -> Dict[str, Any]:
    """uid → UniqueString with its first key's location."""
    try:
        uniques = job._uniques_with_context()
    except Exception:       # no strings.json (old jobs, tests): no paths
        uniques = job._uniques()
    return {u.uid: u for u in uniques}


def _text(value: Optional[str], what: str) -> str:
    value = (value or "").strip()
    if len(value) > MAX_TEXT:
        raise IssueError(f"{what} is over {MAX_TEXT} characters")
    return value


def _instance(string, *, suggested_fix: str = "", excerpt: str = "",
              where: str = "") -> Dict[str, Any]:
    keys = [k for k in string.keys if k]
    return {"id": f"in-{uuid.uuid4().hex[:8]}", "uid": string.uid,
            "keys": keys, "source": string.text,
            "asset": asset_of(string.context, keys[0] if keys else ""),
            "where": _text(where, "where"),
            "excerpt": _text(excerpt, "the excerpt"),
            "suggested_fix": _text(suggested_fix, "the suggested fix"),
            "choice": None, "reply": ""}


def strings_using(job, term: str) -> List[Any]:
    from .gate_checks import term_in_text
    return [u for u in _strings(job).values() if term_in_text(term, u.text)]


# ------------------------------------------------------------- raising

def _check_category(category: str) -> str:
    category = LEGACY_CATEGORIES.get(category, category)
    if category not in CATEGORIES:
        raise IssueError(f"category is one of {', '.join(CATEGORIES)}")
    return category


def _check_priority(priority: Optional[str], category: str) -> str:
    if not priority:
        return DEFAULT_PRIORITY[category]
    priority = priority.strip().upper()[:2]
    if priority not in PRIORITIES:
        raise IssueError(f"priority is one of {', '.join(PRIORITIES)}")
    return priority


def raise_query(job, *, category: str, question: str, by: Optional[str],
                uids: Iterable[str] = (), term: Optional[str] = None,
                terms: Iterable[str] = (),
                title: str = "", handling: str = "",
                priority: Optional[str] = None, suggested_fix: str = "",
                locale: Optional[str] = None) -> Dict[str, Any]:
    """A person's query on strings (`uids`), or on every string using a
    glossary `term` (or any of several `terms`, chosen together in glossary
    post-editing, #176). It goes on the client's sheet at once (open)."""
    category = _check_category(category)
    priority = _check_priority(priority, category)
    question = _text(question, "the question")
    if not question:
        raise IssueError("say what is wrong with the source, or what to ask "
                         "the client")
    named = list(dict.fromkeys(t.strip() for t in (term, *terms)
                               if t and t.strip()))
    term = " / ".join(named) or None
    strings = _strings(job)
    wanted = list(dict.fromkeys(u for u in uids if u))
    missing = [u for u in wanted if u not in strings]
    if missing:
        raise IssueError(f"no source string {missing[0]!r} in this job")
    chosen = [strings[u] for u in wanted]
    if named and not chosen:
        seen = set()
        for t in named:
            for found in strings_using(job, t):
                if found.uid not in seen:
                    seen.add(found.uid)
                    chosen.append(found)
        chosen = chosen[:MAX_TERM_INSTANCES]
    if not chosen and not term:
        raise IssueError("which strings? give at least one, or a glossary "
                         "term")
    query = {
        "id": f"sq-{uuid.uuid4().hex[:8]}", "ref": None,
        "category": category, "priority": priority,
        "title": _text(title, "the title") or CATEGORIES[category],
        "question": question, "handling": _text(handling, "the handling"),
        "status": "open", "origin": "human", "group": None, "evidence": "",
        "term": term, "terms": named if len(named) > 1 else None,
        "locale": locale, "by": by, "at": _now(),
        "answer": "", "answered_by": None, "answered_at": None,
        "updated_by": None, "updated_at": None,
        "instances": [_instance(s, suggested_fix=suggested_fix)
                      for s in chosen],
    }
    with _LOCK:
        data = _read(job)
        _give_ref(data, query)
        data["queries"].append(query)
        _write(job, data)
    return query


def raise_issue(job, uid: str, *, category: str, note: str,
                by: Optional[str], suggested_fix: str = "",
                locale: Optional[str] = None) -> Dict[str, Any]:
    """One string — or, for `term:<term>` (a glossary post-editing row),
    every string using that term — the way post-editing and the chat
    raise it."""
    if uid.startswith("term:"):
        return raise_query(job, category=category, question=note, by=by,
                           term=uid[len("term:"):], locale=locale,
                           suggested_fix=suggested_fix)
    return raise_query(job, category=category, question=note, by=by,
                       uids=[uid], suggested_fix=suggested_fix,
                       locale=locale)


def suggest(job, found: List[Dict[str, Any]], *, by: str = "detector"
            ) -> List[Dict[str, Any]]:
    """Add detection's findings as suggested queries. Each finding is
    `{group, category, title, question, handling?, priority?, origin,
    evidence?, term?, instances: [{uid, excerpt?, suggested_fix?}]}`.

    A finding joins the suggested query with the same `origin` and
    `group` (every half-width comma is one query); a string already in a
    query of that origin — whatever its status, dismissed included — is
    not raised again, so a re-run after a new drop adds only what is new.
    Returns the queries that were created or grew."""
    strings = _strings(job)
    with _LOCK:
        data = _read(job)
        seen = {(q.get("origin"), q.get("group"), i.get("uid"))
                for q in data["queries"] for i in q["instances"]}
        groups = {(q.get("origin"), q.get("group")): q
                  for q in data["queries"]
                  if q["status"] == "suggested" and q.get("group")}
        touched: Dict[str, Dict[str, Any]] = {}
        for item in found:
            origin, group = item["origin"], item.get("group")
            fresh = []
            for inst in item["instances"]:
                uid = inst["uid"]
                if uid not in strings or (origin, group, uid) in seen:
                    continue
                seen.add((origin, group, uid))
                fresh.append(_instance(
                    strings[uid], suggested_fix=inst.get("suggested_fix", ""),
                    excerpt=inst.get("excerpt", "")))
            if not fresh:
                continue
            query = groups.get((origin, group)) if group else None
            if query is None:
                category = _check_category(item["category"])
                query = {
                    "id": f"sq-{uuid.uuid4().hex[:8]}", "ref": None,
                    "category": category,
                    "priority": _check_priority(item.get("priority"),
                                                category),
                    "title": _text(item.get("title"), "the title")
                    or CATEGORIES[category],
                    "question": _text(item.get("question"), "the question"),
                    "handling": _text(item.get("handling"), "the handling"),
                    "status": "suggested", "origin": origin, "group": group,
                    "evidence": _text(item.get("evidence"), "the evidence"),
                    "term": item.get("term"), "locale": None, "by": by,
                    "at": _now(), "answer": "", "answered_by": None,
                    "answered_at": None, "updated_by": None,
                    "updated_at": None, "instances": []}
                data["queries"].append(query)
                if group:
                    groups[(origin, group)] = query
            query["instances"].extend(fresh)
            touched[query["id"]] = query
        if touched:
            _write(job, data)
    return list(touched.values())


# ------------------------------------------------------------- changing

def _find(data: Dict[str, Any], qid: str) -> Dict[str, Any]:
    for query in data["queries"]:
        if qid in (query["id"], query.get("ref")):
            return query
    raise IssueError(f"no source issue {qid!r}")


def update(job, qid: str, *, by: Optional[str],
           status: Optional[str] = None, answer: Optional[str] = None,
           note: Optional[str] = None, question: Optional[str] = None,
           category: Optional[str] = None, priority: Optional[str] = None,
           title: Optional[str] = None, handling: Optional[str] = None,
           add_uids: Iterable[str] = (),
           remove_instances: Iterable[str] = (),
           ) -> Dict[str, Any]:
    """Change a query (by its id or CQ number). `note` is the version-1
    name of `question`. Confirming a suggestion is `status="open"`: it
    goes on the client's sheet and gets its CQ number."""
    question = question if question is not None else note
    with _LOCK:
        data = _read(job)
        query = _find(data, qid)
        if category is not None:
            query["category"] = _check_category(category)
        if priority is not None:
            query["priority"] = _check_priority(priority, query["category"])
        if title is not None:
            query["title"] = (_text(title, "the title")
                              or CATEGORIES[query["category"]])
        if question is not None:
            if not question.strip():
                raise IssueError("the question cannot be empty")
            query["question"] = _text(question, "the question")
        if handling is not None:
            query["handling"] = _text(handling, "the handling")
        add = [u for u in dict.fromkeys(add_uids) if u]
        if add:
            strings = _strings(job)
            have = {i["uid"] for i in query["instances"]}
            for uid in add:
                if uid not in strings:
                    raise IssueError(f"no source string {uid!r} in this job")
                if uid not in have:
                    query["instances"].append(_instance(strings[uid]))
        drop = set(remove_instances)
        if drop:
            query["instances"] = [i for i in query["instances"]
                                  if i["id"] not in drop
                                  and i["uid"] not in drop]
        if answer is not None:
            query["answer"] = _text(answer, "the answer")
            query["answered_by"], query["answered_at"] = by, _now()
            if status is None and query["status"] == "open" and query["answer"]:
                status = "answered"
        if status is not None:
            if status not in STATUSES:
                raise IssueError(f"status is one of {', '.join(STATUSES)}")
            if status == "suggested" and query["status"] != "suggested":
                raise IssueError("a query that went to the client cannot "
                                 "become a suggestion again")
            if status in CLIENT_STATUSES and not query["question"]:
                raise IssueError("write the question for the client before "
                                 "it goes out")
            query["status"] = status
            if status in CLIENT_STATUSES:
                _give_ref(data, query)
        if not query["instances"] and not query.get("term"):
            raise IssueError("a query needs at least one string")
        query["updated_by"], query["updated_at"] = by, _now()
        _write(job, data)
    return query


def merge(job, qid: str, into: str, *, by: Optional[str]) -> Dict[str, Any]:
    """Move a query's strings into another query; the first is
    dismissed (a suggestion) or withdrawn (a sent query)."""
    with _LOCK:
        data = _read(job)
        source, target = _find(data, qid), _find(data, into)
        if source is target:
            raise IssueError("a query cannot be merged into itself")
        if target["status"] in ("withdrawn", "dismissed"):
            raise IssueError("merge into a query that is still live")
        have = {i["uid"] for i in target["instances"]}
        target["instances"].extend(i for i in source["instances"]
                                   if i["uid"] not in have)
        source["status"] = ("dismissed" if source["status"] == "suggested"
                            else "withdrawn")
        source["merged_into"] = target["id"]
        for query in (source, target):
            query["updated_by"], query["updated_at"] = by, _now()
        _write(job, data)
    return target


# -------------------------------------------------------------- reading

def overview(job) -> Dict[str, Any]:
    queries = load(job)
    counts = {s: sum(1 for q in queries if q["status"] == s)
              for s in STATUSES}
    from .source_checks import last_run
    return {"queries": queries, "issues": _flat(queries), "counts": counts,
            "last_check": last_run(job),
            "categories": CATEGORIES, "priorities": list(PRIORITIES),
            "statuses": list(STATUSES),
            "scope_choices": list(SCOPE_CHOICES),
            "revision_choices": list(REVISION_CHOICES)}


def _flat_one(query: Dict[str, Any], inst: Optional[Dict[str, Any]],
              uid: str) -> Dict[str, Any]:
    """One query as one string sees it — the version-1 row shape, plus
    the query's number, priority and title."""
    inst = inst or {}
    return {"id": query["id"], "ref": query.get("ref"), "uid": uid,
            "keys": inst.get("keys") or [],
            "source": inst.get("source") or query.get("term") or "",
            "category": query["category"], "priority": query["priority"],
            "title": query["title"], "note": query["question"],
            "suggested_fix": inst.get("suggested_fix") or "",
            "locale": query.get("locale"), "by": query.get("by"),
            "at": query.get("at"), "status": query["status"],
            "answer": query.get("answer") or "",
            "answered_by": query.get("answered_by"),
            "answered_at": query.get("answered_at"),
            "updated_by": query.get("updated_by"),
            "updated_at": query.get("updated_at")}


def _flat(queries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per string, for screens that have not moved to queries."""
    return [_flat_one(q, i, i["uid"]) for q in queries
            for i in q["instances"]]


def for_uids(job, uids) -> Dict[str, List[Dict[str, Any]]]:
    """Queries by string, for the post-editor (withdrawn and dismissed
    left out). A glossary post-editing row (`term:<term>`) gets the
    queries anchored to its term."""
    wanted = set(uids)
    out: Dict[str, List[Dict[str, Any]]] = {}
    for query in load(job):
        if query["status"] in ("withdrawn", "dismissed"):
            continue
        by_uid = {i["uid"]: i for i in query["instances"]}
        hits = set(by_uid) & wanted
        for t in query.get("terms") or ([query["term"]]
                                         if query.get("term") else []):
            if f"term:{t}" in wanted:
                hits.add(f"term:{t}")
        for uid in sorted(hits):
            out.setdefault(uid, []).append(
                _flat_one(query, by_uid.get(uid), uid))
    return out


# ------------------------------------------------- answers into the work

def client_notes(job) -> Dict[str, List[str]]:
    """What the client said about each string's source (#173), for the
    translator and the post-editor's AI: the answer to a query on it, an
    agreed or refused correction, whether it ships. Only queries that went
    to the client count; one still open says nothing yet."""
    out: Dict[str, List[str]] = {}
    for query in load(job):
        if query["status"] not in CLIENT_STATUSES:
            continue
        answer = (query.get("answer") or "").strip()
        for inst in query["instances"]:
            notes = []
            if answer:
                notes.append(f"Client answer on “{query['title']}” — "
                             f"asked: {query['question']} — answer: {answer}")
            choice, fix = inst.get("choice"), inst.get("suggested_fix")
            if choice == "agree" and fix:
                notes.append(f"The client agreed to correct the source to "
                             f"“{fix}” — translate that.")
            elif choice == "disagree":
                notes.append("The client keeps the source as written "
                             "(a suggested correction was refused).")
            elif choice == "remove":
                notes.append("The client says this text is not shipped.")
            elif choice == "replace":
                notes.append("The client will replace this text with final "
                             "wording; translate it as it stands.")
            if inst.get("reply"):
                notes.append(f"Client note: {inst['reply']}")
            if notes:
                out.setdefault(inst["uid"], []).extend(notes)
    return out


# ------------------------------------------------------ the client sheet

_HEAD = {
    "en": {
        "queries": "Queries", "instances": "Instances",
        "scope": "Release scope", "revisions": "Source revisions",
        "title": "Source queries", "intro": (
            "Please answer in the yellow columns. P0: confirm first; "
            "P1: important; P2: revisions. Strings is the number of "
            "strings listed for the query on the other sheets."),
        "q": ["Category", "ID", "Priority", "Issue", "Examples / conflict",
              "Please confirm", "Proposed handling", "Strings",
              "Client reply", "Status"],
        "i": ["Query", "Issue", "Text", "Where", "Asset", "Key", "Ref"],
        "s": ["Type", "ID", "Full text", "Asset", "Please confirm",
              "Client choice", "Client note", "Key", "Ref"],
        "r": ["Type", "Original", "Suggested change", "Asset", "Note",
              "Client confirmation", "Client note", "Key", "Ref"],
    },
    "zh": {
        "queries": "客户确认", "instances": "问题实例",
        "scope": "上线范围", "revisions": "源文修订",
        "title": "本地化问题确认清单", "intro": (
            "请在黄色栏回复。P0：优先确认；P1：重要；P2：一般修订。"
            "问题记录数为对应实例数量；具体文本及 Key 见本文件其他页。"),
        "q": ["类别", "编号", "优先级", "问题", "现有文本及冲突示例",
              "请客户确认", "处理建议", "问题记录数", "客户回复", "状态"],
        "i": ["确认编号", "问题类型", "游戏文本／相关片段", "出现位置或场景",
              "Asset（游戏资产）", "Key（文本标识）", "Ref"],
        "s": ["类型", "编号", "完整文本", "游戏资产", "请客户确认",
              "客户选择", "客户补充", "Key（文本标识）", "Ref"],
        "r": ["类型", "原文片段", "建议修改", "涉及游戏资产", "备注",
              "客户确认", "客户补充", "Key（文本标识）", "Ref"],
    },
}
_STATUS_ZH = {"open": "待回复", "answered": "已回复", "resolved": "已处理"}
_PRIORITY_ZH = {"P0": "P0 · 优先", "P1": "P1 · 重要", "P2": "P2 · 修订"}
_CHOICE_ZH = {"ship": "原样上线", "translate": "翻译",
              "replace": "替换为正式文案", "remove": "不上线",
              "agree": "同意", "disagree": "不同意"}
#: one string each, original → change: these go on the revisions sheet
REVISION_CATEGORIES = ("typo", "punctuation", "grammar", "markup")


def sheet_language(job) -> str:
    """Chinese headings for a Chinese-source client, else English."""
    try:
        source = (job._intake().source_lang or "").lower()
    except Exception:
        source = ""
    return "zh" if source.startswith("zh") else "en"


def _label(category: str, lang: str) -> str:
    if lang == "zh":
        return CATEGORY_ZH.get(category, category)
    return CATEGORIES.get(category, category)


def _examples(query: Dict[str, Any], limit: int = 3) -> str:
    if query.get("evidence"):
        return query["evidence"]
    shown = [i.get("excerpt") or i["source"]
             for i in query["instances"][:limit]]
    more = len(query["instances"]) - len(shown)
    text = "；".join(s.replace("\n", " ")[:120] for s in shown)
    return text + (f" (+{more})" if more > 0 else "")


def _key(inst: Dict[str, Any]) -> str:
    return "\n".join(k.lstrip(",") for k in inst.get("keys") or [])


def _choice_out(choice: Optional[str], lang: str) -> str:
    if not choice:
        return ""
    return _CHOICE_ZH.get(choice, choice) if lang == "zh" else choice


def query_sheet(job, lang: Optional[str] = None) -> bytes:
    """The client's workbook: the queries (one row each), their strings,
    the release-scope choices and the source revisions, with yellow
    columns to answer in. Only open, answered and resolved queries go
    out; a hidden-in-plain-sight Ref column ties each row back."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    lang = lang if lang in _HEAD else sheet_language(job)
    head = _HEAD[lang]
    yellow = PatternFill("solid", fgColor="FFF2CC")
    queries = sorted((q for q in load(job)
                      if q["status"] in CLIENT_STATUSES),
                     key=lambda q: (q["priority"], q.get("ref") or ""))
    wb = Workbook()

    def table(ws, header, rows, answer_cols, widths, intro=None) -> int:
        if intro:
            ws.append([intro[0]])
            ws.append([intro[1]])
            ws["A1"].font = Font(bold=True, size=13)
        ws.append(header)
        top = ws.max_row
        for cell in ws[top]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append(row)
        for row in ws.iter_rows(min_row=top + 1):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            for col in answer_cols:
                row[col].fill = yellow
        for i, width in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = width
        ws.freeze_panes = ws.cell(row=top + 1, column=1)
        return top

    def dropdown(ws, top: int, n: int, options: List[str]) -> None:
        dv = DataValidation(type="list", allow_blank=True,
                            formula1='"' + ",".join(options) + '"')
        ws.add_data_validation(dv)
        dv.add(f"F{top + 1}:F{top + n}")

    ws = wb.active
    ws.title = head["queries"]
    table(ws, head["q"], [
        [_label(q["category"], lang), q["ref"],
         _PRIORITY_ZH.get(q["priority"], q["priority"]) if lang == "zh"
         else q["priority"], q["title"], _examples(q), q["question"],
         q.get("handling") or "", len(q["instances"]),
         q.get("answer") or "",
         _STATUS_ZH.get(q["status"], q["status"]) if lang == "zh"
         else q["status"]] for q in queries],
        (8,), (14, 8, 10, 24, 50, 40, 30, 9, 40, 10),
        intro=(head["title"], head["intro"]))

    ws = wb.create_sheet(head["instances"])
    table(ws, head["i"], [
        [q["ref"], q["title"], i.get("excerpt") or i["source"],
         i.get("where") or "", i.get("asset") or "", _key(i), i["id"]]
        for q in queries
        if q["category"] != "scope" and q["category"] not in
        REVISION_CATEGORIES for i in q["instances"]],
        (), (9, 20, 60, 16, 26, 36, 12))

    scope = [(q, i) for q in queries if q["category"] == "scope"
             for i in q["instances"]]
    if scope:
        ws = wb.create_sheet(head["scope"])
        top = table(ws, head["s"], [
            [q["title"], f"T{n:02d}", i["source"], i.get("asset") or "",
             q["question"], _choice_out(i.get("choice"), lang),
             i.get("reply") or "", _key(i), i["id"]]
            for n, (q, i) in enumerate(scope, 1)],
            (5, 6), (18, 6, 50, 24, 36, 16, 30, 36, 12))
        dropdown(ws, top, len(scope),
                 [_choice_out(c, lang) for c in SCOPE_CHOICES])

    revisions = [(q, i) for q in queries
                 if q["category"] in REVISION_CATEGORIES
                 for i in q["instances"]]
    if revisions:
        ws = wb.create_sheet(head["revisions"])
        top = table(ws, head["r"], [
            [_label(q["category"], lang), i.get("excerpt") or i["source"],
             i.get("suggested_fix") or "", i.get("asset") or "",
             q["title"], _choice_out(i.get("choice"), lang),
             i.get("reply") or "", _key(i), i["id"]]
            for q, i in revisions],
            (5, 6), (12, 40, 40, 24, 20, 12, 30, 36, 12))
        dropdown(ws, top, len(revisions),
                 [_choice_out(c, lang) for c in REVISION_CHOICES])

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ------------------------------------------------- the client's answers

def _choice_in(value: Any, allowed: Iterable[str]) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    back = {v: k for k, v in _CHOICE_ZH.items()}
    choice = back.get(text, text.lower())
    return choice if choice in allowed else None


def _rows(ws, names: List[str]):
    """The rows under the first row (of the top ten) holding every one of
    `names`, as dicts by name; nothing if no row does."""
    header, index = None, {}
    for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 10, 10),
                            values_only=True):
        values = [str(v or "").strip() for v in row]
        if all(n in values for n in names):
            header = values
            index = {n: values.index(n) for n in names}
            break
    if header is None:
        return
    started = False
    for row in ws.iter_rows(values_only=True):
        if not started:
            started = [str(v or "").strip() for v in row] == header
            continue
        if any(v not in (None, "") for v in row):
            yield {n: (row[i] if i < len(row) else None)
                   for n, i in index.items()}


def import_answers(job, data: bytes, *, by: Optional[str]) -> Dict[str, int]:
    """Read the client's returned workbook: replies onto queries (by CQ
    number), choices and notes onto strings (by Ref), under either
    language's headings. A row that matches nothing is counted, not
    guessed at."""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True)
    except Exception as err:
        raise IssueError(f"not an xlsx workbook: {err}") from None
    counts = {"answers": 0, "choices": 0, "unmatched": 0}
    with _LOCK:
        state = _read(job)
        by_ref = {q["ref"]: q for q in state["queries"] if q.get("ref")}
        by_inst = {i["id"]: (q, i) for q in state["queries"]
                   for i in q["instances"]}
        for head in _HEAD.values():
            q_id, q_reply = head["q"][1], head["q"][8]
            for ws in wb.worksheets:
                for row in _rows(ws, [q_id, q_reply]):
                    query = by_ref.get(str(row[q_id] or "").strip())
                    reply = str(row[q_reply] or "").strip()
                    if query is None:
                        counts["unmatched"] += bool(reply)
                        continue
                    if reply and reply != query.get("answer"):
                        query["answer"] = reply[:MAX_TEXT]
                        query["answered_by"] = by
                        query["answered_at"] = _now()
                        if query["status"] == "open":
                            query["status"] = "answered"
                        counts["answers"] += 1
                for cols, allowed in (
                        (head["s"], SCOPE_CHOICES),
                        (head["r"], REVISION_CHOICES)):
                    ref, pick, note = cols[8], cols[5], cols[6]
                    for row in _rows(ws, [ref, pick, note]):
                        hit = by_inst.get(str(row[ref] or "").strip())
                        picked = _choice_in(row[pick], allowed)
                        reply = str(row[note] or "").strip()
                        if hit is None:
                            counts["unmatched"] += bool(picked or reply)
                            continue
                        inst = hit[1]
                        changed = False
                        if picked and picked != inst.get("choice"):
                            inst["choice"], changed = picked, True
                        if reply and reply != inst.get("reply"):
                            inst["reply"], changed = reply[:MAX_TEXT], True
                        counts["choices"] += changed
        if counts["answers"] or counts["choices"]:
            _write(job, state)
    return counts
