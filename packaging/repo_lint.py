"""Executable repository invariant linter replacing unstructured prose rules.

Run: python packaging/repo_lint.py
Exits 0 when all checks pass, 1 otherwise.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OCR_ONLY_PACKAGES = frozenset({
    "numpy",
    "opencv-python",
    "opencv-python-headless",
    "onnxruntime",
    "rapidocr-onnxruntime",
    "rapidocr",
    "shapely",
    "pyclipper",
})
OCR_ONLY_IMPORTS = frozenset({
    "numpy",
    "cv2",
    "onnxruntime",
    "rapidocr_onnxruntime",
    "rapidocr",
})
BANNED_QT_BINDINGS = frozenset({
    "pyside6",
    "pyside2",
    "pyqt5",
})
BANNED_TRACKED_EXTENSIONS = frozenset({
    ".pdf",
    ".ofd",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".exe",
    ".dll",
    ".pyd",
    ".zip",
    ".7z",
    ".rar",
    ".onnx",
    ".pt",
    ".pth",
    ".safetensors",
    ".key",
    ".pem",
    ".pfx",
    ".p12",
})
CHANGELOG_HEADING_RE = re.compile(
    r"^## v(\d+)\.(\d+)\.(\d+)(?:-([a-z0-9.]+))? · (\d{4}-\d{2}-\d{2})$"
)
CHANGELOG_BULLET_RE = re.compile(r"^- (新增|优化|修复|说明)：")
CHANGELOG_HYPE_RE = re.compile(r"(?:绝不会|精准还原|不卡顿|本会话)")
CHANGELOG_EXACT_MATCH_RE = re.compile(r"完全一致")
CHANGELOG_NEGATION_RE = re.compile(r"(?:不|无法|并非|未)[^，。；;\n]{0,16}完全一致")
CHANGELOG_ISSUE_RE = re.compile(r"(?:^|[\s（(])#\d+|ISSUE-\d+")
CHANGELOG_INTERNAL_RE = re.compile(
    r"\b(?:MainWindow|PdfStore|QWidget|QDialog|ShortcutManager|Workspace|PyQt6|PyMuPDF)\b|\b[a-z_]+\.py\b"
)
PERSONAL_PATH_RE = re.compile(r"(?:[CcDd]:\\Users\\|[Dd]:\\code\\pdf-manage)", re.IGNORECASE)
DOC_EXTENSIONS = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".asciidoc", ".html", ".htm", ".svg"}
DOC_NAMES = {"readme", "changelog", "license", "news", "authors", "contributing", "notice"}
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
ISCC_CALL_RE = re.compile(
    r'(?i)^(?:@|call\s+|&\s+)*(?:"[^"]*[\\/]iscc(?:\.exe)?"'
    r'|"?iscc(?:\.exe)?"?|"?%[A-Z0-9_]*setup_compiler%"?|\$setup_?compiler)(?=\s)(?!\s*=)'
)
ISCC_OUTPUT_OPTION_RE = re.compile(
    r'(?i)\s"?(--output-(?:dir|filename)(?=[=\s"]|$)|[/\-][of])'
)


def check_product_metadata(root: Path = ROOT) -> list[str]:
    """Enforce single source of truth for product name, exe, org, and semver."""
    errors: list[str] = []
    init_path = root / "app" / "__init__.py"
    if not init_path.is_file():
        return ["Missing app/__init__.py"]
    namespace: dict[str, object] = {}
    exec(compile(init_path.read_text(encoding="utf-8-sig"), str(init_path), "exec"), namespace)
    expected = {
        "APP_NAME": "纸序 PDF",
        "APP_SLUG": "ZhiXuPDF",
        "APP_EXE_NAME": "ZhiXuPDF.exe",
        "APP_ORGANIZATION": "PDFManage",
    }
    for key, val in expected.items():
        if namespace.get(key) != val:
            errors.append(f"app/__init__.py: {key} must be {val!r}, got {namespace.get(key)!r}")
    version = str(namespace.get("__version__", ""))
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[a-z0-9.]+)?", version):
        errors.append(f"app/__init__.py: invalid __version__ {version!r}")
    else:
        core_parts = tuple(int(p) for p in version.split("-", 1)[0].split("."))
        if namespace.get("APP_VERSION_PARTS") != core_parts:
            errors.append(
                f"app/__init__.py: APP_VERSION_PARTS {namespace.get('APP_VERSION_PARTS')!r} != {core_parts!r}"
            )
    return errors


def _parse_req_names(path: Path) -> list[tuple[int, str]]:
    names: list[tuple[int, str]] = []
    if not path.is_file():
        return names
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pkg = re.split(r"[<>=!;~\[\s]", line, maxsplit=1)[0].strip().lower()
        if pkg:
            names.append((lineno, pkg))
    return names


def check_base_dependency_isolation(root: Path = ROOT) -> list[str]:
    """Ensure base app never depends on OCR-only packages or second Qt bindings."""
    errors: list[str] = []
    for req_rel in ("requirements.txt", "packaging/requirements-build.txt"):
        req_path = root / req_rel
        for lineno, pkg in _parse_req_names(req_path):
            if pkg in OCR_ONLY_PACKAGES:
                errors.append(f"{req_rel}:{lineno}: OCR-only dependency {pkg!r} forbidden in base requirements")
            if pkg in BANNED_QT_BINDINGS:
                errors.append(f"{req_rel}:{lineno}: competing Qt binding {pkg!r} forbidden (use PyQt6)")
    app_dir = root / "app"
    if app_dir.is_dir():
        for py in sorted(app_dir.rglob("*.py")):
            rel = py.relative_to(root).as_posix()
            in_ocr = "ocr" in py.relative_to(app_dir).parts
            tree = ast.parse(py.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods = [node.module.split(".")[0]]
                for mod in mods:
                    if not in_ocr and mod in OCR_ONLY_IMPORTS:
                        errors.append(f"{rel}:{node.lineno}: OCR-only import {mod!r} outside app/ocr/")
                    if mod.lower() in BANNED_QT_BINDINGS:
                        errors.append(f"{rel}:{node.lineno}: competing Qt binding {mod!r} forbidden (use PyQt6)")
    return errors


def check_tr_usage(root: Path = ROOT) -> list[str]:
    """Reject dynamic/pre-formatted first argument in tr() calls."""
    errors: list[str] = []
    app_dir = root / "app"
    if not app_dir.is_dir():
        return errors
    for py in sorted(app_dir.rglob("*.py")):
        rel = py.relative_to(root).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and node.args
            ):
                arg0 = node.args[0]
                if isinstance(arg0, ast.JoinedStr):
                    errors.append(f"{rel}:{node.lineno}: f-string passed to tr(); use placeholder kwargs")
                elif isinstance(arg0, ast.BinOp) and isinstance(arg0.op, (ast.Add, ast.Mod)):
                    errors.append(f"{rel}:{node.lineno}: concatenated/percent-formatted string passed to tr()")
                elif (
                    isinstance(arg0, ast.Call)
                    and isinstance(arg0.func, ast.Attribute)
                    and arg0.func.attr == "format"
                ):
                    errors.append(f"{rel}:{node.lineno}: .format() result passed to tr(); pass kwargs to tr()")
    return errors


def check_changelog_text(text: str, filename: str = "CHANGELOG.md") -> list[str]:
    """Enforce plain-language v0.7.1+ changelog structure and wording rules."""
    errors: list[str] = []
    in_modern = True
    cur_ver: str | None = None
    prev_sort_key: tuple[int, int, int, int] | None = None
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.strip() == "**未发布**" and prev_sort_key is None:
            cur_ver = "未发布"
            continue
        if line.startswith("## "):
            m = CHANGELOG_HEADING_RE.match(line)
            if not m:
                errors.append(f"{filename}:{lineno}: heading must match '## vX.Y.Z · YYYY-MM-DD', got {line!r}")
                cur_ver = None
                continue
            major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
            prerelease = m.group(4)
            cur_ver = f"{major}.{minor}.{patch}" + (f"-{prerelease}" if prerelease else "")
            # Stable ranks above prerelease of same X.Y.Z
            sort_key = (major, minor, patch, 0 if prerelease else 1)
            if prev_sort_key is not None and sort_key > prev_sort_key:
                errors.append(f"{filename}:{lineno}: version v{cur_ver} is out of newest-to-oldest order")
            prev_sort_key = sort_key
            if (major, minor, patch) < (0, 7, 1):
                in_modern = False
            continue
        if not in_modern or cur_ver is None:
            continue
        if cur_ver == "未发布" and line.strip():
            # 发布时直接复制这段正文。应用会把无分类的标题或段落移到所有分组之前。
            prefix = CHANGELOG_BULLET_RE.match(line)
            if not prefix or not line[prefix.end():].strip():
                errors.append(f"{filename}:{lineno} (未发布): 请使用非空的新增、优化、修复或说明条目")
                continue
        if line.startswith("### "):
            errors.append(f"{filename}:{lineno} (v{cur_ver}): nested ### heading not allowed in modern changelog")
        elif line.startswith("- "):
            if line.startswith("- **"):
                errors.append(f"{filename}:{lineno} (v{cur_ver}): bold promotional bullet prefix not allowed")
            elif not CHANGELOG_BULLET_RE.match(line):
                errors.append(
                    f"{filename}:{lineno} (v{cur_ver}): bullet must start with 新增：/优化：/修复：/说明："
                )
            if CHANGELOG_HYPE_RE.search(line) or (
                CHANGELOG_EXACT_MATCH_RE.search(line) and not CHANGELOG_NEGATION_RE.search(line)
            ):
                errors.append(f"{filename}:{lineno} (v{cur_ver}): forbidden absolute/hype or session-log wording")
            if CHANGELOG_ISSUE_RE.search(line):
                errors.append(f"{filename}:{lineno} (v{cur_ver}): issue number reference forbidden in user changelog")
            if CHANGELOG_INTERNAL_RE.search(line):
                errors.append(f"{filename}:{lineno} (v{cur_ver}): internal symbol/filename forbidden in user changelog")
    return errors


def check_changelog(root: Path = ROOT) -> list[str]:
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return ["Missing CHANGELOG.md"]
    return check_changelog_text(path.read_text(encoding="utf-8-sig"), "CHANGELOG.md")


def check_batch_files(root: Path = ROOT) -> list[str]:
    """Enforce CRLF line endings on root batch scripts."""
    errors: list[str] = []
    for bat in sorted(root.glob("*.bat")):
        raw = bat.read_bytes()
        bare_lf = raw.replace(b"\r\n", b"").count(b"\n")
        if bare_lf > 0:
            errors.append(f"{bat.name}: contains {bare_lf} bare LF line endings; .bat files must use CRLF")
    return errors


def check_installer_contract(root: Path = ROOT) -> list[str]:
    """Enforce the single staging location for installers."""
    errors: list[str] = []
    iss = root / "packaging" / "pdf-manage.iss"
    if iss.is_file():
        txt = iss.read_text(encoding="utf-8-sig")
        setup = "\n".join(re.findall(r"(?ims)^[ \t]*\[Setup\][ \t]*$.*?(?=^[ \t]*\[|\Z)", txt))
        for key, expected in (("OutputDir", r"..\release\.stage"), ("OutputBaseFilename", "ZhiXuPDF-Setup")):
            values = re.findall(rf"(?im)^[ \t]*{key}[ \t]*=[ \t]*(.*)$", setup)
            if [value.strip() for value in values] != [expected]:
                errors.append(f"packaging/pdf-manage.iss: define {key}={expected} once in [Setup]")
        if re.search(r"(?im)^[ \t]*SourceDir[ \t]*=", setup):
            errors.append("packaging/pdf-manage.iss: use the script directory as the base for OutputDir")
    for rel in ("build.bat", ".github/workflows/ocr.yml"):
        p = root / rel
        if not p.is_file():
            continue
        txt = p.read_text(encoding="utf-8-sig")
        for lineno, line in enumerate(txt.splitlines(), 1):
            stripped = line.strip()
            invocation = ISCC_CALL_RE.match(stripped)
            if not invocation:
                continue
            override = ISCC_OUTPUT_OPTION_RE.search(stripped, invocation.end())
            if override:
                errors.append(f"{rel}:{lineno}: ISCC {override[1]} is forbidden; use the [Setup] output settings")
    return errors


def public_text_pattern() -> re.Pattern[str]:
    from app import APP_EDGE_URL

    host = re.escape(urlsplit(APP_EDGE_URL).hostname)
    return re.compile(
        rf"{host}|APP_EDGE_URL|EDGE_UPDATE_APIS|edge_check_url|updates/seen(?:Ever|Day|Week|Month)"
        r"|(?:设备|設備|裝置)\s*(?:占用|使用|活跃|安装|总|總)?的?\s*(?:数(?!据)|數(?!據)|量|计数|统计|統計|台数|个数)"
        r"|统计(?:活跃|在线|安装)?设备|活跃设备|装机量|(?:首次|[日周月])\s*使用标记|[日周月]活(?:统计|用户|数)"
        r"|devices?[\s_-]*(?:(?:usage|occupancy)[\s_-]*)?(?:count|quantity|total|statistics|number)"
        r"|(?:number|count)\s+of\s+(?:active\s+)?devices|active\s+devices|(?:activity|usage)\s+flags",
        re.IGNORECASE,
    )


def check_repo_hygiene(root: Path = ROOT) -> list[str]:
    """Enforce allowlist .gitignore, banned tracked artifacts, and no personal paths."""
    errors: list[str] = []
    gi = root / ".gitignore"
    if gi.is_file():
        gi_lines = [l.strip() for l in gi.read_text(encoding="utf-8-sig").splitlines() if l.strip() and not l.strip().startswith("#")]
        if not gi_lines or gi_lines[0] != "/*":
            errors.append(".gitignore: first non-comment rule must be root deny-by-default '/*'")
        if "!/app/assets/donation.png" in gi_lines:
            errors.append(".gitignore: private app/assets/donation.png must never be allowlisted")
    if (root / ".git").exists():
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=root, text=True, encoding="utf-8")
        restricted = public_text_pattern()
        for rel in filter(None, tracked.split("\0")):
            lower = rel.lower()
            path = Path(lower)
            if (lower == "app/assets/donation.png" or lower.startswith(("data/", "release/"))
                    or path.name == ".env" or path.name.startswith(".env.")
                    or {".agents", ".aws", ".codex"}.intersection(path.parts[:-1])):
                errors.append(f"Tracked private file forbidden: {rel}")
            ext = path.suffix
            if ext in BANNED_TRACKED_EXTENSIONS:
                errors.append(f"Tracked binary/business/secret file forbidden: {rel}")
            if (ext in DOC_EXTENSIONS or path.name in DOC_NAMES) and (root / rel).is_file():
                text = unicodedata.normalize("NFKC", (root / rel).read_text(encoding="utf-8", errors="replace"))
                match = restricted.search(text)
                if match:
                    lineno = text.count("\n", 0, match.start()) + 1
                    errors.append(f"{rel}:{lineno}: remove internal details from public documentation")
            if ext in {".py", ".iss", ".spec", ".bat", ".yml", ".yaml"}:
                p = root / rel
                if p.is_file():
                    txt = p.read_text(encoding="utf-8", errors="replace")
                    for lineno, line in enumerate(txt.splitlines(), 1):
                        if PERSONAL_PATH_RE.search(line):
                            errors.append(f"{rel}:{lineno}: hardcoded personal local path forbidden")
    return errors


def check_markdown_links(root: Path = ROOT) -> list[str]:
    """Verify README mutual header links and that relative doc links resolve."""
    errors: list[str] = []
    en = root / "README.md"
    zh = root / "README.zh-CN.md"
    if en.is_file() and zh.is_file():
        en_head = "\n".join(en.read_text(encoding="utf-8-sig").splitlines()[:15])
        zh_head = "\n".join(zh.read_text(encoding="utf-8-sig").splitlines()[:15])
        if "README.zh-CN.md" not in en_head:
            errors.append("README.md: top header must link to README.zh-CN.md")
        if "README.md" not in zh_head:
            errors.append("README.zh-CN.md: top header must link to README.md")
    md_files = [p for p in (en, zh) if p.is_file()]
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for p in sorted(docs_dir.glob("*.md")):
            # Only check tracked docs if inside git repo, else all docs/*.md
            md_files.append(p)
    tracked_set: set[str] | None = None
    if (root / ".git").exists():
        tracked_set = set(
            subprocess.check_output(["git", "ls-files"], cwd=root, text=True, encoding="utf-8").splitlines()
        )
    for md in md_files:
        rel = md.relative_to(root).as_posix()
        if tracked_set is not None and rel not in tracked_set:
            continue
        text = md.read_text(encoding="utf-8-sig")
        for lineno, line in enumerate(text.splitlines(), 1):
            for target in MD_LINK_RE.findall(line):
                target = target.strip()
                if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                    continue
                clean = target.split("#", 1)[0].strip()
                if not clean:
                    continue
                if "/build/" in clean or clean.startswith(("build/", "../build/")):
                    continue
                resolved = (md.parent / clean).resolve()
                if not resolved.exists():
                    errors.append(f"{rel}:{lineno}: broken relative link -> {target}")
    return errors


def check_shortcut_catalogue(root: Path = ROOT) -> list[str]:
    """Verify shortcut command registry integrity."""
    errors: list[str] = []
    if root.resolve() != ROOT.resolve():
        return errors
    from app.shortcutcommands import COMMANDS, SCOPE_LABELS

    for cmd_id, cmd in COMMANDS.items():
        if cmd.id != cmd_id:
            errors.append(f"app/shortcutcommands.py: key {cmd_id!r} != command.id {cmd.id!r}")
        if cmd.scope not in SCOPE_LABELS and not cmd.scope.startswith("window:"):
            errors.append(f"app/shortcutcommands.py: command {cmd_id!r} has unknown scope {cmd.scope!r}")
        if not cmd.label.strip() or not cmd.category.strip():
            errors.append(f"app/shortcutcommands.py: command {cmd_id!r} has empty label/category")
    return errors


def run_all(root: Path = ROOT) -> list[str]:
    checks = (
        check_product_metadata,
        check_base_dependency_isolation,
        check_tr_usage,
        check_changelog,
        check_batch_files,
        check_installer_contract,
        check_repo_hygiene,
        check_markdown_links,
        check_shortcut_catalogue,
    )
    errors: list[str] = []
    for fn in checks:
        errors.extend(fn(root))
    return errors


def main() -> None:
    errors = run_all(ROOT)
    if errors:
        print(f"repo_lint failed with {len(errors)} error(s):")
        for err in errors:
            print(f"  - {err}")
        raise SystemExit(1)
    print("repo_lint: all checks passed.")


if __name__ == "__main__":
    main()
