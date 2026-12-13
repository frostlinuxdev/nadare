# SPDX-License-Identifier: GPL-3.0-or-later
"""The text over the hero art stays readable on bright, busy key art (#2427).

On a light hero (Neverness to Everness) the PLAYING button, the meta line and the
notice with its links nearly disappeared: the scrims fade out toward the top right,
where these lines run. Each line now gets its own dark backing, and PLAYING is solid.
"""

import pytest
from PyQt6.QtGui import QColor, QImage, QPixmap
from PyQt6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton

from nadare.gui import theme
from nadare.gui.game_view import HERO_BACKING, HERO_LINK, GameView, HeroCard

LIGHT_ART = QColor("#f4f6fa")


def luminance(c: QColor) -> float:
    def ch(v: int) -> float:
        x = v / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(c.red()) + 0.7152 * ch(c.green()) + 0.0722 * ch(c.blue())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def over(top: QColor, under: QColor) -> QColor:
    """``top`` (with its alpha) composited over the opaque ``under``."""
    a = top.alpha() / 255
    return QColor(
        round(top.red() * a + under.red() * (1 - a)),
        round(top.green() * a + under.green() * (1 - a)),
        round(top.blue() * a + under.blue() * (1 - a)),
    )


def most_unlike(img: QImage, bg: QColor, x0: int, y0: int, x1: int, y1: int) -> QColor:
    best = bg
    for x in range(max(0, x0), min(img.width(), x1)):
        for y in range(max(0, y0), min(img.height(), y1)):
            c = img.pixelColor(x, y)
            if contrast(c, bg) > contrast(best, bg):
                best = c
    return best


@pytest.fixture
def app():
    application = QApplication.instance() or QApplication([])
    application.setStyleSheet(theme.stylesheet())
    return application


def test_playing_is_solid_over_light_art(app):
    frame = QFrame()
    frame.setObjectName("Hero")
    frame.setStyleSheet(f"QFrame#Hero {{ background: {LIGHT_ART.name()}; }}")
    row = QHBoxLayout(frame)
    playing = QPushButton("PLAYING")
    playing.setObjectName("Playing")
    playing.setEnabled(False)
    row.addWidget(playing)
    frame.resize(500, 90)
    frame.show()
    app.processEvents()
    img = frame.grab(playing.geometry()).toImage()
    bg = img.pixelColor(6, img.height() // 2)
    ink = most_unlike(img, bg, 0, 0, img.width(), img.height())
    frame.close()
    assert contrast(bg, LIGHT_ART) >= 3.0, "PLAYING is see-through over the art"
    assert contrast(ink, bg) >= 4.5, "PLAYING text is not readable on its own background"


@pytest.mark.parametrize("name", ["Muted", "Dim", "Hint"])
def test_header_lines_get_a_backing_over_white_art(app, name):
    hero = HeroCard()
    art = QPixmap(1000, 320)
    art.fill(LIGHT_ART)
    hero.set_source(art)
    hero.resize(1000, 320)
    # Where the scrims are weakest: the upper right of the copy column.
    label = QLabel("v1.5.8 · 1 min played", hero)
    label.setObjectName(name)
    label.adjustSize()
    label.move(560, 70)
    hero.set_backed([label])
    hero.show()
    app.processEvents()
    img = hero.grab().toImage()
    g = label.geometry()
    bg = img.pixelColor(g.left() - 3, g.center().y())
    ink = most_unlike(img, bg, g.left(), g.top(), g.right() + 1, g.bottom() + 1)
    hero.close()
    assert contrast(ink, bg) >= 4.5, f"{name} text over light art: {contrast(ink, bg):.2f}"


def render(size: tuple[int, int], place) -> QImage:
    """The hero over plain light art, with the labels ``place(hero)`` makes and backs."""
    hero = HeroCard()
    art = QPixmap(*size)
    art.fill(LIGHT_ART)
    hero.set_source(art)
    hero.resize(*size)
    hero.set_backed(place(hero))
    hero.show()
    QApplication.processEvents()
    img = hero.grab().toImage()
    hero.close()
    return img


def test_art_away_from_the_text_is_not_darkened(app):
    """The backing sits behind the lines only; the key art stays the subject."""

    def one_label(hero):
        label = QLabel("Direct download", hero)
        label.adjustSize()
        label.move(40, 70)
        return [label]

    plain = render((1000, 320), lambda hero: [])
    backed = render((1000, 320), one_label)
    for point in ((950, 40), (600, 160), (300, 70)):
        assert backed.pixelColor(*point) == plain.pixelColor(*point)
    assert backed.pixelColor(45, 75) != plain.pixelColor(45, 75)


def test_hidden_or_empty_lines_get_no_backing(app):
    def two_labels(hero):
        empty = QLabel("", hero)
        empty.setGeometry(400, 20, 150, 20)
        hidden = QLabel("hidden", hero)
        hidden.setGeometry(400, 60, 150, 20)
        hidden.setVisible(False)
        return [empty, hidden]

    plain = render((600, 200), lambda hero: [])
    backed = render((600, 200), two_labels)
    for y in (30, 70):
        assert backed.pixelColor(470, y) == plain.pixelColor(470, y)


def test_notice_links_read_on_the_backing():
    backing = over(HERO_BACKING, LIGHT_ART)
    assert contrast(QColor(HERO_LINK), backing) >= 4.5


def test_the_game_page_backs_its_header_lines(app):
    view = GameView()
    backed = set(view.hero._backed)
    for widget in (
        view.backend_label,
        view.version_label,
        view.choice_label,
        view.account_label,
        view.notice_label,
    ):
        assert widget in backed
    view._notice_kind = ""
    assert f'style="color:{HERO_LINK}"' in view._notice_link("https://example.org", "Official site")
    view.deleteLater()
    app.processEvents()
