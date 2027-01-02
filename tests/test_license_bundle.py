"""License collection uses actual build dependencies; missing legal files block distribution."""
import importlib.util
from importlib.metadata import version
from pathlib import Path
import shutil
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("license_bundle", ROOT / "packaging/license_bundle.py")
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


@pytest.fixture
def legal_program(tmp_path):
    program = tmp_path / "program"
    internal = program / "_internal"
    for source, destination in bundle.collect_license_data(ROOT) + [(str(ROOT / "packaging/licenses"), "licenses")]:
        source = Path(source)
        target = internal / destination
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        else:
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target / source.name)
    (program / "ZhiXuPDF.exe").write_bytes(b"generated archive entry, never executed")
    return program


def test_collect_real_notices_and_reject_an_incomplete_bundle(legal_program):
    internal = legal_program / "_internal"
    paths = bundle.verify_license_bundle(internal)
    assert "licenses/AGPL-3.0.txt" in paths
    assert {"licenses/PROJECT.txt", "licenses/MIT.txt", "licenses/LICENSE"} <= set(paths)
    assert (internal / "licenses/LICENSE").read_text(encoding="utf-8") == (
        ROOT / "packaging/licenses/AGPL-3.0.txt"
    ).read_text(encoding="utf-8")
    assert "MIT License" in (internal / "licenses/MIT.txt").read_text(encoding="utf-8")
    sources = (internal / "licenses/SOURCES.txt").read_text(encoding="utf-8")
    assert "AGPL-3.0-only" in sources
    assert "mili-tts" in sources and "mili-dictionaries-MIT.txt" in sources
    dictionaries = (internal / "licenses/mili-dictionaries-MIT.txt").read_text(encoding="utf-8")
    assert all(name in dictionaries for name in ("jieba-rs", "Sun Junyi", "mozillazg", "Permission is hereby granted"))
    from pymupdf import mupdf_version
    assert f"PyMuPDF {version('PyMuPDF')}" in sources and f"MuPDF {mupdf_version}" in sources
    (internal / "licenses/AGPL-3.0.txt").unlink()
    with pytest.raises(ValueError, match="AGPL-3.0"):
        bundle.verify_license_bundle(internal)


def test_reject_a_stale_project_license_or_missing_historical_notice(legal_program):
    internal = legal_program / "_internal"
    notices = internal / "licenses"
    original = (notices / "LICENSE").read_bytes()
    shutil.copyfile(notices / "MIT.txt", notices / "LICENSE")
    with pytest.raises(ValueError, match="LICENSE"):
        bundle.verify_license_bundle(internal)
    (notices / "LICENSE").write_bytes(original)
    (notices / "MIT.txt").unlink()
    with pytest.raises(ValueError, match="MIT.txt"):
        bundle.verify_license_bundle(internal)


def test_new_ocr_build_includes_project_grant_and_corresponding_source(tmp_path):
    from app import APP_PROJECT_URL, __version__

    spec = importlib.util.spec_from_file_location("build_ocr", ROOT / "packaging/build_ocr.py")
    ocr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ocr)
    notices = tmp_path / "licenses"
    ocr.collect_project_licenses(notices)
    assert (notices / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    for name in ("MIT.txt", "PROJECT.txt"):
        assert (notices / name).read_bytes() == (ROOT / "packaging/licenses" / name).read_bytes()
    sources = (notices / "SOURCES.txt").read_text(encoding="utf-8")
    assert f"{APP_PROJECT_URL}/releases/tag/v{__version__}" in sources
    assert "AGPL-3.0-only" in sources and "packaging/ocr_worker/" in sources


def test_portable_verifier_rejects_an_archive_missing_a_license(legal_program, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "packaging"))
    spec = importlib.util.spec_from_file_location("verify_portable", ROOT / "packaging/verify_portable.py")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    archive_path = tmp_path / "portable.zip"
    for omit_agpl in (False, True):
        with zipfile.ZipFile(archive_path, "w") as archive:
            for path in legal_program.rglob("*"):
                if path.is_file() and not (omit_agpl and path.name == "AGPL-3.0.txt"):
                    archive.write(path, "ZhiXuPDF-Portable/" + path.relative_to(legal_program).as_posix())
            archive.writestr("ZhiXuPDF-Portable/portable.ini", "[Portable]\nEnabled=true\n")
        if omit_agpl:
            with pytest.raises(AssertionError, match="Missing license"):
                verifier.inspect_archive(archive_path, legal_program / "ZhiXuPDF.exe")
        else:
            verifier.inspect_archive(archive_path, legal_program / "ZhiXuPDF.exe")
