"""Executable invariant tests replacing unstructured prose rules."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "packaging") not in sys.path:
    sys.path.insert(0, str(ROOT / "packaging"))

import repo_lint  # noqa: E402
import sync_translations  # noqa: E402


def test_live_repo_invariants_pass():
    errors = repo_lint.run_all(ROOT)
    assert not errors, "Repository invariant violations:\n" + "\n".join(errors)


def test_translation_catalogues_and_tr_ast_checks():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "packaging" / "sync_translations.py"), "--check", "--require-complete"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"sync_translations failed:\n{proc.stdout}\n{proc.stderr}"


def test_linter_rejects_ocr_deps_in_base_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text("PyQt6>=6.6.0\nnumpy==2.0.0\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("import cv2\nimport PySide6\n", encoding="utf-8")
    errors = repo_lint.check_base_dependency_isolation(tmp_path)
    assert any("numpy" in e for e in errors)
    assert any("cv2" in e for e in errors)
    assert any("PySide6" in e for e in errors)


def test_linter_allows_ocr_imports_under_app_ocr(tmp_path):
    (tmp_path / "requirements.txt").write_text("PyQt6>=6.6.0\n", encoding="utf-8")
    (tmp_path / "app" / "ocr").mkdir(parents=True)
    (tmp_path / "app" / "ocr" / "worker.py").write_text("import numpy\nimport cv2\n", encoding="utf-8")
    assert repo_lint.check_base_dependency_isolation(tmp_path) == []


def test_linter_rejects_dynamic_tr_calls(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "bad.py").write_text(
        'from app.i18n import tr\n'
        'a = tr(f"已选 {1} 页")\n'
        'b = tr("已选 " + "页")\n'
        'c = tr("已选 {p0} 页".format(p0=1))\n'
        'd = tr("已选 {p0} 页", p0=1)\n',
        encoding="utf-8",
    )
    errors = repo_lint.check_tr_usage(tmp_path)
    assert len(errors) == 3
    assert any("f-string" in e for e in errors)
    assert any("concatenated" in e for e in errors)
    assert any(".format()" in e for e in errors)


def test_linter_enforces_changelog_rules():
    good = (
        "# 更新记录\n\n"
        "## v1.4.0 · 2026-12-07\n\n"
        "- 新增：支持在页面工具中检测并移除空白页，结果另存为新副本。\n"
        "- 说明：扫描页建议先检查结果，不保证与原稿完全一致。\n\n"
        "## v1.3.3 · 2026-12-04\n\n"
        "- 修复：修复某处显示偏移的问题。\n"
    )
    assert repo_lint.check_changelog_text(good) == []

    bad = (
        "# 更新记录\n\n"
        "## v1.3.0 · 2026-12-01\n\n"
        "### 内部改动\n"
        "- **重磅升级**：精准还原排版，绝不会出错（见 #99，本会话修改了 MainWindow 和 ui.py）。\n"
        "- 少了前缀的条目。\n\n"
        "## v1.4.0 · 2026-12-07\n\n"
        "- 新增：顺序颠倒的版本。\n"
    )
    errors = repo_lint.check_changelog_text(bad)
    assert any("nested ###" in e for e in errors)
    assert any("bold promotional" in e for e in errors)
    assert any("forbidden absolute/hype" in e for e in errors)
    assert any("issue number" in e for e in errors)
    assert any("internal symbol" in e for e in errors)
    assert any("bullet must start with" in e for e in errors)
    assert any("out of newest-to-oldest order" in e for e in errors)


def test_linter_rejects_lf_batch_file(tmp_path):
    (tmp_path / "build.bat").write_bytes(b"@echo off\npython -m app\n")
    errors = repo_lint.check_batch_files(tmp_path)
    assert len(errors) == 1 and "CRLF" in errors[0]


@pytest.mark.parametrize(("flag", "option"), [
    ("/FCustomName", "/F"), ("/OTemp", "/O"),
    ("-oTemp", "-o"), ("--output-filename=CustomName", "--output-filename"),
])
def test_linter_rejects_iscc_overrides(tmp_path, flag, option):
    (tmp_path / "build.bat").write_bytes(f'ISCC.exe "{flag}" packaging\\pdf-manage.iss\r\n'.encode())
    errors = repo_lint.check_installer_contract(tmp_path)
    assert len(errors) == 1 and option in errors[0]


def test_iscc_checks_invocation_without_flagging_compiler_discovery(tmp_path):
    workflow = tmp_path / ".github" / "workflows" / "ocr.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        '  $setupCompiler = (Get-Command ISCC.exe | Select-Object -First 1)\n'
        '  & $setupCompiler "--output-dir=elsewhere" packaging/pdf-manage.iss\n',
        encoding="utf-8",
    )
    errors = repo_lint.check_installer_contract(tmp_path)
    assert len(errors) == 1 and "ocr.yml:2" in errors[0] and "--output-dir" in errors[0]


def test_linter_checks_effective_iss_settings(tmp_path):
    packaging = tmp_path / "packaging"
    packaging.mkdir()
    iss = packaging / "pdf-manage.iss"
    iss.write_text(
        "[Setup]\n; OutputDir=..\\dist-installer\nOutputDir=elsewhere\n"
        "OutputBaseFilename=ZhiXuPDF-Setup\nSourceDir=elsewhere\n[Setup]\nOutputBaseFilename=elsewhere\n",
        encoding="utf-8",
    )
    errors = repo_lint.check_installer_contract(tmp_path)
    assert len(errors) == 3
    assert "OutputDir" in errors[0] and "OutputBaseFilename" in errors[1] and "base" in errors[2]


def test_missing_language_catalogue_is_reported(tmp_path):
    from app.i18n import LANGUAGES

    paths = [tmp_path / f"{language}.json" for language in LANGUAGES if language != "fr"]
    assert sync_translations.missing_catalogues(paths) == ["fr"]


def test_linter_rejects_tracked_local_files_even_when_force_added(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    paths = ["Data/状态.json", ".env.local", ".codex/配置.json", "资料.PDF"]
    for relative in paths:
        file = tmp_path / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    subprocess.run(["git", "add", "-f", "--", *paths], cwd=tmp_path, check=True)
    errors = repo_lint.check_repo_hygiene(tmp_path)
    assert len(errors) == len(paths)
    assert all(any(path in error for error in errors) for path in paths)
