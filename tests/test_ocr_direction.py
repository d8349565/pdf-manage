"""Page consensus avoids rotating symmetric numeric fields independently."""
from types import SimpleNamespace

import pytest
from app.ocr.worker import refine_numeric_directions, stabilize_short_directions


class Crop:
    def __init__(self,width,rotation=0):
        self.shape=(20,width,3); self.rotation=rotation
    def copy(self):
        return Crop(self.shape[1],self.rotation)
    def __getitem__(self,key):
        return Crop(self.shape[1],180-self.rotation)


def result(labels):
    return SimpleNamespace(cls_res=[(label,.99) for label in labels],img_list=[Crop(100 if index<3 else 40,180 if label=='180' else 0) for index,label in enumerate(labels)])


def test_upright_page_keeps_short_numeric_fields_upright():
    crops=[Crop(100),Crop(100),Crop(100),Crop(40)]
    classified=result(['0','0','0','180'])
    stabilize_short_directions(crops,classified,.9)
    assert classified.img_list[-1].rotation==0


def test_upside_down_page_corrects_short_fields_with_page():
    crops=[Crop(100),Crop(100),Crop(100),Crop(40)]
    classified=result(['180','180','180','0'])
    stabilize_short_directions(crops,classified,.9)
    assert classified.img_list[-1].rotation==180


def test_ambiguous_page_and_long_independent_region_keep_classifier_choice():
    crops=[Crop(100),Crop(100),Crop(100),Crop(40),Crop(100)]
    classified=SimpleNamespace(cls_res=[('0',.99),('0',.99),('180',.99),('180',.99),('180',.99)],img_list=list(crops))
    before=classified.img_list.copy()
    stabilize_short_directions(crops,classified,.9)
    assert all(a is b for a,b in zip(before,classified.img_list))


def test_short_table_labels_can_correct_an_inverted_number_without_wide_crops():
    crops = [Crop(40) for _ in range(5)]
    classified = result(['0', '0', '0', '180', '0'])
    recognized = SimpleNamespace(txts=('编号', '项目', '金额', '86000', '00100'), scores=(.99,)*5, imgs=None)
    read = lambda images: SimpleNamespace(txts=('00098',), scores=[.99])
    refine_numeric_directions(crops, classified, recognized, .9, read)
    assert recognized.txts == ('编号', '项目', '金额', '00098', '00100')


def test_numeric_retry_respects_a_real_upside_down_area():
    crops = [Crop(40) for _ in range(4)]
    classified = result(['180', '180', '180', '0'])
    recognized = SimpleNamespace(txts=('编号', '项目', '金额', '86000'), scores=(.99,)*4, imgs=None)

    def read(images):
        assert [image.rotation for image in images] == [180]
        return SimpleNamespace(txts=('00098',), scores=[.99])

    refine_numeric_directions(crops, classified, recognized, .9, read)
    assert recognized.txts[-1] == '00098'


def test_ambiguous_rotated_number_is_not_exposed_as_certain():
    crops = [Crop(40) for _ in range(2)]
    classified = result(['0', '180'])
    recognized = SimpleNamespace(txts=('编号', '86000'), scores=[.99]*2)
    read = lambda images: SimpleNamespace(txts=('00098',), scores=[.99])
    refine_numeric_directions(crops, classified, recognized, .9, read)
    assert recognized.scores[-1] < .65
    assert recognized.txts[-1] == '86000'


@pytest.mark.parametrize('rotation,label,turn', [
    (0, '0', 0), (1, '0', 90), (2, '180', 180), (3, '180', 270)])
def test_page_turn_uses_text_axis_and_consensus_not_paper_size(tmp_path, rotation, label, turn):
    cv = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    pytest.importorskip('rapidocr')
    from app.ocr.field_reader import page_turn
    # A square page cannot be oriented from its dimensions.
    image = np.full((800, 800), 255, np.uint8)
    for row in range(6):
        cv.putText(image, 'Sample text', (80, 110+row*88), cv.FONT_HERSHEY_SIMPLEX, 1.2, 0, 2)
    path = tmp_path / '方向.png'
    cv.imencode('.png', np.rot90(image, rotation))[1].tofile(str(path))
    def classify(crops):
        assert 3 <= len(crops) <= 7
        assert all(c.shape[1] > 2*c.shape[0] for c in crops)
        return SimpleNamespace(cls_res=[(label, .99)]*len(crops))
    assert page_turn(SimpleNamespace(text_cls=classify), path) == turn
    def disagree(crops):
        return SimpleNamespace(cls_res=[('0' if i%2 else '180', .99) for i in range(len(crops))])
    assert page_turn(SimpleNamespace(text_cls=disagree), path) is None
    image.fill(255)
    cv.imencode('.png', image)[1].tofile(str(path))
    assert page_turn(SimpleNamespace(), path) is None
