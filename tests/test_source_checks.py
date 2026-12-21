"""Finding problems in the client's source text (#172). The cases are
the kinds of problem a client's query list raises: what a person finds
by reading, the rules find here."""
from __future__ import annotations

import json

import pytest

from orbit8 import source_checks as sc
from orbit8 import source_issues as si
from orbit8.controller import Job
from orbit8.schemas import IntakeBrief


def T(text, uid=None, keys=(), asset="A", existing=""):
    return sc.Text(uid=uid or f"u{abs(hash(text)) % 10**8}", text=text,
                   keys=list(keys), asset=asset, existing=existing)


def _by_rule(texts, **kw):
    return {f["group"]: {i["uid"]: i for i in f["instances"]}
            for f in sc.rule_findings(texts, source_lang="zh", **kw)}


FILLER = [T(s) for s in (
    "看看地图", "慢慢走", "哈哈哈", "星帆骑团获胜", "黑潮骑团出现了",
    "黑潮骑团需要推进封锁进度", "黑潮骑团的目标", "黑潮骑团会封锁码头",
    "打开背包", "学徒在炼金工坊的塔里", "炼金工坊的学徒很强", "工坊的学徒们",
    "恢复体力", "持续恢复体力", "请输入文本，最大字数为25")]


def _uids(found, group):
    return set(found.get(group, {}))


# ---------------------------------------------------------------- rules

def test_doubled_words():
    cases = [T("在集会中选出黑潮骑骑团", "a"), T("持续为营地内的人恢复恢复体力", "b"),
             T("通过炼金工坊的的学徒", "c"), T("the the door", "d")]
    found = _by_rule(cases + FILLER)
    assert _uids(found, "doubled") == {"a", "b", "c", "d"}
    assert found["doubled"]["a"]["suggested_fix"] == "在集会中选出黑潮骑团"
    assert found["doubled"]["b"]["suggested_fix"] == "持续为营地内的人恢复体力"


def test_western_punctuation_in_chinese():
    found = _by_rule([T("连接失败,是否重新连接", "a"),
                      T("按下Shift翻滚,长按shift为冲刺", "b"),
                      T("Version 1.2, ok", "c"), T("{0},{1}", "d")])
    assert _uids(found, "cjk_punct") == {"a", "b"}
    assert found["cjk_punct"]["a"]["suggested_fix"] == "连接失败，是否重新连接"


def test_a_backslash_that_escapes_nothing():
    found = _by_rule([T("立即返回营地\\增加体力上限3点", "a"),
                      T("第一行\\n第二行", "b"), T("关卡开启\\\\如果", "c")])
    assert _uids(found, "escape") == {"a", "c"}
    assert found["escape"]["a"]["suggested_fix"] == "立即返回营地\\n增加体力上限3点"


def test_spacing_padding_and_typed_values():
    found = _by_rule([T("返 回", "a"), T("> 确 认", "b"), T("画面     ", "c"),
                      T("  距离开船还有    s", "d"), T(" 请输入6位口令", "e"),
                      T("编译着色器  0%", "f"), T("编译着色器  {0}%", "g"),
                      T("返回", "h"), T("第 1 关", "i")])
    assert _uids(found, "spaced") == {"a", "b"}
    assert found["spaced"]["a"]["suggested_fix"] == "返回"
    assert {"c", "d", "e"} <= _uids(found, "padding")
    assert "h" not in _uids(found, "padding")
    assert _uids(found, "hardcoded") == {"f"}


def test_fragments_the_program_joins():
    found = _by_rule([
        T("得到了补给", "a", existing=" received fresh supplies"),
        T("需要", "b", existing="Requires: "),
        T("学习成功", "c", keys=["ST_UI_Shared,RecipeLearnedSuffix"]),
        T("已被放逐", "d", keys=[",17CD", "ST_UI_Shared,ExileResultSuffix"],
          existing="Has been sent away."),
        T("打开背包", "e", existing="Open the bag"),
        T("名称：", "f", existing="Name:"),
        T("很长的一段说明文字，介绍了游戏规则以及很多其他的内容，不是片段", "g",
          existing=" leading space in a long line")])
    assert _uids(found, "fragment") == {"a", "b", "c", "d"}


def test_test_and_placeholder_text():
    found = _by_rule([T("一号测试服", "a"), T("xxxPlayerNamexxx", "b"),
                      T("NotFound", "c"), T("Text Block", "d"),
                      T("aaaaaaaaaa731kk02", "e"),
                      T("本版本为测试版，内容仍可能调整", "f"),
                      T("找到 Text Block 按钮", "g"), T("Boss玩法", "h")])
    assert _uids(found, "test_text") == {"a", "b", "c", "d", "e", "f"}


