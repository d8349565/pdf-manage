"""File safety tests use generated documents and deterministic OCR lines."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess
import zipfile

import pymupdf as p
import pytest

from app import __version__
from app.ocr.contracts import OCROptions, OCRLine, OCRError
from app.ocr.model_manager import MODEL_NAMES, install_runtime, relocate_runtime, safe_member, validate_runtime
from app.ocr.service import _render_dpi, _sparse_line_chunks, retry_sparse_lines, run_ocr
from app.ocr.tiles import MAX_TILES, merge_tiles, tile_lines, tile_plan
from app.output import OperationCancelled


def make_runtime(root):
    files = {}
    for name in ('runtime/ZhiXuOCR.exe', *(f'models/{name}' for name in MODEL_NAMES)):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'test-only-not-executable')
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = dict(protocol=1, platform='win_amd64', app_series='0.5',
                    rapidocr='3.9.2', onnxruntime='1.23.2', files=files)
    (root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return root


def test_compatible_runtime_is_independent_of_main_program_version(tmp_path,monkeypatch):
    runtime=make_runtime(tmp_path/'legacy-package')
    manifest_path=runtime/'manifest.json'
    manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
    manifest['app_series']='0.9'
    manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
    before=manifest_path.read_bytes()
    monkeypatch.setattr('app.__version__','99.99.99')
    resolved,checked=validate_runtime(runtime)
    assert resolved==runtime.resolve() and checked['app_series']=='0.9'
    assert manifest_path.read_bytes()==before


def test_install_supports_chinese_archive_and_directory_names(tmp_path):
    source = make_runtime(tmp_path / 'source')
    archive = tmp_path / '文字识别 OCR 包.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        for path in source.rglob('*'):
            if path.is_file():
                bundle.write(path, path.relative_to(source).as_posix())
    target = tmp_path / '中文 安装目录' / 'ocr'
    before = archive.read_bytes()
    install_runtime(archive, directory=target)
    assert validate_runtime(target)[0] == target.resolve()
    assert archive.read_bytes() == before


@pytest.mark.skipif(os.name != 'nt', reason='Windows path-length compatibility')
def test_long_install_path_is_reported_before_replacing_existing_components(tmp_path):
    source = make_runtime(tmp_path / 'source')
    archive = tmp_path / 'package.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        for path in source.rglob('*'):
            if path.is_file():
                bundle.write(path, path.relative_to(source).as_posix())
    target = tmp_path / ('a' * max(1, 210 - len(str(tmp_path)))) / 'ocr'
    target.mkdir(parents=True)
    (target / 'keep.txt').write_text('previous installation')
    copied = []
    with pytest.raises(OCRError, match='路径过长'):
        install_runtime(archive, directory=target, progress=lambda *args: copied.append(args))
    assert not copied
    assert (target / 'keep.txt').read_text() == 'previous installation'
    assert not list(target.parent.glob('.ocr-install-*'))
    assert not list(target.parent.glob('.ocr-backup-*'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows path-length compatibility')
def test_long_relocation_path_preserves_original_components(tmp_path):
    source = make_runtime(tmp_path / 'source')
    target = tmp_path / ('a' * max(1, 210 - len(str(tmp_path)))) / 'ocr'
    with pytest.raises(OCRError, match='路径过长'):
        relocate_runtime(source, target)
    assert validate_runtime(source)[0] == source.resolve()
    assert not target.exists()
    assert not list(target.parent.glob('.ocr-install-*'))


def test_invalid_download_has_an_actionable_install_error(tmp_path):
    archive = tmp_path / 'OCR 包.zip'
    archive.write_bytes(b'incomplete download')
    target = tmp_path / 'installed'
    with pytest.raises(OCRError, match='下载不完整'):
        install_runtime(archive, directory=target)
    assert archive.read_bytes() == b'incomplete download'
    assert not target.exists()
    assert not list(tmp_path.glob('.ocr-install-*'))


def test_install_error_includes_the_system_reason_and_location(tmp_path, monkeypatch):
    target = tmp_path / 'installed'
    target.mkdir()
    (target / 'keep.txt').write_text('previous installation')
    original = Path.mkdir
    def denied(self, *args, **kwargs):
        if self == target.parent:
            raise PermissionError('directory access denied')
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'mkdir', denied)
    with pytest.raises(OCRError) as error:
        install_runtime(tmp_path / 'package.zip', directory=target)
    assert str(target) in str(error.value) and 'directory access denied' in str(error.value)
    assert (target / 'keep.txt').read_text() == 'previous installation'


def test_install_retries_transient_windows_directory_lock(tmp_path,monkeypatch):
    source=make_runtime(tmp_path/'package'); archive=tmp_path/'package.zip'
    with zipfile.ZipFile(archive,'w') as bundle:
        for path in source.rglob('*'):
            if path.is_file():bundle.write(path,path.relative_to(source).as_posix())
    target=tmp_path/'installed'; original=Path.rename; attempts=[]
    def locked(self,destination):
        if self.name.startswith('.ocr-install-') and len(attempts)<2:
            attempts.append(1)
            raise PermissionError('Temporary directory lock')
        return original(self,destination)
    monkeypatch.setattr(Path,'rename',locked)
    monkeypatch.setattr('app.ocr.model_manager.time.sleep',lambda seconds:None)
    install_runtime(archive,directory=target)
    validate_runtime(target)
    assert len(attempts)==2 and not list(tmp_path.glob('.ocr-install-*'))


def test_cancel_during_install_commit_restores_previous_directory(tmp_path,monkeypatch):
    source=make_runtime(tmp_path/'package'); archive=tmp_path/'package.zip'
    with zipfile.ZipFile(archive,'w') as bundle:
        for path in source.rglob('*'):
            if path.is_file():bundle.write(path,path.relative_to(source).as_posix())
    target=make_runtime(tmp_path/'installed'); (target/'previous.txt').write_bytes(b'preserve')
    cancelled=[False]; original=Path.rename
    def locked(self,destination):
        if self.name.startswith('.ocr-install-'):
            cancelled[0]=True
            raise PermissionError('Temporary directory lock')
        return original(self,destination)
    monkeypatch.setattr(Path,'rename',locked)
    monkeypatch.setattr('app.ocr.model_manager.time.sleep',lambda seconds:None)
    with pytest.raises(OperationCancelled):
        install_runtime(archive,directory=target,cancel=lambda:cancelled[0])
    assert (target/'previous.txt').read_bytes()==b'preserve'
    assert not list(tmp_path.glob('.ocr-install-*')) and not list(tmp_path.glob('.ocr-backup-*'))


def make_pdf(path, *, password=None, permissions=4095, signature=False):
    with p.open() as doc:
        doc.new_page()
        doc.new_page().insert_text((60, 80), 'Existing searchable electronic text')
        if signature == 'unknown':
            field = doc.get_new_xref()
            doc.update_object(field, '<< /FT /Sig /V (unsupported) >>')
        elif signature:
            sig = doc.get_new_xref()
            doc.update_object(sig, '<< /Type /Sig /ByteRange [0 1 2 3] /Contents <11223344> >>')
            doc.xref_set_key(doc.pdf_catalog(), 'Perms', f'<< /DocMDP {sig} 0 R >>')
        doc.set_toc([[1, 'Synthetic bookmark', 1]])
        doc[0].add_text_annot((30, 30), 'Preserve this annotation')
        doc[0].insert_link({'kind': p.LINK_URI, 'from': p.Rect(20, 150, 150, 170), 'uri': 'https://example.com'})
        doc.set_page_labels([dict(startpage=0, style='D', prefix='Page-')])
        options = dict(encryption=p.PDF_ENCRYPT_AES_256, user_pw=password,
                       owner_pw='owner-test', permissions=permissions) if password else {}
        doc.save(path, **options)


class DeterministicEngine:
    closed = False
    fail = False
    def __init__(self, root, cancel=None):
        self.cancel = cancel
    def recognize(self, image, index):
        if self.fail:
            raise OCRError('合成单页失败')
        return [OCRLine('中文预算 12345.67', (100, 100, 550, 145),
                        (100, 100, 550, 100, 550, 145, 100, 145), .99, index)]
    def close(self):
        type(self).closed = True


def test_cancel_closes_image_reader_before_removing_scratch(job, monkeypatch):
    source, target, options = job
    cancelled = [False]
    class LockedReader(DeterministicEngine):
        stream = None
        def recognize(self, image, index):
            self.stream = Path(image).open('rb')
            cancelled[0] = True
            return super().recognize(image, index)
        def close(self):
            if self.stream:
                self.stream.close()
    monkeypatch.setattr('app.ocr.service.OCREngine', LockedReader)
    with pytest.raises(OperationCancelled):
        run_ocr(source, target, [0], options, cancel_check=lambda: cancelled[0])
    assert not target.exists()


@pytest.fixture
def job(tmp_path, monkeypatch):
    runtime = make_runtime(tmp_path / 'runtime')
    # Keep the document folder separate from the OCR runtime and task cache.
    documents = tmp_path / 'documents'
    documents.mkdir()
    source = documents / 'source.pdf'
    make_pdf(source)
    monkeypatch.setattr('app.ocr.service.OCREngine', DeterministicEngine)
    monkeypatch.setattr(DeterministicEngine, 'fail', False)
    monkeypatch.setattr(DeterministicEngine, 'closed', False)
    return source, documents / 'output.pdf', OCROptions(runtime_dir=str(runtime))


def test_oversized_scan_scales_only_temporary_renders_and_keeps_text_in_place(job, monkeypatch):
    _, output, options = job
    source = output.with_name('large-scan.pdf')
    with p.open() as doc:
        page = doc.new_page(width=270, height=360)
        image = p.Pixmap(p.csRGB, p.IRect(0, 0, 3, 4))
        image.clear_with(220)
        page.insert_image(page.rect, pixmap=image)
        page.set_rotation(90)
        doc.new_page(width=216, height=252)
        doc.new_page(width=1200, height=1600)  # Unselected, still checked on save.
        doc.save(source)
    before = source.read_bytes()
    # Exercise the same pixel limit with small allocations, including the 72 DPI checks.
    monkeypatch.setattr('app.ocr.service.MAX_PIXELS', 480_000)
    renders = []
    get_pixmap = p.Page.get_pixmap

    def record_render(page, **kwargs):
        pix = get_pixmap(page, **kwargs)
        renders.append((page.number, kwargs.get('annots', True), pix.width, pix.height))
        return pix

    monkeypatch.setattr(p.Page, 'get_pixmap', record_render)
    result = run_ocr(source, output, [0, 1], options)
    assert not result.failed_pages
    assert result.processed_pages == (0, 1)
    assert source.read_bytes() == before
    assert all(0 < w * h <= 480_000 for _, _, w, h in renders)
    assert [(w, h) for _, annots, w, h in renders if not annots] == [(800, 600), (600, 700)]
    assert sum(index == 2 for index, *_ in renders) == 2
    with p.open(output) as doc:
        page = doc[0]
        assert page.rotation == 90 and page.rect == p.Rect(0, 0, 360, 270)
        # A moderately oversized page still uses one image, at 160 DPI, in visible orientation.
        hit = page.search_for('中文预算')[0] * page.rotation_matrix
        assert hit.x0 == pytest.approx(45, abs=1) and hit.y0 == pytest.approx(45, abs=1)
        assert doc[1].search_for('中文预算')[0].x0 == pytest.approx(36, abs=1)


@pytest.mark.parametrize('preserve', [False, True])
def test_tiled_scan_keeps_seam_text_once_and_repeated_values_in_other_cells(job, monkeypatch, preserve):
    _, output, options = job
    source = output.with_name('tiled.pdf')
    with p.open() as doc:
        page = doc.new_page(width=432, height=432)
        page.set_rotation(90)
        doc.save(source)
    monkeypatch.setattr('app.ocr.service.MAX_PIXELS', 810_000)
    get_pixmap = p.Page.get_pixmap
    tiles = []

    def record_render(page, **kwargs):
        pix = get_pixmap(page, **kwargs)
        assert pix.width * pix.height <= 810_000
        if not kwargs.get('annots', True):
            tiles.append((pix.xres, p.IRect(pix.irect)))
        return pix

    def recognize(self, image, index, *, word_boxes=True):
        assert word_boxes != preserve
        _, bounds = tiles[-1]
        lines = []
        for x, y in [(600, 600), (980, 940)]:
            if bounds.contains(p.IRect(x - 60, y - 14, x + 60, y + 14)):
                # A few pixels of detector jitter on either side of a four-way seam.
                left = x - 60 - bounds.x0 + (1 if bounds.x0 else -1)
                top = y - 14 - bounds.y0 + (1 if bounds.y0 else -1)
                right, bottom = left + 120, top + 28
                lines.append(OCRLine('123.45', (left, top, right, bottom),
                                     (left, top, right, top, right, bottom, left, bottom), .99, index))
        return lines

    monkeypatch.setattr(p.Page, 'get_pixmap', record_render)
    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    progress = []
    result = run_ocr(source, output, [0], replace(options, preserve_line_text=preserve),
                     lambda done, total, msg: progress.append((done, total)))
    assert result.processed_pages == (0,) and not result.failed_pages
    assert len(tiles) == 4 and all(dpi == 200 for dpi, _ in tiles)
    assert [done for done, total in progress if total == 4] == [0, 1, 2, 3, 4]
    with p.open(output) as doc:
        assert doc[0].rotation == 90
        hits = doc[0].search_for('123.45')
        assert len(hits) == 2
        visible = [hit * doc[0].rotation_matrix for hit in hits]
        assert p.Point(216, 216) in visible[0] and p.Point(352.8, 338.4) in visible[1]
        assert len(doc[0].get_texttrace()) == 2


@pytest.mark.parametrize('rotation', [90, 180, 270])
def test_rotated_scan_ocr_preserves_upright_reading_order_on_export(job, monkeypatch, rotation):
    from app.documentlayout import prepare_export_page

    _, output, options = job
    source = output.with_name(f'rot-{rotation}.pdf')
    with p.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.set_rotation(rotation)
        doc.save(source)

    def recognize(self, image, index, *, word_boxes=True):
        return [
            OCRLine('第一行标题', (40, 40, 220, 70), (40, 40, 220, 40, 220, 70, 40, 70), .99, index),
            OCRLine('第二行正文', (40, 120, 220, 150), (40, 120, 220, 120, 220, 150, 40, 150), .99, index),
        ]

    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    result = run_ocr(source, output, [0], replace(options, preserve_line_text=True))
    assert not result.failed_pages and result.processed_pages == (0,)
    with p.open(output) as doc:
        page = doc[0]
        assert page.rotation == rotation
        prepare_export_page(page)
        assert page.rotation == 0
        lines = [line for block in page.get_text('dict')['blocks'] for line in block.get('lines', ())]
        lines.sort(key=lambda item: item['bbox'][1])
        texts = [''.join(s['text'] for s in line['spans']).strip() for line in lines]
        assert texts == ['第一行标题', '第二行正文']
        assert all(line['dir'][0] > .99 and abs(line['dir'][1]) < .05 for line in lines)


@pytest.mark.parametrize('cancel', [True, False])
def test_interrupted_tile_never_commits_partial_text(job, monkeypatch, cancel):
    source, output, options = job
    before = source.read_bytes()
    monkeypatch.setattr('app.ocr.service._can_parallelize', lambda: False)
    monkeypatch.setattr('app.ocr.service.MAX_PIXELS', 1_000_000)
    calls = []

    def recognize(self, image, index):
        calls.append(index)
        if len(calls) == 2:
            raise OCRError('分块识别失败')
        return [OCRLine('PART', (50, 20, 160, 50), (50, 20, 160, 20, 160, 50, 50, 50), .99, index)]

    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    with pytest.raises(OperationCancelled if cancel else OCRError):
        run_ocr(source, output, [0], options, cancel_check=lambda: cancel and bool(calls))
    assert len(calls) == (1 if cancel else 2) and DeterministicEngine.closed
    assert source.read_bytes() == before and not output.exists()


@pytest.mark.parametrize('second', ['ready', 'unavailable', 'cancel', 'failure'])
def test_two_tile_readers_use_separate_files_and_close_before_cleanup(job, monkeypatch, second):
    from threading import Barrier

    source, output, options = job
    readers = []
    ready = Barrier(2, timeout=5)

    class Reader(DeterministicEngine):
        def __init__(self, root, cancel=None):
            super().__init__(root, cancel)
            if readers and second == 'unavailable':
                raise OCRError('辅助进程启动失败')
            self.paths = set()
            readers.append(self)

        def recognize(self, image, index):
            if not self.paths and second != 'unavailable':
                ready.wait()
            self.paths.add(Path(image))
            if self is readers[-1] and second == 'cancel':
                raise OperationCancelled()
            if self is readers[-1] and second == 'failure':
                raise OCRError('分块识别失败')
            return super().recognize(image, index)

        def close(self):
            self.closed = all(path.exists() for path in self.paths)

    monkeypatch.setattr('app.ocr.service.MAX_PIXELS', 1_000_000)
    monkeypatch.setattr('app.ocr.service._can_parallelize', lambda: True)
    monkeypatch.setattr('app.ocr.service.OCREngine', Reader)
    if second in ('failure', 'cancel'):
        with pytest.raises(OCRError if second == 'failure' else OperationCancelled):
            run_ocr(source, output, [0], options)
        assert not output.exists()
    else:
        result = run_ocr(source, output, [0], options)
        assert result.processed_pages == (0,) and not result.failed_pages
    assert len(readers) == (1 if second == 'unavailable' else 2)
    assert all(reader.closed and len(reader.paths) == 1 for reader in readers)
    paths = set.union(*(reader.paths for reader in readers))
    assert len(paths) == len(readers) and not any(path.exists() for path in paths)


@pytest.mark.parametrize('split', [False, True])
def test_tiled_parentheses_require_visible_full_width_spacing(split):
    from app.ocr.spacing import refine_spacing

    # A tile away from the page origin, with a narrow pair around one glyph.
    tile = p.Pixmap(p.csRGB, p.IRect(300, 400, 500, 460))
    for gap, expected in [(20, '重量（吨）'), (4, '重量(吨)')]:
        tile.clear_with(255)
        end = 386 + gap
        for x, width in [(310, 36), (350, 36), (end, 10), (end+14, 36), (end+54, 10)]:
            tile.set_rect(p.IRect(x, 410, x+width, 450), (0, 0, 0))
        if split:
            # Separate left and right radicals of one glyph.
            tile.set_rect(p.IRect(end+26, 410, end+28, 450), (255, 255, 255))
        line = OCRLine('重量(吨)', (10, 8, 180, 52), (10, 8, 180, 8, 180, 52, 10, 52), .9, 0)
        assert next(refine_spacing(tile, [line])).text == expected
        other = replace(line, text='A1(2)')
        assert next(refine_spacing(tile, [other])) == other


def test_tiled_code_spacing_preserves_characters_and_needs_ink():
    from app.ocr.spacing import refine_spacing

    pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 160, 60))
    pix.clear_with(255)
    line = OCRLine('ID12', (10, 8, 150, 52), (10, 8, 150, 8, 150, 52, 10, 52), .9, 0)
    assert next(refine_spacing(pix, [line])) == line
    for x in (15, 45, 89, 119):
        pix.set_rect(p.IRect(x, 10, x+24, 50), (0, 0, 0))
    assert next(refine_spacing(pix, [line])).text == 'ID 12'
    assert next(refine_spacing(pix, [replace(line, text='1.25')])).text == '1.25'


def test_ocr_dpi_counts_rounded_pixel_bounds():
    assert _render_dpi(p.Rect(0, 0, 1800, 2880), 200) == 200  # Exactly 5000 × 8000.
    assert _render_dpi(p.Rect(0, 0, 1800.03, 2879.95), 200) == 199  # Would be 5001 × 8000.


def test_tile_plan_bounds_work_and_keeps_page_edges():
    rect = p.Rect(0, 0, 14400.1, 12700.2)
    dpi, bounds, clips, overlap = tile_plan(rect, 200, 40_000_000)
    assert _render_dpi(rect, 200) < dpi < 200
    assert 1 < len(clips) <= MAX_TILES
    matrix = p.Matrix(dpi / 72, dpi / 72)
    rendered = [(clip * matrix).irect for clip in clips]
    assert all(0 < box.width * box.height <= 40_000_000 for box in rendered)
    assert (rendered[0] & rendered[1]).width >= overlap - 1
    assert rendered[0].tl == bounds.tl and rendered[-1].br == bounds.br


def test_overlapping_tiles_keep_one_intact_number_without_joining_columns():
    def digits(text, x):
        return [OCRLine(ch, (a, 20, a + 12, 50), (a, 20, a + 12, 20, a + 12, 50, a, 50),
                        .99, 0, word_box=True) for i, ch in enumerate(text) for a in [x + 13 * i]]

    bounds = p.IRect(0, 0, 600, 100)
    left = tile_lines(digits('2026-0', 221), p.IRect(0, 0, 300, 100), bounds, 160)
    right = tile_lines(digits('2026-08-05', 80) + digits('300', 240),
                       p.IRect(140, 0, 600, 100), bounds, 160)
    merged = merge_tiles([*left, *right])
    assert [line.text for line in merged] == ['2026-08-05', '300']
    assert merged[0].polygon == (220, 20, 349, 20, 349, 50, 220, 50)


@pytest.mark.parametrize('rect', [p.Rect(), p.Rect(0, 0, 500_000, 500_000)])
def test_ocr_rejects_invalid_pages_or_those_over_budget_even_at_one_dpi(rect):
    with pytest.raises(OCRError, match='页面尺寸'):
        _render_dpi(rect, 200)


@pytest.mark.parametrize('signed', [False, True])
def test_output_retains_source_structure_and_search(job, signed):
    from app.pdfstructure import signature_state
    source, output, options = job
    if signed:
        source.unlink()
        make_pdf(source, signature=True)
    before = source.read_bytes()
    result = run_ocr(source, output, [0, 1], options)
    assert result.processed_pages == (0,) and result.skipped_pages == (1,)
    assert not result.failed_pages and DeterministicEngine.closed
    assert set(source.parent.iterdir()) == {source, output}
    assert source.read_bytes() == before
    with p.open(source) as original, p.open(output) as generated:
        assert signature_state(generated) == 'none'
        assert '中文预算' in generated[0].get_text()
        assert generated[0].search_for('12345.67')
        assert original.get_toc() == generated.get_toc()
        assert original.get_page_labels() == generated.get_page_labels()
        assert len(list(generated[0].annots())) == 1
        assert generated[0].get_links()[0]['uri'] == 'https://example.com'
        assert original[0].get_pixmap().samples == generated[0].get_pixmap().samples


def test_cancellation_before_commit_removes_temporary_files(job):
    source, output, options = job
    cancelled = False
    def progress(current, total, message):
        nonlocal cancelled
        if current == total == 2:
            cancelled = True
    with pytest.raises(OperationCancelled):
        run_ocr(source, output, [0, 1], options, progress, lambda: cancelled)
    assert set(source.parent.iterdir()) == {source}
    assert DeterministicEngine.closed


def test_never_overwrites_source_existing_target_or_alias(job):
    source, output, options = job
    with pytest.raises(OCRError, match='原 PDF'):
        run_ocr(source, source, [0], options)
    output.write_bytes(b'existing-file')
    with pytest.raises(OCRError, match='已存在'):
        run_ocr(source, output, [0], options)
    assert output.read_bytes() == b'existing-file'


def test_target_created_during_processing_is_retained(job):
    source, output, options = job
    def progress(current, total, message):
        if current == total == 2:
            output.write_bytes(b'created-concurrently')
    with pytest.raises(OCRError):
        run_ocr(source, output, [0, 1], options, progress)
    assert output.read_bytes() == b'created-concurrently'
    assert not list(output.parent.glob('.zhixu-ocr-*'))


def test_single_page_failure_continues(job, monkeypatch):
    source, output, options = job
    def recognize(self, image, index):
        if index == 0:
            raise OCRError('合成单页失败')
        return [OCRLine('第二页新文字', (100, 300, 550, 345),
                        (100, 300, 550, 300, 550, 345, 100, 345), .99, index)]
    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    result = run_ocr(source, output, [0, 1], replace(options, skip_existing_text=False))
    assert result.processed_pages == (1,) and result.failed_pages == ((0, '合成单页失败'),)
    with p.open(output) as doc:
        assert not doc[0].get_text().strip()
        assert '第二页新文字' in doc[1].get_text()


def test_missing_glyphs_keep_entire_search_layer_after_save(job, monkeypatch):
    source, output, options = job
    texts = ('甲☑𠮷乙', '金额 ✔ 123.45')

    def recognize(self, image, index):
        return [OCRLine(text, (100, y, 550, y + 45),
                        (100, y, 550, y, 550, y + 45, 100, y + 45), .99, index)
                for text, y in [('正常文字', 100), (texts[index], 300)]]

    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    result = run_ocr(source, output, [0, 1], replace(options, skip_existing_text=False))
    assert result.processed_pages == (0, 1) and not result.failed_pages
    with p.open(source) as original, p.open(output) as saved:
        for page, text in zip(saved, texts):
            assert page.search_for('正常文字')
            assert text in page.get_text() and page.search_for(text)
            assert page.get_pixmap().samples == original[page.number].get_pixmap().samples


def test_verification_reuses_page_and_reports_checked_pages(job, monkeypatch):
    source, output, options = job
    searches, progress = [], []
    search = p.Page.search_for

    def record_search(page, text, **kwargs):
        searches.append((text, kwargs.get('textpage')))
        return search(page, text, **kwargs)

    def recognize(self, image, index):
        return [OCRLine(text, (100, y, 550, y + 45),
                        (100, y, 550, y, 550, y + 45, 100, y + 45), .99, index)
                for text, y in [('项目', 100), ('编号', 200), ('项目', 300)]]

    monkeypatch.setattr(DeterministicEngine, 'recognize', recognize)
    monkeypatch.setattr(p.Page, 'search_for', record_search)
    run_ocr(source, output, [0], options, lambda *args: progress.append(args))
    assert [text for text, _ in searches] == ['项目', '编号']
    assert searches[0][1] is not None and searches[1][1] is searches[0][1]
    assert progress[-3:] == [(0, 2, '正在校验第 1 页'), (1, 2, '正在校验第 2 页'), (2, 2, '已完成校验')]


def test_cancel_during_output_verification_does_not_publish(job):
    source, output, options = job
    cancelled = False
    def progress(current, total, message):
        nonlocal cancelled
        if '正在校验第' in message:
            cancelled = True
    with pytest.raises(OperationCancelled):
        run_ocr(source, output, [0], options, progress, lambda: cancelled)
    assert set(source.parent.iterdir()) == {source}


def test_all_failed_pages_produce_no_final_pdf(job, monkeypatch):
    source, output, options = job
    monkeypatch.setattr(DeterministicEngine, 'fail', True)
    with pytest.raises(OCRError, match='未生成'):
        run_ocr(source, output, [0], options)
    assert set(source.parent.iterdir()) == {source}


@pytest.mark.parametrize('signature,permissions,password', [('unknown', 4095, None), (True, p.PDF_PERM_PRINT, 'user')])
def test_unknown_signature_and_insufficient_permissions_are_rejected(job, signature, permissions, password):
    source, output, options = job
    source.unlink()
    make_pdf(source, signature=signature, permissions=permissions, password=password)
    with pytest.raises(OCRError, match='数字签名|不允许'):
        run_ocr(source, output, [0], replace(options, password=password))
    assert not output.exists()


def test_encryption_is_kept(job):
    source, output, options = job
    source.unlink()
    make_pdf(source, password='user')
    with pytest.raises(OCRError, match='密码'):
        run_ocr(source, output, [0], options)
    run_ocr(source, output, [0], replace(options, password='user'))
    with p.open(output) as doc:
        assert doc.needs_pass and doc.authenticate('user') > 0
        assert doc[0].search_for('中文预算')


@pytest.mark.parametrize('name', ['../bad', '/bad', 'C:/bad', 'a\\bad', 'a:bad', 'CON.txt', 'a./bad', 'a//b'])
def test_unsafe_bundle_paths_rejected(name):
    assert not safe_member(name)


def test_runtime_missing_corrupt_or_unlisted_files(tmp_path):
    runtime = make_runtime(tmp_path / 'runtime')
    validate_runtime(runtime)
    path = runtime / 'models' / MODEL_NAMES[0]
    path.write_bytes(b'bad')
    with pytest.raises(OCRError, match='校验'):
        validate_runtime(runtime)
    path.unlink()
    with pytest.raises(OCRError):
        validate_runtime(runtime)


def test_naming_parallel_validation_checks_every_file_and_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr(os, 'cpu_count', lambda: 8)
    runtime = make_runtime(tmp_path / 'runtime')
    manifest = runtime / 'manifest.json'
    data = json.loads(manifest.read_text(encoding='utf8'))
    for index in range(6):
        part = runtime / f'part{index}'
        part.write_bytes(bytes([index]))
        data['files'][part.name] = hashlib.sha256(part.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(data), encoding='utf8')
    assert validate_runtime(runtime, parallel=True) == validate_runtime(runtime)
    with pytest.raises(OperationCancelled):
        validate_runtime(runtime, parallel=True, cancel=lambda: True)
    part.write_bytes(b'changed')
    with pytest.raises(OCRError, match='校验'):
        validate_runtime(runtime, parallel=True)


def test_install_validates_before_replacing_and_retains_backup(tmp_path):
    source = make_runtime(tmp_path / 'source')
    archive = tmp_path / 'package.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        for path in source.rglob('*'):
            if path.is_file():
                bundle.write(path, path.relative_to(source).as_posix())
    target = tmp_path / 'installed'
    target.mkdir()
    (target / 'old').write_text('old installation')
    install_runtime(archive, directory=target)
    validate_runtime(target)
    backups = list(tmp_path.glob('.ocr-backup-*'))
    assert len(backups) == 1 and (backups[0] / 'old').read_text() == 'old installation'


def test_unsafe_zip_never_changes_existing_installation(tmp_path):
    target = tmp_path / 'installed'
    target.mkdir()
    (target / 'old').write_text('preserve')
    archive = tmp_path / 'unsafe.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr('../escape', b'unsafe')
    with pytest.raises(OCRError, match='不安全'):
        install_runtime(archive, directory=target)
    assert (target / 'old').read_text() == 'preserve'
    assert not (tmp_path / 'escape').exists() and not list(tmp_path.glob('.ocr-install-*'))


def test_base_import_does_not_load_optional_libraries():
    result = subprocess.run([sys.executable, '-c',
        "import sys; from app.ui import MainWindow; import app.ocr; "
        "assert not {'rapidocr','onnxruntime','cv2','numpy'} & sys.modules.keys()"],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_sparse_line_chunks_splits_wide_line_at_whitespace_only():
    from PIL import Image, ImageDraw

    wide = Image.new('RGB', (480, 32), 'white')
    draw = ImageDraw.Draw(wide)
    for x in range(20, 200, 24):
        draw.rectangle((x, 6, x + 12, 26), fill='black')
    for x in range(280, 460, 24):
        draw.rectangle((x, 6, x + 12, 26), fill='black')
    chunks = _sparse_line_chunks(wide)
    assert len(chunks) == 2
    assert sum(c.width for c in chunks) == 480
    # Solid continuous stroke with no clean vertical gap must not be sliced.
    solid = Image.new('RGB', (480, 32), 'white')
    ImageDraw.Draw(solid).rectangle((10, 8, 470, 24), fill='black')
    assert len(_sparse_line_chunks(solid)) == 1


def test_retry_sparse_lines_batches_split_crops_and_recovers_flipped_line(tmp_path):
    from PIL import Image, ImageDraw

    page_img = tmp_path / 'page.png'
    canvas = Image.new('RGB', (700, 160), 'white')
    draw = ImageDraw.Draw(canvas)
    for x in range(30, 260, 22):
        draw.rectangle((x, 48, x + 12, 70), fill='black')
    for x in range(340, 620, 22):
        draw.rectangle((x, 48, x + 12, 70), fill='black')
    canvas.save(page_img)

    bad = OCRLine('   cec', (20, 40, 630, 76), (20, 40, 630, 40, 630, 76, 20, 76), 0.854, 0)
    good = OCRLine('正常的一行中文内容', (20, 100, 280, 130), (20, 100, 280, 100, 280, 130, 20, 130), 0.99, 0)
    calls = []

    class FakeEngine:
        def recognize(self, image_path, page_index, word_boxes=False):
            calls.append((Path(image_path).name, word_boxes))
            with Image.open(image_path) as im:
                assert im.height > 120
            return [
                OCRLine('旅游资源单体', (36, 38, 300, 78), (36, 38, 300, 38, 300, 78, 36, 78), 0.99, page_index),
                OCRLine('object of tourism', (36, 122, 300, 162), (36, 122, 300, 122, 300, 162, 36, 162), 0.92, page_index),
            ]

    out = retry_sparse_lines(FakeEngine(), page_img, [bad, good], 0)
    assert calls == [('page-retry.png', False)]
    assert out[0].text == '旅游资源单体object of tourism'
    assert out[0].confidence == pytest.approx(0.92)
    assert out[0].bbox == bad.bbox
    assert out[1] == good


def test_retry_sparse_lines_recovers_silently_dropped_text_strip(tmp_path):
    from PIL import Image, ImageDraw

    page_img = tmp_path / 'page.png'
    canvas = Image.new('RGB', (800, 320), 'white')
    draw = ImageDraw.Draw(canvas)
    # 4 lines of character-like strokes; primary OCR recognized lines 0, 2, 3 and dropped line 1.
    for row_y in (40, 100, 160, 220):
        for x in range(40, 740, 20):
            draw.rectangle((x, row_y, x + 10, row_y + 24), fill='black')
    canvas.save(page_img)

    existing = [
        OCRLine('第一行正文内容', (36, 36, 744, 68), (36, 36, 744, 36, 744, 68, 36, 68), 0.99, 0),
        OCRLine('第三行正文内容', (36, 156, 744, 188), (36, 156, 744, 156, 744, 188, 36, 188), 0.99, 0),
        OCRLine('第四行正文内容', (36, 216, 744, 248), (36, 216, 744, 216, 744, 248, 36, 248), 0.99, 0),
    ]

    class DroppedLineEngine:
        def recognize(self, image_path, page_index, word_boxes=False):
            return [
                OCRLine('第二行被漏识的前半段', (36, 40, 350, 68), (36, 40, 350, 40, 350, 68, 36, 68), 0.99, page_index),
                OCRLine('与后半段完整正文', (36, 114, 350, 142), (36, 114, 350, 114, 350, 142, 36, 142), 0.98, page_index),
            ]

    out = retry_sparse_lines(DroppedLineEngine(), page_img, existing, 0)
    assert len(out) == 4
    assert [ln.text for ln in out] == [
        '第一行正文内容',
        '第二行被漏识的前半段与后半段完整正文',
        '第三行正文内容',
        '第四行正文内容',
    ]


def test_missed_text_strips_skips_dark_shaded_header_banner_already_recognized(tmp_path):
    from PIL import Image, ImageDraw
    from app.ocr.service import _missed_text_strips

    canvas = Image.new('RGB', (800, 320), 'white')
    draw = ImageDraw.Draw(canvas)
    # Dark shaded table header banner with already-recognized white column labels inside.
    draw.rectangle((40, 200, 740, 232), fill='#595959')
    existing = [
        OCRLine('正文第一行', (40, 40, 700, 68), (40, 40, 700, 40, 700, 68, 40, 68), 0.99, 0),
        OCRLine('正文第二行', (40, 100, 700, 128), (40, 100, 700, 100, 700, 128, 40, 128), 0.99, 0),
        OCRLine('类别', (56, 204, 110, 228), (56, 204, 110, 204, 110, 228, 56, 228), 0.99, 0),
        OCRLine('废水类型', (240, 204, 340, 228), (240, 204, 340, 204, 340, 228, 240, 228), 0.99, 0),
        OCRLine('可行技术', (520, 204, 620, 228), (520, 204, 620, 204, 620, 228, 520, 228), 0.99, 0),
    ]
    assert _missed_text_strips(canvas, existing) == []


@pytest.mark.parametrize('turn', [90, 180, 270])
def test_run_ocr_auto_orient_rotates_physically_turned_scans_and_keeps_default_immutable(
        tmp_path, monkeypatch, turn):
    runtime = make_runtime(tmp_path / 'runtime')
    src = tmp_path / 'rotated.pdf'
    with p.open() as doc:
        page = doc.new_page(width=400, height=560)
        page.draw_rect(p.Rect(40, 40, 200, 120), color=(0, 0, 0), fill=(0.2, 0.2, 0.2))
        doc.save(src)

    calls = []

    class OrientEngine:
        supports_turn = True
        supports_raw = False
        reusable = True

        def __init__(self, root, cancel=None):
            pass

        def page_turn(self, image_path):
            calls.append(('turn', Path(image_path).name))
            return turn

        def recognize(self, image_path, page_index, word_boxes=True, **kwargs):
            calls.append(('rec', page_index))
            return [OCRLine('正向中文内容', (40, 40, 220, 76), (40, 40, 220, 40, 220, 76, 40, 76), 0.99, page_index)]

        def close(self):
            pass

    monkeypatch.setattr('app.ocr.service.OCREngine', OrientEngine)

    # Default auto_orient=False must NOT call page_turn or change page rotation.
    out_default = tmp_path / 'default.pdf'
    res_default = run_ocr(src, out_default, [0], OCROptions(runtime_dir=str(runtime)))
    assert res_default.processed_pages == (0,)
    assert [c[0] for c in calls] == ['rec']
    with p.open(out_default) as doc:
        assert doc[0].rotation == 0

    # auto_orient=True rotates page by `turn` clockwise and writes searchable upright text.
    calls.clear()
    out_oriented = tmp_path / 'oriented.pdf'
    res_oriented = run_ocr(src, out_oriented, [0], OCROptions(runtime_dir=str(runtime), auto_orient=True))
    assert res_oriented.processed_pages == (0,)
    assert [c[0] for c in calls] == ['turn', 'rec']
    with p.open(out_oriented) as doc:
        assert doc[0].rotation == turn
        assert '正向中文内容' in doc[0].get_text()
        assert doc[0].search_for('正向中文内容')
