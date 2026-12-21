"""#66: source analysis review — the string types and style brief CONTEXT
decided are shown to a person, who corrects them before the glossary."""
from __future__ import annotations

from pathlib import Path

import pytest

from orbit8 import source_analysis as sa
from orbit8.controller import Job
from orbit8.schemas import DomainLabels, IntakeBrief, StyleBrief

PO = '''msgid ""
msgstr ""
"Content-Type: text/plain; charset=UTF-8\\n"

#: /Game/Dialogue/Act1/NPC_Greeting.NPC_Greeting
msgctxt "9F3A0001"
msgid "Well met, traveller. The road north is closed."
msgstr ""

#: /Game/UI/Menus/WBP_Main.WBP_Main
msgctxt "9F3A0002"
msgid "Start"
msgstr ""

#: /Game/UI/Menus/WBP_Main.WBP_Main
msgctxt "9F3A0003"
msgid "Deal {0} damage to <b>all</b> enemies within %d metres of the caster"
msgstr ""

msgctxt "9F3A0004"
msgid "Mysterious hum"
msgstr ""
'''


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    src = tmp_path / "game.po"
    src.write_text(PO, encoding="utf-8")
    return Job.init(tmp_path / "jobs", "sa-ko", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2, source_review=True)


def _to_sa(job):
    for _ in range(20):
        stage = job.derive()
        if stage.gate == "G0":
            job.approve("G0", by="pm")
            continue
        if stage.gate == "SA":
            return stage
        job.next_step(dry_run=True)
    raise AssertionError(job.derive())


def test_review_waits_after_context_with_a_report(job):
    stage = _to_sa(job)
    assert stage.phase == "CONTEXT"
    report = job.store.read(2, "source_report", sa.SourceReport)
    assert report.unique_strings == 4 and report.total_records == 4
    # the .po `#:` engine path reached the classifier (#38 follow-up)
    assert report.by_type.get("dialogue") == 1
    assert report.by_source.get("location") == 3
    assert report.unclassified == 1                     # no path, dry run
    assert report.placeholders.get("{n}") == 1
    assert report.placeholders.get("%s / %d") == 1
    assert report.tags.get("b") == 2
    assert report.long_ui and report.long_ui[0]["key"] == "9F3A0003"
    assert report.by_file == {"game.po": 4}
    assert any("could not be classified" in w for w in job.gate_warnings("SA"))
    job.approve("SA", by="eva")
    assert job.derive().phase == "ASSET"


def test_jobs_without_the_review_go_straight_on(tmp_path):
    src = tmp_path / "game.po"
    src.write_text(PO, encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "plain", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2)
    j.next_step(dry_run=True)
    j.approve("G0", by="pm")
    for _ in range(3):
        j.next_step(dry_run=True)
    assert j.derive().gate != "SA" and not j.store.exists(2, "source_report")


def test_corrections_are_human_labels_everywhere_and_survive_reclassify(job):
    _to_sa(job)
    rows = sa.select(sa.strings(job), source="fallback")
    assert [r["key"] for r in rows] == ["9F3A0004"]
    assert sa.relabel(job, [r["uid"] for r in rows], "item_desc",
                      by="eva", note="sound cue name") == 1
    labels = {i.key: i for i in
              job.store.read(2, "domain_labels", DomainLabels).items}
    fixed = labels[rows[0]["uid"]]
    assert (fixed.domain.value, fixed.source, fixed.confidence) == (
        "item_desc", "human", 1.0)
    assert job._run_db("ko").get(rows[0]["uid"])["domain"] == "item_desc"
    report = job.store.read(2, "source_report", sa.SourceReport)
    assert report.human_corrected == 1 and report.unclassified == 0
    assert sa.corrections(job)[0]["by"] == "eva"
    # a re-classification keeps the person's decision
    from orbit8.lqa_rerun import reclassify
    reclassify(job, provider=None)
    again = {i.key: i for i in
             job.store.read(2, "domain_labels", DomainLabels).items}
    assert again[rows[0]["uid"]].source == "human"
    # relabelling to the same human label changes nothing
    assert sa.relabel(job, [rows[0]["uid"]], "item_desc", by="eva") == 0


def test_select_filters():
    rows = [{"uid": "u1", "key": "UI_A", "text": "Start", "type": "ui",
             "source": "key_rule", "file": "a.po", "location": "/Game/UI"},
            {"uid": "u2", "key": "DLG_B", "text": "Hello there",
             "type": "dialogue", "source": "llm", "file": "b.po",
             "location": None}]
    assert [r["uid"] for r in sa.select(rows, key_prefix="DLG_")] == ["u2"]
    assert [r["uid"] for r in sa.select(rows, file="a.po")] == ["u1"]
    assert [r["uid"] for r in sa.select(rows, q="/game/ui")] == ["u1"]
    assert [r["uid"] for r in sa.select(rows, type="dialogue",
                                        source="llm")] == ["u2"]
    assert sa.select(rows, uids=["u9"]) == []