def test_unbalanced_brackets_and_tags():
    found = _by_rule([T("（挑战成功", "a"), T("<Progress>(1/3)</>", "b"),
                      T("<Bold>注意", "c"), T("(1/3)", "d")])
    assert _uids(found, "unbalanced") == {"a", "c"}


def test_clean_text_raises_nothing():
    assert sc.rule_findings(FILLER, source_lang="zh") == []


# --------------------------------------------------------- term spelling

def test_a_rare_spelling_of_a_frequent_term():
    texts = [T(f"星帆骑团第{i}次获胜，黑潮骑士退场", f"ok{i}") for i in range(8)]
    texts += [T("港口的船长向兴帆骑团发出了求救", "typo"),
              T("持续扣除体力值，集洁营地内可以恢复", "typo2")]
    texts += [T(f"回到集结营地参加第{i}轮集会", f"hall{i}") for i in range(6)]
    # different words after a common phrase are not misspellings
    texts += [T(f"选择的玩家会{w}", f"w{i}") for i, w in
              enumerate("复活 死亡 离开 加入 获胜 失败".split())]
    texts += [T("选择的玩家已复活", "already")]
    (found,) = sc.term_spelling_findings(texts)
    hits = {i["uid"]: i for i in found["instances"]}
    assert set(hits) == {"typo", "typo2"}
    assert hits["typo"]["suggested_fix"] == "港口的船长向星帆骑团发出了求救"
    assert "集洁营地 → 集结营地" in hits["typo2"]["excerpt"]


# ---------------------------------------------------------------- AI

class Fake:
    """A provider that answers by the system prompt it is given."""
    name, model = "fake", "fake"

    def __init__(self, review=None, naming=None, rules=None, fail=False):
        self.review, self.naming, self.rules = review, naming, rules
        self.fail = fail
        self.calls = []

    def complete(self, system, user, *, temperature=0.3, max_tokens=2000):
        self.calls.append(user)
        if system == sc.NAMING_SYSTEM:
            return json.dumps({"groups": self.naming or []},
                              ensure_ascii=False)
        if system == sc.RULES_SYSTEM:
            return json.dumps({"conflicts": self.rules or []},
                              ensure_ascii=False)
        if self.fail and "Bosss" not in user:
            raise RuntimeError("provider down")
        return json.dumps({"issues": self.review(user) if self.review
                           else []}, ensure_ascii=False)


def test_batches_keep_an_asset_together_and_close_on_size():
    texts = [T(f"甲{i}", f"b{i}", asset="DT_B") for i in range(30)] + \
            [T("乙" * 5000, "long", asset="DT_A"), T("丙", "c", asset="DT_A")]
    groups = sc.batches(texts)
    assert [len(g) for g in groups] == [1, 25, 6]   # chars, then count
    assert [t.uid for t in groups[0]] == ["long"]
    order = [t.uid for g in groups for t in g]
    assert order[2:] == [f"b{i}" for i in range(30)]   # DT_B in one run


def test_the_ai_review_reports_by_category():
    def review(user):
        out = []
        for line in user.splitlines():
            ident = line.split("]")[0].lstrip("[")
            if "Bosss" in line:
                out.append({"id": ident, "category": "typo",
                            "excerpt": "Bosss", "suggested_fix": "Boss玩法",
                            "note": "Boss"})
            if "配置允许" in line:
                out.append({"id": ident, "category": "scope",
                            "excerpt": line[-20:], "note": "a dev note"})
            if "打开" in line:
                out.append({"id": ident, "category": "style"})   # not ours
        out.append({"id": "s999", "category": "typo"})            # no such
        return out
    texts = [T("Bosss玩法", "boos"), T("显示此建筑配置允许的配方", "dev"),
             T("打开背包", "bag")]
    found = {f["category"]: f for f in sc.ai_findings(Fake(review), texts)}
    assert set(found) == {"typo", "scope"}
    assert found["typo"]["instances"][0]["suggested_fix"] == "Boss玩法"
    assert found["scope"]["instances"][0]["uid"] == "dev"
    assert found["typo"]["origin"] == "ai:review"


