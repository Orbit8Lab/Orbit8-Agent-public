"""Template library (#56): built-in templates ship with the package, a
client's own versions override them per tenant, every version is kept,
and malformed uploads are refused with the reason."""
from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from pathlib import Path

import pytest

from orbit8.template_library import (TemplateError, TemplateLibrary,
                                     builtin_dir, current_template,
                                     load_manifest, validate)

MD = b"# Our QA plan\n\n## Definition of done\n\n## Open questions\n"


def _docx() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document/>")
    return buffer.getvalue()


def _zip(files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buffer.getvalue()


# --------------------------------------------------------------- built-in

def test_manifest_lists_every_builtin_and_each_file_exists():
    templates = load_manifest()
    ids = {t.id for t in templates}
    assert len(templates) == 21
    assert {"qa-test-plan", "lqa-bug-report", "dev-team-issues",
            "project-skeleton", "document-header"} <= ids
    for t in templates:
        assert (builtin_dir() / t.path).exists(), t.id


def test_builtin_markdown_templates_pass_their_own_validation():
    for t in load_manifest():
        if t.kind == "document":
            data = (builtin_dir() / t.path).read_bytes()
            validate(t, t.path, data)


# A public repo: no client, game or project names in shipped templates.
# Only hashes are kept here, so this test does not publish the names it
# guards. (length, sha256[:16]) of the lower-cased, punctuation-free name.
_DENY = {(8, "1e30b14a8001c739"), (3, "c05fafc1f6d47950"),
         (11, "a2f65b13346a1e07"), (6, "c5e8190a1a882b66")}
_CODE = re.compile(r"\bP00[1-9]\b|project00[1-9]", re.I)


def _deny_terms():
    extra = os.environ.get("ORBIT8_TEMPLATE_DENYLIST")   # optional local list
    terms = set(_DENY)
    if extra and Path(extra).exists():
        for line in Path(extra).read_text(encoding="utf-8").splitlines():
            name = re.sub(r"[\W_]+", "", line.lower())
            if name:
                terms.add((len(name),
                           hashlib.sha256(name.encode()).hexdigest()[:16]))
    return terms


def test_no_client_or_project_names_in_builtin_templates():
    terms = _deny_terms()
    lengths = {n for n, _ in terms}
    for path in sorted(builtin_dir().rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert not _CODE.search(text), f"project code in {path.name}"
        flat = re.sub(r"[\W_]+", "", text.lower())
        for n in lengths:
            for i in range(len(flat) - n + 1):
                digest = hashlib.sha256(flat[i:i + n].encode()).hexdigest()
                assert (n, digest[:16]) not in terms, (
                    f"a client/project name is in {path.relative_to(builtin_dir())}")


# ------------------------------------------------------ overrides, versions

def test_tenant_override_wins_and_other_tenants_keep_the_default(tmp_path):
    acme = TemplateLibrary(tmp_path, "acme")
    acme.upload("qa-test-plan", "plan.md", MD, by="lead", note="ours")
    assert acme.download("qa-test-plan").data == MD
    assert acme.describe("qa-test-plan")["current"] == "client"
    other = TemplateLibrary(tmp_path, "globex")
    assert other.describe("qa-test-plan")["current"] == "builtin"
    assert other.download("qa-test-plan").data.startswith(b"# <LQA")
    assert current_template(tmp_path, "acme", "qa-test-plan").source == "client"


def test_every_version_is_kept_and_reset_restores_the_builtin(tmp_path):
    lib = TemplateLibrary(tmp_path, "acme")
    lib.upload("qa-test-plan", "a.md", MD, by="lead")
    lib.upload("qa-test-plan", "b.docx", _docx(), by="lead")
    info = lib.describe("qa-test-plan")
    assert [v["version"] for v in info["history"]] == [2, 1]
    assert info["override"]["format"] == "docx"
    assert lib.download("qa-test-plan", 1).data == MD           # old version
    assert lib.reset("qa-test-plan", by="lead")
    assert lib.describe("qa-test-plan")["current"] == "builtin"
    assert lib.download("qa-test-plan", 2).filename == "b.docx"  # still kept
    lib.restore("qa-test-plan", 1, by="lead")
    assert lib.download("qa-test-plan").data == MD
    assert not TemplateLibrary(tmp_path, "acme").reset("glossary-format",
                                                       by="lead")


@pytest.mark.parametrize("filename,data,reason", [
    ("plan.pdf", b"%PDF", "accepts .md, .docx"),
    ("plan.md", b"no title here", "start with a '# ' title"),
    ("plan.md", b"# Plan\n\n## Schedule\n", "Definition of done"),
    ("plan.docx", b"PK not a zip", "not a valid .docx"),
    ("plan.md", b"", "empty"),
])
def test_malformed_uploads_are_refused_with_the_reason(tmp_path, filename,
                                                        data, reason):
    lib = TemplateLibrary(tmp_path, "acme")
    with pytest.raises(TemplateError, match=re.escape(reason)):
        lib.upload("qa-test-plan", filename, data, by="lead")
    assert lib.describe("qa-test-plan")["history"] == []


def test_xlsx_must_be_a_workbook(tmp_path):
    lib = TemplateLibrary(tmp_path, "acme")
    with pytest.raises(TemplateError, match="not an Excel"):
        lib.upload("lqa-bug-report", "r.xlsx", _docx(), by="lead")


def test_project_skeleton_zip_rules(tmp_path):
    lib = TemplateLibrary(tmp_path, "acme")
    lib.upload("project-skeleton", "p.zip",
               _zip({"P/PROJECT.md": "# P", "P/00-admin/ABOUT.md": "x"}),
               by="lead")
    with pytest.raises(TemplateError, match="PROJECT.md"):
        lib.upload("project-skeleton", "p.zip", _zip({"README.md": "x"}),
                   by="lead")
    with pytest.raises(TemplateError, match="unsafe path"):
        lib.upload("project-skeleton", "p.zip",
                   _zip({"PROJECT.md": "#", "../evil": "x"}), by="lead")
    builtin = TemplateLibrary(tmp_path, "globex").download("project-skeleton")
    names = zipfile.ZipFile(io.BytesIO(builtin.data)).namelist()
    assert "PROJECT.md" in names and "20-work/_job-template/job.yaml" in names
    # deterministic: the same bytes twice
    assert builtin.data == TemplateLibrary(tmp_path, "x").download(
        "project-skeleton").data


def test_intake_script_and_style_guide_and_prompt_kinds(tmp_path):
    from orbit8.template_library import Template
    script = Template("s", "Script", "intake-script", 1, "x", ("py",))
    validate(script, "a.py", b"import json, sys\nprint(json.dumps([]))\n")
    with pytest.raises(TemplateError, match="socket"):
        validate(script, "a.py", b"import socket\n")
    with pytest.raises(TemplateError, match="does not parse"):
        validate(script, "a.py", b"def (:\n")
    guide = Template("g", "Guide", "style-guide", 1, "x", ("json",))
    validate(guide, "g.json",
             b'{"metadata": {"source_lang": "zh", "target_lang": "en"},'
             b' "rules": []}')
    with pytest.raises(TemplateError, match="not a valid style guide"):
        validate(guide, "g.json", b"[1, 2")
    prompt = Template("p", "Prompt", "prompt", 1, "x", ("md",))
    with pytest.raises(TemplateError, match="maintained by Orbit8"):
        validate(prompt, "p.md", b"# p")


def test_tenant_id_must_be_a_plain_name(tmp_path):
    for bad in ("../acme", "a/b", ""):
        with pytest.raises(TemplateError):
            TemplateLibrary(tmp_path, bad)


# -------------------------------------------------------------------- API

@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from orbit8.server.app import create_app
    from orbit8.server.runner import JobRunner
    monkeypatch.delenv("ORBIT8_PE_LEADS", raising=False)
    runner = JobRunner(tmp_path / "jobs", dry_run=True)
    return TestClient(create_app(jobs_root=tmp_path / "jobs", runner=runner))


def test_api_list_upload_download_reset(client):
    listed = client.get("/templates").json()
    assert listed["editable"] and len(listed["templates"]) == 21
    r = client.post("/templates/qa-test-plan",
                    files={"file": ("我们的计划.md", io.BytesIO(MD))},
                    data={"note": "v2 for the client"})
    assert r.status_code == 201, r.text
    assert r.json()["current"] == "client"
    d = client.get("/templates/qa-test-plan/download")
    assert d.content == MD and d.headers["x-template-source"] == "client"
    assert "UTF-8''" in d.headers["content-disposition"]
    b = client.get("/templates/qa-test-plan/download?version=builtin")
    assert b.headers["x-template-source"] == "builtin"
    assert client.delete("/templates/qa-test-plan/override").json()[
        "current"] == "builtin"
    assert client.delete("/templates/qa-test-plan/override").status_code == 404


def test_api_refusals(client):
    bad = client.post("/templates/qa-test-plan",
                      files={"file": ("x.md", io.BytesIO(b"nope"))})
    assert bad.status_code == 422 and "title" in bad.json()["detail"]
    assert client.get("/templates/nope").status_code == 404
    # #154: the library is the caller's organization's; a tenant named in
    # the query (even a traversal) is ignored, not obeyed.
    listed = client.get("/templates?tenant_id=../x")
    assert listed.status_code == 200 and listed.json()["tenant_id"] == "default"
    assert client.get("/templates/qa-test-plan/download?version=9"
                      ).status_code == 404


def test_api_only_leads_change_templates(client, monkeypatch):
    # Auth is open in tests and an anonymous user counts as a lead, so
    # stand in a lead rule that says no.
    from orbit8.server import templates_api
    monkeypatch.setattr(templates_api, "is_lead", lambda user: False)
    r = client.post("/templates/qa-test-plan",
                    files={"file": ("x.md", io.BytesIO(MD))})
    assert r.status_code == 403
    assert client.get("/templates/qa-test-plan/download").status_code == 200
    assert client.get("/templates").json()["editable"] is False


_HAN = re.compile(r"[㐀-鿿]")


def test_built_in_templates_read_in_english():
    """The console is English: built-in titles and documents carry no
    Chinese. Style guides keep their Chinese examples (the rules are about
    writing Chinese), intake scripts the Chinese column names they match."""
    for template in load_manifest():
        assert not _HAN.search(template.title), template.title
        assert not _HAN.search(template.path), template.path
        assert template.language == "en", template.id
        if template.kind == "document":
            text = (builtin_dir() / template.path).read_text(encoding="utf-8")
            assert not _HAN.search(text), template.path
