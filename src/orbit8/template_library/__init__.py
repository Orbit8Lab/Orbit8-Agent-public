"""Template library: Orbit8's built-in templates, and each client's own
versions over them (#56).

Built-in templates ship in the package (`builtin/`, listed in
`builtin/manifest.json`), so the deployed agent always has them. A client
(tenant) can upload its own version of any client-editable template; the
newest upload wins until it is reset, and every version is kept:

    <jobs root>/tenants/<tenant>/templates/<id>/
        v1.docx, v2.md, ...      every upload, never overwritten
        history.json             versions, who, when, and which is active

Kinds, and who may change them:

| kind             | built-ins today | client upload                     |
|------------------|-----------------|-----------------------------------|
| document         | 12              | md / docx / xlsx, per template    |
| project-skeleton | 1               | .zip with PROJECT.md              |
| intake-script    | none yet (#63)  | .py, standard-library imports     |
| style-guide      | none yet (#60)  | .json that loads as a StyleGuide  |
| prompt           | none yet (#61)  | refused: prompts are Orbit8-owned |

Tenants never see each other's versions: the tenant id is a path
component, checked to be a plain folder name.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import tempfile
import threading
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple, Union

from ..safe_names import safe_filename_part

KINDS = ("document", "project-skeleton", "intake-script", "style-guide",
         "prompt")
#: Prompts stay Orbit8-owned: versioned and evaluated (#61), never
#: replaced by a client upload.
CLIENT_EDITABLE = frozenset(KINDS) - {"prompt"}

MAX_BYTES = {"document": 10 * 1024 * 1024,
             "project-skeleton": 20 * 1024 * 1024,
             "intake-script": 256 * 1024,
             "style-guide": 2 * 1024 * 1024,
             "prompt": 256 * 1024}
MAX_SKELETON_FILES = 500

MEDIA_TYPES = {
    "md": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet",
    "zip": "application/zip",
    "py": "text/x-python; charset=utf-8",
    "json": "application/json",
}

#: Imports an uploaded intake script may use. It runs in the sandbox
#: regardless (sandbox.py); refusing anything else at upload says so early
#: instead of failing inside a job.
SCRIPT_IMPORTS = frozenset({
    "csv", "collections", "itertools", "json", "math", "re", "string",
    "sys", "unicodedata", "xml", "zipfile", "io", "codecs", "html",
    "dataclasses", "typing", "functools", "operator",
    # the vetted read-only set planned for the intake loop (#63)
    "openpyxl", "xlrd", "yaml", "defusedxml",
    # the sandbox's own helper module (intake_helpers.py)
    "orbit8_read"})

_lock = threading.Lock()


class TemplateError(ValueError):
    """An upload or request refused; the message says why."""


class UnknownTemplate(KeyError):
    pass


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    kind: str
    version: int
    path: str
    formats: Tuple[str, ...]
    stage: Optional[str] = None
    gate: Optional[str] = None
    language: str = "en"
    audience: str = ""
    required: Tuple[str, ...] = ()
    description: str = ""
    #: (source, target) for a style guide; None otherwise.
    pair: Optional[Tuple[str, str]] = None

    @property
    def client_editable(self) -> bool:
        return self.kind in CLIENT_EDITABLE


def builtin_dir() -> Path:
    return Path(__file__).resolve().parent / "builtin"


def load_manifest(root: Optional[Path] = None) -> List[Template]:
    root = Path(root or builtin_dir())
    raw = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    out, seen = [], set()
    for entry in raw["templates"]:
        template = Template(
            id=entry["id"], title=entry["title"], kind=entry["kind"],
            version=int(entry["version"]), path=entry["path"],
            formats=tuple(entry["formats"]), stage=entry.get("stage"),
            gate=entry.get("gate"), language=entry.get("language", "en"),
            audience=entry.get("audience", ""),
            required=tuple(entry.get("required", ())),
            description=entry.get("description", ""),
            pair=tuple(entry["pair"]) if entry.get("pair") else None)
        if template.kind not in KINDS:
            raise ValueError(f"{template.id}: unknown kind {template.kind!r}")
        if template.id in seen:
            raise ValueError(f"duplicate template id {template.id!r}")
        if not (root / template.path).exists():
            raise ValueError(f"{template.id}: {template.path} is missing")
        seen.add(template.id)
        out.append(template)
    return out


# ------------------------------------------------------------ validation

def _ext(filename: str) -> str:
    return PurePosixPath(filename or "").suffix.lower().lstrip(".")


def _zip_members(data: bytes, what: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise TemplateError(f"this is not a valid {what} file") from None


def _check_markdown(template: Template, data: bytes) -> None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise TemplateError("a .md template must be UTF-8 text") from None
    first = next((line for line in text.splitlines() if line.strip()), "")
    if not first.startswith("# "):
        raise TemplateError("a .md template must start with a '# ' title")
    missing = [r for r in template.required if r not in text]
    if missing:
        raise TemplateError("this template must contain: "
                            + ", ".join(repr(m) for m in missing))


def _check_skeleton(template: Template, data: bytes) -> None:
    archive = _zip_members(data, ".zip")
    names = [i.filename for i in archive.infolist() if not i.is_dir()]
    if len(names) > MAX_SKELETON_FILES:
        raise TemplateError(f"a skeleton may hold at most "
                            f"{MAX_SKELETON_FILES} files")
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if path.is_absolute() or ".." in path.parts:
            raise TemplateError(f"unsafe path in the .zip: {info.filename}")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise TemplateError(f"links are not allowed: {info.filename}")
    tops = {PurePosixPath(n).parts[0] for n in names}
    prefix = (tops.pop() + "/") if len(tops) == 1 and not any(
        "/" not in n for n in names) else ""
    for required in template.required:
        if prefix + required not in names:
            raise TemplateError(f"the skeleton must contain {required} at "
                                f"its top level")


def _check_script(data: bytes) -> None:
    try:
        tree = ast.parse(data.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError) as err:
        raise TemplateError(f"the script does not parse: {err}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            roots = [(node.module or "").split(".")[0]]
        else:
            continue
        refused = [r for r in roots if r not in SCRIPT_IMPORTS]
        if refused:
            raise TemplateError(f"import not allowed in an intake script: "
                                f"{', '.join(refused)}")


def _check_style_guide(data: bytes) -> None:
    from ..style_guide import StyleGuide
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "guide.json"
        path.write_bytes(data)
        try:
            StyleGuide.load(path)
        except Exception as err:           # any parse/shape error
            raise TemplateError(f"not a valid style guide: {err}") from None


def validate(template: Template, filename: str, data: bytes) -> str:
    """Refuse an upload that cannot serve as this template; return its
    format (`md`, `docx`, ...)."""
    if not template.client_editable:
        raise TemplateError(f"{template.title} is maintained by Orbit8 and "
                            f"cannot be replaced")
    ext = _ext(filename)
    if ext not in template.formats:
        raise TemplateError(f"{template.title} accepts "
                            f"{', '.join('.' + f for f in template.formats)}"
                            f", not {('.' + ext) if ext else 'this file'}")
    if not data:
        raise TemplateError("the file is empty")
    limit = MAX_BYTES[template.kind]
    if len(data) > limit:
        raise TemplateError(f"the file is larger than {limit // 1024} KB")
    if ext == "md":
        _check_markdown(template, data)
    elif ext == "docx":
        if "word/document.xml" not in _zip_members(data, ".docx").namelist():
            raise TemplateError("this is not a Word (.docx) document")
    elif ext == "xlsx":
        if "xl/workbook.xml" not in _zip_members(data, ".xlsx").namelist():
            raise TemplateError("this is not an Excel (.xlsx) workbook")
    elif ext == "zip":
        _check_skeleton(template, data)
    elif ext == "py":
        _check_script(data)
    elif ext == "json":
        _check_style_guide(data)
    return ext


# -------------------------------------------------------------- library

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _zip_folder(folder: Path) -> bytes:
    """Deterministic: sorted names, fixed timestamps."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(path.relative_to(folder).as_posix(),
                                   date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()


