# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The launcher stylesheet, split out of :mod:`nadare.gui.theme` (#1601).

The colour constants and the icon paths come from ``theme``; ``theme`` imports this
module back at the bottom, after its palette is defined.
"""

from __future__ import annotations

from pathlib import Path

from .theme import (
    ACCENT,
    ACCENT_DEEP,
    ACCENT_HI,
    ACCENT_INK,
    BAD,
    BG,
    BORDER,
    BORDER_HI,
    BUTTON_TEXT,
    CARD_RADIUS,
    CONSOLE_BG,
    DIM,
    DISABLED_BG,
    DISABLED_TEXT,
    ELEV,
    FIELD_BG,
    INFO,
    LINE,
    LINE_SOFT,
    MUTED,
    OK,
    PANEL,
    PANEL_2,
    PANEL_3,
    SCROLL,
    SCROLL_HI,
    TEXT,
    TEXT_SOFT,
    WARN,
)

__all__ = [
    "STYLESHEET",
    "_ARROW_ICON",
    "_ARROW_IMAGE",
    "_CHECK_ICON",
    "_CHECK_IMAGE",
    "_UP_ARROW_ICON",
    "_UP_ARROW_IMAGE",
    "_qss_url",
]


#: Object-name based stylesheet. Widgets opt in with ``setObjectName``.
#: Tick drawn inside a checked box (dark ink on the accent). Without the file the
#: box still shows as accent-filled, just without the mark.
_CHECK_ICON = Path(__file__).resolve().parent.parent / "assets" / "icons" / "check.svg"


def _qss_url(path: Path) -> str:
    """A quoted ``url(...)``: an unquoted one breaks on a path with a space (#1207 b245)."""
    text = path.as_posix().replace("\\", "\\\\").replace('"', '\\"')
    return f'url("{text}")'


_CHECK_IMAGE = f"image: {_qss_url(_CHECK_ICON)};" if _CHECK_ICON.is_file() else ""
# Qt draws the CSS zero-size border triangle as a small bar ("="), so the arrow is an icon.
# Its stroke is MUTED; keep the two in step.
_ARROW_ICON = _CHECK_ICON.with_name("chevron-down.svg")
_ARROW_IMAGE = f"image: {_qss_url(_ARROW_ICON)};" if _ARROW_ICON.is_file() else "image: none;"
_UP_ARROW_ICON = _CHECK_ICON.with_name("chevron-up.svg")
_UP_ARROW_IMAGE = (
    f"image: {_qss_url(_UP_ARROW_ICON)};" if _UP_ARROW_ICON.is_file() else "image: none;"
)


STYLESHEET = f"""
* {{
    color: {TEXT};
    font-size: 13px;
    font-family: "Inter", "Cantarell", "Noto Sans", "Segoe UI", sans-serif;
}}
QMainWindow, QWidget#Root, QScrollArea#GameScroll QWidget#Page {{ background: {BG}; }}
QWidget#Page, QStackedWidget {{ background: transparent; }}
QLabel {{ background: transparent; }}
QMessageBox, QDialog {{ background: {PANEL}; }}
QMessageBox QLabel {{
    color: {TEXT};
    selection-background-color: {ACCENT_DEEP};
    selection-color: {TEXT};
}}
/* The box is measured before it is on its screen, where the font can be a little wider: spare
   room at the end of the line keeps its last letter visible (#2824). */
QMessageBox QLabel#qt_msgbox_label, QMessageBox QLabel#qt_msgbox_informativelabel {{
    padding-right: 18px;
}}

/* ---- typography ------------------------------------------------------- */
QLabel#Title {{ font-size: 21px; font-weight: 800; letter-spacing: 1.5px; }}
QLabel#Brand {{ font-size: 22px; font-weight: 800; letter-spacing: 3px; }}
QLabel#BrandDot {{ color: {ACCENT}; font-size: 22px; font-weight: 800; }}
QLabel#Subtitle {{ color: {MUTED}; font-size: 12px; }}
QLabel#HeroTitle {{ font-size: 31px; font-weight: 800; letter-spacing: -0.5px; }}
QScrollArea#GameScroll QLabel#HeroTitle {{
    font-family: "Inter Display", "Inter", sans-serif;
    font-size: 60px; font-weight: 700; letter-spacing: -0.6px; color: #f5f5f8;
}}
QLabel#HeroKicker {{ color: {MUTED}; font-size: 10px; font-weight: 700;
                     letter-spacing: 2px; }}
QLabel#Section {{ color: {MUTED}; font-size: 10px; font-weight: 700;
                  letter-spacing: 2px; }}
QLabel#Hint {{ color: {TEXT_SOFT}; }}
QLabel#Muted {{ color: {MUTED}; }}
QLabel#Dim {{ color: {DIM}; font-size: 11px; }}
QLabel#Accent {{ color: {ACCENT}; font-weight: 700; }}
QLabel#StateGood, QLabel#StateWarn, QLabel#StateBad {{ font-weight: 700; }}
QLabel#StateGood {{ color: {OK}; }}
QLabel#StateWarn {{ color: {WARN}; }}
QLabel#StateBad {{ color: {BAD}; }}

/* ---- status pills ----------------------------------------------------- */
QLabel#Pill {{
    background: {PANEL_3};
    border: 1px solid {LINE};
    border-radius: 7px;
    padding: 3px 9px;
    font-size: 9px;
    font-weight: 750;
    letter-spacing: 1px;
    color: {MUTED};
}}
QLabel#Pill[state="good"] {{
    background: rgba(61, 139, 253, 0.14);
    border-color: rgba(61, 139, 253, 0.38);
    color: {ACCENT};
}}
QLabel#Pill[state="warn"] {{
    background: rgba(245, 200, 106, 0.14);
    border-color: rgba(245, 200, 106, 0.38);
    color: {WARN};
}}
QLabel#Pill[state="bad"] {{
    background: rgba(255, 138, 138, 0.14);
    border-color: rgba(255, 138, 138, 0.40);
    color: {BAD};
}}
QLabel#Pill[state="info"] {{
    background: rgba(138, 180, 255, 0.14);
    border-color: rgba(138, 180, 255, 0.38);
    color: {INFO};
}}

/* ---- sidebar ---------------------------------------------------------- */
QFrame#BrandMark {{
    background: {ACCENT};
    border-radius: 10px;
}}
QLabel#BrandGlyph {{ color: {ACCENT_INK}; font-size: 17px; font-weight: 900; }}
QLabel#RailBeta {{ color: {ACCENT_HI}; font-size: 9px; font-weight: 700;
    background: rgba(61, 139, 253, 0.14);
    border: 1px solid rgba(110, 168, 255, 0.45); border-radius: 6px; padding: 1px 6px; }}
QLabel#BrandCJK {{ color: #8fa6cf; font-size: 12px; font-weight: 600; letter-spacing: 3px; }}
QWidget#LibraryBrand, QWidget#LibraryBrand QLabel {{ background: transparent; }}
QWidget#LibraryBrand QLabel#BrandCJK {{ color: #dbe8ff; }}
QWidget#LibraryBrand QLabel#RailBeta {{ color: #dbe8ff; background: rgba(10, 16, 28, 0.55);
    border-color: rgba(110, 168, 255, 0.6); }}
QLabel#SidebarHeading {{ color: #8b9dc0; font-size: 10px; font-weight: 700;
    letter-spacing: 2px; }}
QLabel#RailVersion {{ color: {DIM}; font-size: 10px; background: transparent; }}
QScrollArea#SidebarScroll {{ background: transparent; border: none; }}
QWidget#SidebarGamesContainer {{ background: transparent; }}
QFrame#SidebarDivider {{ background: rgba(255, 255, 255, 46); border: none; }}

/* ---- short messages --------------------------------------------------- */
QFrame#DownloadRow {{ background: #0c121e;
    border: 1px solid #192232;
    border-radius: 12px; }}
QFrame#DownloadRow:hover {{ background: #101927;
    border-color: rgba(255, 255, 255, 0.20); }}
QFrame#DownloadRow:focus {{ border-color: {ACCENT}; }}
QLabel#RowTitle {{ color: #f5f5f8; font-size: 17px; font-weight: 600; }}
QLabel#RowTitle[state="runner"] {{ font-size: 13px; }}
QLabel#RowPercent {{ font-family: "Inter Display", "Inter", sans-serif;
    color: #ffffff; font-size: 28px; font-weight: 700; }}
QProgressBar#RowBar {{ height: 6px; max-height: 6px; min-height: 6px; border-radius: 3px;
    background: #192333; }}
QProgressBar#RowBar::chunk {{ border-radius: 3px; }}
QPushButton#RowPrimary {{ background: {ACCENT};
    color: {ACCENT_INK}; font-weight: 600;
    border: 1px solid {ACCENT}; border-radius: 8px; padding: 8px 16px; }}
QPushButton#RowPrimary:hover {{ background: {ACCENT_HI}; border-color: {ACCENT_HI}; }}
QPushButton#RowPrimary:pressed {{ background: {ACCENT_DEEP}; border-color: {ACCENT_DEEP}; }}
QPushButton#RowPrimary:focus {{ border-color: {TEXT}; }}
QPushButton#RowPrimary:disabled {{ background: #16283c; color: #6d8db8; border-color: #16283c; }}
QLabel#EmptyTitle {{ font-family: "Inter Display", "Inter", sans-serif;
    color: #f5f5f8; font-size: 22px; font-weight: 700; }}
QLabel#EmptyText, QLabel#PageHint {{ color: #c7c7ca; font-size: 14px; }}
QLabel#FieldLabel, QCheckBox#Toggle[setting="true"] {{ color: #d9d9dc; font-size: 14px; }}
QFrame#Card QLabel#Subtitle, QFrame#Card QLabel#Muted, QFrame#DownloadRow QLabel#Muted {{
    color: #a9a9ac; }}
QLabel#Wordmark {{ font-family: "Inter Display", "Inter", sans-serif;
    color: #ffffff; font-size: 21px; font-weight: 800; letter-spacing: 3px; }}
QLabel#CardTitle {{ color: #f5f5f8; font-size: 16px; font-weight: 600; }}
QPushButton#SectionLink {{ text-align: left; background: transparent; border: none;
    border-radius: 8px; padding: 9px 12px; color: #c7c7ca; font-size: 14px; font-weight: 500; }}
QPushButton#SectionLink:hover {{ background: rgba(255, 255, 255, 0.07); color: {TEXT}; }}
QPushButton#SectionLink:checked {{ background: rgba(61, 139, 253, 0.24); color: #ffffff;
    font-weight: 600; }}
QPushButton#SectionLink:focus {{ background: #151d2b; color: #ffffff; }}
QPushButton#Primary[compact="true"] {{ padding: 10px 22px; font-size: 14px; }}
QFrame#Toast[error="true"] {{ background: #0d131f; border-color: #6b3038; }}
QFrame#Toast {{ background: #0c121c; border: 1px solid #1c2639; border-radius: 12px; }}
QLabel#ToastText {{ color: #ececef; font-size: 14px; background: transparent; }}

/* ---- top bar / breadcrumbs ------------------------------------------- */
QWidget#TopBar {{
    background: rgba(10, 15, 24, 0.92);
    border-bottom: 1px solid {LINE_SOFT};
}}
QLabel#Breadcrumb {{ color: {DIM}; font-size: 11px; }}
QLabel#BreadcrumbStrong {{ color: {TEXT_SOFT}; font-size: 11px; font-weight: 600; }}

/* ---- cards ------------------------------------------------------------ */
QFrame#Card {{
    background: #0c121e;
    border: 1px solid #192232;
    border-radius: {CARD_RADIUS}px;
}}
QFrame#Hero {{
    background: {PANEL_2};
    border: 1px solid {BORDER};
    border-radius: 16px;
}}
/* On the game page the page paints the art, behind the hero and edge to edge. */
QScrollArea#GameScroll QFrame#Hero {{ background: transparent; border: none; border-radius: 0; }}
QFrame#StatsBar {{
    background: {PANEL};
    border: 1px solid {LINE_SOFT};
    border-radius: 10px;
}}
QFrame#GameCard, QFrame#GameCard:hover {{ background: transparent; border: none; }}
QLabel#TileTitle {{ color: #f3f3f6; font-size: 11px; font-weight: 600; }}
QLabel#LibraryTitle {{ color: #e3e3e6; font-size: 10px; }}
QLabel#LibraryMeta {{ color: #89898c; font-size: 10px; }}
/* A state on a library tile: a solid pill so it reads on any art. */
QLabel#TileBadge {{
    background: rgba(8, 12, 19, 0.92);
    border: 1px solid rgba(255, 255, 255, 0.18);
    border-radius: 9px;
    padding: 0px 8px;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 1px;
    color: #cacacd;
}}
QLabel#TileBadge[state="good"] {{ color: {ACCENT}; border-color: rgba(61, 139, 253, 0.6); }}
QLabel#TileBadge[state="warn"] {{ color: {WARN}; border-color: rgba(245, 200, 106, 0.6); }}
QLabel#TileBadge[state="bad"] {{ color: {BAD}; border-color: rgba(255, 138, 138, 0.6); }}
QLabel#TileBadge[state="info"] {{ color: {INFO}; border-color: rgba(138, 180, 255, 0.6); }}
QLabel#LibrarySection {{ color: #f5f5f8; font-size: 17px; font-weight: 600; }}
QLabel#PageTitle {{ font-family: "Inter Display", "Inter", sans-serif; color: #f5f5f8;
    font-size: 28px; font-weight: 700; }}
QLabel#PosterTitle {{ color: #f2f2f5; font-size: 13px; font-weight: 600; }}
QLabel#PosterMeta {{ color: #98989b; font-size: 12px; }}
QLabel#CardHeart {{ color: {ACCENT_HI}; font-size: 13px; }}
QLabel#SpotKicker {{ color: #ceced1; font-size: 13px; font-weight: 600; }}
QLabel#SpotTitle {{ font-family: "Inter Display", "Inter", sans-serif; color: #ffffff;
    font-size: 40px; font-weight: 700; letter-spacing: -0.4px; }}
QLabel#SpotTitle[compact="true"] {{ font-size: 30px; }}
QLabel#SpotWhen {{ color: #ceced1; font-size: 14px; }}
QFrame#Spotlight QPushButton#Primary {{ border-radius: 12px; font-size: 15px; font-weight: 600;
    padding: 0px 24px; }}
QLabel#NewPill {{
    background: {ACCENT}; color: {ACCENT_INK};
    border-radius: 7px; font-size: 10px; font-weight: 700;
}}
QLineEdit#LibrarySearch {{ background: rgba(11, 17, 27, 0.82); font-size: 14px;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 12px; padding: 0px 10px; }}
QLineEdit#LibrarySearch:focus {{ border-color: {ACCENT}; background: #0b111b; }}
QComboBox#PageFilter {{ background: rgba(11, 17, 27, 0.82); color: #f2f2f5; font-size: 14px;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 12px; padding: 0px 14px; }}
QComboBox#PageFilter:focus {{ border-color: {ACCENT}; }}
QPushButton#LibraryAdd {{ background: rgba(11, 17, 27, 0.82); color: #f2f2f5;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 12px; padding: 0px 16px;
    font-size: 14px; font-weight: 500; }}
QPushButton#LibraryAdd:hover {{ background: #1e2a3d; }}
QPushButton#LibraryAdd:focus {{ border-color: {ACCENT}; }}
QPushButton#QuickPlay {{ background: #5b8cff; color: white; border-radius: 16px;
    border: 1px solid rgba(255,255,255,0.4); padding: 0px; }}
QPushButton#QuickPlay:hover {{ background: #8a5cff; }}
QFrame#AddGameCard {{
    background: transparent;
    border: 1px dashed {BORDER};
    border-radius: {CARD_RADIUS}px;
}}
QFrame#AddGameCard:hover {{
    border: 1px dashed {ACCENT};
    background: rgba(61, 139, 253, 0.05);
}}
QLabel#CardTitle {{ font-weight: 700; font-size: 14px; }}
QLabel#CardMeta {{ color: {MUTED}; font-size: 11px; }}
QPushButton#CardPlay {{
    background: {ACCENT};
    color: #ffffff;
    border: 1px solid {ACCENT};
    border-radius: 7px;
    padding: 3px 10px;
    font-size: 10px;
    font-weight: 700;
}}
QPushButton#CardPlay:hover {{ background: {ACCENT_HI}; border-color: {ACCENT_HI}; }}
QPushButton#CardPlay:pressed {{ background: {ACCENT_DEEP}; border-color: {ACCENT_DEEP}; }}
QPushButton#CardPlay:focus {{ border: 1px solid {TEXT}; }}
QFrame#AddPlus {{
    background: rgba(61, 139, 253, 0.10);
    border: 1px solid rgba(61, 139, 253, 0.30);
    border-radius: 26px;
}}
QLabel#AddPlusGlyph {{ color: {ACCENT}; font-size: 30px; font-weight: 300; }}
QFrame#ArtFrame {{
    background: {PANEL};
    border: 1px solid {LINE};
    border-radius: 12px;
}}
QLabel#LogHeader {{ color: {MUTED}; font-size: 10px; font-weight: 700;
                    letter-spacing: 2px; }}

/* ---- news ------------------------------------------------------------- */
QScrollArea#GameScroll {{ background: {BG}; border: none; }}
QFrame#NewsSection, QFrame#BannerStrip {{
    background: {PANEL};
    border: 1px solid {LINE_SOFT};
    border-radius: 14px;
}}
QFrame#NewsCard {{
    background: {PANEL_2};
    border: 1px solid {LINE};
    border-radius: {CARD_RADIUS}px;
}}
QFrame#NewsCard:hover {{
    background: {PANEL_3};
    border: 1px solid {BORDER_HI};
}}
QLabel#NewsThumb {{ background: {CONSOLE_BG}; border-radius: 10px; }}
QLabel#NewsTitle {{ font-weight: 600; font-size: 13px; }}
QLabel#NewsCategory {{
    background: rgba(61, 139, 253, 0.14);
    border: 1px solid rgba(61, 139, 253, 0.38);
    border-radius: 6px;
    color: {ACCENT};
    font-size: 9px;
    font-weight: 750;
    letter-spacing: 1px;
    padding: 2px 7px;
}}

/* ---- buttons ---------------------------------------------------------- */
QPushButton {{
    background: {PANEL_3};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 9px 14px;
    font-weight: 600;
    color: {BUTTON_TEXT};
}}
QPushButton:hover {{ background: {ELEV}; border-color: {BORDER_HI}; }}
QPushButton:pressed {{ background: {PANEL_2}; }}
QPushButton:focus {{ border: 1px solid {ACCENT}; }}
QPushButton:disabled {{
    color: {DISABLED_TEXT};
    background: {DISABLED_BG};
    border-color: {LINE};
}}
QFrame#Banner {{
    background: {PANEL_2};
    border-bottom: 1px solid {LINE};
}}
QTabWidget::pane {{ border: none; border-top: 1px solid {LINE}; top: -1px; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
    background: transparent;
    color: {MUTED};
    padding: 9px 18px;
    margin-right: 4px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: 600;
}}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
QPushButton#GhostButton {{
    background: transparent;
    border: 1px solid {LINE};
    border-radius: 7px;
    padding: 7px 12px;
    color: {TEXT_SOFT};
    font-weight: 600;
}}
QPushButton#GhostButton:hover {{
    background: {PANEL_3};
    color: {TEXT};
    border-color: {BORDER_HI};
}}
QPushButton#GhostButton:disabled {{ color: {DISABLED_TEXT}; border-color: {LINE_SOFT}; }}
QPushButton#PredownloadLink {{
    background: transparent;
    border: 1px solid transparent;
    padding: 2px;
    color: {ACCENT_HI};
    font-weight: 600;
}}
QPushButton#PredownloadLink:hover {{ color: {TEXT}; text-decoration: underline; }}
QPushButton#PredownloadLink:focus {{ border-color: {ACCENT}; }}
QPushButton#PredownloadLink:disabled {{ color: {BUTTON_TEXT}; }}
QPushButton#Primary {{
    background: {ACCENT};
    color: {ACCENT_INK};
    border: 1px solid {ACCENT};
    border-radius: 10px;
    padding: 15px;
    font-size: 15px;
    font-weight: 800;
    letter-spacing: 1px;
}}
QPushButton#Primary:hover {{ background: {ACCENT_HI}; border-color: {ACCENT_HI}; }}
QPushButton#Primary:pressed {{ background: {ACCENT_DEEP}; border-color: {ACCENT_DEEP}; }}
QPushButton#Primary:disabled {{ background: #16283c; color: #6d8db8; border-color: #16283c; }}
/* Dialog buttons sit in a fixed footer row: the page-sized padding clipped
   the label's descenders ("Add game" lost the tail of the g). */
QDialog QPushButton#Primary, QDialog QPushButton#Danger {{
    padding: 9px 20px;
    font-size: 14px;
}}
QPushButton#Danger {{
    background: rgba(255, 138, 138, 0.12);
    border: 1px solid rgba(255, 138, 138, 0.45);
    color: #ffb3b3;
    border-radius: 10px;
    padding: 15px;
    font-size: 15px;
    font-weight: 800;
    letter-spacing: 1px;
}}
/* Keyboard focus. "QPushButton:focus" above loses to these #id rules, so without the lines
   below Tab moved through Launch, the sidebar and every ghost button with nothing to see.
   Only the border colour changes (same width), so nothing moves. */
QPushButton#GhostButton:focus {{ border: 1px solid {ACCENT}; }}
QPushButton#Primary:focus {{ border: 1px solid {TEXT}; }}
QPushButton#Danger:focus {{ border: 1px solid #ffb3b3; }}
/* The game page's text and controls, straight on the art and its scrims. */
QLabel#Fact, QLabel#HeroLine {{ color: #d0d0d3; font-size: 16px; }}
QLabel#HeroLine {{ font-size: 15px; }}
QLabel#SwitchLabel, QCheckBox#Toggle {{ color: #d9d9dc; font-size: 15px; background: transparent; }}
QComboBox#FlatCombo {{
    font-size: 15px; font-weight: 600; min-height: 0; padding: 0; border: none;
}}
QFrame#Hero QLabel#Muted, QFrame#Hero QLabel#Dim {{ color: #d0d0d3; }}
QFrame#Hero QPushButton#GhostButton {{
    background: rgba(10, 16, 25, 0.78);
    border: 2px solid transparent;
    border-radius: 10px;
    color: #ececef;
}}
QFrame#Hero QPushButton#GhostButton:hover {{ background: #1e2a3d; color: #ffffff; }}
QFrame#Hero QPushButton#GhostButton:pressed,
QFrame#Hero QPushButton#GhostButton:open {{ background: #1e2a3d; }}
QFrame#Hero QPushButton#GhostButton:focus {{ border-color: {ACCENT_HI}; }}
QFrame#Hero QPushButton#GhostButton:disabled {{ color: #939396; }}
QFrame#Hero QPushButton#GhostButton[action="true"] {{
    border-radius: 14px;
    padding: 0 22px;
    font-size: 15px;
    font-weight: 600;
}}
QScrollArea#GameScroll QPushButton#Primary, QScrollArea#GameScroll QPushButton#Danger,
QScrollArea#GameScroll QPushButton#Playing, QScrollArea#GameScroll QPushButton#Playing:disabled {{
    border-width: 2px;
    border-radius: 14px;
    padding: 0 26px;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: 0px;
}}
QScrollArea#GameScroll QPushButton#Danger {{ background: #35181d; border-color: #7a3a42; }}
QScrollArea#GameScroll QPushButton#Danger:hover {{ background: #4a2027; }}
QScrollArea#GameScroll QPushButton#Playing, QScrollArea#GameScroll QPushButton#Playing:disabled {{
    border-color: transparent; background: #163255; color: #a9caff;
}}
QScrollArea#GameScroll QPushButton#StopButton {{
    border: 2px solid transparent; border-radius: 14px; background: rgba(10, 16, 25, 0.86);
}}
QScrollArea#GameScroll QPushButton#StopButton:hover {{ background: #4a2027; }}
QScrollArea#GameScroll QPushButton#StopButton:focus {{ border-color: {ACCENT_HI}; }}
QFrame#ProgressStrip {{ background: rgba(10, 16, 25, 0.86); border: none; border-radius: 14px; }}
QFrame#ProgressStrip QLabel#Hint {{ color: #ececef; font-size: 14px; }}
QPushButton#StripLink {{
    background: transparent; border: none; border-radius: 4px; padding: 0 2px;
    color: {ACCENT_HI}; font-size: 13px; font-weight: 600; min-height: 0;
}}
QPushButton#StripLink:hover {{ color: #ffffff; }}
QPushButton#StripLink:focus {{ color: #ffffff; text-decoration: underline; }}
/* Known issues: a line on the art, and the card it opens. */
QPushButton#IssueChip {{ font-size: 14px; font-weight: 500; }}
QFrame#IssueLine {{ background: transparent; border: none; }}
QFrame#IssuePopup {{ background: #0c121c; border: 1px solid #1c2639; border-radius: 14px; }}
QLabel#IssueText {{ color: #ececef; font-size: 14px; }}
QLabel#IssueFixed {{ color: {ACCENT_HI}; font-size: 13px; }}
QPushButton#IssueUpdate, QPushButton#IssueLink {{
    background: #171f2e; border: 2px solid transparent; border-radius: 8px;
    padding: 5px 12px; color: #ececef; font-size: 13px; font-weight: 600;
}}
QPushButton#IssueUpdate {{ background: {ACCENT}; color: {ACCENT_INK}; }}
QPushButton#IssueLink:hover {{ background: #1e2a3d; }}
QPushButton#IssueUpdate:hover {{ background: {ACCENT_HI}; }}
QPushButton#IssueUpdate:focus, QPushButton#IssueLink:focus {{ border-color: {ACCENT_HI}; }}
/* The small news at the foot of the first screen: the picture and its title, no frame. */
QFrame#NewsTile {{ background: transparent; border: none; border-radius: 12px; }}
QFrame#NewsTile:hover {{ background: rgba(255, 255, 255, 0.08); }}
QLabel#NewsTileTitle {{ color: #e0e0e3; font-size: 13px; font-weight: 500; }}
/* Stop next to PLAYING: solid, so it is found on any art. */
QPushButton#StopButton {{
    background: rgba(8, 12, 19, 0.92);
    border: 1px solid rgba(255, 138, 138, 0.55);
    border-radius: 10px;
    color: {BAD};
    font-size: 18px;
    font-weight: 700;
}}
QPushButton#StopButton:hover {{
    background: rgba(255, 138, 138, 0.18);
    color: #ffffff;
    border-color: {BAD};
}}
QPushButton#StopButton:focus {{ border: 1px solid {TEXT}; }}
QPushButton#StopButton:disabled {{ color: {DISABLED_TEXT}; border-color: {LINE_SOFT}; }}
/* A running game: a state, not an action. Not greyed out when disabled. */
/* Solid, so PLAYING reads on the brightest key art (#2427). */
QPushButton#Playing, QPushButton#Playing:disabled {{
    background: #0e1f36;
    border: 1px solid {ACCENT};
    color: {ACCENT_HI};
    border-radius: 10px;
    padding: 15px;
    font-size: 15px;
    font-weight: 800;
    letter-spacing: 1px;
}}
QPushButton::menu-indicator {{ image: none; width: 0; }}
QMenu {{
    background: #0c121c;
    border: 1px solid #1c2639;
    border-radius: 14px;
    padding: 7px;
    color: {TEXT};
    font-size: 14px;
}}
QMenu::item {{ padding: 11px 16px; border-radius: 8px; }}
QMenu::item:selected {{ background: #171f2e; color: #ffffff; }}
QMenu::item:disabled {{ color: {DISABLED_TEXT}; }}
QMenu::separator {{ height: 1px; background: #1c2639; margin: 6px 8px; }}
QPushButton#Danger:hover {{ background: rgba(255, 138, 138, 0.22); }}
QPushButton#Danger:pressed {{ background: rgba(255, 138, 138, 0.30); }}

/* ---- inputs ----------------------------------------------------------- */
QLineEdit, QComboBox, QAbstractSpinBox {{
    background: {FIELD_BG};
    border: 1px solid {LINE};
    border-radius: 8px;
    padding: 8px 11px;
    color: {TEXT};
    min-height: 18px;
    selection-background-color: {ACCENT};
    selection-color: {ACCENT_INK};
}}
QPlainTextEdit {{
    background: {FIELD_BG};
    border: 1px solid {LINE};
    border-radius: 8px;
    padding: 6px 9px;
    color: {TEXT};
    selection-background-color: {ACCENT};
    selection-color: {ACCENT_INK};
}}
QPlainTextEdit:focus {{ border: 1px solid {ACCENT}; }}
QLineEdit:hover, QComboBox:hover, QAbstractSpinBox:hover {{ border-color: {BORDER_HI}; }}
QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {{ border: 1px solid {ACCENT}; }}
QLineEdit:read-only, QLineEdit:disabled {{ color: {MUTED}; background: {PANEL}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{
    {_ARROW_IMAGE}
    width: 12px; height: 12px;
    margin-right: 8px;
}}
/* Styled spin boxes lose the native arrows (two dots on KDE): draw the chevrons. */
QAbstractSpinBox {{ padding-right: 24px; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{
    subcontrol-origin: border;
    width: 22px;
    border: none;
    background: transparent;
}}
QAbstractSpinBox::up-button {{ subcontrol-position: top right; margin: 3px 3px 0 0; }}
QAbstractSpinBox::down-button {{ subcontrol-position: bottom right; margin: 0 3px 3px 0; }}
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover {{
    background: rgba(255, 255, 255, 0.06);
    border-radius: 4px;
}}
QAbstractSpinBox::up-arrow {{ {_UP_ARROW_IMAGE} width: 10px; height: 10px; }}
QAbstractSpinBox::down-arrow {{ {_ARROW_IMAGE} width: 10px; height: 10px; }}
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::down-arrow:disabled {{ image: none; }}
QComboBox QAbstractItemView {{
    background: {PANEL_2};
    border: 1px solid {LINE};
    border-radius: 8px;
    padding: 4px;
    outline: none;
    selection-background-color: rgba(61, 139, 253, 0.14);
    selection-color: {ACCENT};
}}
QListWidget {{
    background: {PANEL_2};
    /* Alternating rows: without this Qt takes the platform palette, which in the Flatpak (no
       KDE colour scheme) is its light default: every other row near-white (2026-11-11). */
    alternate-background-color: {PANEL};
    border: 1px solid {LINE};
    border-radius: 10px;
    padding: 6px;
    outline: none;
    color: {TEXT};
}}
QListWidget::item {{ padding: 7px 10px; border-radius: 7px; }}
QListWidget::item:hover {{ background: {PANEL_3}; }}
QListWidget::item:selected {{
    background: rgba(61, 139, 253, 0.16);
    color: {ACCENT_HI};
}}
QListWidget::item:disabled {{
    color: {DIM};
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 1px;
    padding-top: 10px;
}}
QCheckBox {{ spacing: 9px; color: {TEXT_SOFT}; }}
QCheckBox::indicator {{
    width: 18px; height: 18px;
    border-radius: 5px;
    border: 1px solid {BORDER_HI};
    background: {FIELD_BG};
}}
QCheckBox::indicator:hover {{ border-color: {BORDER_HI}; }}
/* Focus is the light text colour, so accent keeps meaning "ticked". */
QCheckBox::indicator:focus, QCheckBox::indicator:checked:focus {{ border-color: {TEXT}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; {_CHECK_IMAGE} }}
QTableWidget {{
    background: {FIELD_BG}; color: {TEXT}; gridline-color: {BORDER};
    border: 1px solid {BORDER}; border-radius: 10px;
}}
QTableWidget::item {{ padding: 6px 8px; }}
QHeaderView::section {{
    background: {FIELD_BG}; color: {TEXT_SOFT}; border: none;
    border-bottom: 1px solid {BORDER}; padding: 6px 8px;
}}
QTableCornerButton::section {{ background: {FIELD_BG}; border: none; }}
QRadioButton {{ spacing: 9px; color: {TEXT_SOFT}; }}
QRadioButton:checked {{ color: {TEXT}; }}
QRadioButton:disabled {{ color: {TEXT_SOFT}; }}
QRadioButton::indicator {{
    width: 14px; height: 14px;
    border-radius: 9px;
    border: 2px solid {BORDER_HI};
    background: {FIELD_BG};
}}
QRadioButton::indicator:hover {{ border-color: {ACCENT_HI}; }}
QRadioButton::indicator:checked {{
    border: 2px solid {ACCENT};
    background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
        stop:0 {ACCENT}, stop:0.55 {ACCENT}, stop:0.6 {FIELD_BG}, stop:1 {FIELD_BG});
}}

/* ---- console / progress ---------------------------------------------- */
QPlainTextEdit#Console {{
    background: {CONSOLE_BG};
    border: 1px solid {LINE_SOFT};
    border-radius: 12px;
    font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace;
    font-size: 12px;
    color: {TEXT_SOFT};
    padding: 10px 12px;
    selection-background-color: #16283c;
    selection-color: {ACCENT};
}}
QTextBrowser#Terms {{
    background: #f3f5f9;
    border: 1px solid {LINE_SOFT};
    border-radius: 12px;
    font-size: 14px;
    color: #14181f;
    padding: 10px 12px;
    selection-background-color: #1a4fa3;
    selection-color: #ffffff;
}}
QTextBrowser#Report {{
    background: {CONSOLE_BG};
    border: 1px solid {LINE_SOFT};
    border-radius: 12px;
    font-size: 13px;
    color: {TEXT_SOFT};
    padding: 10px 12px;
    selection-background-color: #16283c;
    selection-color: {ACCENT};
}}
QProgressBar {{
    background: {PANEL_3};
    border: none;
    border-radius: 6px;
    height: 12px;
    text-align: center;
    color: {TEXT_SOFT};
    font-size: 10px;
    font-weight: 700;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 6px; }}

/* ---- scrollbars ------------------------------------------------------- */
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollArea > QWidget {{ background: transparent; }}
QScrollArea > QWidget#LibraryContainer {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 12px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {SCROLL}; border-radius: 3px; min-height: 36px; }}
QScrollBar::handle:vertical:hover {{ background: {SCROLL_HI}; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {SCROLL}; border-radius: 5px; min-width: 36px; }}
QScrollBar::handle:horizontal:hover {{ background: {SCROLL_HI}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QToolTip {{
    background: {PANEL_2};
    color: {TEXT};
    border: 1px solid {LINE};
    padding: 5px 7px;
    border-radius: 6px;
}}

/* ---- surfaces and controls: tones instead of outlines, round ends, one type scale ------- */
QLabel#PageTitle {{ font-size: 32px; font-weight: 700; letter-spacing: -0.3px; }}
QFrame#Card, QFrame#DownloadRow {{ background: rgba(16, 28, 50, 0.72);
    border: 1px solid rgba(110, 168, 255, 0.24); border-radius: 20px; }}
QFrame#DownloadRow:hover {{ background: rgba(28, 44, 74, 0.80); }}
QFrame#DownloadRow:focus {{ border-color: {ACCENT}; }}
QLabel#CardTitle {{ font-size: 18px; }}
QFrame#Card QLabel#Subtitle, QFrame#Card QLabel#Muted, QFrame#DownloadRow QLabel#Muted {{
    color: #a5a5ad; font-size: 14px; }}
QLabel#FieldLabel, QCheckBox#Toggle[setting="true"] {{ color: #ececf0; font-size: 16px; }}
QLabel#RowTitle {{ font-size: 20px; }}
QLabel#RowTitle[state="runner"] {{ font-size: 15px; }}
QLabel#PosterTitle {{ font-size: 15px; }}
QLabel#PosterMeta {{ font-size: 13px; color: #b4b4ba; }}
QPushButton#GhostButton {{ background: rgba(255, 255, 255, 0.10);
    border: 2px solid rgba(110, 168, 255, 0.20);
    border-radius: 18px;
    padding: 9px 18px; color: #ececf0; font-size: 14px; font-weight: 600; }}
QPushButton#GhostButton:hover {{ background: rgba(255, 255, 255, 0.18); color: #ffffff; }}
QPushButton#GhostButton:focus {{ border-color: {ACCENT_HI}; }}
QPushButton#GhostButton:disabled {{ background: rgba(255, 255, 255, 0.05); color: #3e567f; }}
/* A dialog's unnamed buttons, message boxes included, look like the pages' own. */
QDialog QPushButton {{ background: rgba(255, 255, 255, 0.10);
    border: 2px solid rgba(110, 168, 255, 0.20); border-radius: 18px;
    padding: 9px 18px; color: #ececf0; font-size: 14px; font-weight: 600; }}
QDialog QPushButton:hover {{ background: rgba(255, 255, 255, 0.18); color: #ffffff; }}
QDialog QPushButton:focus {{ border-color: {ACCENT_HI}; }}
QDialog QPushButton:disabled {{ background: rgba(255, 255, 255, 0.05); color: #3e567f; }}
QDialog QPushButton#Primary, QDialog QPushButton#Danger {{ border-width: 2px;
    border-radius: 18px; font-weight: 700; letter-spacing: 0px; }}
QTableWidget QPushButton#GhostButton {{ border-radius: 12px; padding: 5px 14px; }}
/* Cancel first and the main button last, whatever the desktop's own order is. */
QDialogButtonBox {{ button-layout: 3; }}
QMessageBox {{ button-layout: 3; }}
QPushButton#RowPrimary, QPushButton#Primary[compact="true"] {{ border-width: 2px;
    border-radius: 19px; padding: 8px 22px; min-height: 18px; font-size: 14px; font-weight: 600;
    letter-spacing: 0px; }}
QFrame#Card QLineEdit, QFrame#Card QComboBox, QFrame#Card QAbstractSpinBox {{
    background: rgba(255, 255, 255, 0.10); border: 2px solid transparent;
    border-radius: 12px; padding: 9px 14px;
    font-size: 15px; }}
QFrame#Card QAbstractSpinBox {{ padding-right: 26px; }}
QFrame#Card QLineEdit:hover, QFrame#Card QComboBox:hover, QFrame#Card QAbstractSpinBox:hover {{
    background: rgba(255, 255, 255, 0.15); }}
QFrame#Card QLineEdit:focus, QFrame#Card QComboBox:focus, QFrame#Card QAbstractSpinBox:focus {{
    border-color: {ACCENT}; }}
QFrame#Card QLineEdit:read-only, QFrame#Card QLineEdit:disabled {{
    background: rgba(255, 255, 255, 0.05); }}
QLineEdit#LibrarySearch, QComboBox#PageFilter {{ background: rgba(16, 25, 40, 0.72);
    border: 2px solid rgba(110, 168, 255, 0.22); border-radius: 18px; font-size: 15px; }}
QLineEdit#LibrarySearch:focus, QComboBox#PageFilter:focus {{ background: #151d2b;
    border-color: {ACCENT}; }}
QPushButton#LibraryAdd {{ background: rgba(16, 25, 40, 0.72);
    border: 2px solid rgba(110, 168, 255, 0.22);
    border-radius: 18px;
    padding: 0px 20px; }}
QPushButton#LibraryAdd:hover {{ background: rgba(255, 255, 255, 0.15); }}
QPushButton#SectionLink {{ border-radius: 17px; padding: 11px 16px; font-size: 14px; }}
QPushButton#SectionLink:checked {{ background: rgba(61, 139, 253, 0.20); color: #dbe8ff;
    border: 1px solid rgba(110, 168, 255, 0.45); padding: 10px 15px; }}
QTabBar::tab {{ font-size: 15px; }}
QFrame#DownloadRow QLabel#Pill {{ background: transparent; border: none; padding: 0px;
    color: #a5a5ad; font-size: 13px; letter-spacing: 0px; }}
QLabel#TileBadge {{ border: none; border-radius: 11px; background: rgba(8, 12, 19, 0.78);
    font-size: 11px; font-weight: 600; letter-spacing: 0px; padding: 0px 10px; }}
QLabel#TileBadge[state="good"] {{ color: #ffffff; }}
QFrame#Hero QPushButton#GhostButton {{ background: rgba(13, 20, 32, 0.62); }}
QFrame#Hero QPushButton#GhostButton[inline="true"] {{ background: rgba(255, 255, 255, 0.14);
    border-width: 1px; border-radius: 11px; padding: 0px 12px; font-size: 13px; }}
QFrame#Hero QPushButton#GhostButton[action="true"] {{ background: rgba(40, 55, 81, 0.90); }}
QFrame#Hero QPushButton#GhostButton:hover, QFrame#Hero QPushButton#GhostButton:open,
QFrame#Hero QPushButton#GhostButton[action="true"]:hover,
QFrame#Hero QPushButton#GhostButton[action="true"]:open {{
    background: rgba(53, 73, 107, 0.94); }}
QFrame#Hero QPushButton#GhostButton[action="true"],
QScrollArea#GameScroll QPushButton#Primary, QScrollArea#GameScroll QPushButton#Danger,
QScrollArea#GameScroll QPushButton#Playing, QScrollArea#GameScroll QPushButton#Playing:disabled,
QScrollArea#GameScroll QPushButton#StopButton {{ border-radius: 26px; }}
QFrame#Spotlight QPushButton#Primary {{ border-radius: 23px; font-size: 16px; }}
/* Keyboard focus again, last: the rules above for the same buttons would hide it. */
QPushButton#SectionLink:focus {{ border: 1px solid {ACCENT_HI}; padding: 10px 15px; }}
QScrollArea#GameScroll QPushButton#Danger:focus {{ border-color: #ffb3b3; }}
QPlainTextEdit#Console:focus {{ border-color: {ACCENT}; }}
"""
