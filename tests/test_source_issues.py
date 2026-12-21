"""Source issues as client queries (#171): one query covers many
strings, with a priority, the question for the client and our proposed
handling; detection suggests, a person confirms; the client's workbook
goes out and its answers come back in."""
from __future__ import annotations

import io
import json

import pytest

from orbit8 import source_issues as si
from orbit8.actions import ActionContext, ActionError, run as run_action

from test_drop_apply import _job, advance


@pytest.fixture
def job(tmp_path):
    job = _job(tmp_path)
    advance(job, approve=("G0", "SA", "G1"))
    return job


def _uid(job, text="退出"):
    return next(u.uid for u in job._uniques() if u.text == text)


# ------------------------------------------------------------- raising

def test_raise_answer_resolve(job):
    issue = si.raise_issue(job, _uid(job), category="ambiguous",
                           note="Quit the game or the menu?", by="pe",
                           locale="en")
    inst = issue["instances"][0]
    assert (issue["status"], issue["ref"], inst["source"], inst["keys"]) == (
        "open", "CQ-01", "退出", ["MENU_QUIT"])
    assert issue["priority"] == "P1"            # ambiguous defaults to P1
    answered = si.update(job, "CQ-01", by="pm",
                         answer="The whole game, to desktop.")
    assert answered["status"] == "answered"
    assert answered["answered_by"] == "pm"
    done = si.update(job, issue["id"], by="pm", status="resolved")
    assert done["status"] == "resolved"
    counts = si.overview(job)["counts"]
    assert counts["resolved"] == 1 and sum(counts.values()) == 1


def test_one_query_on_many_strings(job):
    q = si.raise_query(job, category="terminology", by="pm",
                       uids=[_uid(job), _uid(job, "开始游戏")],
                       title="游戏 or not", priority="p0",
                       question="Should menu items say 游戏?",
                       handling="Follow the answer everywhere.")
    assert [i["source"] for i in q["instances"]] == ["退出", "开始游戏"]
    assert q["priority"] == "P0"
    grown = si.update(job, q["id"], by="pm",
                      add_uids=[_uid(job, "按住空格跳跃")],
                      remove_instances=[q["instances"][0]["id"]])
    assert [i["source"] for i in grown["instances"]] == ["开始游戏",
                                                        "按住空格跳跃"]


def test_what_cannot_be_raised(job):
    with pytest.raises(si.IssueError, match="category"):
        si.raise_issue(job, _uid(job), category="vibes", note="x", by="pe")
    with pytest.raises(si.IssueError, match="say what is wrong"):
        si.raise_issue(job, _uid(job), category="typo", note=" ", by="pe")
    with pytest.raises(si.IssueError, match="no source string"):
        si.raise_issue(job, "u9999", category="typo", note="x", by="pe")
    with pytest.raises(si.IssueError, match="priority"):
        si.raise_query(job, category="typo", question="x", by="pe",
                       uids=[_uid(job)], priority="P7")
    with pytest.raises(si.IssueError, match="which strings"):
        si.raise_query(job, category="typo", question="x", by="pe")
    issue = si.raise_issue(job, _uid(job), category="typo", note="x",
                           by="pe")
    with pytest.raises(si.IssueError, match="status"):
        si.update(job, issue["id"], by="pm", status="closed")
    with pytest.raises(si.IssueError, match="cannot become a suggestion"):
        si.update(job, issue["id"], by="pm", status="suggested")
    with pytest.raises(si.IssueError, match="at least one string"):
        si.update(job, issue["id"], by="pm",
                  remove_instances=[issue["instances"][0]["id"]])


def test_a_glossary_term_is_raised_on_every_string_using_it(job):
    """Glossary post-editing rows are `term:<term>`: the query lists the
    strings that use the term, and the term's row sees it."""
    q = si.raise_issue(job, "term:游戏", category="terminology",
                       note="Is 游戏 part of the menu names?", by="pe")
    assert q["term"] == "游戏"
    assert {i["source"] for i in q["instances"]} == {"开始游戏"}
    by_uid = si.for_uids(job, ["term:游戏", _uid(job, "开始游戏")])
    assert set(by_uid) == {"term:游戏", _uid(job, "开始游戏")}
    # a term nobody uses is still a question worth asking
    lone = si.raise_issue(job, "term:法力", category="terminology",
                          note="Do we need 法力 at all?", by="pe")
    assert lone["instances"] == []


