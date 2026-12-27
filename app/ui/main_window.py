"""Main application window for KuGou Concept Edition Batch Music Downloader."""

from __future__ import annotations

import datetime
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QThreadPool, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import __app_name__, __version__
from app.api_client import KuGouApiClient
from app.config_store import ConfigStore
from app.downloader import DownloadManager
from app.models import (
    Album,
    DownloadTask,
    Playlist,
    QUALITY_FALLBACK_ORDER,
    QUALITY_LABELS,
    QUALITY_OPTIONS,
    Track,
    VIPER_QUALITIES,
    song_identity_key,
)
from app.ui.qr_dialog import QRLoginDialog
from app.ui.replace_quality_dialog import QualityReplaceDialog
from app.ui.settings_dialog import SettingsPage
from app.ui.workers import FunctionWorker


QUALITY_BADGE_LABELS: Dict[str, str] = {
    "viper_tape": "臻品母带",
    "viper_atmos": "臻品全景声",
    "viper_clear": "臻品音质",
    "high": "Hi-Res",
    "flac": "SQ",
    "320": "HQ",
    "128": "标准",
}


def split_track_artists(artist: str) -> List[str]:
    """Split KuGou multi-singer names joined by '、' into trimmed unique tokens."""
    if not artist:
        return []
    parts = [p.strip() for p in artist.split("、") if p.strip()]
    return parts or [artist.strip()]


def collect_artist_counts(tracks: List[Track]) -> List[tuple[str, int]]:
    """Return (artist, track_count) sorted by count desc then name asc."""
    counts: Dict[str, int] = {}
    for tr in tracks:
        for name in dict.fromkeys(split_track_artists(tr.artist)):
            counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))


def collect_quality_counts(tracks: List[Track]) -> List[tuple[str, int]]:
    """Return (quality_key, track_count) ordered by QUALITY_FALLBACK_ORDER."""
    counts: Dict[str, int] = {}
    for tr in tracks:
        mq = tr.max_quality
        counts[mq] = counts.get(mq, 0) + 1
    result: List[tuple[str, int]] = []
    for q in QUALITY_FALLBACK_ORDER:
        cnt = counts.get(q, 0)
        if q in VIPER_QUALITIES and cnt == 0:
            continue
        result.append((q, cnt))
    return result


def matches_track_filters(
    track: Track,
    keyword: str = "",
    artist: str = "",
    quality: str = "",
) -> bool:
    """Return True if a track matches all active keyword, artist, and quality filters."""
    kw = (keyword or "").strip().lower()
    if kw:
        if kw not in track.title.lower() and kw not in track.artist.lower() and kw not in track.album.lower():
            return False
    art = (artist or "").strip()
    if art and art != "all":
        art_lower = art.lower()
        tokens = [t.lower() for t in split_track_artists(track.artist)]
        if art_lower not in tokens and track.artist.strip().lower() != art_lower:
            return False
    q = (quality or "").strip()
    if q and q != "all":
        if track.max_quality != q:
            return False
    return True


def plan_favorite_add(
    target_tracks: List[Track],
    fav_tracks: List[Track],
) -> Tuple[List[Track], int]:
    """Return (tracks_to_add, already_liked_count).

    Treats tracks as identical when either lowercase hash or normalized (title, artist)
    matches, ignoring album differences.
    """
    existing_hashes = {(t.hash or "").strip().lower() for t in fav_tracks if t.hash}
    existing_keys = {k for t in fav_tracks if (k := song_identity_key(t))[0]}
    seen_hashes: set[str] = set()
    seen_keys: set[Tuple[str, str]] = set()
    to_add: List[Track] = []
    already_liked = 0
    for tr in target_tracks:
        h = (tr.hash or "").strip().lower()
        if not h:
            continue
        key = song_identity_key(tr)
        if h in seen_hashes or (key[0] and key in seen_keys):
            continue
        seen_hashes.add(h)
        if key[0]:
            seen_keys.add(key)
        if h in existing_hashes or (key[0] and key in existing_keys):
            already_liked += 1
        else:
            to_add.append(tr)
    return to_add, already_liked


def plan_favorite_remove(
    target_tracks: List[Track],
    fav_tracks: List[Track],
) -> Tuple[List[int], int, int]:
    """Return (fileids_to_remove, not_in_fav_count, missing_fileid_count).

    Matches target tracks against '我喜欢' by exact lowercase hash first (so removing one
    specific quality version inside '我喜欢' does not delete another version), then falls
    back to normalized (title, artist) ignoring album differences.
    """
    fav_by_hash: Dict[str, List[Track]] = {}
    fav_by_key: Dict[Tuple[str, str], List[Track]] = {}
    for ft in fav_tracks:
        h = (ft.hash or "").strip().lower()
        if h:
            fav_by_hash.setdefault(h, []).append(ft)
        key = song_identity_key(ft)
        if key[0]:
            fav_by_key.setdefault(key, []).append(ft)

    seen_hashes: set[str] = set()
    seen_fileids: set[int] = set()
    fileids: List[int] = []
    not_in_fav = 0
    missing_fileid = 0

    for tr in target_tracks:
        h = (tr.hash or "").strip().lower()
        if not h or h in seen_hashes:
            continue
        seen_hashes.add(h)
        matches = fav_by_hash.get(h)
        if not matches:
            key = song_identity_key(tr)
            matches = fav_by_key.get(key) if key[0] else None
        if not matches:
            not_in_fav += 1
            continue
        found_valid = False
        for m in matches:
            if m.fileid > 0:
                found_valid = True
                if m.fileid not in seen_fileids:
                    seen_fileids.add(m.fileid)
                    fileids.append(m.fileid)
        if not found_valid:
            missing_fileid += 1
    return fileids, not_in_fav, missing_fileid


def _make_round_pixmap(pix: QPixmap, size: int) -> QPixmap:
    if pix.isNull():
        return pix
    scaled = pix.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    cropped = scaled.copy(x, y, size, size)
    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    return out


def _format_speed(bps: float) -> str:
    if bps <= 0:
        return "-"
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.2f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps:.0f} B/s"


def _open_folder(path: str, select_file: Optional[str] = None) -> None:
    if select_file and Path(select_file).exists() and sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(Path(select_file))])
        return
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))


class TrackTablePanel(QWidget):
    """Reusable table of Track items with checkboxes, favorite hearts, filtering, and full-list selection."""

    download_requested = Signal(list)  # List[Track]
    favorite_toggle_requested = Signal(object, bool)  # (Track, add_to_fav)
    selection_changed = Signal()

    def __init__(self, show_track_no: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._show_track_no = show_track_no
        self._all_tracks: List[Track] = []
        self._visible_tracks: List[Track] = []
        self._checked_indices: set[int] = set()
        self._favorite_hashes: set[str] = set()
        self._favorite_keys: set[Tuple[str, str]] = set()
        self._auto_check_new: bool = False
        self._filter_keyword: str = ""
        self._filter_artist: str = "all"
        self._filter_quality: str = "all"
        self._updating = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Action toolbar
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.clicked.connect(lambda: self._set_all_checks(True))
        self.invert_btn = QPushButton("反选")
        self.invert_btn.clicked.connect(self._invert_checks)
        self.clear_btn = QPushButton("清空")
        self.clear_btn.clicked.connect(lambda: self._set_all_checks(False))

        self.sel_label = QLabel("已选 0 / 0 首")
        self.sel_label.setObjectName("mutedLabel")

        self.download_sel_btn = QPushButton("下载所选")
        self.download_sel_btn.setObjectName("primaryBtn")
        self.download_sel_btn.clicked.connect(self._emit_selected)

        self.download_all_btn = QPushButton("下载全部")
        self.download_all_btn.clicked.connect(self._emit_all)

        bar.addWidget(self.select_all_btn)
        bar.addWidget(self.invert_btn)
        bar.addWidget(self.clear_btn)
        bar.addSpacing(6)
        bar.addWidget(self.sel_label)
        bar.addStretch()
        bar.addWidget(self.download_all_btn)
        bar.addWidget(self.download_sel_btn)
        layout.addLayout(bar)

        # Table: 0=select/no, 1=favorite heart, 2=title, 3=artist, 4=album, 5=quality, 6=duration
        self.table = QTableWidget(0, 7)
        headers = ["选择", "喜欢", "歌名", "歌手", "专辑", "最高音质", "时长"]
        if self._show_track_no:
            headers[0] = "序号"
        self.table.setHorizontalHeaderLabels(headers)
        fav_hdr = self.table.horizontalHeaderItem(1)
        if fav_hdr is not None:
            fav_hdr.setToolTip("点击红心可单首喜欢或取消喜欢")
        q_hdr = self.table.horizontalHeaderItem(5)
        if q_hdr is not None:
            q_hdr.setToolTip("歌曲在酷狗上的最高可用音质；若低于所选音质则自动按歌曲最高音质下载，否则按所选音质下载")
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setShowGrid(False)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.Interactive)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        self.table.setColumnWidth(0, 72 if self._show_track_no else 46)
        self.table.setColumnWidth(1, 46)
        self.table.setColumnWidth(3, 160)
        self.table.setColumnWidth(4, 180)

        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        layout.addWidget(self.table, 1)

    def set_tracks(self, tracks: List[Track], default_checked: bool = False) -> None:
        self._all_tracks = list(tracks)
        self._auto_check_new = default_checked
        self._filter_keyword = ""
        self._filter_artist = "all"
        self._filter_quality = "all"
        self._render_tracks(self._all_tracks, default_checked=default_checked)

    def append_tracks(self, new_tracks: List[Track]) -> None:
        """Append API-fetched batch directly to the table without resetting scroll or checks."""
        if not new_tracks:
            return
        self._all_tracks.extend(new_tracks)
        if self.is_filtered:
            matched = [
                t
                for t in new_tracks
                if matches_track_filters(t, self._filter_keyword, self._filter_artist, self._filter_quality)
            ]
        else:
            matched = list(new_tracks)
        if not matched:
            self._update_sel_label()
            return
        start = len(self._visible_tracks)
        self._visible_tracks.extend(matched)
        if self._auto_check_new:
            self._checked_indices.update(range(start, len(self._visible_tracks)))
        self._append_rows_to_table(start, len(self._visible_tracks))
        self._update_sel_label()

    @property
    def is_filtered(self) -> bool:
        return bool(
            self._filter_keyword
            or (self._filter_artist and self._filter_artist != "all")
            or (self._filter_quality and self._filter_quality != "all")
        )

    @property
    def visible_count(self) -> int:
        return len(self._visible_tracks)

    @property
    def total_count(self) -> int:
        return len(self._all_tracks)

    def filter_tracks(self, keyword: str = "", artist: str = "all", quality: str = "all") -> None:
        self._filter_keyword = (keyword or "").strip().lower()
        self._filter_artist = (artist or "all").strip() or "all"
        self._filter_quality = (quality or "all").strip() or "all"
        if not self.is_filtered:
            self._render_tracks(self._all_tracks, default_checked=self._auto_check_new)
            return
        filtered = [
            t
            for t in self._all_tracks
            if matches_track_filters(t, self._filter_keyword, self._filter_artist, self._filter_quality)
        ]
        self._render_tracks(filtered, default_checked=self._auto_check_new)

    def _render_tracks(self, tracks: List[Track], default_checked: bool = False) -> None:
        self._visible_tracks = list(tracks)
        self._checked_indices = set(range(len(self._visible_tracks))) if default_checked else set()
        self._updating = True
        self.table.setRowCount(0)
        self.table.verticalScrollBar().setValue(0)
        self._updating = False
        self._append_rows_to_table(0, len(self._visible_tracks))
        self._update_sel_label()

    def set_favorite_hashes(
        self,
        fav_hashes: set[str],
        fav_keys: Optional[set[Tuple[str, str]]] = None,
    ) -> None:
        """Update heart indicators in place across all visible rows."""
        self._favorite_hashes = {h.strip().lower() for h in fav_hashes if h}
        self._favorite_keys = {k for k in (fav_keys or set()) if k[0]}
        if self.table.rowCount() == 0:
            return
        prev_updating = self._updating
        self._updating = True
        self.table.setUpdatesEnabled(False)
        try:
            for row, tr in enumerate(self._visible_tracks):
                if row < self.table.rowCount():
                    self._update_heart_cell(row, tr)
        finally:
            self.table.setUpdatesEnabled(True)
            self._updating = prev_updating

    def _is_track_liked(self, tr: Track) -> bool:
        if (tr.hash or "").strip().lower() in self._favorite_hashes:
            return True
        key = song_identity_key(tr)
        return bool(key[0] and key in self._favorite_keys)

    def _update_heart_cell(self, row: int, tr: Track) -> None:
        liked = self._is_track_liked(tr)
        item = self.table.item(row, 1)
        if item is None:
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setTextAlignment(Qt.AlignCenter)
            f = item.font()
            f.setPointSize(13)
            item.setFont(f)
            self.table.setItem(row, 1, item)
        if liked:
            item.setText("♥")
            item.setForeground(QColor("#E11D48"))
            item.setToolTip("已在「我喜欢」中，点击取消喜欢")
        else:
            item.setText("♡")
            item.setForeground(QColor("#9CA3AF"))
            item.setToolTip("点击添加到「我喜欢」")

    def _append_rows_to_table(self, start: int, end: int) -> None:
        if end <= start:
            return
        self._updating = True
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(end)
            for row in range(start, end):
                tr = self._visible_tracks[row]
                is_checked = row in self._checked_indices

                chk_text = f"{tr.track_number or (row + 1):02d}" if self._show_track_no else ""
                chk_item = QTableWidgetItem(chk_text)
                chk_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                chk_item.setCheckState(Qt.Checked if is_checked else Qt.Unchecked)
                chk_item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, 0, chk_item)

                self._update_heart_cell(row, tr)

                title_item = QTableWidgetItem(tr.title)
                title_item.setToolTip(f"{tr.title} - {tr.artist}")
                self.table.setItem(row, 2, title_item)

                artist_item = QTableWidgetItem(tr.artist)
                artist_item.setToolTip(tr.artist)
                self.table.setItem(row, 3, artist_item)

                album_item = QTableWidgetItem(tr.album or "-")
                album_item.setToolTip(tr.album or "")
                self.table.setItem(row, 4, album_item)

                badge = tr.max_quality_badge
                q_item = QTableWidgetItem(badge)
                q_item.setTextAlignment(Qt.AlignCenter)
                if badge in ("臻品母带", "臻品全景声", "臻品音质"):
                    q_item.setForeground(QColor("#7C3AED"))
                elif badge == "Hi-Res":
                    q_item.setForeground(QColor("#B45309"))
                elif badge == "SQ":
                    q_item.setForeground(QColor("#0066FF"))
                elif badge == "HQ":
                    q_item.setForeground(QColor("#059669"))
                else:
                    q_item.setForeground(QColor("#6B7280"))
                self.table.setItem(row, 5, q_item)

                dur_item = QTableWidgetItem(tr.duration_text)
                dur_item.setTextAlignment(Qt.AlignCenter)
                dur_item.setForeground(QColor("#6B7280"))
                self.table.setItem(row, 6, dur_item)

                if is_checked:
                    self._apply_row_checked_style(row, True)
        finally:
            self.table.setUpdatesEnabled(True)
            self._updating = False

    def _apply_row_checked_style(self, row: int, checked: bool) -> None:
        brush = QBrush(QColor("#E8F1FF")) if checked else QBrush()
        for col in range(self.table.columnCount()):
            cell = self.table.item(row, col)
            if cell is not None:
                cell.setBackground(brush)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if not self._updating and item.column() == 0:
            checked = item.checkState() == Qt.Checked
            if checked:
                self._checked_indices.add(item.row())
            else:
                self._checked_indices.discard(item.row())
            self._updating = True
            self._apply_row_checked_style(item.row(), checked)
            self._updating = False
            self._update_sel_label()

    def _on_cell_clicked(self, row: int, col: int) -> None:
        if col != 1 or self._updating:
            return
        if 0 <= row < len(self._visible_tracks):
            tr = self._visible_tracks[row]
            self.favorite_toggle_requested.emit(tr, not self._is_track_liked(tr))

    def _on_row_double_clicked(self, row: int, col: int) -> None:
        if col in (0, 1):
            return
        chk = self.table.item(row, 0)
        if chk is not None:
            chk.setCheckState(Qt.Unchecked if chk.checkState() == Qt.Checked else Qt.Checked)

    def _set_all_checks(self, checked: bool) -> None:
        # Operate on the FULL dataset, not just currently loaded rows
        self._auto_check_new = checked
        if checked:
            self._checked_indices = set(range(len(self._visible_tracks)))
        else:
            self._checked_indices.clear()
        self._updating = True
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it:
                it.setCheckState(state)
            self._apply_row_checked_style(r, checked)
        self._updating = False
        self._update_sel_label()

    def _invert_checks(self) -> None:
        # Invert selection across the FULL dataset
        self._auto_check_new = not self._auto_check_new
        all_idx = set(range(len(self._visible_tracks)))
        self._checked_indices = all_idx - self._checked_indices
        self._updating = True
        for r in range(self.table.rowCount()):
            new_checked = r in self._checked_indices
            it = self.table.item(r, 0)
            if it:
                it.setCheckState(Qt.Checked if new_checked else Qt.Unchecked)
            self._apply_row_checked_style(r, new_checked)
        self._updating = False
        self._update_sel_label()

    def get_selected_tracks(self) -> List[Track]:
        return [
            self._visible_tracks[i]
            for i in sorted(self._checked_indices)
            if 0 <= i < len(self._visible_tracks)
        ]

    def get_visible_tracks(self) -> List[Track]:
        return list(self._visible_tracks)

    def get_target_tracks(self) -> List[Track]:
        """Return checked tracks if any are selected, otherwise all visible (filtered) tracks."""
        selected = self.get_selected_tracks()
        return selected if selected else list(self._visible_tracks)

    def _update_sel_label(self) -> None:
        sel = len(self._checked_indices)
        tot = len(self._visible_tracks)
        self.sel_label.setText(f"已选 {sel} / {tot} 首")
        self.download_sel_btn.setEnabled(sel > 0)
        self.download_all_btn.setEnabled(tot > 0)
        self.selection_changed.emit()

    def _emit_selected(self) -> None:
        tracks = self.get_selected_tracks()
        if tracks:
            self.download_requested.emit(tracks)

    def _emit_all(self) -> None:
        if self._visible_tracks:
            self.download_requested.emit(list(self._visible_tracks))


