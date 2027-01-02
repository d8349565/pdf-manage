"""Local, decorative avatars for the unranked acknowledgements."""
from random import sample

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import QGridLayout, QLabel


# Store only the display names. Anonymous and incomplete names share the general thanks.
SUPPORTERS = (
    '御**行', 'A**N', '小*明', '范**', 'l**o',
    '开', '不**名', '杜**', '何***默', 'A****e',
    'C*******g',
)

# All motifs use the same 64-unit artboard and rounded ink strokes.
_INK = '#234B45'
_PAPER = '#FFFEF5'
_GOLD = '#F7BA52'
_TEAL = '#3F9989'
_CORAL = '#EA8061'


class _Drawing:
    def __init__(self, painter):
        self.painter = painter

    def _style(self, fill, ink, width):
        self.painter.setBrush(QColor(fill) if fill else Qt.BrushStyle.NoBrush)
        self.painter.setPen(QPen(QColor(ink), width, Qt.PenStyle.SolidLine,
                                 Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                            if ink else Qt.PenStyle.NoPen)

    def path(self, start, *segments, fill=None, ink=_INK, width=1.8):
        """A point draws a line. Two points give the control and end of a curve."""
        shape = QPainterPath(QPointF(*start))
        for segment in segments:
            if len(segment) == 2:
                shape.lineTo(*segment)
            else:
                shape.quadTo(*segment)
        if fill:
            shape.closeSubpath()
        self._style(fill, ink, width)
        self.painter.drawPath(shape)

    def oval(self, x, y, rx, ry, fill, ink=_INK, width=1.8):
        self._style(fill, ink, width)
        self.painter.drawEllipse(QPointF(x, y), rx, ry)

    def box(self, x, y, w, h, radius, fill, ink=_INK, width=1.8):
        self._style(fill, ink, width)
        self.painter.drawRoundedRect(QRectF(x, y, w, h), radius, radius)

    def shadow(self, x=32, y=49, radius=13):
        self.oval(x, y, radius, 2.1, '#1920443D', None)


def _book(d):
    d.shadow(y=46, radius=17)
    d.box(12, 21, 40, 24, 3, _TEAL)
    d.path((15, 18), (24, 16, 32, 21), (40, 16, 49, 18), (49, 40),
           (40, 38, 32, 43), (24, 38, 15, 40), fill=_PAPER)
    d.path((32, 21), (32, 43), ink='#608579', width=1.4)
    for y in (24, 29, 34):
        d.path((19, y), (23, y - 1, 28, y + 1), ink='#8CAA9B', width=1.3)
    d.path((36, 34), (40, 32, 45, 33), ink='#8CAA9B', width=1.3)
    d.path((38, 19), (38, 29), (41, 26), (44, 28), (44, 17.5), fill=_CORAL, width=1.4)


def _plane(d):
    d.path((11, 42), (13, 44, 16, 44), ink='#5793BD', width=1.6)
    d.path((19, 43), (21, 41), ink='#5793BD', width=1.6)
    d.path((12, 25), (51, 15), (36, 49), (29, 36), (24, 40), (25, 31), fill=_PAPER)
    d.path((25, 31), (51, 15), (29, 36), (24, 40), fill='#8DC8EA', width=1.5)
    d.path((12, 25), (25, 31))


def _lamp(d):
    d.shadow()
    d.path((20, 30), (38, 30), (47, 46), (12, 46), fill='#62FFCF4E', ink=None)
    d.oval(28, 29, 4.5, 5, '#FFE498', width=1.4)
    d.path((38, 20), (47, 30), (37, 45), width=3.2)
    d.oval(47, 30, 2.8, 2.8, _GOLD)
    d.path((16, 29), (22, 18, 30, 17), (38, 16, 40, 29), fill=_TEAL)
    d.path((24, 23), (27, 20, 30, 20), ink='#B2E3CC', width=1.8)
    d.path((20, 47), (22, 42, 27, 42), (39, 42), (44, 42, 45, 47), fill=_PAPER)
    d.path((22, 33), (20, 36), ink='#C78E2C', width=1.6)


def _pen(d):
    d.path((13, 48), (19, 46, 25, 48), (35, 51, 44, 46), ink='#8D75AC', width=1.7)
    d.path((15, 45), (20, 27), (31, 22), (40, 31), (34, 41), fill=_GOLD)
    d.path((15, 45), (26, 35), width=1.6)
    d.oval(27, 34, 2.3, 2.3, _PAPER, width=1.4)
    d.path((29, 23), (40, 12), (42, 10, 45, 13), (51, 19), (53, 21, 50, 24),
           (40, 34), fill='#706292')
    d.path((30, 22), (42, 34), (39, 37), (27, 25), fill='#FDF4DE', width=1.5)
    d.path((36, 21), (43, 14), ink='#DCD4F3', width=2)


def _coffee(d):
    d.shadow()
    d.path((25, 20), (21, 17, 25, 13), ink='#668A83', width=1.6)
    d.path((34, 19), (38, 16, 34, 11), ink='#668A83', width=1.6)
    d.oval(44, 33, 7.5, 6.5, _PAPER)
    d.oval(44, 33, 4, 3, '#D7F2EB', width=1.4)
    d.path((16, 26), (43, 26), (42, 37), (41, 46, 30, 46), (18, 46, 17, 37), fill=_PAPER)
    d.path((16.5, 30), (29, 34, 42.5, 30), (42, 38), (29, 43, 17, 38), fill=_TEAL, width=1.3)
    d.oval(29.5, 26, 13.5, 3.8, '#945636')
    d.path((23, 26), (28, 24, 34, 26), ink='#FFE0AE', width=1.4)
    d.path((29, 34), (25, 31, 25, 35), (26, 37, 29, 38.5),
           (35, 35, 32, 33.5), (31, 32.5, 29, 34), fill='#FFEDC2', ink=None)
    d.path((14, 46), (45, 46), width=2.1)


def _ginkgo(d):
    d.shadow(x=38, y=50, radius=8)
    d.path((44, 49), (33, 46, 28, 33), width=2)
    d.path((37, 44), (35, 31, 50, 29), (53, 39, 44, 43), fill='#EAA453', width=1.5)
    d.path((37, 44), (45, 36), ink='#97582B', width=1.3)
    d.path((30, 39), (14, 39, 11, 26), (11, 20, 20, 16), (24, 23), (24, 14),
           (35, 9, 43, 18), (45, 30, 30, 39), fill='#FAC451')
    for x, y in ((16, 26), (25, 26), (30, 17), (38, 20)):
        d.path((30, 37), (x + 1, y + 5, x, y), ink='#CF852E', width=1.2)
    d.path((14, 25), (15, 22, 18, 21), ink='#FFF0B4', width=2.1)


def _mail(d):
    d.shadow(y=47, radius=16)
    d.box(13, 20, 38, 25, 3, _PAPER)
    d.path((14, 43), (29, 30), (35, 30), (50, 43), fill='#FFE3BE', width=1.5)
    d.path((14, 22), (30, 34, 32, 34), (35, 34, 50, 22), fill='#FFF8E3')
    d.oval(32, 34, 5.1, 5.1, '#E77864', width=1.5)
    d.path((30, 34), (32, 36), (35, 32), ink='#FFEAC2', width=1.3)


def _boat(d):
    d.path((32, 13), (32, 39), width=1.9)
    d.path((32, 13), (42, 16), (32, 19), fill=_CORAL, width=1.4)
    d.path((29, 18), (15, 35), (29, 35), fill=_PAPER)
    d.path((35, 22), (47, 35), (35, 35), fill='#FFD686')
    d.path((12, 38), (52, 38), (44, 46), (20, 46), fill='#54B1BE')
    d.path((18, 41), (45, 41), ink='#DFFFFA', width=1.5)
    d.path((14, 49), (18, 46, 23, 49), (28, 52, 33, 49), (38, 46, 43, 49),
           (47, 51, 50, 49), ink='#518FAD', width=1.7)


def _stamp(d):
    d.shadow(y=51, radius=15)
    d.painter.translate(32, 32)
    d.painter.rotate(-12)
    d.painter.translate(-32, -32)
    d.box(18, 41, 28, 7, 2, '#E0735F')
    d.path((27, 35), (29, 29, 25, 23), (19, 13, 32, 12), (45, 13, 39, 23),
           (35, 29, 37, 35), fill='#D89360')
    d.path((28, 19), (28, 16, 32, 16), ink='#FFE2A7', width=2.2)
    d.box(15, 33, 34, 11, 3, '#ECB77E')
    d.box(26, 36, 12, 5, 1.5, _PAPER, width=1.4)


def _sprout(d):
    d.shadow(y=50, radius=12)
    d.path((32, 37), (31, 26, 40, 20), width=2.2)
    d.path((33, 33), (27, 26, 24, 26), width=2.1)
    d.path((33, 27), (31, 13, 48, 13), (47, 30, 33, 27), fill='#57AB83')
    d.path((30, 30), (16, 35, 14, 20), (28, 18, 30, 30), fill='#96CB7D')
    d.path((34, 26), (42, 19), ink='#377459', width=1.4)
    d.path((21, 25), (30, 30), ink='#52835E', width=1.4)
    d.path((21, 34), (43, 34), (40, 48), (24, 48), fill='#EC9476')
    d.box(19, 32, 26, 5, 2, '#FFE0A5')
    d.path((26, 40), (27, 44), ink='#FFDEBD', width=2)


def _bookmark(d):
    d.shadow(y=51, radius=12)
    d.path((20, 49), (20, 21), (20, 17, 24, 17), (40, 17), (44, 17, 44, 21),
           (44, 49), (32, 43), fill='#FFFAEF')
    d.oval(32, 22, 2.1, 2.1, '#FCC4BF', width=1.4)
    d.path((32, 22), (26, 14, 33, 11), (38, 9, 40, 13), ink='#C25775', width=2.2)
    d.oval(36, 31, 4, 4, '#F6B450', ink=None)
    d.path((20, 37), (27, 28), (36, 40), (20, 40), fill='#97CDBE', width=1.4)
    d.path((20, 41), (38, 34), (44, 38), (44, 49), (32, 43), (20, 49), fill='#4A9689', width=1.5)


def _crane(d):
    d.shadow(y=48, radius=12)
    d.path((21, 32), (33, 13), (41, 35), fill='#F39870')
    d.path((19, 36), (15, 24), (10, 25), (15, 20), (20, 21), (27, 34), fill='#FFF6DF')
    d.path((35, 35), (53, 20), (45, 39), fill='#FFB87A')
    d.path((18, 36), (33, 29), (46, 38), (32, 45), fill='#FFF7E5')
    d.path((18, 36), (33, 25), (46, 38), fill=_PAPER)
    d.path((18, 36), (36, 36), (32, 45), fill='#FFD2A3', width=1.5)


# Each tint has a single illustration. Assign both independently of the names.
_ILLUSTRATIONS = (
    ('#E4F0DF', _book), ('#DDECFB', _plane), ('#E3F0D6', _lamp),
    ('#EDE6F9', _pen), ('#D7F2EB', _coffee), ('#FBF1D3', _ginkgo),
    ('#FCE7DF', _mail), ('#DBF1F5', _boat), ('#F9E4D9', _stamp),
    ('#ECF2DB', _sprout), ('#F8E5EF', _bookmark), ('#FCEAD5', _crane),
)


def _avatar(illustration):
    tint, draw = illustration
    pixmap = QPixmap(104, 104)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(pixmap.width() / 64, pixmap.height() / 64)
        art = _Drawing(painter)
        art.oval(32, 32, 30.8, 30.8, tint, QColor(tint).darker(110), 1.2)
        draw(art)
    pixmap.setDevicePixelRatio(2)
    return pixmap


def supporter_grid():
    grid = QGridLayout()
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(4)
    illustrations = sample(_ILLUSTRATIONS, len(_ILLUSTRATIONS))
    for index, nickname in enumerate(sample(SUPPORTERS, len(SUPPORTERS))):
        row, column = divmod(index, 5)
        icon = QLabel()
        icon.setPixmap(_avatar(illustrations[index % len(illustrations)]))
        name = QLabel(nickname)
        name.setTextFormat(Qt.TextFormat.PlainText)
        grid.setColumnStretch(column, 1)
        grid.addWidget(icon, row * 3, column, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(name, row * 3 + 1, column, Qt.AlignmentFlag.AlignCenter)
        if row:
            grid.setRowMinimumHeight(row * 3 - 1, 6)
    return grid