def test_the_chat_labels_a_string_by_its_key(job):
    out = run_action("flag_source_issue", job,
                     {"key": "MENU_QUIT", "category": "inconsistent",
                      "note": "which quit?"}, ActionContext(by="pm"))
    assert (out["status"], out["issue"], out["source"]) == (
        "raised", "CQ-01", "退出")
    assert si.load(job)[0]["category"] == "terminology"   # old name
    with pytest.raises(ActionError, match="no source string"):
        run_action("flag_source_issue", job,
                   {"key": "NOPE", "category": "typo", "note": "x"},
                   ActionContext(by="pm"))


# ---------------------------------------------------- the old file

def test_a_version_1_file_loads_as_queries(job):
    (job.store.job_dir / si.FILENAME).write_text(json.dumps([
        {"id": "si-aaaa", "uid": _uid(job), "keys": ["MENU_QUIT"],
         "source": "退出", "category": "inconsistent", "note": "two names",
         "suggested_fix": "退出游戏", "locale": "en", "by": "pe",
         "at": "2026-12-01T00:00:00+00:00", "status": "answered",
         "answer": "use 退出游戏", "answered_by": "pm", "answered_at": None,
         "updated_by": None, "updated_at": None},
        {"id": "si-bbbb", "uid": _uid(job, "开始游戏"), "keys": [],
         "source": "开始游戏", "category": "typo", "note": "oops",
         "status": "withdrawn"}], ensure_ascii=False), "utf-8")
    first, second = si.load(job)
    assert (first["id"], first["ref"], first["category"],
            first["question"], first["answer"]) == (
        "si-aaaa", "CQ-01", "terminology", "two names", "use 退出游戏")
    assert first["instances"][0]["suggested_fix"] == "退出游戏"
    assert second["ref"] is None                    # never went out
    # the old flat view still answers the post-editor
    assert si.for_uids(job, [_uid(job)])[_uid(job)][0]["note"] == "two names"
    # the next one continues the numbering
    nxt = si.raise_issue(job, _uid(job), category="typo", note="x", by="pe")
    assert nxt["ref"] == "CQ-02"
    assert json.loads((job.store.job_dir / si.FILENAME).read_text())[
        "version"] == 2


# -------------------------------------------------------- suggestions

def _found(job, *texts, group="comma", origin="rule:cjk_comma"):
    return [{"group": group, "category": "punctuation", "origin": origin,
             "title": "Western comma in Chinese",
             "question": "OK to use ， ?",
             "instances": [{"uid": _uid(job, t), "excerpt": t,
                            "suggested_fix": t + "!"} for t in texts]}]


def test_detection_suggests_and_a_person_confirms(job):
    made = si.suggest(job, _found(job, "退出"))
    assert len(made) == 1 and made[0]["status"] == "suggested"
    assert made[0]["ref"] is None                  # not the client's yet
    # the same rule finds more: the same query grows
    si.suggest(job, _found(job, "退出", "开始游戏"))
    (q,) = si.load(job)
    assert [i["source"] for i in q["instances"]] == ["退出", "开始游戏"]
    # a suggestion never reaches the client
    assert si.overview(job)["counts"]["suggested"] == 1
    sent = si.update(job, q["id"], by="pm", status="open")
    assert sent["ref"] == "CQ-01"
    # after confirming, a re-run does not raise those strings again
    assert si.suggest(job, _found(job, "退出", "开始游戏")) == []


def test_a_dismissed_suggestion_is_not_raised_again(job):
    (q,) = si.suggest(job, _found(job, "退出"))
    si.update(job, q["id"], by="pm", status="dismissed")
    assert si.suggest(job, _found(job, "退出")) == []
    # a new string under the same rule starts a fresh suggestion
    (fresh,) = si.suggest(job, _found(job, "开始游戏"))
    assert fresh["id"] != q["id"]
    assert si.for_uids(job, [_uid(job)]) == {}     # dismissed: not shown


def test_merging_queries(job):
    (a,) = si.suggest(job, _found(job, "退出"))
    (b,) = si.suggest(job, _found(job, "开始游戏", group="other"))
    merged = si.merge(job, a["id"], b["id"], by="pm")
    assert {i["source"] for i in merged["instances"]} == {"退出", "开始游戏"}
    first = next(q for q in si.load(job) if q["id"] == a["id"])
    assert first["status"] == "dismissed" and first["merged_into"] == b["id"]
    with pytest.raises(si.IssueError, match="itself"):
        si.merge(job, b["id"], b["id"], by="pm")


