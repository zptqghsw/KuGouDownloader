"""Dialog and core logic for batch upgrading playlist tracks to higher-quality versions."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.api_client import AuthExpiredError, KuGouApiClient
from app.models import Playlist, QUALITY_FALLBACK_ORDER, Track, quality_rank


_SEARCH_MAX_QUALITY_RANK = quality_rank("high")
_PAREN_RE = re.compile(r"\([^()]*\)|（[^（）]*）")


def strip_title_parentheses(title: str) -> str:
    """Remove (...) / （...） remarks from a song title, falling back to original if empty."""
    raw = re.sub(r"\s+", " ", (title or "").replace("\u3000", " ")).strip()
    cleaned = raw
    while True:
        nxt = _PAREN_RE.sub("", cleaned)
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or raw


def normalize_song_title(title: str) -> str:
    """Normalize song title for exact same-name comparison."""
    return re.sub(r"\s+", " ", (title or "").replace("\u3000", " ")).strip().lower()


def find_higher_quality_replacement(
    track: Track,
    candidates: List[Track],
    require_higher: bool = True,
) -> Optional[Track]:
    """Return the first highest-quality same-name alternative track from search results.

    Ignores parenthetical remarks in `track.title` when matching candidate titles.
    When `require_higher` is True, returns None unless a candidate has strictly higher
    quality than `track`. When False (used for replacing failed downloads), returns the
    first highest-quality other version regardless of the failed track's metadata quality.
    """
    target_title = normalize_song_title(strip_title_parentheses(track.title))
    if not target_title:
        return None
    old_hash = (track.hash or "").strip().lower()
    old_rank = quality_rank(track.max_quality)

    best: Optional[Track] = None
    best_rank = old_rank if require_higher else (len(QUALITY_FALLBACK_ORDER) + 1)
    for cand in candidates:
        cand_hash = (cand.hash or "").strip().lower()
        if not cand_hash or cand_hash == old_hash:
            continue
        if normalize_song_title(cand.title) != target_title:
            continue
        cand_rank = quality_rank(cand.max_quality)
        # Strict '<' ensures we keep the FIRST candidate that achieves the highest quality.
        if cand_rank < best_rank:
            best = cand
            best_rank = cand_rank
    return best


@dataclass
class QualityReplaceItem:
    old_track: Track
    new_track: Optional[Track] = None
    status: str = "no_upgrade"  # matched / new_already_liked / old_not_in_fav / already_best / no_upgrade / error
    message: str = ""
    old_in_fav: bool = False
    new_in_fav: bool = False
    checked: bool = False

    @property
    def can_replace(self) -> bool:
        return self.new_track is not None and self.status in ("matched", "new_already_liked")


def classify_replacement(
    old_track: Track,
    new_track: Optional[Track],
    fav_by_hash: Dict[str, List[Track]],
    already_best: bool = False,
    error_msg: str = "",
    fav_name: str = "我喜欢",
    allow_missing_old: bool = False,
) -> QualityReplaceItem:
    """Build a QualityReplaceItem describing whether/how `old_track` can be replaced."""
    old_hash = (old_track.hash or "").strip().lower()
    old_matches = fav_by_hash.get(old_hash, [])
    old_in_fav = any(m.fileid > 0 for m in old_matches)

    if error_msg:
        return QualityReplaceItem(
            old_track=old_track,
            status="error",
            message=f"搜索失败：{error_msg}",
            old_in_fav=old_in_fav,
        )
    if already_best:
        return QualityReplaceItem(
            old_track=old_track,
            status="already_best",
            message=f"已是搜索可获得的最高音质（{old_track.max_quality_badge}）",
            old_in_fav=old_in_fav,
        )
    if new_track is None:
        return QualityReplaceItem(
            old_track=old_track,
            status="no_upgrade",
            message="未找到同名其他版本" if allow_missing_old else "未找到同名更高音质版本",
            old_in_fav=old_in_fav,
        )

    new_hash = (new_track.hash or "").strip().lower()
    new_in_fav = new_hash in fav_by_hash
    if not old_in_fav and not allow_missing_old:
        msg = (
            f"原曲缺少 fileid（请刷新歌单重试）"
            if old_matches
            else f"原曲不在「{fav_name}」中，跳过替换"
        )
        return QualityReplaceItem(
            old_track=old_track,
            new_track=new_track,
            status="old_not_in_fav",
            message=msg,
            old_in_fav=False,
            new_in_fav=new_in_fav,
            checked=False,
        )
    if allow_missing_old:
        if new_in_fav:
            msg = (
                "新版已在喜欢（将下载新版，旧版取消喜欢并移出队列）"
                if old_in_fav
                else "新版已在喜欢（将下载新版，移出旧任务）"
            )
            return QualityReplaceItem(
                old_track=old_track,
                new_track=new_track,
                status="new_already_liked",
                message=msg,
                old_in_fav=old_in_fav,
                new_in_fav=True,
                checked=True,
            )
        msg = (
            "可替换（新版加入喜欢并下载，旧版取消喜欢并移出队列）"
            if old_in_fav
            else "旧版不在喜欢（将添加新版到喜欢并下载，移出旧任务）"
        )
        return QualityReplaceItem(
            old_track=old_track,
            new_track=new_track,
            status="matched",
            message=msg,
            old_in_fav=old_in_fav,
            new_in_fav=False,
            checked=True,
        )
    if new_in_fav:
        return QualityReplaceItem(
            old_track=old_track,
            new_track=new_track,
            status="new_already_liked",
            message="新版本已在喜欢中，将仅移除旧版",
            old_in_fav=True,
            new_in_fav=True,
            checked=True,
        )
    return QualityReplaceItem(
        old_track=old_track,
        new_track=new_track,
        status="matched",
        message="可替换（添加新版 → 移除旧版）",
        old_in_fav=True,
        new_in_fav=False,
        checked=True,
    )


def execute_quality_replacements(
    api: KuGouApiClient,
    fav_pl: Playlist,
    fav_tracks: List[Track],
    items: List[QualityReplaceItem],
    chunk_size: int = 50,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    allow_missing_old: bool = False,
) -> Dict[str, Any]:
    """Execute confirmed quality replacements safely against `fav_pl`.

    For each chunk, new versions are added BEFORE old versions are removed so a
    failed add never causes songs to be dropped from 「我喜欢」.
    """
    fav_by_hash: Dict[str, List[Track]] = {}
    for ft in fav_tracks:
        h = (ft.hash or "").strip().lower()
        if h:
            fav_by_hash.setdefault(h, []).append(ft)
    existing_hashes: set[str] = set(fav_by_hash.keys())

    # Deduplicate by old track hash
    valid_items: List[QualityReplaceItem] = []
    seen_old: set[str] = set()
    skipped_missing_old = 0
    for it in items:
        if not it.new_track:
            continue
        oh = (it.old_track.hash or "").strip().lower()
        if not oh or oh in seen_old:
            continue
        seen_old.add(oh)
        matches = fav_by_hash.get(oh, [])
        if not any(m.fileid > 0 for m in matches) and not allow_missing_old:
            skipped_missing_old += 1
            continue
        valid_items.append(it)

    if not valid_items:
        return {
            "replaced": 0,
            "added": 0,
            "removed": 0,
            "skipped_missing_old": skipped_missing_old,
            "errors": [],
            "fav_tracks": list(fav_tracks),
            "refreshed": False,
            "replaced_pairs": [],
        }

    step = max(1, int(chunk_size))
    total = len(valid_items)
    replaced = 0
    added_total = 0
    removed_total = 0
    errors: List[str] = []
    replaced_pairs: List[Tuple[Track, Track]] = []

    for start in range(0, total, step):
        chunk = valid_items[start : start + step]
        if progress_cb:
            progress_cb(start, total, f"正在替换第 {start + 1}–{start + len(chunk)} / {total} 首...")

        to_add: List[Track] = []
        chunk_new_hashes: List[str] = []
        seen_add: set[str] = set()
        for it in chunk:
            nt = it.new_track
            assert nt is not None
            nh = (nt.hash or "").strip().lower()
            if not nh or nh in existing_hashes or nh in seen_add:
                continue
            seen_add.add(nh)
            to_add.append(nt)
            chunk_new_hashes.append(nh)

        if to_add:
            ok_add, add_errs = api.add_tracks_to_playlist(fav_pl.listid, to_add, chunk_size=len(to_add))
            if add_errs:
                errors.extend(add_errs)
                # Do NOT remove old tracks when adding their replacements failed.
                continue
            added_total += ok_add
            existing_hashes.update(chunk_new_hashes)

        # Record pairs whose new version is now confirmed in favorites.
        for it in chunk:
            if it.new_track is not None:
                replaced_pairs.append((it.old_track, it.new_track))

        # Collect old fileids for this chunk whose replacement is now confirmed in favorites
        old_fileids: List[int] = []
        seen_fids: set[int] = set()
        for it in chunk:
            oh = (it.old_track.hash or "").strip().lower()
            for m in fav_by_hash.get(oh, []):
                if m.fileid > 0 and m.fileid not in seen_fids:
                    seen_fids.add(m.fileid)
                    old_fileids.append(m.fileid)

        if old_fileids:
            ok_rm, rm_errs = api.remove_tracks_from_playlist(fav_pl.listid, old_fileids, chunk_size=len(old_fileids))
            removed_total += ok_rm
            if rm_errs:
                errors.extend(rm_errs)
            else:
                replaced += len(chunk)
        elif allow_missing_old:
            replaced += len(chunk)
        else:
            skipped_missing_old += len(chunk)

    refreshed = added_total > 0 or removed_total > 0
    new_fav_tracks = api.get_playlist_tracks(fav_pl) if refreshed else list(fav_tracks)
    if progress_cb:
        progress_cb(total, total, "替换处理完成")
    return {
        "replaced": replaced,
        "added": added_total,
        "removed": removed_total,
        "skipped_missing_old": skipped_missing_old,
        "errors": errors,
        "fav_tracks": new_fav_tracks,
        "refreshed": refreshed,
        "replaced_pairs": replaced_pairs,
    }


class _SignalBridge(QObject):
    progress = Signal(int, int, str)
    item_ready = Signal(object)
    scan_done = Signal(object, bool)  # (fav_tracks, cancelled)
    exec_done = Signal(object)
    failed = Signal(str)


class _RunnableTask(QRunnable):
    def __init__(self, fn: Callable[[], None]) -> None:
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        self._fn()


def _safe_emit(sig: Any, *args: Any) -> None:
    try:
        sig.emit(*args)
    except RuntimeError:
        pass


class QualityReplaceDialog(QDialog):
    """Scan selected/visible playlist tracks for higher-quality same-name versions and replace them."""

    replacement_completed = Signal(object)  # List[Track] refreshed fav_tracks
    replaced_pairs_ready = Signal(object)  # List[Tuple[Track, Track]] succeeded (old, new) pairs

    def __init__(
        self,
        api: KuGouApiClient,
        fav_pl: Playlist,
        target_tracks: List[Track],
        cached_fav_tracks: Optional[List[Track]] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        parent: Optional[QWidget] = None,
        replace_failed_mode: bool = False,
    ) -> None:
        super().__init__(parent)
        self.api = api
        self.fav_pl = fav_pl
        self._replace_failed_mode = replace_failed_mode
        # Deduplicate target tracks by lowercase hash preserving order
        seen: set[str] = set()
        deduped: List[Track] = []
        for tr in target_tracks:
            h = (tr.hash or "").strip().lower()
            if h and h not in seen:
                seen.add(h)
                deduped.append(tr)
        self._targets = deduped
        self._fav_tracks: Optional[List[Track]] = list(cached_fav_tracks) if cached_fav_tracks is not None else None
        self._log_cb = log_callback

        self._items: List[QualityReplaceItem] = []
        self._visible_items: List[QualityReplaceItem] = []
        self._updating_table = False
        self._scanning = False
        self._executing = False
        self._cancel_event = threading.Event()
        self._pool = QThreadPool.globalInstance()
        self._bridge = _SignalBridge(self)
        self._bridge.progress.connect(self._on_progress)
        self._bridge.item_ready.connect(self._on_item_ready)
        self._bridge.scan_done.connect(self._on_scan_done)
        self._bridge.exec_done.connect(self._on_exec_done)
        self._bridge.failed.connect(self._on_worker_failed)

        self.setWindowTitle("批量替换下载失败歌曲" if self._replace_failed_mode else "批量替换为高音质版本")
        self.resize(920, 580)
        self.setMinimumSize(760, 460)

        self._build_ui()
        self._start_scan()

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        if self._replace_failed_mode:
            desc_text = (
                f"将对 {len(self._targets)} 首下载失败的歌曲按歌名（忽略括号内容）搜索其他版本，"
                f"取列表中第一个音质最高的其他版本；确认后将新版本加入「{self.fav_pl.name}」（listid: {self.fav_pl.listid}）"
                f"并加入下载队列，同时将失败旧版本取消喜欢并从下载队列移除。"
            )
        else:
            desc_text = (
                f"将对 {len(self._targets)} 首歌曲按歌名搜索同名版本，取列表中第一个音质最高的版本；"
                f"确认后将新版本添加到「{self.fav_pl.name}」（listid: {self.fav_pl.listid}）并移除原低音质版本。"
            )
        desc = QLabel(desc_text)
        desc.setWordWrap(True)
        desc.setObjectName("mutedLabel")
        layout.addWidget(desc)

        # Progress row
        prog_row = QHBoxLayout()
        prog_row.setSpacing(10)
        self.status_lbl = QLabel("准备开始扫描...")
        self.status_lbl.setStyleSheet("color: #374151; font-weight: 500;")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, max(1, len(self._targets)))
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(220)
        prog_row.addWidget(self.status_lbl, 1)
        prog_row.addWidget(self.progress_bar)
        layout.addLayout(prog_row)

        # Toolbar row
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.clicked.connect(lambda: self._set_all_checks(True))
        self.invert_btn = QPushButton("反选")
        self.invert_btn.clicked.connect(self._invert_checks)
        self.clear_btn = QPushButton("清空")
        self.clear_btn.clicked.connect(lambda: self._set_all_checks(False))
        self.only_replaceable_chk = QCheckBox("仅显示可替换")
        self.only_replaceable_chk.setChecked(True)
        self.only_replaceable_chk.toggled.connect(self._render_table)
        self.summary_lbl = QLabel("")
        self.summary_lbl.setObjectName("mutedLabel")

        bar.addWidget(self.select_all_btn)
        bar.addWidget(self.invert_btn)
        bar.addWidget(self.clear_btn)
        bar.addSpacing(10)
        bar.addWidget(self.only_replaceable_chk)
        bar.addStretch()
        bar.addWidget(self.summary_lbl)
        layout.addLayout(bar)

        # Preview table
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["选择", "歌名", "原版本（歌手 · 音质）", "新版本（歌手 · 专辑 · 音质）", "说明"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setShowGrid(False)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.Interactive)
        self.table.setColumnWidth(0, 46)
        self.table.setColumnWidth(1, 180)
        self.table.setColumnWidth(2, 185)
        self.table.setColumnWidth(4, 185)

        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        layout.addWidget(self.table, 1)

        # Footer buttons
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.stop_btn = QPushButton("停止扫描")
        self.stop_btn.clicked.connect(self._cancel_scan)
        self.rescan_btn = QPushButton("重新扫描")
        self.rescan_btn.clicked.connect(self._start_scan)
        self.rescan_btn.setVisible(False)

        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.reject)
        self.execute_btn = QPushButton("执行替换 (0)")
        self.execute_btn.setObjectName("primaryBtn")
        self.execute_btn.setEnabled(False)
        self.execute_btn.clicked.connect(self._on_execute_clicked)

        footer.addWidget(self.stop_btn)
        footer.addWidget(self.rescan_btn)
        footer.addStretch()
        footer.addWidget(self.close_btn)
        footer.addWidget(self.execute_btn)
        layout.addLayout(footer)

    # ------------------------------------------------------------------
    # Scan logic
    # ------------------------------------------------------------------

    def _start_scan(self) -> None:
        if self._scanning or self._executing:
            return
        self._cancel_event.clear()
        self._items.clear()
        self._visible_items.clear()
        self.table.setRowCount(0)
        self._scanning = True
        self.stop_btn.setVisible(True)
        self.stop_btn.setEnabled(True)
        self.rescan_btn.setVisible(False)
        self.execute_btn.setEnabled(False)
        self.progress_bar.setRange(0, max(1, len(self._targets)))
        self.progress_bar.setValue(0)
        self.status_lbl.setText("正在读取「我喜欢」歌单索引...")
        self._update_controls()

        targets = list(self._targets)
        cached_fav = list(self._fav_tracks) if self._fav_tracks is not None else None
        interval_sec = max(0, int(self.api.store.config.request_interval_ms)) / 1000.0

        def _work() -> None:
            try:
                fav_tracks = cached_fav if cached_fav is not None else self.api.get_playlist_tracks(self.fav_pl)
                fav_by_hash: Dict[str, List[Track]] = {}
                for ft in fav_tracks:
                    h = (ft.hash or "").strip().lower()
                    if h:
                        fav_by_hash.setdefault(h, []).append(ft)

                total = len(targets)
                cancelled = False
                for idx, tr in enumerate(targets, start=1):
                    if self._cancel_event.is_set():
                        cancelled = True
                        break
                    search_keyword = strip_title_parentheses(tr.title)
                    prog_name = tr.title if search_keyword == tr.title else f"{tr.title}（搜索：{search_keyword}）"
                    _safe_emit(self._bridge.progress, idx - 1, total, f"正在搜索 {idx}/{total}：{prog_name}")

                    # /search only returns quality hashes up to Hi-Res ("high").
                    # In failed-replacement mode, never skip high-quality failed tracks because we want another hash/version.
                    if not self._replace_failed_mode and quality_rank(tr.max_quality) <= _SEARCH_MAX_QUALITY_RANK:
                        item = classify_replacement(
                            tr, None, fav_by_hash, already_best=True, fav_name=self.fav_pl.name
                        )
                        _safe_emit(self._bridge.item_ready, item)
                        continue

                    try:
                        candidates, _total = self.api.search_songs(search_keyword, page=1, pagesize=30)
                        best = find_higher_quality_replacement(
                            tr, candidates, require_higher=not self._replace_failed_mode
                        )
                        item = classify_replacement(
                            tr,
                            best,
                            fav_by_hash,
                            fav_name=self.fav_pl.name,
                            allow_missing_old=self._replace_failed_mode,
                        )
                    except AuthExpiredError:
                        raise
                    except Exception as exc:
                        item = classify_replacement(
                            tr,
                            None,
                            fav_by_hash,
                            error_msg=str(exc),
                            fav_name=self.fav_pl.name,
                            allow_missing_old=self._replace_failed_mode,
                        )

                    _safe_emit(self._bridge.item_ready, item)

                    if idx < total and interval_sec > 0:
                        if self._cancel_event.wait(interval_sec):
                            cancelled = True
                            break

                _safe_emit(self._bridge.scan_done, fav_tracks, cancelled)
            except Exception as exc:
                _safe_emit(self._bridge.failed, str(exc) or exc.__class__.__name__)

        self._pool.start(_RunnableTask(_work))

    def _cancel_scan(self) -> None:
        self._cancel_event.set()
        self.stop_btn.setEnabled(False)
        self.status_lbl.setText("正在停止扫描...")

    def _on_progress(self, current: int, total: int, text: str) -> None:
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(min(current, total))
        self.status_lbl.setText(text)

    def _on_item_ready(self, obj: object) -> None:
        item: QualityReplaceItem = obj  # type: ignore[assignment]
        self._items.append(item)
        if not self.only_replaceable_chk.isChecked() or item.can_replace:
            self._visible_items.append(item)
            self._append_row(len(self._visible_items) - 1, item)
        self._update_controls()

    def _on_scan_done(self, fav_tracks_obj: object, cancelled: bool) -> None:
        self._scanning = False
        self._fav_tracks = list(fav_tracks_obj)  # type: ignore[arg-type]
        self.stop_btn.setVisible(False)
        self.rescan_btn.setVisible(True)
        self.progress_bar.setValue(len(self._items))
        self.progress_bar.setRange(0, max(1, len(self._targets)))

        replaceable = sum(1 for it in self._items if it.can_replace)
        already_best = sum(1 for it in self._items if it.status == "already_best")
        no_upgrade = sum(1 for it in self._items if it.status == "no_upgrade")
        not_in_fav = sum(1 for it in self._items if it.status == "old_not_in_fav")
        errs = sum(1 for it in self._items if it.status == "error")

        prefix = "扫描已停止" if cancelled else "扫描完成"
        parts = [f"可替换 {replaceable} 首"]
        if already_best:
            parts.append(f"已最高音质 {already_best} 首")
        if no_upgrade:
            parts.append(f"无更高版本 {no_upgrade} 首")
        if not_in_fav:
            parts.append(f"不在喜欢中 {not_in_fav} 首")
        if errs:
            parts.append(f"失败 {errs} 首")
        self.status_lbl.setText(f"{prefix}：" + "，".join(parts))
        self._update_controls()

    def _on_worker_failed(self, err: str) -> None:
        self._scanning = False
        self._executing = False
        self.stop_btn.setVisible(False)
        self.rescan_btn.setVisible(True)
        self.close_btn.setEnabled(True)
        self.status_lbl.setText(f"操作失败：{err}")
        self._update_controls()
        QMessageBox.warning(self, "操作失败", err)

    # ------------------------------------------------------------------
    # Table rendering & selection
    # ------------------------------------------------------------------

    def _render_table(self) -> None:
        only_rep = self.only_replaceable_chk.isChecked()
        self._visible_items = [it for it in self._items if (not only_rep or it.can_replace)]
        self._updating_table = True
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            for idx, it in enumerate(self._visible_items):
                self._append_row(idx, it)
        finally:
            self.table.setUpdatesEnabled(True)
            self._updating_table = False
        self._update_controls()

    def _append_row(self, row: int, it: QualityReplaceItem) -> None:
        prev_updating = self._updating_table
        self._updating_table = True
        try:
            if row >= self.table.rowCount():
                self.table.insertRow(row)

            chk = QTableWidgetItem("")
            flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
            if it.can_replace:
                flags |= Qt.ItemIsUserCheckable
                chk.setCheckState(Qt.Checked if it.checked else Qt.Unchecked)
            chk.setFlags(flags)
            chk.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, 0, chk)

            title_item = QTableWidgetItem(it.old_track.title)
            title_item.setToolTip(f"{it.old_track.title} (hash: {it.old_track.hash})")
            self.table.setItem(row, 1, title_item)

            old_text = f"{it.old_track.artist} · {it.old_track.max_quality_badge}"
            old_item = QTableWidgetItem(old_text)
            old_item.setToolTip(f"{it.old_track.artist} | 专辑：{it.old_track.album or '-'} | 音质：{it.old_track.max_quality_badge}")
            old_item.setForeground(QColor("#6B7280"))
            self.table.setItem(row, 2, old_item)

            if it.new_track is not None:
                album_part = f" · {it.new_track.album}" if it.new_track.album else ""
                new_text = f"{it.new_track.artist}{album_part} · {it.new_track.max_quality_badge}"
                new_item = QTableWidgetItem(new_text)
                new_item.setToolTip(
                    f"{it.new_track.title} - {it.new_track.artist}\n"
                    f"专辑：{it.new_track.album or '-'}\n"
                    f"音质：{it.new_track.max_quality_badge} | 时长：{it.new_track.duration_text}"
                )
                badge = it.new_track.max_quality_badge
                if badge == "Hi-Res":
                    new_item.setForeground(QColor("#B45309"))
                elif badge == "SQ":
                    new_item.setForeground(QColor("#0066FF"))
                elif badge == "HQ":
                    new_item.setForeground(QColor("#059669"))
            else:
                new_item = QTableWidgetItem("-")
                new_item.setForeground(QColor("#9CA3AF"))
            self.table.setItem(row, 3, new_item)

            msg_item = QTableWidgetItem(it.message)
            msg_item.setToolTip(it.message)
            if it.status == "matched":
                msg_item.setForeground(QColor("#059669"))
            elif it.status == "new_already_liked":
                msg_item.setForeground(QColor("#0066FF"))
            elif it.status == "error":
                msg_item.setForeground(QColor("#DC2626"))
            else:
                msg_item.setForeground(QColor("#6B7280"))
            self.table.setItem(row, 4, msg_item)

            self._apply_row_style(row, it.can_replace and it.checked)
        finally:
            self._updating_table = prev_updating

    def _apply_row_style(self, row: int, checked: bool) -> None:
        brush = QBrush(QColor("#E8F1FF")) if checked else QBrush()
        for col in range(self.table.columnCount()):
            cell = self.table.item(row, col)
            if cell is not None:
                cell.setBackground(brush)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self._visible_items):
            target = self._visible_items[row]
            if not target.can_replace:
                return
            target.checked = item.checkState() == Qt.Checked
            self._updating_table = True
            self._apply_row_style(row, target.checked)
            self._updating_table = False
            self._update_controls()

    def _on_row_double_clicked(self, row: int, col: int) -> None:
        if col == 0 or self._scanning or self._executing:
            return
        if 0 <= row < len(self._visible_items) and self._visible_items[row].can_replace:
            chk = self.table.item(row, 0)
            if chk is not None:
                chk.setCheckState(Qt.Unchecked if chk.checkState() == Qt.Checked else Qt.Checked)

    def _set_all_checks(self, checked: bool) -> None:
        self._updating_table = True
        for row, it in enumerate(self._visible_items):
            if it.can_replace:
                it.checked = checked
                chk = self.table.item(row, 0)
                if chk is not None:
                    chk.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                self._apply_row_style(row, checked)
        self._updating_table = False
        self._update_controls()

    def _invert_checks(self) -> None:
        self._updating_table = True
        for row, it in enumerate(self._visible_items):
            if it.can_replace:
                it.checked = not it.checked
                chk = self.table.item(row, 0)
                if chk is not None:
                    chk.setCheckState(Qt.Checked if it.checked else Qt.Unchecked)
                self._apply_row_style(row, it.checked)
        self._updating_table = False
        self._update_controls()

    def _selected_replaceable_items(self) -> List[QualityReplaceItem]:
        return [it for it in self._items if it.can_replace and it.checked]

    def _update_controls(self) -> None:
        replaceable_total = sum(1 for it in self._items if it.can_replace)
        selected_cnt = len(self._selected_replaceable_items())
        self.summary_lbl.setText(f"已选 {selected_cnt} / 可替换 {replaceable_total} 首（共扫描 {len(self._items)} 首）")
        busy = self._scanning or self._executing
        self.execute_btn.setText(f"执行替换 ({selected_cnt})")
        self.execute_btn.setEnabled(selected_cnt > 0 and not busy)
        self.select_all_btn.setEnabled(replaceable_total > 0 and not busy)
        self.invert_btn.setEnabled(replaceable_total > 0 and not busy)
        self.clear_btn.setEnabled(replaceable_total > 0 and not busy)
        self.rescan_btn.setEnabled(not busy)
        self.only_replaceable_chk.setEnabled(not self._executing)

    # ------------------------------------------------------------------
    # Execution logic
    # ------------------------------------------------------------------

    def _on_execute_clicked(self) -> None:
        chosen = self._selected_replaceable_items()
        if not chosen or self._executing or self._scanning:
            return
        confirm_msg = (
            f"确定要替换所选的 {len(chosen)} 首下载失败歌曲吗？\n\n"
            f"操作顺序：先将新版本加入「{self.fav_pl.name}」，确认成功后再将旧版本取消喜欢、"
            f"移除对应失败任务，并将新版本加入下载队列。"
            if self._replace_failed_mode
            else f"确定要替换所选的 {len(chosen)} 首歌曲吗？\n\n"
            f"操作顺序：先将高音质新版本添加到「{self.fav_pl.name}」，确认成功后再移除原低音质版本"
            f"（新版本若已在喜欢中则直接移除旧版）。"
        )
        reply = QMessageBox.question(
            self,
            "确认批量替换",
            confirm_msg,
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._executing = True
        self.close_btn.setEnabled(False)
        self.rescan_btn.setEnabled(False)
        self._update_controls()
        self.progress_bar.setRange(0, max(1, len(chosen)))
        self.progress_bar.setValue(0)
        self.status_lbl.setText(f"正在替换 0/{len(chosen)}...")

        fav_tracks = list(self._fav_tracks) if self._fav_tracks is not None else []
        allow_missing_old = self._replace_failed_mode

        def _work() -> None:
            try:
                cur_fav = fav_tracks if fav_tracks else self.api.get_playlist_tracks(self.fav_pl)
                res = execute_quality_replacements(
                    self.api,
                    self.fav_pl,
                    cur_fav,
                    chosen,
                    progress_cb=lambda c, t, m: _safe_emit(self._bridge.progress, c, t, m),
                    allow_missing_old=allow_missing_old,
                )
                _safe_emit(self._bridge.exec_done, res)
            except Exception as exc:
                _safe_emit(self._bridge.failed, str(exc) or exc.__class__.__name__)

        self._pool.start(_RunnableTask(_work))

    def _on_exec_done(self, obj: object) -> None:
        data: Dict[str, Any] = obj  # type: ignore[assignment]
        self._executing = False
        self.close_btn.setEnabled(True)
        self.rescan_btn.setVisible(True)
        self.rescan_btn.setEnabled(True)

        replaced = int(data["replaced"])
        added = int(data["added"])
        removed = int(data["removed"])
        skipped_missing = int(data["skipped_missing_old"])
        errs: List[str] = list(data["errors"])
        refreshed = bool(data["refreshed"])
        new_fav_tracks: List[Track] = list(data["fav_tracks"])
        replaced_pairs: List[Tuple[Track, Track]] = list(data.get("replaced_pairs") or [])
        self._fav_tracks = new_fav_tracks

        if refreshed:
            self.replacement_completed.emit(new_fav_tracks)
        if replaced_pairs:
            self.replaced_pairs_ready.emit(replaced_pairs)

        parts = [f"成功替换 {replaced} 首（新增 {added} 首，移除旧版 {removed} 首）"]
        if skipped_missing:
            parts.append(f"原曲不在喜欢中/缺少 fileid 跳过 {skipped_missing} 首")
        if errs:
            parts.append(f"失败：{errs[0]}")
        summary = "，".join(parts)
        self.status_lbl.setText(summary)
        self._log(f"批量替换高音质完成：{summary}")

        self._update_controls()
        if errs:
            QMessageBox.warning(self, "批量替换部分失败", summary + "\n\n" + "\n".join(errs[:5]))
            self.accept()
        else:
            QMessageBox.information(self, "批量替换完成", summary)
            self.accept()

    def reject(self) -> None:
        if self._executing:
            QMessageBox.information(self, "正在替换", "正在执行替换操作，请等待完成后再关闭。")
            return
        self._cancel_event.set()
        super().reject()

    def closeEvent(self, event) -> None:
        if self._executing:
            QMessageBox.information(self, "正在替换", "正在执行替换操作，请等待完成后再关闭。")
            event.ignore()
            return
        self._cancel_event.set()
        super().closeEvent(event)
