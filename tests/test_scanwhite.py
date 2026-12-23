"""Generated samples only. The user's photograph is checked locally outside Git."""
import hashlib
from pathlib import Path
from time import monotonic

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, ImageStat
import pymupdf as p
import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt, QUrl, QMimeData, QThreadPool
from PyQt6.QtGui import QDropEvent, QImage, QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog, QMessageBox

from app.output import OperationCancelled
from app.pdfio import PdfError, PdfStore
from app.scanwhite import FULL_PAGE, PaperProposal, crop_paper, inset_region, prepare_whitening, recommend_paper, valid_quad, whiten_image
from app.scanwhiteui import WhiteningDialog
from app.ui import MainWindow
from app.workspace import Workspace


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def scan():
    image=Image.new('RGB',(500,700),(175,179,182))
    draw=ImageDraw.Draw(image)
    for x in range(500):
        value=130+round(x/500*70)
        draw.line((x,0,x,699),fill=(value,value+3,value+6))
    draw.text((50,70),'Printed letters and faint pencil',fill=(15,15,15),font_size=21)
    draw.line((50,170,380,170),fill=(105,108,111),width=2)
    draw.line((50,220,80,250,160,190),fill=(170,30,40),width=4)
    return image


@pytest.mark.parametrize('mode',['color','bw'])
def test_local_background_removal_preserves_pencil_and_strokes(mode):
    image=scan(); result=whiten_image(image,mode=mode)
    assert result.size==image.size
    assert ImageStat.Stat(result.crop((250,300,400,500))).mean[0]>248
    assert result.convert('L').getpixel((150,170))<210
    assert result.convert('L').getpixel((65,235))<180
    if mode=='bw':
        assert result.mode=='L'
    else:
        r,g,b=result.getpixel((65,235)); assert r>g+50 and r>b+30


@pytest.mark.parametrize('mode,strong', [('color', False), ('bw', False), ('bw', True)])
def test_large_scan_correction_bounds_intermediates_without_changing_pixels(monkeypatch, mode, strong):
    from app import scanwhite

    image = scan().resize((1223, 457))
    if mode == 'bw':
        image = image.convert('L').convert('RGB')
    original = image.copy()
    heights = []
    evaluate = scanwhite.ImageMath.lambda_eval

    def record_size(expression, **images):
        heights.extend(im.height for im in images.values() if im.width == image.width)
        return evaluate(expression, **images)

    monkeypatch.setattr(scanwhite.ImageMath, 'lambda_eval', record_size)
    result = whiten_image(image, mode=mode, strength=80, strong_cleanup=strong)
    assert heights and max(heights) * image.width <= 256 * 1024
    monkeypatch.setattr(scanwhite, '_CORRECTION_PIXELS', image.width * image.height)
    assert result == whiten_image(image, mode=mode, strength=80, strong_cleanup=strong)
    assert image == original


