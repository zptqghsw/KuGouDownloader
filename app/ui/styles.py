"""Clean, modern light-theme Qt stylesheet for KuGou Concept Batch Downloader."""

import sys
from pathlib import Path


def get_assets_dir() -> Path:
    """Resolve UI assets both in source mode and inside PyInstaller --onefile bundle."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "app" / "ui" / "assets"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent / "assets"


_ASSETS = get_assets_dir().as_posix()

_RAW_STYLESHEET = """
QMainWindow, QWidget#centralWidget {
    background-color: #F5F7FB;
    color: #1F2937;
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px;
}

QDialog {
    background-color: #FFFFFF;
    color: #1F2937;
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px;
}

/* Sidebar */
QFrame#sidebar {
    background-color: #FFFFFF;
    border-right: 1px solid #E5EAF2;
}

QLabel#brandTitle {
    font-size: 17px;
    font-weight: 700;
    color: #111827;
}

QLabel#brandSub {
    font-size: 11px;
    color: #6B7280;
}

QPushButton#navBtn {
    text-align: left;
    padding: 11px 16px;
    border-radius: 10px;
    border: none;
    background-color: transparent;
    color: #4B5563;
    font-size: 13.5px;
    font-weight: 500;
}

QPushButton#navBtn:hover {
    background-color: #F1F5FD;
    color: #1D4ED8;
}

QPushButton#navBtn:checked {
    background-color: #EAF2FF;
    color: #0066FF;
    font-weight: 700;
}

/* Account card in sidebar */
QFrame#accountCard {
    background-color: #F7F9FC;
    border: 1px solid #E6EBF3;
    border-radius: 12px;
}

QLabel#accountName {
    font-size: 13px;
    font-weight: 600;
    color: #111827;
}

QLabel#accountSub {
    font-size: 11px;
    color: #6B7280;
}

QLabel#vipBadge {
    background-color: #FEF3C7;
    color: #B45309;
    border-radius: 6px;
    padding: 1px 6px;
    font-size: 10px;
    font-weight: 600;
}

/* Cards & Panels */
QFrame#topBar, QFrame#card {
    background-color: #FFFFFF;
    border: 1px solid #E5EAF2;
    border-radius: 12px;
}

QLabel#pageTitle {
    font-size: 18px;
    font-weight: 700;
    color: #111827;
}

QLabel#mutedLabel {
    color: #6B7280;
    font-size: 12px;
}

/* Buttons */
QPushButton {
    background-color: #FFFFFF;
    color: #374151;
    border: 1px solid #D5DCE6;
    border-radius: 8px;
    padding: 6px 14px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #F3F6FA;
    border-color: #B8C4D4;
}

QPushButton:pressed {
    background-color: #E8EEF6;
}

QPushButton:disabled {
    color: #9CA3AF;
    background-color: #F3F4F6;
    border-color: #E5E7EB;
}

QPushButton#primaryBtn {
    background-color: #0066FF;
    color: #FFFFFF;
    border: 1px solid #0066FF;
    font-weight: 600;
}

QPushButton#primaryBtn:hover {
    background-color: #0054D6;
    border-color: #0054D6;
}

QPushButton#primaryBtn:pressed {
    background-color: #0044B0;
}

QPushButton#primaryBtn:disabled {
    background-color: #93C5FD;
    border-color: #93C5FD;
    color: #FFFFFF;
}

QPushButton#dangerBtn {
    background-color: #FFFFFF;
    color: #DC2626;
    border: 1px solid #FCA5A5;
}

QPushButton#dangerBtn:hover {
    background-color: #FEF2F2;
    border-color: #EF4444;
}

QPushButton#dangerBtn:disabled {
    color: #9CA3AF;
    background-color: #F3F4F6;
    border-color: #E5E7EB;
}

/* Inputs */
QLineEdit, QComboBox, QSpinBox {
    background-color: #FFFFFF;
    border: 1px solid #D5DCE6;
    border-radius: 8px;
    padding: 6px 10px;
    color: #1F2937;
    selection-background-color: #DBEAFE;
}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1.5px solid #0066FF;
}

QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border: none;
}

QComboBox::down-arrow {
    image: url(__ASSETS__/arrow_down.svg);
    width: 11px;
    height: 11px;
}

QSpinBox {
    padding-right: 26px;
}

QSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 22px;
    border-left: 1px solid #E2E8F0;
    border-bottom: 1px solid #E2E8F0;
    border-top-right-radius: 7px;
    background-color: #F8FAFC;
}

QSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 22px;
    border-left: 1px solid #E2E8F0;
    border-bottom-right-radius: 7px;
    background-color: #F8FAFC;
}

QSpinBox::up-button:hover, QSpinBox::down-button:hover {
    background-color: #EAF2FF;
}

QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {
    background-color: #DBEAFE;
}

QSpinBox::up-arrow {
    image: url(__ASSETS__/arrow_up.svg);
    width: 10px;
    height: 10px;
}

QSpinBox::down-arrow {
    image: url(__ASSETS__/arrow_down.svg);
    width: 10px;
    height: 10px;
}

QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    border: 1px solid #D5DCE6;
    border-radius: 8px;
    selection-background-color: #EAF2FF;
    selection-color: #0066FF;
    outline: 0;
}

/* Tables & Lists */
QTableWidget, QListWidget {
    background-color: #FFFFFF;
    border: 1px solid #E5EAF2;
    border-radius: 10px;
    gridline-color: #F1F5F9;
    outline: 0;
    selection-background-color: #EAF2FF;
    selection-color: #111827;
}

QTableWidget::item {
    padding: 6px 8px;
    border-bottom: 1px solid #F1F5F9;
}

QTableWidget::item:selected {
    background-color: #EAF2FF;
    color: #111827;
}

QHeaderView::section {
    background-color: #F8FAFC;
    color: #4B5563;
    font-weight: 600;
    font-size: 12px;
    padding: 8px 8px;
    border: none;
    border-bottom: 1px solid #E5EAF2;
}

QListWidget::item {
    padding: 8px 10px;
    border-radius: 8px;
    margin: 2px 4px;
}

QListWidget::item:hover {
    background-color: #F3F6FC;
}

QListWidget::item:selected {
    background-color: #EAF2FF;
    color: #0066FF;
    font-weight: 600;
}

/* Progress Bar */
QProgressBar {
    background-color: #EEF2F7;
    border: none;
    border-radius: 6px;
    height: 12px;
    text-align: center;
    font-size: 10px;
    color: #374151;
}

QProgressBar::chunk {
    background-color: #0066FF;
    border-radius: 6px;
}

/* Stat Pills */
QFrame#statCard {
    background-color: #F8FAFC;
    border: 1px solid #E5EAF2;
    border-radius: 10px;
}

QLabel#statValue {
    font-size: 18px;
    font-weight: 700;
    color: #111827;
}

QLabel#statLabel {
    font-size: 11px;
    color: #6B7280;
}

/* Log Box */
QPlainTextEdit#logBox {
    background-color: #0F172A;
    color: #CBD5E1;
    border: 1px solid #1E293B;
    border-radius: 8px;
    font-family: "Consolas", "Microsoft YaHei Mono", monospace;
    font-size: 11.5px;
    padding: 6px;
}

/* Scrollbar */
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
}

QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 28px;
}

QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}

QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 2px;
}

QScrollBar::handle:horizontal {
    background: #CBD5E1;
    border-radius: 4px;
    min-width: 28px;
}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}

/* GroupBox in Settings */
QGroupBox {
    font-weight: 600;
    font-size: 13px;
    color: #111827;
    border: 1px solid #E5EAF2;
    border-radius: 10px;
    margin-top: 12px;
    padding-top: 14px;
    background-color: #FFFFFF;
}

QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    background-color: #FFFFFF;
}

QCheckBox {
    spacing: 8px;
    color: #374151;
}

QCheckBox::indicator, QTableWidget::indicator {
    width: 18px;
    height: 18px;
}

QCheckBox::indicator:unchecked, QTableWidget::indicator:unchecked {
    image: url(__ASSETS__/checkbox_unchecked.svg);
}

QCheckBox::indicator:unchecked:hover, QTableWidget::indicator:unchecked:hover {
    image: url(__ASSETS__/checkbox_unchecked_hover.svg);
}

QCheckBox::indicator:checked, QTableWidget::indicator:checked {
    image: url(__ASSETS__/checkbox_checked.svg);
}
"""

APP_STYLESHEET = _RAW_STYLESHEET.replace("__ASSETS__", _ASSETS)
