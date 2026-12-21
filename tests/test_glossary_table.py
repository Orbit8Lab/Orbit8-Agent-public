"""Glossary review workbook (before G1), its import, and the locked table
written at G1."""
from __future__ import annotations

import io
import json
from pathlib import Path

import openpyxl
import pytest

from orbit8 import glossary_table as gt
from orbit8.controller import Job
from orbit8.graphs.asset import build_t1_from_delta
from orbit8.schemas import (GlossaryDelta, HealthReport, IntakeBrief,
                            TermConflict, TermProposal)

LOCALES = ["zh", "ja"]
DELTA = GlossaryDelta(
    new_terms=[
        TermProposal(term="Drum", type="item", frequency=1,
                     proposed={"zh": "小鼓", "ja": "太鼓"},
                     context_sample="The drum is by the door."),
        TermProposal(term="Bee", type="role", frequency=3,
                     proposed={"zh": "蜜蜂", "ja": "ミツバチ"},
                     context_sample="Hm... hey, little bee."),
        TermProposal(term="Jump", type="mechanic", frequency=2,
                     proposed={"zh": "跳跃", "ja": "ジャンプ"},
                     context_sample="Jump"),
    ],
    conflicts=[
        TermConflict(term="Bee", issue="variant_cluster",
                     variants=["Bee", "little bee"],
                     recommendation="Standardize."),
        TermConflict(term="Velkins", issue="variant_cluster",
                     variants=["Velkira", "Velkins"],
                     recommendation="Dev decides canonical term."),
    ])


@pytest.fixture
def job(tmp_path: Path) -> Job:
    """A job paused at G1 with a realistic extraction."""
    src = tmp_path / "s.json"
    src.write_text(json.dumps({"K1": "Jump on the bee with the drum",
                               "K2": "Little bee"}))
    job = Job.init(tmp_path / "jobs", "j",
                   intake=IntakeBrief(game="TaleofAshes 2 11/11/2026",
                                      source_lang="en",
                                      target_locales=LOCALES),
                   source_files=[str(src)])
    for _ in range(20):
        stage = job.derive()
        if stage.gate == "G0":
            job.approve("G0", by="t")
        elif stage.gate:
            break
        else:
            job.next_step(None, dry_run=True)
    assert job.derive().gate == "G1"
    job.store.write(3, "glossary_delta", DELTA, produced_by="test")
    s3 = job.store.stage_dir(3)
    for loc in LOCALES:
        (s3 / f"t1.{loc}.staged.json").write_text(json.dumps(
            {"terms": build_t1_from_delta(DELTA, loc)}, ensure_ascii=False))
    job._write_glossary_tables()
    return job


def _review(job: Job) -> Path:
    return job.store.stage_dir(3) / gt.REVIEW_FILE


def _edit(path: Path, out: Path, edits=(), append=()) -> Path:
    """Change cells by (term, header) → value, append rows (dicts)."""
    book = openpyxl.load_workbook(path)
    sheet = book[gt.SHEET]
    header = [c.value for c in sheet[1]]
    for (term, column), value in dict(edits).items():
        for row in sheet.iter_rows(min_row=2):
            if row[0].value == term:
                row[header.index(column)].value = value
    for values in append:
        sheet.append([values.get(h) for h in header])
    book.save(out)
    return out


def _staged(job: Job, loc: str) -> dict:
    return json.loads((job.store.stage_dir(3) / f"t1.{loc}.staged.json")
                      .read_text(encoding="utf-8"))["terms"]


# ------------------------------------------------------------ workbook