@dataclass
class Download:
    data: bytes
    filename: str
    media_type: str
    source: str                      # builtin | client
    version: int


@dataclass
class _History:
    active: Optional[int] = None
    versions: List[dict] = field(default_factory=list)
    events: List[dict] = field(default_factory=list)


class TemplateLibrary:
    """One tenant's view: built-ins, overridden by that tenant's uploads."""

    def __init__(self, root: Path, tenant_id: str = "default", *,
                 builtin_root: Optional[Path] = None):
        if not tenant_id or safe_filename_part(tenant_id) != tenant_id:
            raise TemplateError(f"invalid tenant id {tenant_id!r}")
        self.tenant_id = tenant_id
        self.builtin_root = Path(builtin_root or builtin_dir())
        self.templates = {t.id: t for t in load_manifest(self.builtin_root)}
        self.dir = Path(root) / "tenants" / tenant_id / "templates"

    # -- reading -------------------------------------------------------

    def get(self, template_id: str) -> Template:
        try:
            return self.templates[template_id]
        except KeyError:
            raise UnknownTemplate(template_id) from None

    def _history(self, template_id: str) -> _History:
        path = self.dir / template_id / "history.json"
        if not path.exists():
            return _History()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _History(active=raw.get("active"),
                        versions=raw.get("versions", []),
                        events=raw.get("events", []))

    def describe(self, template_id: str) -> dict:
        template = self.get(template_id)
        history = self._history(template_id)
        active = next((v for v in history.versions
                       if v["version"] == history.active), None)
        out = {k: v for k, v in asdict(template).items() if k != "path"}
        out["pair"] = list(template.pair) if template.pair else None
        out.update(
            formats=list(template.formats), required=list(template.required),
            client_editable=template.client_editable,
            builtin={"version": template.version,
                     "format": ("zip" if template.kind == "project-skeleton"
                                else _ext(template.path))},
            current=("client" if active else "builtin"),
            override=active,
            history=list(reversed(history.versions)),
            events=list(reversed(history.events)))
        return out

    def list(self) -> List[dict]:
        return [self.describe(t) for t in self.templates]

    def download(self, template_id: str,
                 version: Union[str, int, None] = None) -> Download:
        """`version`: None/"current" (what jobs use), "builtin", or a
        client version number."""
        template = self.get(template_id)
        history = self._history(template_id)
        if version in (None, "", "current"):
            version = history.active if history.active else "builtin"
        if version == "builtin":
            source = self.builtin_root / template.path
            if source.is_dir():
                return Download(_zip_folder(source), f"{template.id}.zip",
                                MEDIA_TYPES["zip"], "builtin",
                                template.version)
            ext = _ext(source.name)
            return Download(source.read_bytes(), source.name,
                            MEDIA_TYPES.get(ext, "application/octet-stream"),
                            "builtin", template.version)
        try:
            number = int(version)
        except (TypeError, ValueError):
            raise TemplateError(f"unknown version {version!r}") from None
        record = next((v for v in history.versions
                       if v["version"] == number), None)
        if record is None:
            raise TemplateError(f"{template_id} has no client version "
                                f"{number}")
        data = (self.dir / template_id / record["file"]).read_bytes()
        return Download(data, record["filename"],
                        MEDIA_TYPES.get(record["format"],
                                        "application/octet-stream"),
                        "client", number)

    # -- writing (a person's explicit action, never automation) --------

    def _save(self, template_id: str, history: _History) -> None:
        folder = self.dir / template_id
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / "history.json.tmp"
        tmp.write_text(json.dumps(asdict(history), ensure_ascii=False,
                                  indent=2), encoding="utf-8")
        tmp.replace(folder / "history.json")

    def upload(self, template_id: str, filename: str, data: bytes, *,
               by: Optional[str], note: str = "") -> dict:
        template = self.get(template_id)
        fmt = validate(template, filename, data)
        with _lock:
            history = self._history(template_id)
            number = max((v["version"] for v in history.versions),
                         default=0) + 1
            folder = self.dir / template_id
            folder.mkdir(parents=True, exist_ok=True)
            stored = f"v{number}.{fmt}"
            (folder / stored).write_bytes(data)     # new name: never overwrites
            record = {
                "version": number, "file": stored, "format": fmt,
                "filename": safe_filename_part(PurePosixPath(filename).name,
                                               fallback=stored),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "by": by, "at": _now(), "note": note.strip()[:500]}
            history.versions.append(record)
            history.active = number
            history.events.append({"action": "upload", "version": number,
                                   "by": by, "at": record["at"]})
            self._save(template_id, history)
        return record

    def reset(self, template_id: str, *, by: Optional[str]) -> bool:
        """Back to the built-in. Client versions stay downloadable.
        False if there was nothing to reset."""
        self.get(template_id)
        with _lock:
            history = self._history(template_id)
            if not history.active:
                return False
            history.events.append({"action": "reset",
                                   "from_version": history.active,
                                   "by": by, "at": _now()})
            history.active = None
            self._save(template_id, history)
        return True

    def restore(self, template_id: str, version: int, *,
                by: Optional[str]) -> dict:
        """Make an earlier client version the current one again."""
        self.get(template_id)
        with _lock:
            history = self._history(template_id)
            record = next((v for v in history.versions
                           if v["version"] == version), None)
            if record is None:
                raise TemplateError(f"{template_id} has no client version "
                                    f"{version}")
            history.active = version
            history.events.append({"action": "restore", "version": version,
                                   "by": by, "at": _now()})
            self._save(template_id, history)
        return record