class MainWindow(QMainWindow):
    """Main desktop window combining Playlists, Song Search, Album Search, Queue, and Settings."""

    _log_signal = Signal(str)
    _auth_expired_signal = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{__app_name__} v{__version__}")
        self.resize(1220, 780)
        self.setMinimumSize(980, 640)

        self.store = ConfigStore()
        self._log_signal.connect(self._append_log)
        self._auth_expired_signal.connect(self._on_auth_expired)
        self._auth_prompt_active = False
        self._last_auth_prompt_ts = 0.0
        self.api = KuGouApiClient(
            self.store,
            log_callback=self._log_signal.emit,
            auth_expired_callback=self._auth_expired_signal.emit,
        )
        self.downloader = DownloadManager(self.api, self.store, self)
        self.downloader.log_message.connect(self._append_log)
        self.downloader.task_added.connect(self._on_task_added)
        self.downloader.task_updated.connect(self._on_task_updated)
        self.downloader.queue_changed.connect(self._on_queue_changed)

        self.pool = QThreadPool.globalInstance()
        self._workers: List[FunctionWorker] = []

        # State
        self._playlists: List[Playlist] = []
        self._current_playlist: Optional[Playlist] = None
        self._playlist_cache: Dict[str, List[Track]] = {}
        self._pl_load_gen: int = 0
        self._pl_loaded_tracks: List[Track] = []
        self._song_page = 1
        self._song_total = 0
        self._song_keyword = ""
        self._album_page = 1
        self._album_total = 0
        self._album_keyword = ""
        self._albums: List[Album] = []
        self._current_album: Optional[Album] = None
        self._task_rows: Dict[str, int] = {}
        self._fav_op_busy = False
        self._fav_hashes: set[str] = set()
        self._fav_keys: set[Tuple[str, str]] = set()
        self._pending_heart_ops: Dict[str, Tuple[bool, Tuple[str, str]]] = {}  # hash_lower -> (desired, key)

        self._build_ui()
        self._sync_quick_bar()
        self._update_account_card()
        self._append_log(f"程序已启动 | API: {self.api.base_url} | 下载目录: {self.store.config.download_dir}")

        # Background startup init: register device + refresh login info if already logged in
        self._run_bg(self._startup_init, on_result=self._on_startup_done)

    # ------------------------------------------------------------------
    # Worker helper
    # ------------------------------------------------------------------

    def _run_bg(self, fn, *args, on_result=None, on_error=None, on_finished=None) -> FunctionWorker:
        worker = FunctionWorker(fn, *args)
        self._workers.append(worker)
        if on_result:
            worker.signals.result.connect(on_result)
        if on_error:
            worker.signals.error.connect(on_error)
        else:
            worker.signals.error.connect(lambda e: self._append_log(f"错误: {e}"))

        def _cleanup():
            if worker in self._workers:
                self._workers.remove(worker)
            if on_finished:
                on_finished()

        worker.signals.finished.connect(_cleanup)
        self.pool.start(worker)
        return worker

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("centralWidget")
        self.setCentralWidget(central)

        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Left Sidebar
        sidebar = self._build_sidebar()
        root.addWidget(sidebar)

        # Right Main Content Area
        right_wrap = QWidget()
        right_layout = QVBoxLayout(right_wrap)
        right_layout.setContentsMargins(16, 14, 16, 12)
        right_layout.setSpacing(12)

        right_layout.addWidget(self._build_top_bar())

        self.stack = QStackedWidget()
        self.playlists_page = self._build_playlists_page()
        self.song_search_page = self._build_song_search_page()
        self.album_search_page = self._build_album_search_page()
        self.queue_page = self._build_queue_page()
        self.settings_page = SettingsPage(self.store, self.api)
        self.settings_page.settings_saved.connect(self._on_settings_saved)
        self.settings_page.logout_requested.connect(self._on_logout)

        self.stack.addWidget(self.playlists_page)
        self.stack.addWidget(self.song_search_page)
        self.stack.addWidget(self.album_search_page)
        self.stack.addWidget(self.queue_page)
        self.stack.addWidget(self.settings_page)

        right_layout.addWidget(self.stack, 1)
        right_layout.addWidget(self._build_log_drawer())

        root.addWidget(right_wrap, 1)
        self.nav_buttons[0].setChecked(True)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(226)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 18, 14, 14)
        layout.setSpacing(6)

        # Brand
        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        logo = QLabel("♫")
        logo.setFixedSize(36, 36)
        logo.setAlignment(Qt.AlignCenter)
        logo.setStyleSheet(
            "background-color: #0066FF; color: #FFFFFF; border-radius: 10px; font-size: 18px; font-weight: 700;"
        )
        brand_col = QVBoxLayout()
        brand_col.setSpacing(0)
        b_title = QLabel("酷狗下载器")
        b_title.setObjectName("brandTitle")
        b_sub = QLabel("概念版批量工具")
        b_sub.setObjectName("brandSub")
        brand_col.addWidget(b_title)
        brand_col.addWidget(b_sub)
        brand_row.addWidget(logo)
        brand_row.addLayout(brand_col, 1)
        layout.addLayout(brand_row)
        layout.addSpacing(14)

        # Navigation buttons
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        nav_items = [
            ("我的歌单", 0),
            ("搜索歌曲", 1),
            ("搜索专辑", 2),
            ("下载队列", 3),
            ("系统设置", 4),
        ]
        self.nav_buttons: List[QPushButton] = []
        for text, idx in nav_items:
            btn = QPushButton(text)
            btn.setObjectName("navBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda checked=False, i=idx: self._switch_page(i))
            self.nav_group.addButton(btn, idx)
            self.nav_buttons.append(btn)
            layout.addWidget(btn)

        layout.addStretch()

        # Account card
        acc = QFrame()
        acc.setObjectName("accountCard")
        acc_layout = QVBoxLayout(acc)
        acc_layout.setContentsMargins(12, 12, 12, 12)
        acc_layout.setSpacing(8)

        info_row = QHBoxLayout()
        info_row.setSpacing(10)
        self.avatar_lbl = QLabel("👤")
        self.avatar_lbl.setFixedSize(40, 40)
        self.avatar_lbl.setAlignment(Qt.AlignCenter)
        self.avatar_lbl.setStyleSheet(
            "background-color: #E5EBF5; border-radius: 20px; font-size: 18px; color: #64748B;"
        )
        name_col = QVBoxLayout()
        name_col.setSpacing(2)
        self.acc_name_lbl = QLabel("未登录")
        self.acc_name_lbl.setObjectName("accountName")
        self.acc_sub_lbl = QLabel("点击下方扫码登录")
        self.acc_sub_lbl.setObjectName("accountSub")
        self.vip_badge_lbl = QLabel("")
        self.vip_badge_lbl.setObjectName("vipBadge")
        self.vip_badge_lbl.setVisible(False)
        self.acc_name_lbl.setWordWrap(True)
        name_col.addWidget(self.acc_name_lbl)
        name_col.addWidget(self.acc_sub_lbl)
        name_col.addWidget(self.vip_badge_lbl, 0, Qt.AlignLeft)
        info_row.addWidget(self.avatar_lbl)
        info_row.addLayout(name_col, 1)
        acc_layout.addLayout(info_row)

        self.login_btn = QPushButton("扫码登录")
        self.login_btn.setObjectName("primaryBtn")
        self.login_btn.clicked.connect(self._open_qr_login)
        acc_layout.addWidget(self.login_btn)

        acc_actions = QHBoxLayout()
        acc_actions.setContentsMargins(0, 0, 0, 0)
        acc_actions.setSpacing(6)
        self.refresh_acc_btn = QPushButton("刷新")
        self.refresh_acc_btn.clicked.connect(self._refresh_account)
        self.logout_acc_btn = QPushButton("退出")
        self.logout_acc_btn.clicked.connect(self._on_logout)
        acc_actions.addWidget(self.refresh_acc_btn)
        acc_actions.addWidget(self.logout_acc_btn)
        self.acc_actions_widget = QWidget()
        self.acc_actions_widget.setLayout(acc_actions)
        acc_layout.addWidget(self.acc_actions_widget)

        layout.addWidget(acc)
        return sidebar

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(12)

        q_lbl = QLabel("音质：")
        q_lbl.setObjectName("mutedLabel")
        self.quick_quality = QComboBox()
        self.quick_quality.setMinimumWidth(165)
        self.quick_quality.setToolTip("若歌曲最高音质低于所选音质，自动按歌曲最高音质下载；否则按所选音质下载")
        for key, label in QUALITY_OPTIONS:
            self.quick_quality.addItem(label, key)
        self.quick_quality.currentIndexChanged.connect(self._on_quick_quality_changed)

        c_lbl = QLabel("并发：")
        c_lbl.setObjectName("mutedLabel")
        self.quick_concurrency = QSpinBox()
        self.quick_concurrency.setRange(1, 8)
        self.quick_concurrency.setMinimumWidth(78)
        self.quick_concurrency.setAlignment(Qt.AlignCenter)
        self.quick_concurrency.setToolTip("同时下载数（默认 5，过高可能触发风控）")
        self.quick_concurrency.valueChanged.connect(self._on_quick_concurrency_changed)

        d_lbl = QLabel("保存至：")
        d_lbl.setObjectName("mutedLabel")
        self.quick_dir_edit = QLineEdit()
        self.quick_dir_edit.setReadOnly(True)
        self.quick_dir_edit.setMinimumWidth(180)
        pick_btn = QPushButton("选择目录")
        pick_btn.clicked.connect(self._quick_pick_dir)
        open_btn = QPushButton("打开")
        open_btn.clicked.connect(lambda: _open_folder(self.store.config.download_dir))

        layout.addWidget(q_lbl)
        layout.addWidget(self.quick_quality)
        layout.addWidget(c_lbl)
        layout.addWidget(self.quick_concurrency)
        layout.addWidget(d_lbl)
        layout.addWidget(self.quick_dir_edit, 1)
        layout.addWidget(pick_btn)
        layout.addWidget(open_btn)
        return bar

    def _build_playlists_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("我的歌单")
        title.setObjectName("pageTitle")
        self.pl_hint_lbl = QLabel("登录后即可同步酷狗账号的创建与收藏歌单")
        self.pl_hint_lbl.setObjectName("mutedLabel")
        self.pl_refresh_btn = QPushButton("刷新歌单")
        self.pl_refresh_btn.clicked.connect(self._load_playlists)
        head.addWidget(title)
        head.addSpacing(8)
        head.addWidget(self.pl_hint_lbl)
        head.addStretch()
        head.addWidget(self.pl_refresh_btn)
        layout.addLayout(head)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(8)

        # Left playlist list
        left_card = QFrame()
        left_card.setObjectName("card")
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)
        pl_title = QLabel("歌单列表")
        pl_title.setStyleSheet("font-weight: 600; color: #374151;")
        self.playlist_list = QListWidget()
        self.playlist_list.currentRowChanged.connect(self._on_playlist_selected)
        left_layout.addWidget(pl_title)
        left_layout.addWidget(self.playlist_list, 1)
        splitter.addWidget(left_card)

        # Right track table
        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(12, 10, 12, 10)
        right_layout.setSpacing(8)

        info_row = QHBoxLayout()
        info_row.setSpacing(8)
        self.pl_name_lbl = QLabel("请从左侧选择歌单")
        self.pl_name_lbl.setStyleSheet("font-size: 15px; font-weight: 700; color: #111827;")
        self.pl_filter_count_lbl = QLabel("")
        self.pl_filter_count_lbl.setObjectName("mutedLabel")
        self.pl_filter_count_lbl.setVisible(False)
        self.pl_fav_add_btn = QPushButton("批量喜欢")
        self.pl_fav_add_btn.setEnabled(False)
        self.pl_fav_add_btn.setToolTip("批量添加到「我喜欢」（有勾选时操作所选歌曲，否则操作当前筛选结果）")
        self.pl_fav_add_btn.clicked.connect(lambda: self._on_playlist_favorite_clicked(add=True))
        self.pl_fav_del_btn = QPushButton("取消喜欢")
        self.pl_fav_del_btn.setObjectName("dangerBtn")
        self.pl_fav_del_btn.setEnabled(False)
        self.pl_fav_del_btn.setToolTip("批量从「我喜欢」移除（有勾选时操作所选歌曲，否则操作当前筛选结果）")
        self.pl_fav_del_btn.clicked.connect(lambda: self._on_playlist_favorite_clicked(add=False))
        self.pl_upgrade_btn = QPushButton("替换高音质")
        self.pl_upgrade_btn.setEnabled(False)
        self.pl_upgrade_btn.setToolTip("搜索同名更高音质版本，将老版本取消喜欢并将新版本设为喜欢")
        self.pl_upgrade_btn.clicked.connect(self._on_playlist_upgrade_clicked)
        info_row.addWidget(self.pl_name_lbl, 1)
        info_row.addWidget(self.pl_filter_count_lbl)
        info_row.addWidget(self.pl_upgrade_btn)
        info_row.addWidget(self.pl_fav_add_btn)
        info_row.addWidget(self.pl_fav_del_btn)
        right_layout.addLayout(info_row)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.pl_filter_edit = QLineEdit()
        self.pl_filter_edit.setPlaceholderText("筛选歌名 / 歌手 / 专辑...")
        self.pl_filter_edit.setClearButtonEnabled(True)
        self.pl_filter_edit.textChanged.connect(self._apply_playlist_filters)

        self.pl_artist_combo = QComboBox()
        self.pl_artist_combo.setMinimumWidth(140)
        self.pl_artist_combo.setMaximumWidth(210)
        self.pl_artist_combo.setMaxVisibleItems(20)
        self.pl_artist_combo.addItem("全部歌手", "all")
        self.pl_artist_combo.setToolTip("按歌手筛选当前歌单")
        self.pl_artist_combo.currentIndexChanged.connect(self._apply_playlist_filters)

        self.pl_quality_combo = QComboBox()
        self.pl_quality_combo.setMinimumWidth(115)
        self.pl_quality_combo.setMaximumWidth(155)
        self.pl_quality_combo.addItem("全部音质", "all")
        self.pl_quality_combo.setToolTip("按歌曲最高音质筛选当前歌单")
        self.pl_quality_combo.currentIndexChanged.connect(self._apply_playlist_filters)

        self.pl_reset_filter_btn = QPushButton("重置筛选")
        self.pl_reset_filter_btn.setEnabled(False)
        self.pl_reset_filter_btn.clicked.connect(self._reset_playlist_filters)

        filter_row.addWidget(self.pl_filter_edit, 1)
        filter_row.addWidget(self.pl_artist_combo)
        filter_row.addWidget(self.pl_quality_combo)
        filter_row.addWidget(self.pl_reset_filter_btn)
        right_layout.addLayout(filter_row)

        self.pl_track_panel = TrackTablePanel(show_track_no=False)
        self.pl_track_panel.download_requested.connect(self._enqueue_playlist_tracks)
        self.pl_track_panel.favorite_toggle_requested.connect(self._on_single_favorite_toggle)
        self.pl_track_panel.selection_changed.connect(self._update_pl_favorite_buttons)
        right_layout.addWidget(self.pl_track_panel, 1)

        splitter.addWidget(right_card)
        splitter.setSizes([270, 700])
        layout.addWidget(splitter, 1)
        return page

    def _build_song_search_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("搜索歌曲")
        title.setObjectName("pageTitle")
        self.song_status_lbl = QLabel("输入歌名或歌手关键词进行搜索")
        self.song_status_lbl.setObjectName("mutedLabel")
        self.song_fav_add_btn = QPushButton("批量喜欢")
        self.song_fav_add_btn.setEnabled(False)
        self.song_fav_add_btn.setToolTip("批量添加到「我喜欢」（有勾选时操作所选歌曲，否则操作当前搜索结果）")
        self.song_fav_add_btn.clicked.connect(
            lambda: self._on_panel_favorite_clicked(self.song_track_panel, add=True, source_label="搜索结果")
        )
        self.song_fav_del_btn = QPushButton("取消喜欢")
        self.song_fav_del_btn.setObjectName("dangerBtn")
        self.song_fav_del_btn.setEnabled(False)
        self.song_fav_del_btn.setToolTip("批量从「我喜欢」移除（有勾选时操作所选歌曲，否则操作当前搜索结果）")
        self.song_fav_del_btn.clicked.connect(
            lambda: self._on_panel_favorite_clicked(self.song_track_panel, add=False, source_label="搜索结果")
        )
        head.addWidget(title)
        head.addSpacing(8)
        head.addWidget(self.song_status_lbl)
        head.addStretch()
        head.addWidget(self.song_fav_add_btn)
        head.addWidget(self.song_fav_del_btn)
        layout.addLayout(head)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(10)

        s_row = QHBoxLayout()
        s_row.setSpacing(8)
        self.song_search_edit = QLineEdit()
        self.song_search_edit.setPlaceholderText("输入歌名或歌手，例如：周杰伦 / 海阔天空...")
        self.song_search_edit.returnPressed.connect(lambda: self._search_songs(page=1))
        self.song_search_btn = QPushButton("搜索")
        self.song_search_btn.setObjectName("primaryBtn")
        self.song_search_btn.clicked.connect(lambda: self._search_songs(page=1))
        s_row.addWidget(self.song_search_edit, 1)
        s_row.addWidget(self.song_search_btn)
        card_layout.addLayout(s_row)

        self.song_track_panel = TrackTablePanel(show_track_no=False)
        self.song_track_panel.download_requested.connect(self._enqueue_tracks)
        self.song_track_panel.favorite_toggle_requested.connect(self._on_single_favorite_toggle)
        self.song_track_panel.selection_changed.connect(self._update_pl_favorite_buttons)
        card_layout.addWidget(self.song_track_panel, 1)

        # Pagination
        pg_row = QHBoxLayout()
        self.song_prev_btn = QPushButton("上一页")
        self.song_prev_btn.clicked.connect(lambda: self._search_songs(self._song_page - 1))
        self.song_page_lbl = QLabel("第 0 / 0 页")
        self.song_page_lbl.setObjectName("mutedLabel")
        self.song_next_btn = QPushButton("下一页")
        self.song_next_btn.clicked.connect(lambda: self._search_songs(self._song_page + 1))
        pg_row.addStretch()
        pg_row.addWidget(self.song_prev_btn)
        pg_row.addWidget(self.song_page_lbl)
        pg_row.addWidget(self.song_next_btn)
        pg_row.addStretch()
        card_layout.addLayout(pg_row)

        layout.addWidget(card, 1)
        self._update_song_pagination()
        return page

    def _build_album_search_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("搜索专辑")
        title.setObjectName("pageTitle")
        self.album_status_lbl = QLabel("搜索专辑后可预览曲目或一键下载整张专辑")
        self.album_status_lbl.setObjectName("mutedLabel")
        self.album_fav_add_btn = QPushButton("批量喜欢")
        self.album_fav_add_btn.setEnabled(False)
        self.album_fav_add_btn.setToolTip("批量添加到「我喜欢」（有勾选时操作所选歌曲，否则操作当前专辑曲目）")
        self.album_fav_add_btn.clicked.connect(
            lambda: self._on_panel_favorite_clicked(self.album_track_panel, add=True, source_label="专辑曲目")
        )
        self.album_fav_del_btn = QPushButton("取消喜欢")
        self.album_fav_del_btn.setObjectName("dangerBtn")
        self.album_fav_del_btn.setEnabled(False)
        self.album_fav_del_btn.setToolTip("批量从「我喜欢」移除（有勾选时操作所选歌曲，否则操作当前专辑曲目）")
        self.album_fav_del_btn.clicked.connect(
            lambda: self._on_panel_favorite_clicked(self.album_track_panel, add=False, source_label="专辑曲目")
        )
        head.addWidget(title)
        head.addSpacing(8)
        head.addWidget(self.album_status_lbl)
        head.addStretch()
        head.addWidget(self.album_fav_add_btn)
        head.addWidget(self.album_fav_del_btn)
        layout.addLayout(head)

        s_card = QFrame()
        s_card.setObjectName("card")
        s_row = QHBoxLayout(s_card)
        s_row.setContentsMargins(14, 10, 14, 10)
        s_row.setSpacing(8)
        self.album_search_edit = QLineEdit()
        self.album_search_edit.setPlaceholderText("输入专辑名或歌手，例如：叶惠美 / 乐与怒...")
        self.album_search_edit.returnPressed.connect(lambda: self._search_albums(page=1))
        self.album_search_btn = QPushButton("搜索专辑")
        self.album_search_btn.setObjectName("primaryBtn")
        self.album_search_btn.clicked.connect(lambda: self._search_albums(page=1))
        s_row.addWidget(self.album_search_edit, 1)
        s_row.addWidget(self.album_search_btn)
        layout.addWidget(s_card)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(8)

        # Left album results
        left_card = QFrame()
        left_card.setObjectName("card")
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        self.album_list = QListWidget()
        self.album_list.currentRowChanged.connect(self._on_album_selected)
        left_layout.addWidget(self.album_list, 1)

        pg_row = QHBoxLayout()
        self.album_prev_btn = QPushButton("上一页")
        self.album_prev_btn.clicked.connect(lambda: self._search_albums(self._album_page - 1))
        self.album_page_lbl = QLabel("0/0")
        self.album_page_lbl.setObjectName("mutedLabel")
        self.album_next_btn = QPushButton("下一页")
        self.album_next_btn.clicked.connect(lambda: self._search_albums(self._album_page + 1))
        pg_row.addWidget(self.album_prev_btn)
        pg_row.addStretch()
        pg_row.addWidget(self.album_page_lbl)
        pg_row.addStretch()
        pg_row.addWidget(self.album_next_btn)
        left_layout.addLayout(pg_row)
        splitter.addWidget(left_card)

        # Right album detail & tracks
        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(12, 12, 12, 10)
        right_layout.setSpacing(10)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(12)
        self.album_cover_lbl = QLabel("💿")
        self.album_cover_lbl.setFixedSize(72, 72)
        self.album_cover_lbl.setAlignment(Qt.AlignCenter)
        self.album_cover_lbl.setStyleSheet(
            "background-color: #F1F5F9; border: 1px solid #E5EAF2; border-radius: 10px; font-size: 28px;"
        )
        info_col = QVBoxLayout()
        info_col.setSpacing(3)
        self.album_name_lbl = QLabel("请从左侧选择专辑")
        self.album_name_lbl.setStyleSheet("font-size: 16px; font-weight: 700; color: #111827;")
        self.album_meta_lbl = QLabel("")
        self.album_meta_lbl.setObjectName("mutedLabel")
        self.album_meta_lbl.setWordWrap(True)
        info_col.addWidget(self.album_name_lbl)
        info_col.addWidget(self.album_meta_lbl)
        self.dl_whole_album_btn = QPushButton("下载整张专辑")
        self.dl_whole_album_btn.setObjectName("primaryBtn")
        self.dl_whole_album_btn.setEnabled(False)
        self.dl_whole_album_btn.clicked.connect(self._download_current_album)
        meta_row.addWidget(self.album_cover_lbl)
        meta_row.addLayout(info_col, 1)
        meta_row.addWidget(self.dl_whole_album_btn)
        right_layout.addLayout(meta_row)

        self.album_track_panel = TrackTablePanel(show_track_no=True)
        self.album_track_panel.download_requested.connect(self._enqueue_album_tracks)
        self.album_track_panel.favorite_toggle_requested.connect(self._on_single_favorite_toggle)
        self.album_track_panel.selection_changed.connect(self._update_pl_favorite_buttons)
        right_layout.addWidget(self.album_track_panel, 1)
        splitter.addWidget(right_card)

        splitter.setSizes([320, 650])
        layout.addWidget(splitter, 1)
        self._update_album_pagination()
        return page

    def _build_queue_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("下载队列")
        title.setObjectName("pageTitle")
        self.pause_btn = QPushButton("暂停队列")
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.retry_btn = QPushButton("重试失败")
        self.retry_btn.clicked.connect(self.downloader.retry_failed)
        self.replace_failed_btn = QPushButton("替换失败歌曲")
        self.replace_failed_btn.setEnabled(False)
        self.replace_failed_btn.setToolTip(
            "搜索同名其他高音质版本，新版加入「我喜欢」并加入下载队列，旧版取消喜欢并从下载队列移除"
        )
        self.replace_failed_btn.clicked.connect(self._on_replace_failed_clicked)
        self.unlike_failed_btn = QPushButton("取消喜欢失败")
        self.unlike_failed_btn.setObjectName("dangerBtn")
        self.unlike_failed_btn.setEnabled(False)
        self.unlike_failed_btn.setToolTip("将下载队列中所有失败的歌曲从「我喜欢」中移除")
        self.unlike_failed_btn.clicked.connect(self._on_unlike_failed_clicked)
        self.cancel_pending_btn = QPushButton("取消等待")
        self.cancel_pending_btn.clicked.connect(self.downloader.cancel_pending)
        self.clear_done_btn = QPushButton("清理已完成")
        self.clear_done_btn.clicked.connect(self._clear_finished_tasks)
        open_dir_btn = QPushButton("打开目录")
        open_dir_btn.clicked.connect(lambda: _open_folder(self.store.config.download_dir))

        head.addWidget(title)
        head.addStretch()
        head.addWidget(self.pause_btn)
        head.addWidget(self.retry_btn)
        head.addWidget(self.replace_failed_btn)
        head.addWidget(self.unlike_failed_btn)
        head.addWidget(self.cancel_pending_btn)
        head.addWidget(self.clear_done_btn)
        head.addWidget(open_dir_btn)
        layout.addLayout(head)

        # Stats row
        stats_row = QHBoxLayout()
        stats_row.setSpacing(10)
        self.stat_labels: Dict[str, QLabel] = {}
        for key, label, color in (
            ("total", "总任务", "#111827"),
            ("pending", "等待中", "#4B5563"),
            ("active", "进行中", "#0066FF"),
            ("done", "已完成", "#059669"),
            ("skipped", "已跳过", "#D97706"),
            ("failed", "失败", "#DC2626"),
        ):
            sc = QFrame()
            sc.setObjectName("statCard")
            sl = QVBoxLayout(sc)
            sl.setContentsMargins(14, 8, 14, 8)
            sl.setSpacing(0)
            val = QLabel("0")
            val.setObjectName("statValue")
            val.setStyleSheet(f"font-size: 18px; font-weight: 700; color: {color};")
            lbl = QLabel(label)
            lbl.setObjectName("statLabel")
            sl.addWidget(val)
            sl.addWidget(lbl)
            stats_row.addWidget(sc)
            self.stat_labels[key] = val
        layout.addLayout(stats_row)

        # Queue table
        card = QFrame()
        card.setObjectName("card")
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(12, 10, 12, 10)

        self.queue_table = QTableWidget(0, 6)
        self.queue_table.setHorizontalHeaderLabels(["歌曲", "歌手", "进度", "速度", "状态", "详情 / 音质"])
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.queue_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.queue_table.setAlternatingRowColors(True)
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.verticalHeader().setDefaultSectionSize(40)
        self.queue_table.setShowGrid(False)
        self.queue_table.cellDoubleClicked.connect(self._on_queue_row_double_clicked)

        hdr = self.queue_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Interactive)
        self.queue_table.setColumnWidth(1, 140)
        self.queue_table.setColumnWidth(2, 150)
        self.queue_table.setColumnWidth(5, 210)

        c_layout.addWidget(self.queue_table, 1)
        hint = QLabel("提示：双击已完成的行可在资源管理器中定位该音乐文件。文件命名规则：歌名-歌手.格式")
        hint.setObjectName("mutedLabel")
        c_layout.addWidget(hint)
        layout.addWidget(card, 1)
        return page

    def _build_log_drawer(self) -> QWidget:
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        top = QHBoxLayout()
        self.log_toggle_btn = QPushButton("▸ 运行日志")
        self.log_toggle_btn.setStyleSheet(
            "border: none; background: transparent; color: #6B7280; font-size: 12px; padding: 2px 4px; text-align: left;"
        )
        self.log_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.log_toggle_btn.clicked.connect(self._toggle_log_drawer)
        self.log_clear_btn = QPushButton("清空日志")
        self.log_clear_btn.setStyleSheet("padding: 2px 8px; font-size: 11px;")
        self.log_clear_btn.setVisible(False)
        self.log_clear_btn.clicked.connect(lambda: self.log_box.clear())
        top.addWidget(self.log_toggle_btn)
        top.addStretch()
        top.addWidget(self.log_clear_btn)
        layout.addLayout(top)

        self.log_box = QPlainTextEdit()
        self.log_box.setObjectName("logBox")
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(1000)
        self.log_box.setFixedHeight(125)
        self.log_box.setVisible(False)
        layout.addWidget(self.log_box)
        return wrap

    # ------------------------------------------------------------------
    # Navigation, Logs, Settings Sync
    # ------------------------------------------------------------------

    def _switch_page(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        if 0 <= idx < len(self.nav_buttons):
            self.nav_buttons[idx].setChecked(True)
        if idx == 4:
            self.settings_page.load_from_config()

    def _toggle_log_drawer(self) -> None:
        vis = not self.log_box.isVisible()
        self.log_box.setVisible(vis)
        self.log_clear_btn.setVisible(vis)
        self.log_toggle_btn.setText("▾ 运行日志" if vis else "▸ 运行日志")

    def _append_log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{ts}] {message}")

    def _sync_quick_bar(self) -> None:
        cfg = self.store.config
        self.quick_quality.blockSignals(True)
        idx = self.quick_quality.findData(cfg.quality)
        if idx >= 0:
            self.quick_quality.setCurrentIndex(idx)
        self.quick_quality.blockSignals(False)

        self.quick_concurrency.blockSignals(True)
        self.quick_concurrency.setValue(cfg.concurrency)
        self.quick_concurrency.blockSignals(False)

        self.quick_dir_edit.setText(cfg.download_dir)

    def _on_quick_quality_changed(self) -> None:
        q = str(self.quick_quality.currentData() or "flac")
        self.store.config.quality = q
        self.store.save()
        self.settings_page.load_from_config()
        self._append_log(f"默认音质已切换为: {QUALITY_LABELS.get(q, q)}")

    def _on_quick_concurrency_changed(self, value: int) -> None:
        self.store.config.concurrency = value
        self.store.save()
        self.downloader.set_concurrency(value)
        self.settings_page.load_from_config()
        self._append_log(f"下载并发度已调整为: {value} 线程")

    def _quick_pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择音乐下载目录", self.store.config.download_dir)
        if chosen:
            self.store.config.download_dir = chosen
            self.store.save()
            self._sync_quick_bar()
            self.settings_page.load_from_config()
            self._append_log(f"下载目录已更新为: {chosen}")

    def _on_settings_saved(self) -> None:
        self._sync_quick_bar()
        self.downloader.set_concurrency(self.store.config.concurrency)
        self._append_log(f"设置已保存 | API: {self.api.base_url} | 并发: {self.store.config.concurrency}")

    # ------------------------------------------------------------------
    # Startup & Account
    # ------------------------------------------------------------------

    def _startup_init(self):
        self.api.ensure_device_registered()
        if self.store.config.is_logged_in:
            self.api.refresh_login_token()
            self.api.fetch_user_profile()
            return True
        return False

    def _on_startup_done(self, logged_in: object) -> None:
        self._update_account_card()
        if logged_in:
            self._load_playlists()

    def _update_account_card(self) -> None:
        cfg = self.store.config
        if cfg.is_logged_in:
            user = cfg.user_info
            vip = cfg.vip_info
            nick = user.get("nickname") or f"用户 {cfg.cookies.get('userid')}"
            self.acc_name_lbl.setText(nick)
            self.acc_sub_lbl.setText(f"ID: {cfg.cookies.get('userid')}")

            # Detect concept VIP status
            is_vip = bool(vip.get("is_vip")) or (str(cfg.cookies.get("vip_type", "0")) not in ("", "0"))
            busi = vip.get("busi_vip")
            if not is_vip and isinstance(busi, list):
                for b in busi:
                    if isinstance(b, dict) and b.get("is_vip"):
                        is_vip = True
                        break
            if is_vip:
                self.vip_badge_lbl.setText("概念版 VIP")
                self.vip_badge_lbl.setVisible(True)
            else:
                self.vip_badge_lbl.setVisible(False)

            self.login_btn.setVisible(False)
            self.acc_actions_widget.setVisible(True)
            self.pl_hint_lbl.setText(f"已登录：{nick}")

            pic_url = user.get("pic", "")
            if pic_url:
                self._run_bg(
                    self.api.download_bytes,
                    pic_url,
                    on_result=self._on_avatar_loaded,
                )
        else:
            self.acc_name_lbl.setText("未登录")
            self.acc_sub_lbl.setText("扫码后可同步歌单")
            self.vip_badge_lbl.setVisible(False)
            self.avatar_lbl.clear()
            self.avatar_lbl.setText("👤")
            self.login_btn.setVisible(True)
            self.acc_actions_widget.setVisible(False)
            self.pl_hint_lbl.setText("请先在左下角扫码登录酷狗概念版账号")
        if hasattr(self, "settings_page"):
            self.settings_page.logout_btn.setVisible(cfg.is_logged_in)
            self.settings_page.logout_btn.setEnabled(cfg.is_logged_in)

    def _on_avatar_loaded(self, data: object) -> None:
        if not data:
            return
        pix = QPixmap()
        pix.loadFromData(bytes(data))  # type: ignore[arg-type]
        if not pix.isNull():
            self.avatar_lbl.setPixmap(_make_round_pixmap(pix, 40))

    def _open_qr_login(self) -> None:
        dlg = QRLoginDialog(self.api, self)
        dlg.login_succeeded.connect(self._on_qr_login_succeeded)
        dlg.exec()

    def _on_qr_login_succeeded(self, info: dict) -> None:
        self._append_log(f"扫码登录成功！UID: {info.get('userid')}")
        self._last_auth_prompt_ts = 0.0
        self._run_bg(self.api.fetch_user_profile, on_result=lambda _: (self._update_account_card(), self._load_playlists()))

    def _on_auth_expired(self, reason: str) -> None:
        """Debounced, thread-safe prompt when account login/token expires or fails auth."""
        if self._auth_prompt_active:
            return
        now = time.monotonic()
        if self._last_auth_prompt_ts > 0 and now - self._last_auth_prompt_ts < 10.0:
            return

        self._auth_prompt_active = True
        try:
            was_running_queue = False
            st = self.downloader.stats()
            if (st["active"] + st["pending"]) > 0 and not self.downloader.is_paused:
                was_running_queue = True
                self.downloader.pause()

            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Warning)
            msg.setWindowTitle("登录状态已失效")
            msg.setText("检测到酷狗账号权限异常或登录已失效")
            msg.setInformativeText(f"原因：{reason}\n\n请重新扫码登录账号后再继续操作。")
            relogin_btn = msg.addButton("重新扫码登录", QMessageBox.AcceptRole)
            msg.addButton("暂不", QMessageBox.RejectRole)
            msg.setDefaultButton(relogin_btn)
            msg.exec()

            if msg.clickedButton() is relogin_btn:
                dlg = QRLoginDialog(self.api, self)
                dlg.login_succeeded.connect(self._on_qr_login_succeeded)
                if dlg.exec() == QMessageBox.Accepted or dlg.result() == 1:
                    if was_running_queue:
                        self.downloader.resume()
                        self._append_log("重新登录成功，已自动恢复下载队列")
        finally:
            self._auth_prompt_active = False
            self._last_auth_prompt_ts = time.monotonic()

    def _refresh_account(self) -> None:
        if not self.store.config.is_logged_in:
            return
        self.refresh_acc_btn.setEnabled(False)
        self._run_bg(
            lambda: (self.api.refresh_login_token(), self.api.fetch_user_profile()),
            on_result=lambda _: (self._update_account_card(), self._load_playlists()),
            on_finished=lambda: self.refresh_acc_btn.setEnabled(True),
        )

    def _on_logout(self) -> None:
        self._pl_load_gen += 1
        self._playlist_cache.clear()
        self._fav_hashes.clear()
        self._fav_keys.clear()
        self._pending_heart_ops.clear()
        self._sync_favorite_hearts()
        self.api.logout()
        self._playlists.clear()
        self.playlist_list.clear()
        self._refresh_playlist_filter_options([], reset_selection=True)
        self.pl_filter_edit.clear()
        self.pl_track_panel.set_tracks([])
        self.pl_filter_count_lbl.setVisible(False)
        self.pl_name_lbl.setText("请先扫码登录酷狗账号")
        self._update_pl_favorite_buttons()
        self._update_account_card()
        self.settings_page.load_from_config()
        self._append_log("已退出登录并清除本地账号凭证")

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    def _load_playlists(self) -> None:
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        self._playlist_cache.clear()
        self.pl_refresh_btn.setEnabled(False)
        self.pl_hint_lbl.setText("正在获取歌单列表...")
        self._run_bg(
            self.api.get_user_playlists,
            on_result=self._on_playlists_loaded,
            on_error=lambda e: (self.pl_hint_lbl.setText(f"获取歌单失败：{e}"), self._append_log(f"获取歌单失败: {e}")),
            on_finished=lambda: self.pl_refresh_btn.setEnabled(True),
        )

    @staticmethod
    def _format_playlist_item_text(pl: Playlist) -> str:
        tag = "♥ " if (pl.is_created and pl.name == "我喜欢") else ("自建 · " if pl.is_created else "收藏 · ")
        return f"{tag}{pl.name}\n   {pl.count} 首"

    def _update_playlist_item_count(self, pl: Playlist, new_count: int) -> None:
        pl.count = max(0, int(new_count))
        for idx, item_pl in enumerate(self._playlists):
            if item_pl is pl or (pl.listid and item_pl.listid == pl.listid):
                item_pl.count = pl.count
                list_item = self.playlist_list.item(idx)
                if list_item is not None:
                    list_item.setText(self._format_playlist_item_text(item_pl))
                break

    def _on_playlists_loaded(self, playlists: object) -> None:
        prev_pl = self._current_playlist
        self._playlists = list(playlists)  # type: ignore[arg-type]

        target_row = 0
        if prev_pl is not None:
            for idx, pl in enumerate(self._playlists):
                if self._is_same_playlist(pl, prev_pl):
                    target_row = idx
                    break

        self.playlist_list.blockSignals(True)
        self.playlist_list.clear()
        for pl in self._playlists:
            item = QListWidgetItem(self._format_playlist_item_text(pl))
            self.playlist_list.addItem(item)
        self.playlist_list.blockSignals(False)

        self.pl_hint_lbl.setText(f"共获取到 {len(self._playlists)} 个歌单")
        if self._playlists:
            self.playlist_list.setCurrentRow(target_row)
            cur_item = self.playlist_list.item(target_row)
            if cur_item is not None:
                self.playlist_list.scrollToItem(cur_item)

    def _on_playlist_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._playlists):
            return
        pl = self._playlists[row]
        self._current_playlist = pl
        self._pl_load_gen += 1
        gen = self._pl_load_gen
        self.pl_filter_edit.blockSignals(True)
        self.pl_filter_edit.clear()
        self.pl_filter_edit.blockSignals(False)
        self._refresh_playlist_filter_options([], reset_selection=True)
        self.pl_filter_count_lbl.setVisible(False)
        self.pl_reset_filter_btn.setEnabled(False)

        cache_key = pl.global_collection_id or pl.listid
        cached = self._playlist_cache.get(cache_key)
        if cached is not None:
            self.pl_name_lbl.setText(f"{pl.name}（共 {len(cached)} 首）")
            self._refresh_playlist_filter_options(cached, reset_selection=True)
            self.pl_track_panel.set_tracks(cached, default_checked=False)
            self._update_pl_favorite_buttons()
            return

        self.pl_name_lbl.setText(f"{pl.name}（加载中...）")
        self.pl_track_panel.set_tracks([])
        self._update_pl_favorite_buttons()

        self._run_bg(
            self.api.get_playlist_tracks,
            pl,
            on_result=lambda tracks, p=pl, g=gen: self._on_playlist_tracks_loaded(p, g, tracks),
            on_error=lambda e, p=pl, g=gen: self._on_playlist_load_error(p, g, e),
        )

    def _on_playlist_tracks_loaded(self, pl: Playlist, gen: int, tracks: object) -> None:
        if gen != self._pl_load_gen or self._current_playlist is not pl:
            return
        tr_list = list(tracks)  # type: ignore[arg-type]
        cache_key = pl.global_collection_id or pl.listid
        self._playlist_cache[cache_key] = tr_list
        if self._is_same_playlist(pl, self._get_favorite_playlist()):
            self._sync_favorite_hearts_from_tracks(tr_list)
        self.pl_name_lbl.setText(f"{pl.name}（共 {len(tr_list)} 首）")
        self._refresh_playlist_filter_options(tr_list, reset_selection=True)
        self.pl_track_panel.set_tracks(tr_list, default_checked=False)
        self._update_pl_favorite_buttons()

    def _on_playlist_load_error(self, pl: Playlist, gen: int, err: str) -> None:
        if gen != self._pl_load_gen or self._current_playlist is not pl:
            return
        self.pl_name_lbl.setText(f"{pl.name}（加载失败）")
        self._append_log(f"加载歌单 [{pl.name}] 失败: {err}")

    def _refresh_playlist_filter_options(self, tracks: List[Track], reset_selection: bool = False) -> None:
        prev_artist = "all" if reset_selection else str(self.pl_artist_combo.currentData() or "all")
        prev_quality = "all" if reset_selection else str(self.pl_quality_combo.currentData() or "all")

        self.pl_artist_combo.blockSignals(True)
        self.pl_artist_combo.clear()
        self.pl_artist_combo.addItem("全部歌手", "all")
        for artist_name, cnt in collect_artist_counts(tracks):
            self.pl_artist_combo.addItem(f"{artist_name} ({cnt})", artist_name)
        art_idx = self.pl_artist_combo.findData(prev_artist)
        self.pl_artist_combo.setCurrentIndex(art_idx if art_idx >= 0 else 0)
        self.pl_artist_combo.blockSignals(False)

        self.pl_quality_combo.blockSignals(True)
        self.pl_quality_combo.clear()
        self.pl_quality_combo.addItem("全部音质", "all")
        for q_key, cnt in collect_quality_counts(tracks):
            label = QUALITY_BADGE_LABELS.get(q_key, q_key)
            self.pl_quality_combo.addItem(f"{label} ({cnt})", q_key)
        q_idx = self.pl_quality_combo.findData(prev_quality)
        self.pl_quality_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
        self.pl_quality_combo.blockSignals(False)

    def _apply_playlist_filters(self) -> None:
        kw = self.pl_filter_edit.text()
        artist = str(self.pl_artist_combo.currentData() or "all")
        quality = str(self.pl_quality_combo.currentData() or "all")
        self.pl_track_panel.filter_tracks(keyword=kw, artist=artist, quality=quality)

        is_filtered = self.pl_track_panel.is_filtered
        self.pl_reset_filter_btn.setEnabled(is_filtered)
        if is_filtered and self.pl_track_panel.total_count > 0:
            self.pl_filter_count_lbl.setText(
                f"筛选：{self.pl_track_panel.visible_count} / {self.pl_track_panel.total_count} 首"
            )
            self.pl_filter_count_lbl.setVisible(True)
        else:
            self.pl_filter_count_lbl.setVisible(False)
        self._update_pl_favorite_buttons()

    def _reset_playlist_filters(self) -> None:
        self.pl_filter_edit.blockSignals(True)
        self.pl_artist_combo.blockSignals(True)
        self.pl_quality_combo.blockSignals(True)
        self.pl_filter_edit.clear()
        self.pl_artist_combo.setCurrentIndex(0)
        self.pl_quality_combo.setCurrentIndex(0)
        self.pl_filter_edit.blockSignals(False)
        self.pl_artist_combo.blockSignals(False)
        self.pl_quality_combo.blockSignals(False)
        self._apply_playlist_filters()

    def _get_favorite_playlist(self) -> Optional[Playlist]:
        # Prefer created "我喜欢" over legacy is_def=1 playlists such as "默认收藏".
        for pl in self._playlists:
            if pl.is_created and pl.name == "我喜欢":
                return pl
        for pl in self._playlists:
            if pl.is_created and pl.is_default and pl.name != "默认收藏":
                return pl
        for pl in self._playlists:
            if pl.name == "我喜欢":
                return pl
        for pl in self._playlists:
            if pl.is_created and pl.is_default:
                return pl
        return None

    @staticmethod
    def _is_same_playlist(a: Optional[Playlist], b: Optional[Playlist]) -> bool:
        if a is None or b is None:
            return False
        if a is b:
            return True
        if a.listid and b.listid and a.listid == b.listid:
            return True
        return bool(a.global_collection_id and b.global_collection_id and a.global_collection_id == b.global_collection_id)

    def _all_track_panels(self) -> List[TrackTablePanel]:
        panels: List[TrackTablePanel] = []
        for attr in ("pl_track_panel", "song_track_panel", "album_track_panel"):
            p = getattr(self, attr, None)
            if isinstance(p, TrackTablePanel):
                panels.append(p)
        return panels

    def _sync_favorite_hearts(self) -> None:
        for panel in self._all_track_panels():
            panel.set_favorite_hashes(self._fav_hashes, self._fav_keys)

    def _sync_favorite_hearts_from_tracks(self, fav_tracks: List[Track]) -> None:
        hashes = {(t.hash or "").strip().lower() for t in fav_tracks if t.hash}
        keys = {k for t in fav_tracks if (k := song_identity_key(t))[0]}
        for h, (desired, op_key) in self._pending_heart_ops.items():
            if desired:
                hashes.add(h)
                if op_key[0]:
                    keys.add(op_key)
            else:
                hashes.discard(h)
                if op_key[0]:
                    keys.discard(op_key)
        self._fav_hashes = hashes
        self._fav_keys = keys
        self._sync_favorite_hearts()

    def _refresh_fav_playlist_view(self, fav_pl: Playlist, new_fav_tracks: List[Track]) -> None:
        """Update playlist table once without redundant full+filtered double rendering."""
        self.pl_name_lbl.setText(f"{fav_pl.name}（共 {len(new_fav_tracks)} 首）")
        self._refresh_playlist_filter_options(new_fav_tracks, reset_selection=False)
        if self.pl_track_panel.is_filtered:
            self.pl_track_panel._all_tracks = list(new_fav_tracks)
            self._apply_playlist_filters()
        else:
            self.pl_track_panel.set_tracks(new_fav_tracks, default_checked=False)

    def _update_single_panel_fav_buttons(
        self,
        panel: TrackTablePanel,
        add_btn: Optional[QPushButton],
        del_btn: Optional[QPushButton],
        source_label: str,
    ) -> None:
        if add_btn is None or del_btn is None:
            return
        sel = len(panel.get_selected_tracks())
        vis = panel.visible_count
        enabled = vis > 0 and not self._fav_op_busy
        add_btn.setEnabled(enabled)
        del_btn.setEnabled(enabled)
        if sel > 0:
            scope = f"已勾选的 {sel} 首歌曲"
        elif panel.is_filtered:
            scope = f"当前筛选出的 {vis} 首歌曲"
        else:
            scope = f"当前{source_label}的 {vis} 首歌曲"
        add_btn.setToolTip(f"批量添加到「我喜欢」（目标：{scope}）")
        del_btn.setToolTip(f"批量从「我喜欢」移除（目标：{scope}）")

    def _update_pl_favorite_buttons(self) -> None:
        if not hasattr(self, "pl_fav_add_btn"):
            return
        self._update_single_panel_fav_buttons(
            self.pl_track_panel, self.pl_fav_add_btn, self.pl_fav_del_btn, "歌单"
        )
        if hasattr(self, "pl_upgrade_btn"):
            sel = len(self.pl_track_panel.get_selected_tracks())
            vis = self.pl_track_panel.visible_count
            self.pl_upgrade_btn.setEnabled(vis > 0 and not self._fav_op_busy)
            if sel > 0:
                scope = f"已勾选的 {sel} 首歌曲"
            elif self.pl_track_panel.is_filtered:
                scope = f"当前筛选出的 {vis} 首歌曲"
            else:
                scope = f"当前歌单的 {vis} 首歌曲"
            self.pl_upgrade_btn.setToolTip(
                f"搜索同名更高音质版本并替换（取消旧版喜欢、添加新版喜欢；目标：{scope}）"
            )
        if hasattr(self, "song_track_panel"):
            self._update_single_panel_fav_buttons(
                self.song_track_panel,
                getattr(self, "song_fav_add_btn", None),
                getattr(self, "song_fav_del_btn", None),
                "搜索结果",
            )
        if hasattr(self, "album_track_panel"):
            self._update_single_panel_fav_buttons(
                self.album_track_panel,
                getattr(self, "album_fav_add_btn", None),
                getattr(self, "album_fav_del_btn", None),
                "专辑曲目",
            )
        if hasattr(self, "unlike_failed_btn"):
            failed_cnt = self.downloader.stats()["failed"]
            self.unlike_failed_btn.setEnabled(failed_cnt > 0 and not self._fav_op_busy)
            if hasattr(self, "replace_failed_btn"):
                self.replace_failed_btn.setEnabled(failed_cnt > 0 and not self._fav_op_busy)

    def _on_single_favorite_toggle(self, track_obj: object, add: bool) -> None:
        track: Track = track_obj  # type: ignore[assignment]
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        fav_pl = self._get_favorite_playlist()
        if fav_pl is None or not fav_pl.listid:
            QMessageBox.warning(self, "未找到「我喜欢」歌单", "未能找到账号的「我喜欢」歌单，请先点击「刷新歌单」。")
            return
        h = (track.hash or "").strip().lower()
        if not h or h in self._pending_heart_ops:
            return
        op_key = song_identity_key(track)

        # Optimistic UI feedback so single heart clicks feel instantaneous
        self._pending_heart_ops[h] = (add, op_key)
        if add:
            self._fav_hashes.add(h)
            if op_key[0]:
                self._fav_keys.add(op_key)
        else:
            self._fav_hashes.discard(h)
            if op_key[0]:
                self._fav_keys.discard(op_key)
        self._sync_favorite_hearts()

        fav_cache_key = fav_pl.global_collection_id or fav_pl.listid
        cached_fav = self._playlist_cache.get(fav_cache_key)
        action_name = "喜欢" if add else "取消喜欢"

        def _work() -> Dict[str, object]:
            fav_tracks = list(cached_fav) if cached_fav is not None else self.api.get_playlist_tracks(fav_pl)
            if add:
                to_add, skipped = plan_favorite_add([track], fav_tracks)
                if not to_add:
                    return {"ok": True, "mode": "already", "removed_fids": set(), "fav_tracks": fav_tracks}
                ok_cnt, errs = self.api.add_tracks_to_playlist(fav_pl.listid, to_add)
                if errs or ok_cnt == 0:
                    raise RuntimeError(errs[0] if errs else "添加失败")
                # Refresh to capture the newly assigned fileid so a later unlike works immediately.
                refreshed = self.api.get_playlist_tracks(fav_pl, no_cache=True)
                return {"ok": True, "mode": "added", "removed_fids": set(), "fav_tracks": refreshed}
            else:
                fileids, not_in_fav, missing_fid = plan_favorite_remove([track], fav_tracks)
                if not fileids and missing_fid > 0:
                    fav_tracks = self.api.get_playlist_tracks(fav_pl, no_cache=True)
                    fileids, not_in_fav, missing_fid = plan_favorite_remove([track], fav_tracks)
                if not fileids:
                    if missing_fid > 0:
                        raise RuntimeError("歌曲缺少 fileid，请刷新歌单后重试")
                    return {"ok": True, "mode": "not_in_fav", "removed_fids": set(), "fav_tracks": fav_tracks}
                ok_cnt, errs = self.api.remove_tracks_from_playlist(fav_pl.listid, fileids)
                if errs or ok_cnt == 0:
                    raise RuntimeError(errs[0] if errs else "移除失败")
                return {"ok": True, "mode": "removed", "removed_fids": set(fileids), "fav_tracks": fav_tracks}

        def _on_done(res: object) -> None:
            data = res  # type: ignore[assignment]
            mode = str(data["mode"])
            self._pending_heart_ops.pop(h, None)
            if mode == "removed":
                removed_fids: set[int] = set(data["removed_fids"])
                base_list = self._playlist_cache.get(fav_cache_key)
                if base_list is None:
                    base_list = list(data["fav_tracks"])
                updated = [t for t in base_list if t.fileid not in removed_fids and (t.hash or "").strip().lower() != h]
                self._playlist_cache[fav_cache_key] = updated
                self._update_playlist_item_count(fav_pl, len(updated))
                self._sync_favorite_hearts_from_tracks(updated)
                if self._is_same_playlist(self._current_playlist, fav_pl):
                    self._refresh_fav_playlist_view(fav_pl, updated)
                self._append_log(f"已取消喜欢：{track.title} - {track.artist}")
            elif mode == "added":
                updated = list(data["fav_tracks"])
                self._playlist_cache[fav_cache_key] = updated
                self._update_playlist_item_count(fav_pl, len(updated))
                self._sync_favorite_hearts_from_tracks(updated)
                if self._is_same_playlist(self._current_playlist, fav_pl):
                    self._refresh_fav_playlist_view(fav_pl, updated)
                self._append_log(f"已喜欢：{track.title} - {track.artist}")
            else:
                updated = list(data["fav_tracks"])
                self._playlist_cache[fav_cache_key] = updated
                self._sync_favorite_hearts_from_tracks(updated)

        def _on_err(err: str) -> None:
            self._pending_heart_ops.pop(h, None)
            # Revert optimistic heart toggle based on actual playlist cache
            base_list = self._playlist_cache.get(fav_cache_key)
            if base_list is not None:
                self._sync_favorite_hearts_from_tracks(base_list)
            else:
                if add:
                    self._fav_hashes.discard(h)
                    if op_key[0]:
                        self._fav_keys.discard(op_key)
                else:
                    self._fav_hashes.add(h)
                    if op_key[0]:
                        self._fav_keys.add(op_key)
                self._sync_favorite_hearts()
            self._append_log(f"单首{action_name}失败 [{track.title}]: {err}")
            QMessageBox.warning(self, f"{action_name}失败", f"{track.title} - {track.artist}\n{err}")

        self._run_bg(_work, on_result=_on_done, on_error=_on_err)

    def _on_playlist_upgrade_clicked(self) -> None:
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        if self._fav_op_busy:
            return
        fav_pl = self._get_favorite_playlist()
        if fav_pl is None or not fav_pl.listid:
            QMessageBox.warning(self, "未找到「我喜欢」歌单", "未能找到账号的「我喜欢」歌单，请先点击「刷新歌单」。")
            return

        selected = self.pl_track_panel.get_selected_tracks()
        targets = selected if selected else self.pl_track_panel.get_visible_tracks()
        if not targets:
            return

        fav_cache_key = fav_pl.global_collection_id or fav_pl.listid
        cached_fav = self._playlist_cache.get(fav_cache_key)
        current_pl = self._current_playlist

        dlg = QualityReplaceDialog(
            api=self.api,
            fav_pl=fav_pl,
            target_tracks=targets,
            cached_fav_tracks=cached_fav,
            log_callback=self._append_log,
            parent=self,
        )

        def _on_replaced(new_fav_tracks_obj: object) -> None:
            new_fav_tracks: List[Track] = list(new_fav_tracks_obj)  # type: ignore[arg-type]
            self._playlist_cache[fav_cache_key] = new_fav_tracks
            self._update_playlist_item_count(fav_pl, len(new_fav_tracks))
            self._sync_favorite_hearts_from_tracks(new_fav_tracks)

            if current_pl is not None and self._current_playlist is current_pl and self._is_same_playlist(current_pl, fav_pl):
                self._refresh_fav_playlist_view(fav_pl, new_fav_tracks)
            self.pl_hint_lbl.setText(f"已更新「{fav_pl.name}」（共 {len(new_fav_tracks)} 首）")

        dlg.replacement_completed.connect(_on_replaced)
        dlg.exec()

    def _on_playlist_favorite_clicked(self, add: bool) -> None:
        self._on_panel_favorite_clicked(self.pl_track_panel, add=add, source_label="歌单")

    def _on_panel_favorite_clicked(self, panel: TrackTablePanel, add: bool, source_label: str) -> None:
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        if self._fav_op_busy:
            return
        fav_pl = self._get_favorite_playlist()
        if fav_pl is None or not fav_pl.listid:
            QMessageBox.warning(self, "未找到「我喜欢」歌单", "未能找到账号的「我喜欢」歌单，请先点击「刷新歌单」。")
            return

        selected = panel.get_selected_tracks()
        targets = selected if selected else panel.get_visible_tracks()
        if not targets:
            return

        if selected:
            scope_desc = f"已勾选的 {len(targets)} 首歌曲"
        elif panel.is_filtered:
            scope_desc = f"当前筛选结果中的 {len(targets)} 首歌曲"
        else:
            scope_desc = f"当前{source_label}中的全部 {len(targets)} 首歌曲"

        action_name = "喜欢" if add else "取消喜欢"
        detail = (
            f"确定要将{scope_desc}添加到「{fav_pl.name}」吗？\n（已在「{fav_pl.name}」中的歌曲会自动跳过）"
            if add
            else f"确定要将{scope_desc}从「{fav_pl.name}」中移除吗？"
        )
        reply = QMessageBox.question(
            self,
            f"确认批量{action_name}",
            detail,
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._fav_op_busy = True
        self._update_pl_favorite_buttons()
        self.pl_hint_lbl.setText(f"正在批量{action_name}...")

        fav_cache_key = fav_pl.global_collection_id or fav_pl.listid
        cached_fav = self._playlist_cache.get(fav_cache_key)
        current_pl = self._current_playlist

        def _work() -> Dict[str, object]:
            fav_tracks = list(cached_fav) if cached_fav is not None else self.api.get_playlist_tracks(fav_pl)
            if add:
                to_add, skipped = plan_favorite_add(targets, fav_tracks)
                if not to_add:
                    return {
                        "add": True,
                        "succeeded": 0,
                        "skipped": skipped,
                        "missing_fileid": 0,
                        "errors": [],
                        "fav_tracks": fav_tracks,
                        "refreshed": False,
                    }
                ok_cnt, errs = self.api.add_tracks_to_playlist(fav_pl.listid, to_add)
                refreshed_tracks = self.api.get_playlist_tracks(fav_pl, no_cache=True) if ok_cnt > 0 else fav_tracks
                return {
                    "add": True,
                    "succeeded": ok_cnt,
                    "skipped": skipped,
                    "missing_fileid": 0,
                    "errors": errs,
                    "fav_tracks": refreshed_tracks,
                    "refreshed": ok_cnt > 0,
                }
            else:
                fileids, not_in_fav, missing_fid = plan_favorite_remove(targets, fav_tracks)
                if not fileids:
                    return {
                        "add": False,
                        "succeeded": 0,
                        "skipped": not_in_fav,
                        "missing_fileid": missing_fid,
                        "errors": [],
                        "fav_tracks": fav_tracks,
                        "refreshed": False,
                    }
                ok_cnt, errs = self.api.remove_tracks_from_playlist(fav_pl.listid, fileids)
                if ok_cnt > 0 and not errs:
                    # Fast path: remove deleted fileids locally without re-fetching the entire playlist.
                    removed_fids = set(fileids)
                    refreshed_tracks = [t for t in fav_tracks if t.fileid not in removed_fids]
                elif ok_cnt > 0:
                    refreshed_tracks = self.api.get_playlist_tracks(fav_pl, no_cache=True)
                else:
                    refreshed_tracks = fav_tracks
                return {
                    "add": False,
                    "succeeded": ok_cnt,
                    "skipped": not_in_fav,
                    "missing_fileid": missing_fid,
                    "errors": errs,
                    "fav_tracks": refreshed_tracks,
                    "refreshed": ok_cnt > 0,
                }

        def _on_done(res: object) -> None:
            data = res  # type: ignore[assignment]
            ok_cnt = int(data["succeeded"])
            skipped = int(data["skipped"])
            missing_fid = int(data["missing_fileid"])
            errs: List[str] = list(data["errors"])
            new_fav_tracks: List[Track] = list(data["fav_tracks"])
            refreshed = bool(data["refreshed"])

            self._playlist_cache[fav_cache_key] = new_fav_tracks
            if refreshed:
                self._update_playlist_item_count(fav_pl, len(new_fav_tracks))
            self._sync_favorite_hearts_from_tracks(new_fav_tracks)

            is_viewing_fav = (
                current_pl is not None
                and self._current_playlist is current_pl
                and self._is_same_playlist(current_pl, fav_pl)
            )
            if refreshed and is_viewing_fav:
                self._refresh_fav_playlist_view(fav_pl, new_fav_tracks)

            parts: List[str] = []
            if add:
                parts.append(f"已添加 {ok_cnt} 首到「{fav_pl.name}」")
                if skipped:
                    parts.append(f"已在喜欢中跳过 {skipped} 首")
            else:
                parts.append(f"已从「{fav_pl.name}」移除 {ok_cnt} 首")
                if skipped:
                    parts.append(f"不在喜欢中跳过 {skipped} 首")
                if missing_fid:
                    parts.append(f"缺少 fileid 无法移除 {missing_fid} 首（请刷新歌单重试）")
            if errs:
                parts.append(f"部分失败：{errs[0]}")

            summary = "，".join(parts)
            self.pl_hint_lbl.setText(summary)
            self._append_log(f"批量{action_name}完成：{summary}")
            if errs:
                QMessageBox.warning(self, f"批量{action_name}部分失败", summary + "\n\n" + "\n".join(errs[:5]))
            elif ok_cnt == 0 and missing_fid > 0:
                QMessageBox.warning(self, f"批量{action_name}失败", summary)
            else:
                QMessageBox.information(self, f"批量{action_name}完成", summary)

        def _on_err(err: str) -> None:
            self.pl_hint_lbl.setText(f"批量{action_name}失败：{err}")
            self._append_log(f"批量{action_name}失败: {err}")
            QMessageBox.warning(self, f"批量{action_name}失败", str(err))

        def _on_finish() -> None:
            self._fav_op_busy = False
            self._update_pl_favorite_buttons()

        self._run_bg(_work, on_result=_on_done, on_error=_on_err, on_finished=_on_finish)

    def _enqueue_playlist_tracks(self, tracks: List[Track]) -> None:
        self._enqueue_tracks(tracks, subfolder="")

    # ------------------------------------------------------------------
    # Song Search
    # ------------------------------------------------------------------

    def _search_songs(self, page: int = 1) -> None:
        kw = self.song_search_edit.text().strip()
        if not kw:
            return
        if page < 1:
            return
        self._song_keyword = kw
        self._song_page = page
        self.song_search_btn.setEnabled(False)
        self.song_status_lbl.setText(f"正在搜索「{kw}」第 {page} 页...")

        self._run_bg(
            self.api.search_songs,
            kw,
            page,
            30,
            on_result=self._on_songs_searched,
            on_error=lambda e: (self.song_status_lbl.setText(f"搜索失败：{e}"), self._append_log(f"搜索歌曲失败: {e}")),
            on_finished=lambda: self.song_search_btn.setEnabled(True),
        )

    def _on_songs_searched(self, payload: object) -> None:
        tracks, total = payload  # type: ignore[misc]
        self._song_total = int(total or 0)
        self.song_track_panel.set_tracks(tracks, default_checked=False)
        self.song_status_lbl.setText(f"「{self._song_keyword}」共找到约 {self._song_total} 首歌曲")
        self._update_song_pagination()

    def _update_song_pagination(self) -> None:
        total_pages = max(1, math.ceil(self._song_total / 30)) if self._song_total > 0 else 0
        self.song_page_lbl.setText(f"第 {self._song_page if total_pages else 0} / {total_pages} 页")
        self.song_prev_btn.setEnabled(self._song_page > 1 and total_pages > 0)
        self.song_next_btn.setEnabled(self._song_page < total_pages)

    # ------------------------------------------------------------------
    # Album Search
    # ------------------------------------------------------------------

    def _search_albums(self, page: int = 1) -> None:
        kw = self.album_search_edit.text().strip()
        if not kw or page < 1:
            return
        self._album_keyword = kw
        self._album_page = page
        self.album_search_btn.setEnabled(False)
        self.album_status_lbl.setText(f"正在搜索专辑「{kw}」...")

        self._run_bg(
            self.api.search_albums,
            kw,
            page,
            20,
            on_result=self._on_albums_searched,
            on_error=lambda e: (self.album_status_lbl.setText(f"搜索失败：{e}"), self._append_log(f"搜索专辑失败: {e}")),
            on_finished=lambda: self.album_search_btn.setEnabled(True),
        )

    def _on_albums_searched(self, payload: object) -> None:
        albums, total = payload  # type: ignore[misc]
        self._albums = list(albums)
        self._album_total = int(total or 0)
        self.album_list.clear()
        for al in self._albums:
            date_str = al.publish_date[:10] if al.publish_date else "未知日期"
            self.album_list.addItem(f"{al.name}\n   {al.artist} · {date_str} · {al.song_count} 首")
        self.album_status_lbl.setText(f"「{self._album_keyword}」共找到约 {self._album_total} 张专辑")
        self._update_album_pagination()
        if self._albums:
            self.album_list.setCurrentRow(0)

    def _update_album_pagination(self) -> None:
        total_pages = max(1, math.ceil(self._album_total / 20)) if self._album_total > 0 else 0
        self.album_page_lbl.setText(f"{self._album_page if total_pages else 0} / {total_pages}")
        self.album_prev_btn.setEnabled(self._album_page > 1 and total_pages > 0)
        self.album_next_btn.setEnabled(self._album_page < total_pages)

    def _on_album_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._albums):
            return
        al = self._albums[row]
        self._current_album = al
        self.album_name_lbl.setText(f"{al.name}（加载中...）")
        self.album_meta_lbl.setText(f"{al.artist} · {al.publish_date}")
        self.dl_whole_album_btn.setEnabled(False)
        self.album_track_panel.set_tracks([])
        self.album_cover_lbl.clear()
        self.album_cover_lbl.setText("💿")

        self._run_bg(
            self.api.get_album_tracks,
            al.album_id,
            al,
            on_result=lambda payload, orig=al: self._on_album_tracks_loaded(orig, payload),
            on_error=lambda e, orig=al: (
                self.album_name_lbl.setText(f"{orig.name}（加载失败）"),
                self._append_log(f"加载专辑 [{orig.name}] 失败: {e}"),
            ),
        )

    def _on_album_tracks_loaded(self, orig: Album, payload: object) -> None:
        if self._current_album is not orig:
            return
        album_obj, tracks = payload  # type: ignore[misc]
        self._current_album = album_obj
        self.album_name_lbl.setText(album_obj.name)
        meta_parts = [p for p in (album_obj.artist, album_obj.publish_date[:10] if album_obj.publish_date else "", album_obj.company, album_obj.language, f"共 {len(tracks)} 首") if p]
        self.album_meta_lbl.setText(" · ".join(meta_parts))
        self.album_track_panel.set_tracks(tracks, default_checked=True)
        self.dl_whole_album_btn.setEnabled(len(tracks) > 0)

        if album_obj.cover_url:
            self._run_bg(
                self.api.download_bytes,
                album_obj.cover_url,
                on_result=lambda raw, cur=album_obj: self._on_album_cover_loaded(cur, raw),
            )

    def _on_album_cover_loaded(self, album_obj: Album, data: object) -> None:
        if self._current_album is not album_obj or not data:
            return
        pix = QPixmap()
        pix.loadFromData(bytes(data))  # type: ignore[arg-type]
        if not pix.isNull():
            self.album_cover_lbl.setPixmap(pix.scaled(72, 72, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))

    def _download_current_album(self) -> None:
        if not self._current_album:
            return
        tracks = list(self.album_track_panel._all_tracks)
        if tracks:
            self._enqueue_album_tracks(tracks)

    def _enqueue_album_tracks(self, tracks: List[Track]) -> None:
        subfolder = ""
        if self.store.config.album_subfolder and self._current_album:
            subfolder = f"{self._current_album.name}-{self._current_album.artist}"
        self._enqueue_tracks(tracks, subfolder=subfolder)

    # ------------------------------------------------------------------
    # Download Queue Integration
    # ------------------------------------------------------------------

    def _enqueue_tracks(self, tracks: List[Track], subfolder: str = "") -> None:
        if not tracks:
            return
        added, skipped_local, skipped_dup = self.downloader.add_tracks(
            tracks,
            quality=self.store.config.quality,
            output_dir=self.store.config.download_dir,
            subfolder_name=subfolder,
        )
        if added > 0 or skipped_local > 0:
            self._switch_page(3)
        elif skipped_dup > 0:
            QMessageBox.information(
                self,
                "已跳过重复歌曲",
                f"所选歌曲均已在下载队列中，共跳过 {skipped_dup} 首重复歌曲。",
            )

    def _on_task_added(self, task: object) -> None:
        t: DownloadTask = task  # type: ignore[assignment]
        row = self.queue_table.rowCount()
        self.queue_table.insertRow(row)
        self._task_rows[t.task_id] = row

        title_it = QTableWidgetItem(t.track.title)
        title_it.setData(Qt.UserRole, t.task_id)
        self.queue_table.setItem(row, 0, title_it)
        self.queue_table.setItem(row, 1, QTableWidgetItem(t.track.artist))

        pbar = QProgressBar()
        pbar.setRange(0, 100)
        pbar.setValue(t.progress)
        self.queue_table.setCellWidget(row, 2, pbar)

        spd_it = QTableWidgetItem("-")
        spd_it.setTextAlignment(Qt.AlignCenter)
        self.queue_table.setItem(row, 3, spd_it)

        st_it = QTableWidgetItem(t.status)
        st_it.setTextAlignment(Qt.AlignCenter)
        self.queue_table.setItem(row, 4, st_it)

        msg_it = QTableWidgetItem(t.message)
        msg_it.setToolTip(t.message)
        self.queue_table.setItem(row, 5, msg_it)

    def _on_task_updated(self, task: object) -> None:
        t: DownloadTask = task  # type: ignore[assignment]
        row = self._task_rows.get(t.task_id)
        if row is None or row >= self.queue_table.rowCount():
            return

        pbar = self.queue_table.cellWidget(row, 2)
        if isinstance(pbar, QProgressBar):
            pbar.setValue(t.progress)

        spd_it = self.queue_table.item(row, 3)
        if spd_it:
            spd_it.setText(_format_speed(t.speed_bps) if t.status == "下载中" else "-")

        st_it = self.queue_table.item(row, 4)
        if st_it:
            st_it.setText(t.status)
            color_map = {
                "已完成": "#059669",
                "已跳过": "#D97706",
                "失败": "#DC2626",
                "已取消": "#9CA3AF",
                "下载中": "#0066FF",
                "写入标签": "#7C3AED",
            }
            st_it.setForeground(QColor(color_map.get(t.status, "#4B5563")))

        msg_it = self.queue_table.item(row, 5)
        if msg_it:
            msg_it.setText(t.message)
            tip = f"{t.message}\n{t.file_path}" if t.file_path else t.message
            msg_it.setToolTip(tip)

    def _on_queue_changed(self) -> None:
        st = self.downloader.stats()
        for k, lbl in self.stat_labels.items():
            lbl.setText(str(st.get(k, 0)))

        busy = st["pending"] + st["active"]
        self.nav_buttons[3].setText(f"下载队列 ({busy})" if busy > 0 else "下载队列")
        self.pause_btn.setText("继续队列" if self.downloader.is_paused else "暂停队列")
        if hasattr(self, "replace_failed_btn"):
            self.replace_failed_btn.setEnabled(st["failed"] > 0 and not self._fav_op_busy)
        if hasattr(self, "unlike_failed_btn"):
            self.unlike_failed_btn.setEnabled(st["failed"] > 0 and not self._fav_op_busy)

    def _toggle_pause(self) -> None:
        if self.downloader.is_paused:
            self.downloader.resume()
        else:
            self.downloader.pause()

    def _rebuild_queue_table(self) -> None:
        self.queue_table.setRowCount(0)
        self._task_rows.clear()
        for t in self.downloader.tasks:
            self._on_task_added(t)
            self._on_task_updated(t)
        self._on_queue_changed()

    def _clear_finished_tasks(self) -> None:
        self.downloader.clear_finished()
        self._rebuild_queue_table()

    def _on_replace_failed_clicked(self) -> None:
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        if self._fav_op_busy:
            return
        fav_pl = self._get_favorite_playlist()
        if fav_pl is None or not fav_pl.listid:
            QMessageBox.warning(self, "未找到「我喜欢」歌单", "未能找到账号的「我喜欢」歌单，请先点击「刷新歌单」。")
            return

        failed_tasks = [t for t in self.downloader.tasks if t.status == "失败"]
        if not failed_tasks:
            return

        failed_by_hash: Dict[str, List[DownloadTask]] = {}
        target_tracks: List[Track] = []
        for task in failed_tasks:
            h = (task.track.hash or "").strip().lower()
            if h:
                failed_by_hash.setdefault(h, []).append(task)
            target_tracks.append(task.track)

        fav_cache_key = fav_pl.global_collection_id or fav_pl.listid
        cached_fav = self._playlist_cache.get(fav_cache_key)
        current_pl = self._current_playlist

        dlg = QualityReplaceDialog(
            api=self.api,
            fav_pl=fav_pl,
            target_tracks=target_tracks,
            cached_fav_tracks=cached_fav,
            log_callback=self._append_log,
            parent=self,
            replace_failed_mode=True,
        )

        def _on_replaced(new_fav_tracks_obj: object) -> None:
            new_fav_tracks: List[Track] = list(new_fav_tracks_obj)  # type: ignore[arg-type]
            self._playlist_cache[fav_cache_key] = new_fav_tracks
            self._update_playlist_item_count(fav_pl, len(new_fav_tracks))
            self._sync_favorite_hearts_from_tracks(new_fav_tracks)
            if current_pl is not None and self._current_playlist is current_pl and self._is_same_playlist(current_pl, fav_pl):
                self._refresh_fav_playlist_view(fav_pl, new_fav_tracks)
            self.pl_hint_lbl.setText(f"已更新「{fav_pl.name}」（共 {len(new_fav_tracks)} 首）")

        def _on_pairs_ready(pairs_obj: object) -> None:
            pairs: List[Tuple[Track, Track]] = list(pairs_obj)  # type: ignore[arg-type]
            if not pairs:
                return
            remove_ids: List[str] = []
            enqueue_by_dir: Dict[str, List[Track]] = {}
            seen_new: set[str] = set()
            default_dir = self.store.config.download_dir
            for old_tr, new_tr in pairs:
                oh = (old_tr.hash or "").strip().lower()
                matched_tasks = failed_by_hash.get(oh, [])
                out_dir = matched_tasks[0].output_dir if matched_tasks else default_dir
                for mt in matched_tasks:
                    remove_ids.append(mt.task_id)
                nh = (new_tr.hash or "").strip().lower()
                if nh and nh not in seen_new:
                    seen_new.add(nh)
                    enqueue_by_dir.setdefault(out_dir, []).append(new_tr)

            removed_cnt = self.downloader.remove_tasks(remove_ids)
            self._rebuild_queue_table()

            added_total = 0
            for out_dir, tracks_batch in enqueue_by_dir.items():
                added, _skipped_local, _skipped_dup = self.downloader.add_tracks(
                    tracks_batch,
                    quality=self.store.config.quality,
                    output_dir=out_dir,
                    subfolder_name="",
                )
                added_total += added
            self._append_log(f"失败歌曲替换队列已更新：移除失败任务 {removed_cnt} 个，新增替换任务 {added_total} 个")

        dlg.replacement_completed.connect(_on_replaced)
        dlg.replaced_pairs_ready.connect(_on_pairs_ready)
        dlg.exec()

    def _on_unlike_failed_clicked(self) -> None:
        if not self.store.config.is_logged_in:
            self._open_qr_login()
            return
        if self._fav_op_busy:
            return
        fav_pl = self._get_favorite_playlist()
        if fav_pl is None or not fav_pl.listid:
            QMessageBox.warning(self, "未找到「我喜欢」歌单", "未能找到账号的「我喜欢」歌单，请先点击「刷新歌单」。")
            return

        failed_tasks = [t for t in self.downloader.tasks if t.status == "失败"]
        if not failed_tasks:
            return
        targets = [t.track for t in failed_tasks]

        reply = QMessageBox.question(
            self,
            "确认取消喜欢失败歌曲",
            f"确定要将当前下载队列中的 {len(failed_tasks)} 首失败歌曲从「{fav_pl.name}」中移除吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._fav_op_busy = True
        self._update_pl_favorite_buttons()
        self.pl_hint_lbl.setText("正在取消喜欢失败歌曲...")

        fav_cache_key = fav_pl.global_collection_id or fav_pl.listid
        cached_fav = self._playlist_cache.get(fav_cache_key)
        current_pl = self._current_playlist

        def _work() -> Dict[str, object]:
            fav_tracks = list(cached_fav) if cached_fav is not None else self.api.get_playlist_tracks(fav_pl)
            fileids, not_in_fav, missing_fid = plan_favorite_remove(targets, fav_tracks)
            if not fileids:
                return {
                    "succeeded": 0,
                    "skipped": not_in_fav,
                    "missing_fileid": missing_fid,
                    "errors": [],
                    "fav_tracks": fav_tracks,
                    "refreshed": False,
                }
            ok_cnt, errs = self.api.remove_tracks_from_playlist(fav_pl.listid, fileids)
            if ok_cnt > 0 and not errs:
                removed_fids = set(fileids)
                refreshed_tracks = [t for t in fav_tracks if t.fileid not in removed_fids]
            elif ok_cnt > 0:
                refreshed_tracks = self.api.get_playlist_tracks(fav_pl, no_cache=True)
            else:
                refreshed_tracks = fav_tracks
            return {
                "succeeded": ok_cnt,
                "skipped": not_in_fav,
                "missing_fileid": missing_fid,
                "errors": errs,
                "fav_tracks": refreshed_tracks,
                "refreshed": ok_cnt > 0,
            }

        def _on_done(res: object) -> None:
            data = res  # type: ignore[assignment]
            ok_cnt = int(data["succeeded"])
            skipped = int(data["skipped"])
            missing_fid = int(data["missing_fileid"])
            errs: List[str] = list(data["errors"])
            new_fav_tracks: List[Track] = list(data["fav_tracks"])
            refreshed = bool(data["refreshed"])

            self._playlist_cache[fav_cache_key] = new_fav_tracks
            if refreshed:
                self._update_playlist_item_count(fav_pl, len(new_fav_tracks))
            self._sync_favorite_hearts_from_tracks(new_fav_tracks)

            is_viewing_fav = (
                current_pl is not None
                and self._current_playlist is current_pl
                and self._is_same_playlist(current_pl, fav_pl)
            )
            if refreshed and is_viewing_fav:
                self._refresh_fav_playlist_view(fav_pl, new_fav_tracks)

            parts = [f"已从「{fav_pl.name}」移除 {ok_cnt} 首失败歌曲"]
            if skipped:
                parts.append(f"不在喜欢中跳过 {skipped} 首")
            if missing_fid:
                parts.append(f"缺少 fileid 无法移除 {missing_fid} 首（请刷新歌单重试）")
            if errs:
                parts.append(f"部分失败：{errs[0]}")
            summary = "，".join(parts)
            self.pl_hint_lbl.setText(summary)
            self._append_log(f"取消喜欢失败歌曲完成：{summary}")
            if errs:
                QMessageBox.warning(self, "取消喜欢失败歌曲部分失败", summary + "\n\n" + "\n".join(errs[:5]))
            elif ok_cnt == 0 and missing_fid > 0:
                QMessageBox.warning(self, "取消喜欢失败歌曲失败", summary)
            else:
                QMessageBox.information(self, "取消喜欢失败歌曲完成", summary)

        def _on_err(err: str) -> None:
            self.pl_hint_lbl.setText(f"取消喜欢失败歌曲出错：{err}")
            self._append_log(f"取消喜欢失败歌曲出错: {err}")
            QMessageBox.warning(self, "取消喜欢失败歌曲失败", str(err))

        def _on_finish() -> None:
            self._fav_op_busy = False
            self._update_pl_favorite_buttons()

        self._run_bg(_work, on_result=_on_done, on_error=_on_err, on_finished=_on_finish)

    def _on_queue_row_double_clicked(self, row: int, _col: int) -> None:
        it = self.queue_table.item(row, 0)
        if not it:
            return
        tid = it.data(Qt.UserRole)
        for t in self.downloader.tasks:
            if t.task_id == tid and t.file_path:
                _open_folder(t.output_dir, select_file=t.file_path)
                break

    def closeEvent(self, event) -> None:
        self.downloader.shutdown()
        super().closeEvent(event)