def test_review_workbook_layout(job: Job):
    book = openpyxl.load_workbook(_review(job))
    sheet = book[gt.SHEET]
    header = [c.value for c in sheet[1]]
    assert header == gt.review_headers(LOCALES)
    terms = [r[0].value for r in sheet.iter_rows(min_row=2)]
    # conflicts first (Bee, then the conflict-only Velkins), then frequency
    assert terms[:2] == ["Bee", "Velkins"]
    assert terms[2:] == ["Jump", "Drum"]
    bee = next(r for r in sheet.iter_rows(min_row=2, values_only=True)
               if r[0] == "Bee")
    assert bee[header.index("zh proposed")] == "蜜蜂"
    assert bee[header.index("zh final")] == "蜜蜂"
    assert "little bee" in bee[header.index("Conflict")]
    assert sheet.data_validations.dataValidation        # Decision dropdown
    assert gt.GUIDE_SHEET in book.sheetnames


def test_unchanged_upload_is_a_no_op(job: Job, tmp_path: Path):
    before = {loc: _staged(job, loc) for loc in LOCALES}
    record = job.import_glossary_review(_review(job), by="tester")
    assert (record["changed"], record["removed"], record["added"]) == (0, 0, 0)
    assert record["unchanged"] == 3
    for loc in LOCALES:
        assert {t: e["translation"] for t, e in _staged(job, loc).items()} == {
            t: e["translation"] for t, e in before[loc].items()}


# -------------------------------------------------------------- import

def test_import_applies_edits_approvals_removals_and_new_terms(job, tmp_path):
    upload = _edit(_review(job), tmp_path / "filled.xlsx", edits={
        ("Bee", "zh final"): "小蜜蜂",
        ("Drum", "Decision"): "Approve",
        ("Jump", "Decision"): "Remove",
        ("Bee", "Notes"): "character name",
    }, append=[{"Source term": "Lantern", "Type": "item",
                "zh final": "灯笼", "ja final": "ランタン"}])

    record = job.import_glossary_review(upload, by="tester")
    assert (record["changed"], record["removed"], record["added"],
            record["approved"]) == (2, 1, 1, 1)   # Bee edited, Drum locked

    zh = _staged(job, "zh")
    assert zh["Bee"]["translation"] == "小蜜蜂"
    assert zh["Bee"]["notes"] == "character name"
    assert zh["Drum"]["locked"] is True and zh["Bee"]["locked"] is False
    assert "Jump" not in zh and "Jump" not in _staged(job, "ja")
    assert _staged(job, "ja")["Lantern"]["translation"] == "ランタン"
    # the health check re-ran against the new glossary
    assert job.store.read(3, "health.zh", HealthReport).stats["terms"] == 3
    # upload + change record kept, out of the Files listing
    records = list((job.store.job_dir / "glossary-imports").glob("*.json"))
    assert json.loads(records[0].read_text())["by"] == "tester"

    # the regenerated workbook reflects the import, and round-trips
    regenerated = {r[0]: r for r in openpyxl.load_workbook(_review(job))[
        gt.SHEET].iter_rows(min_row=2, values_only=True)}
    header = gt.review_headers(LOCALES)
    assert regenerated["Jump"][header.index("Decision")] == "Remove"
    assert regenerated["Drum"][header.index("Decision")] == "Approve"
    again = job.import_glossary_review(_review(job), by="tester")
    assert (again["changed"], again["removed"], again["added"]) == (0, 0, 0)


def test_chinese_decision_words_work(job, tmp_path):
    upload = _edit(_review(job), tmp_path / "f.xlsx",
                   edits={("Drum", "Decision"): "批准",
                          ("Jump", "Decision"): "删除"})
    record = job.import_glossary_review(upload, by="t")
    assert (record["approved"], record["removed"]) == (1, 1)


