"""Settings widget/panel for API URL, download directory, quality, concurrency, and metadata options."""

from __future__ import annotations

import datetime
from typing import Optional

from PySide6.QtCore import QThreadPool, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.api_client import KuGouApiClient
from app.config_store import ConfigStore, get_config_path
from app.models import QUALITY_OPTIONS
from app.ui.workers import FunctionWorker


class SettingsPage(QWidget):
    """Embedded settings page in the main window."""

    settings_saved = Signal()
    logout_requested = Signal()

    def __init__(
        self,
        config_store: ConfigStore,
        api_client: KuGouApiClient,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.store = config_store
        self.api = api_client
        self.pool = QThreadPool.globalInstance()
        self._workers = []
        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(4, 4, 12, 16)
        layout.setSpacing(14)

        title = QLabel("系统设置")
        title.setObjectName("pageTitle")
        layout.addWidget(title)

        # Group 1: API
        api_group = QGroupBox("API 服务配置（酷狗概念版）")
        api_form = QFormLayout(api_group)
        api_form.setContentsMargins(16, 16, 16, 16)
        api_form.setSpacing(10)

        api_row = QHBoxLayout()
        self.api_url_edit = QLineEdit()
        self.api_url_edit.setPlaceholderText("例如：https://kg-api.hohoo.fun")
        self.test_btn = QPushButton("测试连接")
        self.test_btn.clicked.connect(self._test_api)
        api_row.addWidget(self.api_url_edit, 1)
        api_row.addWidget(self.test_btn)
        api_form.addRow("API 地址：", api_row)

        self.api_status_lbl = QLabel("提示：请确保部署的 KuGouMusicApi 环境变量已配置 platform=lite")
        self.api_status_lbl.setObjectName("mutedLabel")
        self.api_status_lbl.setWordWrap(True)
        api_form.addRow("", self.api_status_lbl)

        self.reg_dev_btn = QPushButton("重新注册设备指纹 (dfid)")
        self.reg_dev_btn.clicked.connect(self._reregister_dev)
        dev_row = QHBoxLayout()
        self.dfid_lbl = QLabel("未注册")
        self.dfid_lbl.setObjectName("mutedLabel")
        dev_row.addWidget(self.dfid_lbl, 1)
        dev_row.addWidget(self.reg_dev_btn)
        api_form.addRow("设备标识：", dev_row)

        layout.addWidget(api_group)

        # Group 2: Download
        dl_group = QGroupBox("下载与防风控配置")
        dl_form = QFormLayout(dl_group)
        dl_form.setContentsMargins(16, 16, 16, 16)
        dl_form.setSpacing(10)

        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit()
        browse_btn = QPushButton("浏览...")
        browse_btn.clicked.connect(self._pick_dir)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse_btn)
        dl_form.addRow("下载目录：", dir_row)

        self.quality_combo = QComboBox()
        for key, label in QUALITY_OPTIONS:
            self.quality_combo.addItem(label, key)
        dl_form.addRow("默认音质：", self.quality_combo)

        q_hint = QLabel("说明：若歌曲最高音质低于所选音质，自动按歌曲最高音质下载；否则按所选音质下载。")
        q_hint.setObjectName("mutedLabel")
        q_hint.setWordWrap(True)
        dl_form.addRow("", q_hint)

        self.fallback_chk = QCheckBox("目标音质无法获取时自动降级为更低音质（推荐开启）")
        dl_form.addRow("", self.fallback_chk)

        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 8)
        self.concurrency_spin.setSuffix(" 线程")
        self.concurrency_spin.setToolTip("同时下载的歌曲数量（默认 5）。过高可能触发酷狗风控。")
        dl_form.addRow("下载并发度：", self.concurrency_spin)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(0, 10000)
        self.interval_spin.setSingleStep(100)
        self.interval_spin.setSuffix(" 毫秒")
        self.interval_spin.setToolTip("每次调用听歌接口之间的最小间隔（附加随机抖动），避免触发风控。")
        dl_form.addRow("请求间隔：", self.interval_spin)

        self.retry_spin = QSpinBox()
        self.retry_spin.setRange(0, 10)
        self.retry_spin.setSuffix(" 次")
        self.retry_spin.setToolTip("接口调用或下载失败时的自动重试次数（默认 5），重试间隔与「请求间隔」一致。")
        dl_form.addRow("失败重试次数：", self.retry_spin)

        self.skip_existing_chk = QCheckBox("检测到重复或已存在歌曲时直接跳过（不重复下载）")
        dl_form.addRow("", self.skip_existing_chk)

        self.album_sub_chk = QCheckBox("下载整张专辑时自动创建专辑子文件夹")
        dl_form.addRow("", self.album_sub_chk)

        self.allow_preview_chk = QCheckBox("无完整版权限时允许下载试听片段（默认关闭，避免混入 30/60 秒残缺歌曲）")
        dl_form.addRow("", self.allow_preview_chk)

        layout.addWidget(dl_group)

        # Group 3: Metadata
        meta_group = QGroupBox("音频文件属性与歌词")
        meta_form = QFormLayout(meta_group)
        meta_form.setContentsMargins(16, 16, 16, 16)
        meta_form.setSpacing(10)

        self.embed_cover_chk = QCheckBox("自动内嵌专辑封面图片到音频文件（MP3 / FLAC / M4A / OGG）")
        self.embed_lyrics_chk = QCheckBox("自动内嵌 LRC 歌词到音频文件标签")
        self.save_lrc_chk = QCheckBox("同时在歌曲同目录保存独立的 .lrc 歌词文件")
        meta_form.addRow(self.embed_cover_chk)
        meta_form.addRow(self.embed_lyrics_chk)
        meta_form.addRow(self.save_lrc_chk)

        layout.addWidget(meta_group)

        # Group 4: Data & Actions
        cfg_lbl = QLabel(f"本地配置文件路径：{get_config_path()}")
        cfg_lbl.setObjectName("mutedLabel")
        cfg_lbl.setWordWrap(True)
        layout.addWidget(cfg_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.save_btn = QPushButton("保存设置")
        self.save_btn.setObjectName("primaryBtn")
        self.save_btn.clicked.connect(self.save_to_config)
        self.logout_btn = QPushButton("退出当前账号")
        self.logout_btn.setObjectName("dangerBtn")
        self.logout_btn.clicked.connect(self._on_logout)
        btn_row.addWidget(self.save_btn)
        btn_row.addWidget(self.logout_btn)
        self.save_status_lbl = QLabel("")
        self.save_status_lbl.setStyleSheet("font-size: 12.5px; color: #059669; font-weight: 600;")
        self.save_status_lbl.setVisible(False)
        btn_row.addWidget(self.save_status_lbl)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        layout.addStretch()
        scroll.setWidget(container)
        outer.addWidget(scroll)

    def load_from_config(self) -> None:
        cfg = self.store.config
        self.api_url_edit.setText(cfg.api_base_url)
        self.dir_edit.setText(cfg.download_dir)
        idx = self.quality_combo.findData(cfg.quality)
        if idx >= 0:
            self.quality_combo.setCurrentIndex(idx)
        self.fallback_chk.setChecked(cfg.auto_fallback_quality)
        self.concurrency_spin.setValue(cfg.concurrency)
        self.interval_spin.setValue(cfg.request_interval_ms)
        self.retry_spin.setValue(cfg.max_retries)
        self.skip_existing_chk.setChecked(cfg.skip_existing)
        self.album_sub_chk.setChecked(cfg.album_subfolder)
        self.allow_preview_chk.setChecked(cfg.allow_free_part)
        self.embed_cover_chk.setChecked(cfg.embed_cover)
        self.embed_lyrics_chk.setChecked(cfg.embed_lyrics)
        self.save_lrc_chk.setChecked(cfg.save_lrc_file)
        dfid = cfg.cookies.get("dfid", "")
        if dfid and dfid != "-":
            self.dfid_lbl.setText(f"已注册 ({dfid[:6]}...{dfid[-4:] if len(dfid) > 10 else ''})")
        else:
            self.dfid_lbl.setText("未注册（首次登录或下载时会自动注册）")
        self.logout_btn.setVisible(cfg.is_logged_in)
        self.logout_btn.setEnabled(cfg.is_logged_in)

    def save_to_config(self) -> None:
        url = self.api_url_edit.text().strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "参数无效", "API 地址必须以 http:// 或 https:// 开头。")
            return
        cfg = self.store.config
        cfg.api_base_url = url
        cfg.download_dir = self.dir_edit.text().strip() or cfg.download_dir
        cfg.quality = str(self.quality_combo.currentData() or "flac")
        cfg.auto_fallback_quality = self.fallback_chk.isChecked()
        cfg.concurrency = self.concurrency_spin.value()
        cfg.request_interval_ms = self.interval_spin.value()
        cfg.max_retries = self.retry_spin.value()
        cfg.skip_existing = self.skip_existing_chk.isChecked()
        cfg.album_subfolder = self.album_sub_chk.isChecked()
        cfg.allow_free_part = self.allow_preview_chk.isChecked()
        cfg.embed_cover = self.embed_cover_chk.isChecked()
        cfg.embed_lyrics = self.embed_lyrics_chk.isChecked()
        cfg.save_lrc_file = self.save_lrc_chk.isChecked()
        self.store.save()
        self.settings_saved.emit()
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.save_status_lbl.setText(f"✓ 设置已保存并立即生效（{ts}）")
        self.save_status_lbl.setVisible(True)
        QMessageBox.information(self, "保存成功", "设置已保存并立即生效。")

    def _pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择音乐下载目录", self.dir_edit.text().strip())
        if chosen:
            self.dir_edit.setText(chosen)

    def _test_api(self) -> None:
        url = self.api_url_edit.text().strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "地址无效", "请输入正确的 API 地址（以 http:// 或 https:// 开头）")
            return
        # Temporarily apply URL for test
        self.store.config.api_base_url = url
        self.store.save()
        self.test_btn.setEnabled(False)
        self.api_status_lbl.setStyleSheet("font-size: 12px; color: #0066FF;")
        self.api_status_lbl.setText("正在测试连接...")

        worker = FunctionWorker(self.api.test_connection)
        self._workers.append(worker)
        worker.signals.result.connect(self._on_test_result)
        worker.signals.error.connect(self._on_test_error)
        worker.signals.finished.connect(lambda: (self.test_btn.setEnabled(True), self._workers.remove(worker) if worker in self._workers else None))
        self.pool.start(worker)

    def _on_test_result(self, payload: object) -> None:
        ok, msg = payload  # type: ignore[misc]
        color = "#059669" if ok else "#DC2626"
        prefix = "✓ " if ok else "✗ "
        self.api_status_lbl.setStyleSheet(f"font-size: 12px; color: {color};")
        self.api_status_lbl.setText(prefix + msg)
        self.settings_saved.emit()

    def _on_test_error(self, err: str) -> None:
        self.api_status_lbl.setStyleSheet("font-size: 12px; color: #DC2626;")
        self.api_status_lbl.setText(f"✗ 连接失败：{err}")

    def _reregister_dev(self) -> None:
        self.reg_dev_btn.setEnabled(False)
        self.dfid_lbl.setText("正在重新注册...")
        worker = FunctionWorker(self.api.ensure_device_registered, force=True)
        self._workers.append(worker)
        worker.signals.result.connect(lambda dfid: self.dfid_lbl.setText(f"已注册 ({dfid[:6]}...)" if dfid else "注册未返回有效 dfid"))
        worker.signals.error.connect(lambda e: self.dfid_lbl.setText(f"注册失败：{e}"))
        worker.signals.finished.connect(lambda: (self.reg_dev_btn.setEnabled(True), self._workers.remove(worker) if worker in self._workers else None))
        self.pool.start(worker)

    def _on_logout(self) -> None:
        reply = QMessageBox.question(
            self,
            "确认退出登录",
            "确定要退出当前酷狗账号并清除本地登录凭证吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self.logout_requested.emit()
            self.load_from_config()