def test_asset_of():
    assert si.asset_of("/Game/Config/DT_Codex_Mode.DT_Codex_Mode.0.Text") \
        == "DT_Codex_Mode"
    assert si.asset_of("/Game/UI/WBP_Shop.WBP_Shop_C:WidgetTree.T") \
        == "WBP_Shop"
    assert si.asset_of(None, "ST_UI_Common,Common_Guardian") == "ST_UI_Common"
    assert si.asset_of(None, ",A1B2C3D4E5F60718") == ""


# ------------------------------------------------------ the workbook

def _sheet(job, lang=None):
    from openpyxl import load_workbook
    return load_workbook(io.BytesIO(si.query_sheet(job, lang)))


def _rows(ws, header_row):
    rows = list(ws.iter_rows(values_only=True))
    return rows[header_row - 1], rows[header_row:]


def _three(job):
    rule = si.raise_query(job, category="rule_conflict", by="pm",
                          uids=[_uid(job), _uid(job, "开始游戏")],
                          title="Storm starts when?",
                          question="Minute 5 or 4.5?",
                          handling="Use the confirmed value everywhere.")
    scope = si.raise_query(job, category="scope", by="pm",
                           uids=[_uid(job, "按住空格跳跃")],
                           title="Test text", question="Shipped?")
    typo = si.raise_query(job, category="typo", by="pm",
                          uids=[_uid(job, "你好，旅行者")],
                          question="Typo?", suggested_fix="你好，旅人")
    gone = si.raise_issue(job, _uid(job, "收集金币可以升级"),
                          category="typo", note="mistake", by="pe")
    si.update(job, gone["id"], by="pe", status="withdrawn")
    si.suggest(job, _found(job, "退出"))           # not sent
    return rule, scope, typo


def test_the_workbook_has_the_clients_four_sheets(job):
    rule, scope, typo = _three(job)
    wb = _sheet(job)                       # a zh source: Chinese headings
    assert wb.sheetnames == ["客户确认", "问题实例", "上线范围", "源文修订"]
    head, rows = _rows(wb["客户确认"], 3)
    assert head[:4] == ("类别", "编号", "优先级", "问题")
    assert [r[1] for r in rows] == ["CQ-01", "CQ-02", "CQ-03"]   # P0 first
    assert rows[0][0] == "游戏规则冲突" and rows[0][2] == "P0 · 优先"
    assert rows[0][5] == "Minute 5 or 4.5?" and rows[0][7] == 2
    _head, inst = _rows(wb["问题实例"], 1)
    assert [(r[0], r[2], r[5]) for r in inst] == [
        ("CQ-01", "退出", "MENU_QUIT"), ("CQ-01", "开始游戏", "MENU_START")]
    _head, sc = _rows(wb["上线范围"], 1)
    assert [(r[1], r[2]) for r in sc] == [("T01", "按住空格跳跃")]
    _head, rev = _rows(wb["源文修订"], 1)
    assert [(r[1], r[2]) for r in rev] == [("你好，旅行者", "你好，旅人")]
    en = _sheet(job, "en")
    assert en.sheetnames == ["Queries", "Instances", "Release scope",
                             "Source revisions"]


def test_the_clients_answers_come_back(job):
    rule, scope, typo = _three(job)
    wb = _sheet(job)
    ws = wb["客户确认"]
    ws.cell(row=4, column=9, value="第5分钟")             # CQ-01 reply
    wb["上线范围"].cell(row=2, column=6, value="不上线")
    wb["上线范围"].cell(row=2, column=7, value="测试提示，删除")
    wb["源文修订"].cell(row=2, column=6, value="同意")
    out = io.BytesIO()
    wb.save(out)
    counts = si.import_answers(job, out.getvalue(), by="pm")
    assert counts == {"answers": 1, "choices": 2, "unmatched": 0}
    got = {q["id"]: q for q in si.load(job)}
    assert (got[rule["id"]]["answer"], got[rule["id"]]["status"]) == (
        "第5分钟", "answered")
    s_inst = got[scope["id"]]["instances"][0]
    assert (s_inst["choice"], s_inst["reply"]) == ("remove", "测试提示，删除")
    assert got[typo["id"]]["instances"][0]["choice"] == "agree"
    # importing the same file again changes nothing
    assert si.import_answers(job, out.getvalue(), by="pm") == {
        "answers": 0, "choices": 0, "unmatched": 0}