@pytest.mark.parametrize('scale',[1,3])
def test_strong_bw_fades_show_through_but_keeps_faint_strokes(scale):
    # The reverse print and sharp pencil strokes have the same ink level.
    page=Image.new('L',(480*scale,680*scale),245)
    ImageDraw.Draw(page).text((50*scale,90*scale),'AB = CD    12.35    ABCD',205,font_size=18*scale)
    page=ImageOps.mirror(page).filter(ImageFilter.GaussianBlur(.6*scale))
    draw=ImageDraw.Draw(page)
    draw.text((50*scale,55*scale),'14.  x + 0.25 = 3',45,font_size=12*scale)
    draw.line((60*scale,200*scale,160*scale,150*scale),205,width=scale)
    # A faint one-pixel diagonal can lack both dark anchors and horizontal runs.
    draw.line((60*scale,280*scale,140*scale,320*scale),215,width=1)
    for x in range(60,240,12):
        draw.line((x*scale,235*scale,(x+6)*scale,235*scale),205,width=scale)
    def ink(result,box):
        region=result.crop(tuple(v*scale for v in box))
        return sum((255-i)*n for i,n in enumerate(region.histogram()))
    low,medium,high=[whiten_image(page,mode='bw',strength=k) for k in (45,80,100)]
    reverse=(30,85,450,120)
    assert ink(low,reverse)>ink(medium,reverse)>ink(high,reverse)
    assert ink(high,reverse)<ink(low,reverse)*.12
    assert ink(high,(45,50,175,75))>ink(low,(45,50,175,75))*.9
    assert sum(high.getpixel((x*scale,(230-x//2)*scale))<238 for x in range(64,158,2))>=43
    assert all(high.getpixel((x*scale,(250+x//2)*scale))<245 for x in range(66,136,2))
    for x in range(60,240,12):
        assert high.getpixel(((x+3)*scale,235*scale))<238
        assert high.getpixel(((x+9)*scale,235*scale))==255


@pytest.mark.parametrize('scale', [1, 3])
def test_optional_print_cleanup_removes_sharp_faint_text_and_specks(scale):
    page = Image.new('L', (480 * scale, 720 * scale), 255)
    ImageDraw.Draw(page).text((30 * scale, 120 * scale), 'REVERSE PRINT 123', 175, font_size=19 * scale)
    page = ImageOps.mirror(page)
    draw = ImageDraw.Draw(page)
    draw.text((30 * scale, 50 * scale), '2. Where is it?', 35, font_size=17 * scale)
    draw.line((30 * scale, 190 * scale, 410 * scale, 190 * scale), 186, width=scale)
    for x in range(60, 320, 15):
        draw.point((x * scale, 230 * scale), 50)
        draw.ellipse((x * scale, 235 * scale, (x + 2) * scale, 237 * scale), 132)

    def ink(image, box):
        hist = image.crop(tuple(x * scale for x in box)).histogram()
        return sum((255 - value) * count for value, count in enumerate(hist))

    normal = whiten_image(page, mode='bw', strength=100)
    strong = whiten_image(page, mode='bw', strength=100, strong_cleanup=True)
    reverse = (10, 110, 470, 155)
    question = (10, 40, 260, 80)
    assert ink(strong, reverse) < ink(normal, reverse) * .1
    assert ink(strong, question) > ink(normal, question) * .98
    assert strong.getpixel((200 * scale, 190 * scale)) < 210
    assert ink(strong, (40, 220, 350, 240)) == 0
    assert whiten_image(page, mode='color', strong_cleanup=True) == whiten_image(page, mode='color')


def test_show_through_preserves_print_when_the_entire_photo_is_faint():
    photo = Image.new('L', (480, 680), 235)
    draw = ImageDraw.Draw(photo)
    for y in range(40, 620, 64):
        draw.text((45, y), '12 / 4 =     5 x 9 =     8 x 8 =', 158, font_size=18)
        draw.text((74, y + 29), 'Back of page', 211, font_size=15)
    normal = whiten_image(photo, mode='bw', strength=100)
    strong = whiten_image(photo, mode='bw', strength=100, strong_cleanup=True)

    def ink(im, rect):
        return sum((255 - v) * count for v, count in enumerate(im.crop(rect).histogram()))

    front, back = (30, 38, 400, 65), (30, 68, 400, 95)
    assert ink(strong, front) >= ink(normal, front) * .9 > 0
    assert ink(strong, back) < ink(normal, back) * .1


def test_isolated_solid_copy_specks_are_distinct_from_decimal_points_and_rules():
    page = Image.new('L', (920, 1600), 255)
    draw = ImageDraw.Draw(page)
    draw.rectangle((120, 96, 122, 98), fill=0)
    # Identical dot between two digits.
    draw.rectangle((200, 78, 209, 98), outline=0, width=2)
    draw.rectangle((214, 96, 216, 98), fill=0)
    draw.rectangle((221, 78, 230, 98), outline=0, width=2)
    draw.line((80, 134, 480, 134), fill=0)
    for x in range(80, 480, 14):
        draw.line((x, 150, x + 6, 150), fill=0)
    strong = whiten_image(page, mode='bw', strength=100, strong_cleanup=True)
    assert strong.crop((120, 96, 123, 99)).getextrema() == (255, 255)
    for rect in ((195, 74, 236, 105), (75, 130, 500, 157)):
        assert strong.crop(rect) == page.crop(rect)


@pytest.mark.parametrize('scale', [1, 3])
def test_pencil_paths_survive_strong_cleanup_across_local_shadows(scale):
    # A dark header would fool a single page-wide threshold. Track actual
    # hand-drawn stroke locations separately from the paper and reverse text.
    page = Image.new('L', (700 * scale, 900 * scale), 255)
    draw = ImageDraw.Draw(page)
    for x in range(410 * scale):
        draw.line((x, 0, x, page.height), fill=148 + round(107 * x / (410 * scale)))
    draw.text((50 * scale, 35 * scale), 'Front text 123.45', 38, font_size=24 * scale)
    draw.text((460 * scale, 85 * scale), 'BACK 3.56', 190, font_size=17 * scale)
    pen = Image.new('L', page.size)
    paths = (
        [(72, 150), (84, 134), (93, 140), (72, 166), (96, 166)],
        [(106, 151), (124, 151)], [(115, 142), (115, 159)],
        [(132, 134), (136, 138), (135, 165)],
        [(125, 209), (237, 287), (432, 135)], [(500, 210), (535, 230)],
    )
    for points in paths:
        ImageDraw.Draw(pen).line([(x * scale, y * scale) for x, y in points], fill=19, width=scale)
    page = ImageChops.subtract(page, pen)
    result = whiten_image(page, mode='bw', strength=100, strong_cleanup=True)
    for box in ((60, 129, 141, 175), (99, 193, 300, 296), (450, 204, 550, 260)):
        area = tuple(v * scale for v in box)
        hist = result.crop(area).histogram(pen.crop(area))
        assert sum(hist[:240]) >= .9 * sum(hist) > 0
    for box in ((445, 75, 630, 120), (95, 485, 470, 650)):
        assert result.crop(tuple(v * scale for v in box)).getextrema() == (255, 255)


def test_paper_max_matches_rank_filter_including_edges():
    from app.scanwhite import _paper_max
    from random import Random

    rng = Random(19)
    for w, h in ((1, 1), (2, 9), (13, 37), (102, 71)):
        sample = Image.frombytes('L', (w, h), rng.randbytes(w * h))
        for radius in range(1, 8):
            assert _paper_max(sample, radius) == sample.filter(ImageFilter.MaxFilter(2 * radius + 1))


@pytest.mark.parametrize('offset',[0,20,45])
def test_paper_recommendation_on_independent_generated_photos(offset):
    image=Image.new('RGB',(600,850),(80+offset,45,25))
    corners=((70,80),(555,100),(570,790),(45,810))
    draw=ImageDraw.Draw(image)
    draw.polygon(corners,fill=(160+offset,163+offset,164+offset))
    draw.text((130,180),'Document sample',fill='black',font_size=26)
    proposal=recommend_paper(image)
    assert proposal.quad!=FULL_PAGE and valid_quad(proposal.quad)
    for (x,y),(expected_x,expected_y) in zip(proposal.quad,corners):
        assert abs(x-expected_x/600)<.045 and abs(y-expected_y/850)<.045


def test_uncertain_paper_keeps_whole_page_and_invalid_regions_are_rejected():
    assert recommend_paper(Image.new('RGB',(500,700),'white')).quad==FULL_PAGE
    with pytest.raises(ValueError):
        crop_paper(scan(),((0,0),(1,1),(1,0),(0,1)))
    with pytest.raises(ValueError):
        whiten_image(scan(),strength=101)
    with pytest.raises(OperationCancelled):
        whiten_image(scan(),cancel=lambda:True)


def test_inner_trim_is_explicit_and_preserves_corner_order():
    quad=inset_region(FULL_PAGE,.005)
    assert quad==((.005,.005),(.995,.005),(.995,.995),(.005,.995))
    assert valid_quad(quad)
    with pytest.raises(ValueError):
        inset_region(FULL_PAGE,.5)


def test_projective_crop_preserves_corners_without_hardcoded_photo_positions():
    image=Image.new('RGB',(500,700),'white'); draw=ImageDraw.Draw(image)
    quad=((.12,.1),(.9,.14),(.94,.88),(.08,.92))
    colors=('red','green','blue','black')
    for (x,y),color in zip(quad,colors):
        draw.ellipse((x*499-12,y*699-12,x*499+12,y*699+12),fill=color)
    result=crop_paper(image,quad)
    assert result.width<500 and result.height<700
    for point,color in zip(((0,0),(result.width-1,0),(result.width-1,result.height-1),(0,result.height-1)),colors):
        assert result.getpixel(point)==Image.new('RGB',(1,1),color).getpixel((0,0))


def test_prepare_save_reopen_undo_and_source_protection(qapp,tmp_path):
    image_path=tmp_path/'scan.png'; scan().save(image_path)
    original=hashlib.sha256(image_path.read_bytes()).hexdigest()
    store=PdfStore(); ws=Workspace()
    try:
        pages=store.load(str(image_path)); ws.insert_pages(pages)
        source_pdf=tmp_path/'source.pdf'; store.write(pages,str(source_pdf))
        ws.open_replace(store.load(str(source_pdf)),str(source_pdf))
        before=tuple(ws.pages)
        changes=prepare_whitening(store,before,[0],mode='bw')
        assert tuple(ws.pages)==before
        ws.edit_pages(changes,'文档漂白',as_copy=True)
        assert ws.path is None and ws.blocks_save_to(str(source_pdf))
        with pytest.raises(PdfError,match='另存副本'):
            store.write(ws.pages,str(source_pdf))
        output=tmp_path/'cleaned.pdf'; store.write(ws.pages,str(output))
        with p.open(output) as document:
            assert len(document)==1 and document[0].get_images()
            pix=document[0].get_pixmap(colorspace=p.csGRAY)
            assert max(pix.samples)>248
        ws.undo_stack.undo(); assert tuple(ws.pages)==before and ws.path==str(source_pdf)
        ws.undo_stack.redo(); assert ws.path is None
        assert hashlib.sha256(image_path.read_bytes()).hexdigest()==original
    finally:
        store.close_all()


def test_batch_failure_and_cancel_do_not_apply_partial_pages(qapp,tmp_path):
    path=tmp_path/'notes.pdf'
    with p.open() as doc:
        doc.new_page(width=200,height=300)
        page=doc.new_page(width=200,height=300); page.add_text_annot((30,40),'Keep this note')
        doc.save(path)
    store=PdfStore(); ws=Workspace()
    try:
        ws.open_replace(store.load(str(path)),str(path)); before=tuple(ws.pages)
        with pytest.raises(ValueError,match='批注'):
            prepare_whitening(store,before,[0,1])
        assert tuple(ws.pages)==before and not ws.dirty
        with pytest.raises(OperationCancelled):
            prepare_whitening(store,before,[0],cancel=lambda:True)
        assert tuple(ws.pages)==before
    finally:
        store.close_all()


@pytest.fixture
def host(qapp,monkeypatch):
    warnings=[]
    monkeypatch.setattr(QMessageBox,'warning',lambda *args:warnings.append(args[-1]))
    window=MainWindow(); window.resize(1180,800); window.show(); qapp.processEvents()
    yield window,warnings
    QThreadPool.globalInstance().waitForDone(10000)
    for tab in window._tabs:
        tab.ws.reset()
    window.store.close_all(); window.close(); qapp.processEvents()


def wait(qapp,condition):
    deadline=monotonic()+12
    while not condition() and monotonic()<deadline:
        qapp.processEvents(); QTest.qWait(10)
    assert condition()


def drop(window,paths):
    mime=QMimeData(); mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    event=QDropEvent(QPointF(500,350),Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
    window.dropEvent(event)
    return event


def pdf(path):
    with p.open() as doc:
        doc.new_page(width=300,height=400).insert_text((30,60),'Generated PDF')
        doc.save(path)


@pytest.mark.parametrize('image_first',[False,True])
def test_pdf_and_image_continuous_drop_and_single_step_undo(host,qapp,tmp_path,image_first):
    window,warnings=host
    picture=tmp_path/'photo.png'; scan().save(picture)
    document=tmp_path/'sample.pdf'; pdf(document)
    first,second=(picture,document) if image_first else (document,picture)
    assert drop(window,[first]).isAccepted(); qapp.processEvents()
    assert len(window.ws.pages)==1
    assert drop(window,[second]).isAccepted(); qapp.processEvents()
    assert len(window._tabs)==1 and len(window.ws.pages)==2
    assert [Path(ref.source_path).suffix for ref in window.ws.pages]==[first.suffix,second.suffix]
    window.ws.undo_stack.undo(); assert len(window.ws.pages)==1
    window.ws.undo_stack.redo(); assert len(window.ws.pages)==2
    assert not warnings


def test_mixed_batch_order_tiff_frames_and_bad_image_are_atomic(host,qapp,tmp_path,monkeypatch):
    window,warnings=host
    document=tmp_path/'sample.pdf'; pdf(document)
    picture=tmp_path/'photo.tiff'
    scan().save(picture,save_all=True,append_images=[Image.new('RGB',(400,300),'white')])
    assert drop(window,[document,picture]).isAccepted(); qapp.processEvents()
    assert len(window._tabs)==1 and len(window.ws.pages)==3
    assert [ref.source_page for ref in window.ws.pages]==[0,0,1]
    before=tuple(window.ws.pages)
    corrupt=tmp_path/'corrupt.png'; corrupt.write_bytes(b'bad image')
    assert not window.insert_dropped_files([str(document),str(corrupt)],at_index=1)
    assert tuple(window.ws.pages)==before and warnings
    monkeypatch.setattr(QFileDialog,'getOpenFileNames',lambda *args:([str(document),str(corrupt)],''))
    window.insert_files()
    assert tuple(window.ws.pages)==before


def test_whitening_preview_adjustment_mode_scroll_and_cancel(host,qapp,tmp_path):
    window,warnings=host
    picture=tmp_path/'scan.png'; scan().save(picture)
    assert window.open_files_in_tabs([str(picture),str(picture)])
    window.ws.select_every_page(); before=tuple(window.ws.pages)
    dialog=WhiteningDialog(window); dialog.show()
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    assert dialog.cleaned.images is dialog.original.images
    assert dialog.cleaned.image_key(0)==dialog.original.image_key(0)
    dialog.proposals[1]=PaperProposal(inset_region(FULL_PAGE),.8,'Generated unseen recommendation')
    assert dialog.regions()[1]==FULL_PAGE
    assert dialog.strength_panel.isHidden() and dialog.coordinate_panel.isHidden()
    assert not dialog.original_box.isVisible() and dialog.cleaned_box.isVisible()
    assert dialog.cleaned.fit_page
    QTest.mouseClick(dialog.crop_button,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert dialog.original.isVisible() and not dialog.cleaned.isVisible()
    row=dialog.original.page_model.index(0); area=dialog.original.area(row)
    start=QPoint(round(area.x()+area.width()*.12),round(area.y()+area.height()*.12))
    end=QPoint(round(area.x()+area.width()*.9),round(min(area.bottom(),dialog.original.viewport().height()-2)))
    QTest.mousePress(dialog.original.viewport(),Qt.MouseButton.LeftButton,pos=start)
    QTest.mouseMove(dialog.original.viewport(),end)
    QTest.mouseRelease(dialog.original.viewport(),Qt.MouseButton.LeftButton,pos=end)
    assert 0 in dialog.manual
    QTest.mouseClick(dialog.crop_button,Qt.MouseButton.LeftButton);qapp.processEvents()
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    region=dialog.manual[0]
    QTest.mouseClick(dialog.advanced,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert dialog.trim.isVisible()
    QTest.mouseClick(dialog.trim,Qt.MouseButton.LeftButton)
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    assert dialog.manual[0]!=region
    region=dialog.manual[0]
    dialog.mode.setCurrentIndex(1)
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    assert dialog.manual[0]==region and dialog.regions()[1]==FULL_PAGE
    assert dialog.straighten.isChecked()
    dialog.straighten.setChecked(False)
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    assert dialog.manual[0]==region
    QTest.mouseClick(dialog.compare,Qt.MouseButton.LeftButton);qapp.processEvents()
    dialog.original.verticalScrollBar().setValue(1); qapp.processEvents()
    assert dialog.cleaned.verticalScrollBar().value()==dialog.original.verticalScrollBar().value()
    previous=dict(dialog.results)
    dialog.finished_preview(dialog.generation-1,0,None,QImage(), '')
    assert dict(dialog.results)==previous
    dialog.reject(); assert dialog.closed and dialog.cancel.is_set()
    assert not dialog.results and not dialog.original.images and not dialog.original.scaled_papers
    assert tuple(window.ws.pages)==before and not warnings
    dialog.deleteLater()


@pytest.mark.parametrize('strength,cleanup', [(100, False), (45, True)])
def test_strong_bw_preview_filters_the_same_pixels_as_export(host, qapp, tmp_path, strength, cleanup):
    from app.scanwhite import render_scan
    from app.scanwhiteui import _pil

    window, warnings = host
    path = tmp_path / 'faint.pdf'
    paper = Image.new('RGB', (1600, 2000), (245,)*3)
    ImageDraw.Draw(paper).line((160, 625, 1300, 625), fill=(205,)*3, width=3)
    paper.save(tmp_path / 'faint.png')
    with p.open() as doc:
        page = doc.new_page(width=384, height=480)
        page.insert_image(page.rect, filename=str(tmp_path / 'faint.png'))
        doc.save(path)
    assert window.open_files_in_tabs([str(path)])
    dialog = WhiteningDialog(window)
    try:
        assert dialog.strong_cleanup.isHidden() and not dialog.strong_cleanup.isChecked()
        dialog.mode.setCurrentIndex(dialog.mode.findData('bw'))
        assert not dialog.strong_cleanup.isHidden()
        dialog.strong_cleanup.setChecked(cleanup)
        assert dialog.cleanup_hint.isHidden() != cleanup
        dialog.strength.setValue(strength)
        dialog.straighten.setChecked(False)
        dialog.region_changed(0, FULL_PAGE)
        dialog.show()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        preview = _pil(dialog.results[0])
        source, _ = render_scan(window.store, window.ws.pages[0])
        expected = whiten_image(source, mode='bw', strength=strength, strong_cleanup=cleanup)
        expected.thumbnail(_pil(dialog.original.images[dialog.original.image_key(0)]).size,
                           Image.Resampling.LANCZOS)
        assert preview.width < source.width and expected.getextrema()[0] < 245
        assert preview.size == expected.size and preview == expected.convert('RGB')
        assert not warnings
    finally:
        dialog.reject()


@pytest.mark.parametrize('kind',['png','pdf'])
def test_real_apply_button_is_atomic_and_undoable(host,qapp,tmp_path,monkeypatch,kind):
    import app.scanwhiteui as module
    window,warnings=host
    picture=tmp_path/'scan.png'; scan().save(picture)
    if kind=='pdf':
        image=picture
        picture=tmp_path/'original.pdf'
        with p.open() as doc:
            page=doc.new_page(width=300,height=420)
            page.insert_image(page.rect,filename=str(image))
            doc.set_metadata({'title':'Generated scan title'})
            doc.set_toc([[1,'Chapter',1]])
            doc.set_page_labels([dict(startpage=0,prefix='Form-',style='D',firstpagenum=3)])
            doc.embfile_add('reference.txt',b'generated attachment')
            doc.save(picture)
    window.open_files_in_tabs([str(picture)])
    before=tuple(window.ws.pages)
    def accept_ready(dialog):
        dialog.show()
        wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
        dialog.straighten.setChecked(True)
        wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
        QTest.mouseClick(dialog.buttons.button(QDialogButtonBox.StandardButton.Ok),Qt.MouseButton.LeftButton)
        assert dialog.closed
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(module.WhiteningDialog,'exec',accept_ready)
    module.open_whitening(window)
    assert tuple(window.ws.pages)!=before and window.ws.path is None
    if kind=='pdf':
        output=tmp_path/'cleaned-with-properties.pdf'
        window._write_pdf(list(window.ws.pages),str(output),'Test save')
        with p.open(output) as doc:
            assert doc.metadata['title']=='Generated scan title'
            assert doc.get_toc()==[[1,'Chapter',1]]
            assert doc[0].get_label()=='Form-3'
            assert doc.embfile_get('reference.txt')==b'generated attachment'
    window.ws.undo_stack.undo(); assert tuple(window.ws.pages)==before
    window.ws.undo_stack.redo(); assert tuple(window.ws.pages)!=before
    assert not warnings


def test_show_through_preview_png_and_applied_pdf_share_pixels(host, qapp, tmp_path, monkeypatch):
    from app.scanwhiteui import open_whitening, _pil

    window, warnings = host
    with p.open() as doc:
        page = doc.new_page(width=180, height=240)
        page.insert_text((20, 50), 'Front text', fontsize=14)
        page.insert_text((20, 80), 'Reverse', color=(.68,) * 3, fontsize=14)
        doc.save(tmp_path / 'paper.pdf')
    assert window.open_files_in_tabs([str(tmp_path / 'paper.pdf')])
    png, pdf = tmp_path / 'result.png', tmp_path / 'result.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(png), ''))

    def apply(dialog):
        dialog.mode.setCurrentIndex(dialog.mode.findData('bw'))
        dialog.strong_cleanup.setChecked(True)
        dialog.straighten.setChecked(False)
        dialog.region_changed(0, FULL_PAGE)
        dialog.show()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        assert 0 in dialog.prepared
        # Both export routes should consume the full-resolution preview.
        def redundant_render(*args, **kwargs):
            raise AssertionError('Repeated full-resolution render')
        monkeypatch.setattr('app.scanwhite.render_scan', redundant_render)
        monkeypatch.setattr('app.scanwhiteui.render_scan', redundant_render)
        dialog.save_image.click()
        with Image.open(png) as result:
            assert result.crop((50, 265, 600, 360)).getextrema() == (255, 255)
            assert result.crop((50, 120, 600, 228)).getextrema()[0] < 30
            assert _pil(dialog.results[0]) == result.convert('RGB')
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(WhiteningDialog, 'exec', apply)
    open_whitening(window)
    window.store.write(window.ws.pages, str(pdf))
    with Image.open(png) as result, p.open(pdf) as doc:
        pix = p.Pixmap(doc, doc[0].get_images()[0][0])
        assert result.size == (pix.width, pix.height)
        assert result.tobytes() == pix.samples
    assert not warnings


def test_reuse_requires_same_page_settings_and_permissions(host, qapp, tmp_path, monkeypatch):
    window, warnings = host
    source = tmp_path / 'photo.png'
    scan().save(source)
    assert window.open_files_in_tabs([str(source)])
    dialog = WhiteningDialog(window)
    try:
        dialog.mode.setCurrentIndex(dialog.mode.findData('bw'))
        dialog.strong_cleanup.setChecked(True)
        dialog.straighten.setChecked(False)
        dialog.region_changed(0, FULL_PAGE)
        dialog.show()
        wait(qapp, lambda: 0 in dialog.prepared and not dialog.busy)
        cached = dialog.prepared[0]
        store, ref = window.store, window.ws.pages[0]
        assert cached.matches(store, ref, FULL_PAGE, 45, False)
        assert not cached.matches(store, ref, inset_region(FULL_PAGE), 45, False)
        assert not cached.matches(store, ref.rotated(90), FULL_PAGE, 45, False)
        assert not cached.matches(store, ref, FULL_PAGE, 100, False)
        assert not cached.matches(store, ref, FULL_PAGE, 45, True)
        with monkeypatch.context() as changed:
            def require(refs, operation):
                if operation == 'copy':
                    raise PdfError('copy unavailable')
            changed.setattr(store, 'require_operation', require)
            with pytest.raises(PdfError, match='copy unavailable'):
                prepare_whitening(store, [ref], [0], mode='bw', strong_cleanup=True,
                                  prepared={0: cached})
        dialog.strength.setValue(90)
        assert not dialog.prepared and not dialog.save_image.isEnabled()
        wait(qapp, lambda: 0 in dialog.prepared and not dialog.busy)
        assert dialog.prepared[0].strength == 90
        dialog.mode.setCurrentIndex(dialog.mode.findData('color'))
        assert not dialog.prepared and not warnings
    finally:
        dialog.reject()


def test_invalid_range_or_corners_cannot_be_applied(host,qapp,tmp_path):
    window,_=host
    picture=tmp_path/'scan.png'; scan().save(picture)
    window.open_files_in_tabs([str(picture)])
    dialog=WhiteningDialog(window); dialog.show()
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    dialog.corner_inputs[0][0].setValue(100)
    assert not dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
    assert not dialog.save_image.isEnabled()
    dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
    dialog.scope.range.setText('99')
    qapp.processEvents()
    assert not dialog.original.rows and not dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
    dialog.reject(); dialog.deleteLater()


@pytest.mark.parametrize('size',[(900,700),(1380,900)])
@pytest.mark.parametrize('landscape',[False,True])
def test_enhancement_defaults_to_an_entire_page_with_optional_comparison(host,qapp,tmp_path,size,landscape):
    window,_=host
    path=tmp_path/'generated-layout.png'
    image=scan()
    if landscape:image=image.rotate(90,expand=True)
    image.save(path)
    window.open_files_in_tabs([str(path)])
    dialog=WhiteningDialog(window);dialog.resize(*size);dialog.show()
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    assert dialog.windowTitle()=='扫描件增强'
    assert dialog.cleaned.isVisible() and not dialog.original.isVisible()
    assert dialog.strength_panel.isHidden() and dialog.coordinate_panel.isHidden()
    assert dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).text()=='应用到文档'
    rectangle=dialog.cleaned.visualRect(dialog.cleaned.page_model.index(0))
    paper=dialog.cleaned.paper_rect(0,rectangle)
    assert paper.left()>=0 and paper.top()>=0
    assert paper.right()<=dialog.cleaned.viewport().width() and paper.bottom()<=dialog.cleaned.viewport().height()
    assert dialog.straighten.isChecked()
    QTest.mouseClick(dialog.compare,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert dialog.original.isVisible() and dialog.cleaned.isVisible()
    QTest.mouseClick(dialog.detail,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert not dialog.original.fit_page and not dialog.cleaned.fit_page
    QTest.mouseClick(dialog.detail,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert dialog.cleaned.fit_page
    dialog.reject();dialog.deleteLater()


def test_enhancement_wheel_changes_one_full_page_and_keeps_views_in_sync(host,qapp,tmp_path):
    from PyQt6.QtGui import QWheelEvent
    window,_=host
    path=tmp_path/'generated-multiple.png';scan().save(path)
    window.open_files_in_tabs([str(path)]*3);window.ws.select_every_page()
    dialog=WhiteningDialog(window);dialog.resize(1200,820);dialog.show()
    wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
    point=dialog.cleaned.viewport().rect().center()
    event=QWheelEvent(QPointF(point),QPointF(dialog.cleaned.viewport().mapToGlobal(point)),QPoint(),QPoint(0,-120),
        Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.ScrollUpdate,False)
    QApplication.sendEvent(dialog.cleaned.viewport(),event)
    wait(qapp,lambda:dialog.current_row()==1 and dialog.results.get(1) is not None)
    assert dialog.cleaned.verticalScrollBar().value()==1
    QTest.mouseClick(dialog.compare,Qt.MouseButton.LeftButton);qapp.processEvents()
    assert dialog.original.verticalScrollBar().value()==dialog.cleaned.verticalScrollBar().value()
    dialog.reject();dialog.deleteLater()

def test_hidden_original_retries_until_page_preview_is_ready(host, qapp, tmp_path, monkeypatch):
    """Without 原图对比, whitening must retry after the shared page image arrives."""
    import app.pagepreviewlist as preview_module
    from time import sleep

    window, warnings = host
    path = tmp_path / 'multi-scan.pdf'
    with p.open() as doc:
        for index in range(4):
            image = scan()
            draw = ImageDraw.Draw(image)
            draw.text((40, 40), f'PAGE {index + 1}', fill=(20, 20, 20), font_size=28)
            png = tmp_path / f'page-{index}.png'
            image.save(png)
            page = doc.new_page(width=300, height=420)
            page.insert_image(page.rect, filename=str(png))
        doc.save(path)
    assert window.open_files_in_tabs([str(path)])
    window.ws.select_every_page()

    real_render = preview_module.PreviewRender

    class SlowFirstLoads(real_render):
        def run(self):
            # Delay source renders so process_next can fire before images exist.
            sleep(0.25)
            return super().run()

    monkeypatch.setattr(preview_module, 'PreviewRender', SlowFirstLoads)
    dialog = WhiteningDialog(window)
    try:
        dialog.resize(1100, 820)
        dialog.mode.setCurrentIndex(dialog.mode.findData('bw'))
        dialog.show()
        assert not dialog.compare.isChecked() and not dialog.original.isVisible()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        point = dialog.cleaned.viewport().rect().center()
        from PyQt6.QtGui import QWheelEvent
        event = QWheelEvent(QPointF(point), QPointF(dialog.cleaned.viewport().mapToGlobal(point)),
            QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate, False)
        QApplication.sendEvent(dialog.cleaned.viewport(), event)
        wait(qapp, lambda: dialog.current_row() == 1 and dialog.results.get(1) is not None and not dialog.busy)
        assert dialog.save_image.isEnabled()
        assert 1 not in dialog.preview_errors
        assert not warnings
    finally:
        dialog.reject(); dialog.deleteLater()


def test_preview_failure_shows_error_instead_of_preparing_forever(host, qapp, tmp_path):
    window, warnings = host
    picture = tmp_path / 'scan.png'
    scan().save(picture)
    window.open_files_in_tabs([str(picture)])
    dialog = WhiteningDialog(window)
    try:
        dialog.show()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        dialog.finished_preview(dialog.generation, 0, None, None, '模拟预览失败：纸张识别异常', None)
        qapp.processEvents()
        assert 0 in dialog.preview_errors and 0 not in dialog.results
        assert dialog.status.text() == '模拟预览失败：纸张识别异常'
        assert not dialog.save_image.isEnabled()
        # Force a repaint path through draw_cleaned.
        dialog.cleaned.viewport().update()
        qapp.processEvents()
        assert dialog.preview_errors[0] == '模拟预览失败：纸张识别异常'
        # Changing settings clears the error and retries.
        dialog.strength.setValue(dialog.strength.value() + 1)
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        assert 0 not in dialog.preview_errors
        assert not warnings
    finally:
        dialog.reject(); dialog.deleteLater()


def test_clean_worker_always_releases_busy_flag(host, qapp, tmp_path, monkeypatch):
    window, _ = host
    picture = tmp_path / 'scan.png'
    scan().save(picture)
    window.open_files_in_tabs([str(picture)])
    dialog = WhiteningDialog(window)
    try:
        dialog.show()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)

        def boom(*args, **kwargs):
            raise RuntimeError('worker boom')

        monkeypatch.setattr('app.scanwhiteui.whiten_image', boom)
        monkeypatch.setattr('app.scanwhite.whiten_image', boom)
        dialog.invalidate()
        wait(qapp, lambda: 0 in dialog.preview_errors and not dialog.busy)
        assert dialog.preview_errors[0] == 'worker boom'
        assert 0 not in dialog.results
        # finished_preview must clear a stuck busy flag even for stale tokens.
        dialog.busy = True
        dialog.finished_preview(dialog.generation - 1, 0, None, None, '', None)
        assert not dialog.busy
    finally:
        dialog.reject(); dialog.deleteLater()


ANNOTATION_ERROR = '含批注、印章、链接或表单的页请先另存图片副本，再增强；原页未修改。'


def make_scan_pdf(tmp_path, name, pages=4, annot_pages=(), link_pages=()):
    path = tmp_path / name
    with p.open() as doc:
        for index in range(pages):
            image = scan()
            ImageDraw.Draw(image).text((40, 40), f'PAGE {index + 1}', fill=(20, 20, 20), font_size=28)
            png = tmp_path / f'{name}-{index}.png'
            image.save(png)
            page = doc.new_page(width=300, height=420)
            page.insert_image(page.rect, filename=str(png))
            if index in annot_pages:
                page.add_highlight_annot(p.Rect(50, 50, 200, 70))
            if index in link_pages:
                page.insert_link({'kind': p.LINK_URI, 'from': p.Rect(10, 10, 40, 20), 'uri': 'https://example.com'})
        doc.save(path)
    return path


def turn_page(view, qapp, steps=1):
    from PyQt6.QtGui import QWheelEvent
    point = view.viewport().rect().center()
    for _ in range(abs(steps)):
        event = QWheelEvent(QPointF(point), QPointF(view.viewport().mapToGlobal(point)), QPoint(),
            QPoint(0, -120 if steps > 0 else 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate, False)
        QApplication.sendEvent(view.viewport(), event)
        qapp.processEvents()


def count_process_next(dialog):
    calls = []
    original = dialog.process_next

    def counted():
        calls.append(1)
        return original()

    dialog.pump.timeout.disconnect()
    dialog.pump.timeout.connect(counted)
    return calls


def settled(dialog, row):
    """Row finished (result or error) and no other visible row is still pending."""
    if row not in dialog.results and row not in dialog.preview_errors:
        return False
    if dialog.busy:
        return False
    for position in dialog.original.visible_positions():
        other = dialog.original.rows[position]
        if other not in dialog.results and other not in dialog.preview_errors:
            return False
    return True


@pytest.mark.parametrize('stage', ['source', 'enhancement'])
def test_empty_preview_exception_stops_after_one_attempt(host, qapp, tmp_path, monkeypatch, stage):
    window, _ = host
    assert window.open_files_in_tabs([str(make_scan_pdf(tmp_path, 'empty-error.pdf', pages=1))])
    dialog = WhiteningDialog(window)
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise MemoryError()

    if stage == 'source':
        monkeypatch.setattr(dialog.original, 'render_image', fail)
    else:
        monkeypatch.setattr('app.scanwhiteui.whiten_image', fail)
    try:
        dialog.show()
        wait(qapp, lambda: settled(dialog, 0) or len(attempts) > 1)
        QTest.qWait(400)
        assert len(attempts) == 1
        assert dialog.preview_errors[0] == dialog.status.text() == '无法预览页面'
        assert not dialog.save_image.isEnabled()
        assert not dialog.pump.isActive()
        assert not dialog.original.pump.isActive()
    finally:
        dialog.reject(); dialog.deleteLater()


def test_cached_page_status_translates_each_result(host, qapp, tmp_path, monkeypatch):
    from app import i18n

    window, _ = host
    assert window.open_files_in_tabs([str(make_scan_pdf(tmp_path, 'status.pdf', pages=2))])
    window.ws.select_every_page()
    monkeypatch.setattr(i18n, '_language', 'en')
    monkeypatch.setattr(i18n, '_catalogue', i18n._load('en'))
    dialog = WhiteningDialog(window)
    try:
        dialog.show()
        wait(qapp, lambda: settled(dialog, 0))
        assert dialog.status.text() == dialog.page_status(0)
        dialog.proposals[1] = PaperProposal(confidence=0)
        turn_page(dialog.cleaned, qapp)
        wait(qapp, lambda: dialog.current_row() == 1)
        assert dialog.status.text() == 'Page 2 · Keep the whole page'
        dialog.proposals[1] = PaperProposal(confidence=1)
        assert dialog.page_status(1) == 'Page 2 · Preview updated'
        dialog.manual[1] = FULL_PAGE
        assert dialog.page_status(1) == 'Page 2 · Paper edges adjusted'
    finally:
        dialog.reject(); dialog.deleteLater()


@pytest.mark.parametrize('kind,strength,cleanup', [('annot', 45, True), ('link', 45, True), ('annot', 70, False)])
def test_annotated_or_linked_page_strong_bw_shows_error_and_keeps_status(host, qapp, tmp_path, kind, strength, cleanup):
    """Real highlight annotation / link: render_scan refuses the page under strong B&W."""
    window, warnings = host
    if kind == 'annot':
        path = make_scan_pdf(tmp_path, 'annot.pdf', annot_pages=(1,))
        failing = {1}
    else:
        path = make_scan_pdf(tmp_path, 'link.pdf', link_pages=(0, 1, 2, 3))
        failing = {0, 1, 2, 3}
    assert window.open_files_in_tabs([str(path)])
    window.ws.select_every_page()
    dialog = WhiteningDialog(window)
    try:
        dialog.resize(1100, 820)
        dialog.mode.setCurrentIndex(dialog.mode.findData('bw'))
        dialog.strong_cleanup.setChecked(cleanup)
        dialog.strength.setValue(strength)
        dialog.show()
        assert not dialog.compare.isChecked() and not dialog.original.isVisible()
        wait(qapp, lambda: settled(dialog, 0))
        if 0 in failing:
            assert dialog.preview_errors.get(0) == ANNOTATION_ERROR
            assert dialog.status.text() == ANNOTATION_ERROR
        else:
            assert dialog.results.get(0) is not None
            assert dialog.status.text() == dialog.page_status(0)
        turn_page(dialog.cleaned, qapp)
        wait(qapp, lambda: dialog.current_row() == 1)
        wait(qapp, lambda: settled(dialog, 1))
        QTest.qWait(600); qapp.processEvents()
        assert 1 in failing
        assert dialog.preview_errors.get(1) == ANNOTATION_ERROR
        assert 1 not in dialog.results
        # The adjacent visible page finished afterwards; it must not replace the error.
        assert dialog.status.text() == ANNOTATION_ERROR
        assert not dialog.save_image.isEnabled()
        if kind == 'annot':
            assert dialog.results.get(2) is not None
            turn_page(dialog.cleaned, qapp)
            wait(qapp, lambda: dialog.current_row() == 2 and dialog.results.get(2) is not None)
            wait(qapp, lambda: settled(dialog, 2))
            QTest.qWait(300); qapp.processEvents()
            assert dialog.status.text() == dialog.page_status(2)
            turn_page(dialog.cleaned, qapp, -1)
            wait(qapp, lambda: dialog.current_row() == 1)
            QTest.qWait(300); qapp.processEvents()
            assert dialog.status.text() == ANNOTATION_ERROR
            turn_page(dialog.cleaned, qapp, -1)
            wait(qapp, lambda: dialog.current_row() == 0)
            wait(qapp, lambda: settled(dialog, 0))
            QTest.qWait(300); qapp.processEvents()
            assert dialog.status.text() == dialog.page_status(0)
        # Changing settings clears the recorded errors and retries.
        dialog.strong_cleanup.setChecked(False)
        dialog.strength.setValue(45)
        wait(qapp, lambda: dialog.results.get(dialog.current_row()) is not None and not dialog.busy)
        assert not dialog.preview_errors
        assert not warnings
    finally:
        dialog.reject(); dialog.deleteLater()


def test_source_page_load_failure_stops_retrying_and_shows_error(host, qapp, tmp_path, monkeypatch):
    import app.pagepreviewlist as preview_module

    window, warnings = host
    path = make_scan_pdf(tmp_path, 'srcfail.pdf')
    assert window.open_files_in_tabs([str(path)])
    window.ws.select_every_page()
    real_render = preview_module.PreviewRender

    class FailThirdPage(real_render):
        def run(self):
            if self.key[1] == 2:
                self.signals.ready.emit(self.key, None, '模拟源图加载失败')
                return
            return super().run()

    monkeypatch.setattr(preview_module, 'PreviewRender', FailThirdPage)
    dialog = WhiteningDialog(window)
    try:
        dialog.resize(1100, 820)
        dialog.show()
        assert not dialog.original.isVisible()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        turn_page(dialog.cleaned, qapp, 2)
        wait(qapp, lambda: dialog.current_row() == 2)
        wait(qapp, lambda: any(key[1] == 2 for key in dialog.original.errors))
        wait(qapp, lambda: 2 in dialog.preview_errors)
        assert dialog.preview_errors[2] == '模拟源图加载失败'
        assert 2 not in dialog.results
        assert dialog.status.text() == '模拟源图加载失败'
        assert not dialog.save_image.isEnabled()
        # The enhanced panel shares the source failures, so it paints the error
        # instead of staying on “正在准备页面…”.
        assert dialog.cleaned.errors is dialog.original.errors
        assert dialog.original.errors[dialog.cleaned.image_key(2)] == '模拟源图加载失败'
        calls = count_process_next(dialog)
        QTest.qWait(2500); qapp.processEvents()
        assert len(calls) <= 2, f'process_next kept retrying: {len(calls)} calls'
        assert not dialog.pump.isActive()
        assert dialog.status.text() == '模拟源图加载失败'
        dialog.cleaned.viewport().repaint(); qapp.processEvents()
    finally:
        dialog.reject(); dialog.deleteLater()


def test_current_page_error_status_survives_adjacent_page_processing(host, qapp, tmp_path, monkeypatch):
    window, _ = host
    path = make_scan_pdf(tmp_path, 'adjacent.pdf')
    assert window.open_files_in_tabs([str(path)])
    window.ws.select_every_page()
    dialog = WhiteningDialog(window)
    try:
        dialog.resize(1100, 820)
        dialog.show()
        wait(qapp, lambda: dialog.results.get(0) is not None and not dialog.busy)
        # Make the current page fail, then let an adjacent visible page be processed.
        dialog.preview_errors[0] = '模拟预览失败：当前页'
        dialog.results.pop(0, None)
        dialog.status.setText(dialog.preview_errors[0])
        neighbours = [dialog.original.rows[position] for position in dialog.original.visible_positions()]
        neighbours = [row for row in neighbours if row != 0]
        assert neighbours, 'expected an adjacent visible page'
        for row in neighbours:
            dialog.results.pop(row, None)
        dialog.schedule()
        wait(qapp, lambda: all(dialog.results.get(row) is not None for row in neighbours) and not dialog.busy)
        QTest.qWait(400); qapp.processEvents()
        assert dialog.current_row() == 0
        assert dialog.status.text() == '模拟预览失败：当前页'
        # Direct calls behave the same way.
        dialog.process_next()
        assert dialog.status.text() == '模拟预览失败：当前页'
    finally:
        dialog.reject(); dialog.deleteLater()

@pytest.mark.parametrize('size',[(940,760),(1380,900)])
@pytest.mark.parametrize('landscape',[False,True])
def test_all_corners_can_be_grabbed_outside_paper_without_jumping(host,qapp,tmp_path,size,landscape):
    window,_=host
    picture=tmp_path/'corner-targets.png';image=scan()
    if landscape:image=image.rotate(90,expand=True)
    image.save(picture);window.open_files_in_tabs([str(picture)])
    dialog=WhiteningDialog(window);dialog.resize(*size);dialog.show()
    try:
        wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
        dialog.crop_button.setChecked(True);qapp.processEvents()
        view=dialog.original;viewport=view.viewport()
        dialog.activateWindow();view.setFocus();qapp.processEvents()
        for corner,(dx,dy) in enumerate(((1,1),(-1,1),(-1,-1),(1,-1))):
            dialog.region_changed(0,FULL_PAGE);qapp.processEvents()
            area=view.area(view.page_model.index(0));point=view.handles(0,area)[corner]
            grab=QPoint(round(point.x()-dx*14),round(point.y()-dy*14))
            assert viewport.rect().contains(grab) and not area.contains(QPointF(grab))
            assert view.handle_at(QPointF(grab))==(0,corner)
            motion=QMouseEvent(QEvent.Type.MouseMove,QPointF(grab),QPointF(viewport.mapToGlobal(grab)),
                Qt.MouseButton.NoButton,Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(viewport,motion);qapp.processEvents()
            assert view.hover_handle==(0,corner)
            assert view.cursor().shape()==Qt.CursorShape.OpenHandCursor
            QTest.mousePress(viewport,Qt.MouseButton.LeftButton,pos=grab)
            assert view.drag[2]==corner and view.regions[0]==FULL_PAGE
            assert view.cursor().shape()==Qt.CursorShape.ClosedHandCursor
            end=grab+QPoint(dx*20,dy*20)
            QTest.mouseMove(viewport,end);qapp.processEvents()
            QTest.mouseRelease(viewport,Qt.MouseButton.LeftButton,pos=end)
            expected=(FULL_PAGE[corner][0]+dx*20/area.width(),FULL_PAGE[corner][1]+dy*20/area.height())
            assert dialog.manual[0][corner]==pytest.approx(expected)
            assert all(dialog.manual[0][i]==FULL_PAGE[i] for i in range(4) if i!=corner)
            assert not dialog.pump.isActive()
        # Keyboard precision follows the selected corner, with a larger Shift step.
        before=dialog.manual[0][3]
        QTest.keyClick(view,Qt.Key.Key_Right)
        QTest.keyClick(view,Qt.Key.Key_Up,Qt.KeyboardModifier.ShiftModifier)
        assert dialog.manual[0][3]==pytest.approx((before[0]+1/area.width(),before[1]-10/area.height()))
    finally:
        dialog.reject();dialog.deleteLater()


def test_crop_batches_enhancement_and_reuses_scaled_source_during_drag(host,qapp,tmp_path,monkeypatch):
    import app.scanwhiteui as module
    window,_=host
    picture=tmp_path/'crop-preview-work.png';scan().save(picture)
    window.open_files_in_tabs([str(picture)])
    dialog=WhiteningDialog(window);dialog.resize(1380,900);dialog.show()
    try:
        wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
        QThreadPool.globalInstance().waitForDone(10000)
        jobs=[];renders=[];scales=[]
        clean=module.whiten_image;render=window.store.render_qimage;scale=QImage.scaled
        def tracked_clean(*args,**kwargs):
            jobs.append(True);return clean(*args,**kwargs)
        def tracked_render(*args,**kwargs):
            renders.append(True);return render(*args,**kwargs)
        def tracked_scale(image,*args,**kwargs):
            scales.append(True);return scale(image,*args,**kwargs)
        monkeypatch.setattr(module,'whiten_image',tracked_clean)
        monkeypatch.setattr(window.store,'render_qimage',tracked_render)
        monkeypatch.setattr(QImage,'scaled',tracked_scale)
        dialog.crop_button.setChecked(True);qapp.processEvents()
        dialog.region_changed(0,FULL_PAGE);qapp.processEvents()
        view=dialog.original;viewport=view.viewport()
        wait(qapp,lambda:bool(view.scaled_papers))
        initial_scales=len(scales)
        for corner,(dx,dy) in enumerate(((1,1),(-1,1),(-1,-1),(1,-1))):
            area=view.area(view.page_model.index(0));point=view.handles(0,area)[corner].toPoint()
            QTest.mousePress(viewport,Qt.MouseButton.LeftButton,pos=point)
            for step in range(1,41):
                QTest.mouseMove(viewport,point+QPoint(dx*step,dy*step));qapp.processEvents()
            QTest.mouseRelease(viewport,Qt.MouseButton.LeftButton,pos=point+QPoint(dx*40,dy*40))
            assert dialog.manual[0][corner]==pytest.approx((FULL_PAGE[corner][0]+dx*40/area.width(),
                                                          FULL_PAGE[corner][1]+dy*40/area.height()))
            # Let the old debounce interval elapse between adjusting corners.
            QTest.qWait(150);qapp.processEvents()
            assert not dialog.pump.isActive() and not dialog.busy and not jobs
            assert not renders and len(scales)==initial_scales
            assert dialog.results=={} and len(view.scaled_papers)<=2
        assert dialog.save_image.isEnabled() is False
        finish=dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert finish.text()=='完成裁纸' and finish.isEnabled()
        QTest.mouseClick(finish,Qt.MouseButton.LeftButton)
        assert not dialog.closed and not dialog.crop_button.isChecked()
        wait(qapp,lambda:dialog.results.get(0) is not None and not dialog.busy)
        assert len(jobs)==1 and not renders
        assert finish.text()=='应用到文档' and dialog.save_image.isEnabled()
    finally:
        dialog.reject();dialog.deleteLater()


def test_whiten_dark_shadow_colored_ink_has_no_complementary_halo_and_preserves_hue():
    from app.colorcleanup import CleanupSettings, clean_image
    w, h = 900, 640
    img = Image.new('RGB', (w, h))
    px = img.load()
    for y in range(h):
        for x in range(w):
            if y >= 320:
                px[x, y] = (104, 99, 89)  # dark warm shadow below val=125
            else:
                t = x / (w - 1)
                px[x, y] = (round(155 * (1 - t) + 230 * t), round(135 * (1 - t) + 234 * t), round(100 * (1 - t) + 238 * t))
    draw = ImageDraw.Draw(img)
    draw.text((50, 355), 'Printed dark text 84 / 7 =', fill=(22, 22, 22), font_size=26)
    draw.text((60, 425), 'RED SHADOW NOTE', fill=(195, 28, 46), font_size=34)
    draw.text((60, 515), 'BLUE SHADOW NOTE', fill=(32, 72, 198), font_size=34)
    draw.rectangle((620, 80, 840, 240), fill=(190, 28, 42))  # large solid colored graphic

    whitened = whiten_image(img, mode='color', strength=45)
    # Paper immediately above/below dark-shadow red & blue text must be spotless white (zero cyan/yellow neon halo).
    for pt in ((160, 412), (160, 472), (160, 502), (160, 565), (120, 220), (500, 220)):
        r, g, b = whitened.getpixel(pt)
        assert min(r, g, b) > 245 and max(r, g, b) - min(r, g, b) < 10, f'Halo or unwhitened paper at {pt}: {(r, g, b)}'
    # Large solid red graphic keeps vivid red interior instead of blowing out to white.
    gr, gg, gb = whitened.getpixel((730, 160))
    assert gr > 200 and gg < 90 and gb < 110, f'Large red banner distorted: {(gr, gg, gb)}'
    # True red and royal-blue hues survive whitening so downstream color cleanup removes both cleanly.
    cleaned, _ = clean_image(whitened, CleanupSettings(colors=((210, 25, 45), (30, 65, 210)), remove_fringe=True))
    for box in ((50, 415, 460, 475), (50, 505, 480, 565)):
        colored = sum(1 for r, g, b in cleaned.crop(box).get_flattened_data() if max(r, g, b) - min(r, g, b) > 30)
        assert colored == 0, f'Whitened colored text failed downstream color cleanup in {box}: {colored} px'