def test_undo_can_reopen_the_review(job):
    _to_sa(job)
    job.approve("SA", by="eva")
    from orbit8 import rewind
    assert rewind.latest_approved_gate(job.control) == "SA"


# --------------------------------------------------------------------- API

@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.setenv("ORBIT8_BASIC_AUTH", "lead:pw1,eva:pw2,sam:pw3")
    monkeypatch.setenv("ORBIT8_PE_LEADS", "lead")
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    client = TestClient(create_app(jobs_root=tmp_path / "jobs",
                                   runner=runner))
    src = tmp_path / "game.po"
    src.write_text(PO, encoding="utf-8")
    j = Job.init(tmp_path / "jobs", "sa-api", intake=IntakeBrief(
        game="G", source_lang="en", target_locales=["ko"]),
        source_files=[str(src)], pilot_size=2, source_review=True)
    _to_sa(j)
    return client, j


LEAD, EVA, SAM = ("lead", "pw1"), ("eva", "pw2"), ("sam", "pw3")


def test_api_review_flow(api):
    client, job = api
    base = f"/jobs/{job.job_id}/source-analysis"
    view = client.get(base, auth=SAM).json()
    assert view["pending"] and view["report"]["unique_strings"] == 4
    assert view["can_edit"] is False
    # only a lead assigns the reviewer
    assert client.put(f"{base}/settings", json={"reviewer": "eva"},
                      auth=SAM).status_code == 403
    assert client.put(f"{base}/settings", json={"reviewer": "eva"},
                      auth=LEAD).json()["settings"]["reviewer"] == "eva"
    # the reviewer corrects a selection
    strings = client.get(f"{base}/strings?source=fallback", auth=EVA).json()
    assert strings["total"] == 1
    r = client.post(f"{base}/labels", auth=EVA, json={
        "domain": "item_desc", "selection": {"source": "fallback"},
        "note": "sound cue"})
    assert r.status_code == 200 and r.json()["changed"] == 1
    assert client.post(f"{base}/labels", auth=SAM, json={
        "domain": "ui", "selection": {"key_prefix": "9F"}}).status_code == 403
    assert client.post(f"{base}/labels", auth=EVA, json={
        "domain": "ui", "selection": {}}).status_code == 422
    # and edits the style brief
    brief = StyleBrief(genre=["rpg"], tone="grim", register="formal")
    r = client.put(f"{base}/style-brief", auth=EVA,
                   json=brief.model_dump(mode="json"))
    assert r.status_code == 200
    assert r.json()["report"]["style_brief"]["tone"] == "grim"
    # only the reviewer or a lead signs SA
    deny = client.post(f"/jobs/{job.job_id}/approve", auth=SAM,
                       json={"gate": "SA", "by": "sam"})
    assert deny.status_code == 403
    ok = client.post(f"/jobs/{job.job_id}/approve", auth=EVA,
                     json={"gate": "SA", "by": "eva"})
    assert ok.status_code == 200, ok.text
    assert job.approved("SA")


def test_api_new_web_jobs_opt_in_by_default(api):
    client, _ = api
    import io
    r = client.post("/jobs", auth=LEAD,
                    files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                    data={"game": "G", "source_lang": "en",
                          "target_locales": "ko", "autostart": "false"})
    jid = r.json()["job_id"]
    assert Job(client.app.state.jobs_root, jid).source_review_enabled()
    off = client.post("/jobs", auth=LEAD,
                      files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                      data={"game": "G", "source_lang": "en",
                            "target_locales": "ko", "autostart": "false",
                            "source_review": "false"})
    assert not Job(client.app.state.jobs_root,
                   off.json()["job_id"]).source_review_enabled()


def test_api_new_job_standardizes_a_country_code_as_language(api):
    """'cn' has a locale's shape, so the shape check let it through; the
    job then ran with no language rules matching (#106 follow-up). It is
    standardized to zh-CN and the change noted on the job."""
    client, _ = api
    import io

    def create(locales, source="en"):
        return client.post("/jobs", auth=LEAD,
                           files={"file": ("s.json", io.BytesIO(b'{"K":"v"}'))},
                           data={"game": "G", "source_lang": source,
                                 "target_locales": locales, "autostart": "false"})
    made = create("cn, zh-cn, ja")
    assert made.status_code == 201, made.text
    assert made.json()["target_locales"] == ["zh-CN", "ja"]
    assert any("'cn'" in n and "'zh-CN'" in n for n in made.json()["language_notes"])
    fine = create("en-US", source="zh-CN").json()
    assert fine["target_locales"] == ["en-US"] and fine["language_notes"] == []
    assert create("zh-CN", source="cn").status_code == 400   # both zh-CN


def test_locale_mistake():
    from orbit8.intake_wizard import locale_mistake
    assert locale_mistake("cn") == "zh-CN"
    assert locale_mistake("jp") == "ja"
    assert locale_mistake("zh-cn") == "zh-CN"
    assert locale_mistake("chinese") == "zh-CN"
    assert [locale_mistake(c) for c in ("zh-CN", "en-US", "en", "pt-BR", "es-419")] == [None] * 5