def test_the_clients_own_layout_is_read_too(job):
    """A list the client keeps themselves (two title rows, then 类别 / 编号
    / … / 客户回复 / 状态) answers our queries by CQ number."""
    from openpyxl import Workbook
    si.raise_issue(job, _uid(job), category="ambiguous", note="Quit what?",
                   by="pe")
    wb = Workbook()
    ws = wb.active
    ws.append(["星尘谷｜正式版本地化问题确认清单"])
    ws.append(["请在黄色栏回复。"])
    ws.append(["类别", "编号", "优先级", "问题", "现有文本及冲突示例",
               "请客户确认", "处理建议", "问题记录数", "客户回复", "状态"])
    ws.append(["语义不明", "CQ-01", "P1", "退出", "", "", "", 1, "退出游戏",
               "待回复"])
    ws.append(["语义不明", "CQ-99", "P1", "?", "", "", "", 1, "unknown",
               "待回复"])
    out = io.BytesIO()
    wb.save(out)
    counts = si.import_answers(job, out.getvalue(), by="pm")
    assert counts == {"answers": 1, "choices": 0, "unmatched": 1}
    assert si.load(job)[0]["answer"] == "退出游戏"
    with pytest.raises(si.IssueError, match="xlsx"):
        si.import_answers(job, b"not a workbook", by="pm")


# ----------------------------------------------------------- routes

@pytest.fixture
def client(job, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    root = job.store.root
    return TestClient(create_app(jobs_root=root,
                                 runner=JobRunner(root, dry_run=True)))


def test_the_routes(job, client):
    base = f"/jobs/{job.job_id}/source-issues"
    r = client.post(base, json={"uid": _uid(job), "category": "typo",
                                "note": "missing 游戏?"})
    assert r.status_code == 201, r.text
    iid = r.json()["id"]
    assert client.post(base, json={"uid": _uid(job), "category": "x",
                                   "note": "n"}).status_code == 422
    many = client.post(base, json={
        "uids": [_uid(job), _uid(job, "开始游戏")], "category": "terminology",
        "title": "menu names", "question": "游戏 or not?", "priority": "P0"})
    assert many.status_code == 201 and many.json()["ref"] == "CQ-02"
    term = client.post(base, json={"uid": "term:游戏", "category":
                                   "terminology", "note": "term?"})
    assert term.status_code == 201 and term.json()["term"] == "游戏"
    listed = client.get(base, params={"uids": _uid(job)}).json()
    assert listed["counts"]["open"] == 3 and _uid(job) in listed["by_uid"]
    assert len(listed["queries"]) == 3 and len(listed["issues"]) == 4
    up = client.put(f"{base}/{iid}", json={"answer": "yes, add it"})
    assert up.json()["status"] == "answered"
    merged = client.post(f"{base}/{iid}/merge", json={"into": "CQ-02"})
    assert merged.status_code == 200, merged.text
    sheet = client.get(f"{base}/export", params={"lang": "en"})
    assert sheet.status_code == 200
    assert sheet.headers["content-type"].startswith(
        "application/vnd.openxmlformats")
    back = client.post(f"{base}/import", files={"file": (
        "answers.xlsx", sheet.content, "application/octet-stream")})
    assert back.status_code == 200 and back.json()["answers"] == 0
    bad = client.post(f"{base}/import", files={"file": ("x.xlsx", b"nope")})
    assert bad.status_code == 422


def test_post_editors_raise_on_their_segment(job, client):
    """The segment route — the one contractors may use — raises on the
    segment's string, and in glossary post-editing on its term."""
    locale = job._intake().target_locales[0]
    sid = client.post(f"/jobs/{job.job_id}/pe/sessions",
                      json={"locale": locale}).json()["id"]
    items = client.get(f"/pe/sessions/{sid}/segments").json()["items"]
    seg = next(s for s in items if s["source"] == "按住空格跳跃")
    base = f"/pe/segments/{seg['id']}/source-issues"
    assert client.get(base).json() == []
    r = client.post(base, json={"category": "ambiguous",
                                "note": "Quit what?"})
    assert r.status_code == 201, r.text
    assert r.json()["ref"] == "CQ-01"
    assert [i["note"] for i in client.get(base).json()] == ["Quit what?"]
    assert client.post(base, json={"category": "nope",
                                   "note": "x"}).status_code == 422
    (q,) = si.load(job)
    assert (q["locale"], q["instances"][0]["source"]) == (locale, "按住空格跳跃")