# ---------------------------------------------------- starter style guides

#: Chinese written in Traditional script. Orbit8's starter guides are for
#: Simplified Chinese (zh-CN), so these get none rather than the wrong one.
_TRADITIONAL = ("zh-tw", "zh-hk", "zh-mo", "zh-hant")


def _lang_matches(guide_lang: str, lang: str) -> bool:
    lang = (lang or "").lower()
    if lang.startswith(_TRADITIONAL):
        return False
    return lang.split("-")[0] == guide_lang.lower().split("-")[0]


def starter_style_guide(source_lang: str, target_lang: str,
                        templates: Optional[List[Template]] = None
                        ) -> Optional[Template]:
    """Orbit8's built-in starter style guide for a language pair, if any.
    `zh` and `zh-CN` match the Chinese guides; Traditional Chinese does not."""
    for template in templates or load_manifest():
        if template.kind == "style-guide" and template.pair and (
                _lang_matches(template.pair[0], source_lang)
                and _lang_matches(template.pair[1], target_lang)):
            return template
    return None


def render_starter_style_guides(folder: Optional[Path] = None) -> dict:
    """The built-in style-guide files, rendered from `style_defaults`
    (the rules the pipeline checks), so the document a client downloads
    and the enforced rules cannot drift. Returns {relative path: text};
    pass `folder` to write them."""
    from ..style_defaults import DEFAULT_GUIDES
    from ..style_guide import render_markdown
    out = {}
    for (src, tgt), guide in DEFAULT_GUIDES.items():
        rel = f"style-guides/{src}-{tgt}.md"
        out[rel] = render_markdown(guide)
        if folder:
            path = Path(folder) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(out[rel], encoding="utf-8")
    return out


def current_template(root: Path, tenant_id: str, template_id: str
                     ) -> Download:
    """What a job should use for `template_id`: the tenant's current
    version if it has one, else the built-in."""
    return TemplateLibrary(root, tenant_id).download(template_id)