def test_a_failing_batch_does_not_lose_the_others():
    texts = [T("Bosss玩法", "boos", asset="A")] + \
            [T(f"字{i}", asset="B") for i in range(30)]
    provider = Fake(lambda user: [{"id": "s1", "category": "typo"}]
                    if "Bosss" in user else [], fail=True)
    found = sc.ai_findings(provider, texts)
    assert [i["uid"] for f in found for i in f["instances"]] == ["boos"]


def test_the_corpus_passes_find_names_and_rules():
    texts = [T("水手的目标是护送商船", "g1"), T("所有水手全部离场", "g2"),
             T("星帆骑团获胜", "s1"), T("星帆骑团玩家", "s2"),
             T("星帆骑团需要补给", "s3"),
             T("游戏每天到5分钟时，会刮起风暴", "n5"),
             T("游戏每天到4.5分钟时，会刮起风暴", "n45"),
             T("猎人击败了BOSS", "other")]
    provider = Fake(
        naming=[{"title": "Faction name", "names": ["水手", "星帆骑团"],
                 "question": "Is 水手 the old name of 星帆骑团?"},
                {"title": "one name only", "names": ["猎人"]}],
        rules=[{"title": "Storm starts", "ids": ["r1", "r2"],
                "evidence": "5 vs 4.5 minutes", "question": "5 or 4.5?"},
               {"title": "too few", "ids": ["r1"]}])
    found = {f["category"]: f for f in sc.ai_corpus_findings(provider, texts)}
    names = {i["uid"] for i in found["terminology"]["instances"]}
    assert names == {"g1", "g2", "s1", "s2", "s3"}
    rule = found["rule_conflict"]
    assert {i["uid"] for i in rule["instances"]} == {"n5", "n45"}
    assert rule["evidence"] == "5 vs 4.5 minutes"
    assert rule["priority"] is None          # P0 by its category
    assert any("星帆骑团 ×3" in c for c in provider.calls)   # the name list


# ------------------------------------------------------------ the job

PROBLEMS = {"K1": "连接失败,是否重新连接", "K2": "返 回", "K3": "一号测试服",
            "K4": "开始游戏", "K5": "炼金工坊的的学徒"}


@pytest.fixture
def job(tmp_path):
    src = tmp_path / "s.json"
    src.write_text(json.dumps(PROBLEMS, ensure_ascii=False), "utf-8")
    job = Job.init(tmp_path / "jobs", "checks", intake=IntakeBrief(
        game="G", source_lang="zh", target_locales=["en"]),
        source_files=[str(src)])
    return job


def _to_context(job):
    for _ in range(20):
        if job.store.exists(2, "domain_labels"):
            return
        stage = job.derive()
        if stage.gate:
            job.approve(stage.gate, by="pm")
            continue
        job.next_step(None, dry_run=True)
    raise AssertionError(job.derive())


def test_the_source_analysis_suggests_what_it_finds(job):
    _to_context(job)
    queries = si.load(job)
    assert {q["status"] for q in queries} == {"suggested"}
    by_origin = {q["origin"]: q for q in queries}
    assert {"rule:cjk_punct", "rule:spaced", "rule:test_text",
            "rule:doubled"} <= set(by_origin)
    assert by_origin["rule:test_text"]["category"] == "scope"
    record = sc.last_run(job)
    assert record["ai"] is False and record["checked"] == 5
    assert si.overview(job)["last_check"]["queries"] == len(queries)
    # checking again adds nothing; a dismissed one stays dismissed
    si.update(job, by_origin["rule:spaced"]["id"], by="pm",
              status="dismissed")
    again = sc.run_for_job(job, None)
    assert again["queries"] == 0 and len(si.load(job)) == len(queries)


def test_a_check_that_breaks_is_recorded_not_raised(job, monkeypatch):
    _to_context(job)

    def boom(*a, **k):
        raise RuntimeError("bad input")
    monkeypatch.setattr(sc, "detect", boom)
    record = sc.run_for_job(job, None)
    assert record["error"] == "RuntimeError: bad input"


def test_the_route_runs_the_check(job, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_BASIC_AUTH", raising=False)
    _to_context(job)
    (job.store.job_dir / si.FILENAME).unlink()
    root = job.store.root
    runner = JobRunner(root, dry_run=True)
    client = TestClient(create_app(jobs_root=root, runner=runner))
    r = client.post(f"/jobs/{job.job_id}/source-issues/detect",
                    json={"ai": False})
    assert r.status_code == 202, r.text
    runner.join(job.job_id, 10)
    assert si.overview(job)["counts"]["suggested"] >= 4