def test_every_problem_is_reported_and_nothing_is_written(job, tmp_path):
    before = {loc: _staged(job, loc) for loc in LOCALES}
    upload = _edit(_review(job), tmp_path / "bad.xlsx", edits={
        ("Drum", "Decision"): "maybe",
        ("Jump", "zh final"): "", ("Jump", "ja final"): "",
        ("Bee", "zh final"): "改了",               # valid on its own
    }, append=[{"Source term": "Lantern", "zh final": "灯笼"},
               {"Source term": "bee", "zh final": "x", "ja final": "y"},
               {"zh final": "orphan"}])
    with pytest.raises(gt.ReviewError) as err:
        job.import_glossary_review(upload, by="t")
    problems = "\n".join(err.value.problems)
    assert "'maybe' is not Approve, Remove or blank" in problems
    assert "Jump" in problems and "use Decision = Remove" in problems
    assert "Lantern" in problems and "no final for ja" in problems
    assert "duplicates row" in problems
    assert "Source term is empty" in problems
    assert all(p.startswith("row ") for p in err.value.problems)
    for loc in LOCALES:                                  # all or nothing
        assert _staged(job, loc) == before[loc]


def test_wrong_columns_are_rejected(job, tmp_path):
    book = openpyxl.load_workbook(_review(job))
    sheet = book[gt.SHEET]
    sheet.cell(row=1, column=gt.review_headers(LOCALES).index("ja final") + 1
               ).value = "ko final"
    book.save(tmp_path / "cols.xlsx")
    with pytest.raises(gt.ReviewError) as err:
        job.import_glossary_review(tmp_path / "cols.xlsx", by="t")
    joined = " ".join(err.value.problems)
    assert "missing column(s): ja final" in joined
    assert "not on this job: ko final" in joined


def test_not_an_xlsx(job, tmp_path):
    junk = tmp_path / "x.xlsx"
    junk.write_text("not a workbook")
    with pytest.raises(gt.ReviewError):
        job.import_glossary_review(junk, by="t")


# ------------------------------------------------------------------ G1

def test_g1_writes_the_locked_table_and_closes_import(job, tmp_path):
    upload = _edit(_review(job), tmp_path / "f.xlsx",
                   edits={("Drum", "Decision"): "Approve"})
    job.import_glossary_review(upload, by="t")
    job.approve("G1", by="t")

    locked = job.store.stage_dir(3) / gt.LOCKED_FILE
    rows = list(openpyxl.load_workbook(locked)[gt.SHEET].iter_rows(
        values_only=True))
    assert list(rows[0][:4]) == ["Source term", "Type", "zh", "ja"]
    drum = next(r for r in rows if r[0] == "Drum")
    assert (drum[2], drum[3], drum[4]) == ("小鼓", "太鼓", "Yes")

    with pytest.raises(ValueError, match="locked"):
        job.import_glossary_review(_review(job), by="t")


# ------------------------------------------------------------------ API

fastapi = pytest.importorskip("fastapi")


@pytest.fixture
def client(job: Job):
    from fastapi.testclient import TestClient

    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    root = job.store.root
    return TestClient(create_app(jobs_root=root,
                                 runner=JobRunner(root, dry_run=True)))


def _post(client, path: Path):
    return client.post("/jobs/j/glossary/review", files={"file": (
        "review.xlsx", io.BytesIO(path.read_bytes()),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})


def test_api_import_and_errors(client, job, tmp_path):
    files = {f["filename"]: f for f in client.get("/jobs/j/files").json()}
    assert files[gt.REVIEW_FILE]["kind"] == "glossary"

    ok = _post(client, _edit(_review(job), tmp_path / "ok.xlsx",
                             edits={("Bee", "zh final"): "小蜜蜂"}))
    assert ok.status_code == 200 and ok.json()["changed"] == 1

    bad = _post(client, _edit(_review(job), tmp_path / "bad.xlsx",
                              edits={("Bee", "Decision"): "??"}))
    assert bad.status_code == 422
    assert "row" in bad.json()["detail"]["problems"][0]


def test_api_tables_for_a_job_already_past_g1(client, job):
    job.approve("G1", by="t")
    (job.store.stage_dir(3) / gt.LOCKED_FILE).unlink()      # an older job
    r = client.post("/jobs/j/glossary/tables")
    assert r.status_code == 200
    assert r.json()["paths"][0].endswith("s3/glossary.v1.xlsx")
    assert _post(client, _review(job)).status_code == 409
