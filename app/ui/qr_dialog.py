"""QR code login dialog for KuGou Concept Edition."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from app.api_client import KuGouApiClient
from app.ui.workers import FunctionWorker


class QRLoginDialog(QDialog):
    """Modal dialog displaying a KuGou QR code and polling login status."""

    login_succeeded = Signal(dict)

    def __init__(self, api_client: KuGouApiClient, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.api = api_client
        self.pool = QThreadPool.globalInstance()
        self._qr_key: str = ""
        self._polling_busy = False
        self._closed = False
        self._active_workers = []

        self.setWindowTitle("扫码登录酷狗概念版账号")
        self.setFixedSize(360, 460)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._build_ui()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_status)

        QTimer.singleShot(100, self.refresh_qr)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 22)
        layout.setSpacing(14)

        title = QLabel("使用酷狗概念版 App 扫码登录")
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("font-size: 16px; font-weight: 700; color: #111827;")
        layout.addWidget(title)

        sub = QLabel(f"当前 API：{self.api.base_url}")
        sub.setAlignment(Qt.AlignCenter)
        sub.setObjectName("mutedLabel")
        sub.setWordWrap(True)
        layout.addWidget(sub)

        self.qr_label = QLabel("正在生成二维码...")
        self.qr_label.setAlignment(Qt.AlignCenter)
        self.qr_label.setFixedSize(230, 230)
        self.qr_label.setStyleSheet(
            "background-color: #F8FAFC; border: 1px solid #E5EAF2; border-radius: 12px; color: #6B7280;"
        )
        qr_wrap = QHBoxLayout()
        qr_wrap.addStretch()
        qr_wrap.addWidget(self.qr_label)
        qr_wrap.addStretch()
        layout.addLayout(qr_wrap)

        self.status_label = QLabel("正在连接服务器...")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("font-size: 13px; color: #0066FF; font-weight: 500;")
        layout.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.refresh_btn = QPushButton("刷新二维码")
        self.refresh_btn.clicked.connect(self.refresh_qr)
        self.cancel_btn = QPushButton("关闭")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.refresh_btn)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)

        tip = QLabel("登录成功后凭证将自动持久化保存在系统用户目录")
        tip.setAlignment(Qt.AlignCenter)
        tip.setStyleSheet("font-size: 11px; color: #9CA3AF;")
        layout.addWidget(tip)

    def _track_worker(self, worker: FunctionWorker) -> None:
        self._active_workers.append(worker)
        worker.signals.finished.connect(lambda: self._active_workers.remove(worker) if worker in self._active_workers else None)

    def refresh_qr(self) -> None:
        if self._closed:
            return
        self._poll_timer.stop()
        self._qr_key = ""
        self.refresh_btn.setEnabled(False)
        self.qr_label.clear()
        self.qr_label.setText("正在获取二维码...")
        self.status_label.setStyleSheet("font-size: 13px; color: #4B5563;")
        self.status_label.setText("正在向酷狗服务器请求二维码...")

        def task():
            self.api.ensure_device_registered()
            key = self.api.qr_get_key()
            url, png_bytes = self.api.qr_create(key)
            return key, url, png_bytes

        worker = FunctionWorker(task)
        self._track_worker(worker)
        worker.signals.result.connect(self._on_qr_ready)
        worker.signals.error.connect(self._on_qr_error)
        self.pool.start(worker)

    def _on_qr_ready(self, payload: object) -> None:
        if self._closed:
            return
        key, _url, png_bytes = payload  # type: ignore[misc]
        self._qr_key = key
        pix = QPixmap()
        pix.loadFromData(png_bytes)
        if not pix.isNull():
            scaled = pix.scaled(210, 210, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.qr_label.setPixmap(scaled)
        else:
            self.qr_label.setText("二维码渲染失败")
        self.status_label.setStyleSheet("font-size: 13px; color: #0066FF; font-weight: 500;")
        self.status_label.setText("请打开手机酷狗概念版 App 扫一扫")
        self.refresh_btn.setEnabled(True)
        self._poll_timer.start()

    def _on_qr_error(self, err: str) -> None:
        if self._closed:
            return
        self.qr_label.setText("获取失败")
        self.status_label.setStyleSheet("font-size: 12.5px; color: #DC2626;")
        self.status_label.setText(f"获取二维码失败：{err}")
        self.refresh_btn.setEnabled(True)

    def _poll_status(self) -> None:
        if self._closed or not self._qr_key or self._polling_busy:
            return
        self._polling_busy = True
        key = self._qr_key
        worker = FunctionWorker(self.api.qr_check, key)
        self._track_worker(worker)
        worker.signals.result.connect(self._on_poll_result)
        worker.signals.error.connect(self._on_poll_error)
        worker.signals.finished.connect(self._on_poll_done)
        self.pool.start(worker)

    def _on_poll_done(self) -> None:
        self._polling_busy = False

    def _on_poll_error(self, err: str) -> None:
        if self._closed:
            return
        self.status_label.setStyleSheet("font-size: 12px; color: #D97706;")
        self.status_label.setText(f"轮询异常，稍后自动重试：{err}")

    def _on_poll_result(self, result: object) -> None:
        if self._closed:
            return
        info = result  # type: ignore[assignment]
        st = info.get("status", -1)
        if st == 0:
            self._poll_timer.stop()
            self.status_label.setStyleSheet("font-size: 13px; color: #DC2626; font-weight: 600;")
            self.status_label.setText("二维码已过期，请点击下方刷新二维码")
        elif st == 1:
            self.status_label.setStyleSheet("font-size: 13px; color: #0066FF; font-weight: 500;")
            self.status_label.setText("等待扫码中...")
        elif st == 2:
            nick = info.get("nickname") or ""
            hint = f"（{nick}）" if nick else ""
            self.status_label.setStyleSheet("font-size: 13px; color: #059669; font-weight: 600;")
            self.status_label.setText(f"已扫码{hint}，请在手机上点击确认登录")
        elif st == 4:
            self._poll_timer.stop()
            self.status_label.setStyleSheet("font-size: 13px; color: #059669; font-weight: 700;")
            self.status_label.setText("登录成功！正在保存账户信息...")
            self.login_succeeded.emit(info)
            self.accept()

    def closeEvent(self, event) -> None:
        self._closed = True
        self._poll_timer.stop()
        super().closeEvent(event)

    def reject(self) -> None:
        self._closed = True
        self._poll_timer.stop()
        super().reject()
