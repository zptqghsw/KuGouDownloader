"""Build KuGou Concept Batch Music Downloader into a single-file Windows EXE.

Usage:
    python build_exe.py
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import List


ROOT_DIR = Path(__file__).resolve().parent
ASSETS_DIR = ROOT_DIR / "app" / "ui" / "assets"
DIST_DIR = ROOT_DIR / "dist"
BUILD_DIR = ROOT_DIR / "build"
APP_EXE_NAME = "酷狗概念版批量下载器"
ICON_PATH = ASSETS_DIR / "app.ico"

# Unused heavy modules excluded to keep the single-file EXE lean and fast to start.
EXCLUDED_MODULES: List[str] = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuick3D",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DExtras",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtWebChannel",
    "PySide6.QtWebSockets",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtSpatialAudio",
    "PySide6.QtTextToSpeech",
    "PySide6.QtScxml",
    "PySide6.QtStateMachine",
    "PySide6.QtRemoteObjects",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtPrintSupport",
    "tkinter",
    "unittest",
    "pytest",
    "pydoc",
]

HIDDEN_IMPORTS: List[str] = [
    "PySide6.QtSvg",
    "mutagen",
    "mutagen.id3",
    "mutagen.mp3",
    "mutagen.flac",
    "mutagen.mp4",
    "mutagen.oggvorbis",
    "certifi",
]


def ensure_pyinstaller() -> None:
    try:
        import PyInstaller  # noqa: F401
        return
    except ImportError:
        pass
    print("[1/4] 未检测到 PyInstaller，正在安装...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])


def generate_app_icon(ico_path: Path) -> None:
    """Generate a multi-size Windows .ico (PNG-encoded frames) matching the blue app logo."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath

    app = QGuiApplication.instance() or QGuiApplication([])
    sizes = [16, 32, 48, 64, 128, 256]
    png_frames: List[bytes] = []

    for sz in sizes:
        img = QImage(sz, sz, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)

        rect = QRectF(0, 0, sz, sz)
        radius = sz * 0.22
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        grad = QLinearGradient(0, 0, sz, sz)
        grad.setColorAt(0.0, QColor("#1A84FF"))
        grad.setColorAt(1.0, QColor("#0056E0"))
        p.fillPath(path, grad)

        # Draw crisp white eighth-note glyph using vector paths (font-independent)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        s = sz / 64.0
        # Two note heads + stems + connecting beam
        p.drawEllipse(QRectF(14 * s, 39 * s, 13 * s, 10 * s))
        p.drawEllipse(QRectF(36 * s, 35 * s, 13 * s, 10 * s))
        p.drawRoundedRect(QRectF(23.5 * s, 18 * s, 3.8 * s, 25 * s), 1.5 * s, 1.5 * s)
        p.drawRoundedRect(QRectF(45.5 * s, 14 * s, 3.8 * s, 25 * s), 1.5 * s, 1.5 * s)
        beam = QPainterPath()
        beam.moveTo(23.5 * s, 18 * s)
        beam.lineTo(49.3 * s, 13 * s)
        beam.lineTo(49.3 * s, 20.5 * s)
        beam.lineTo(23.5 * s, 25.5 * s)
        beam.closeSubpath()
        p.fillPath(beam, QColor("#FFFFFF"))
        p.end()

        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG")
        buf.close()
        png_frames.append(bytes(ba))

    # Pack PNG images into standard ICO container
    header = struct.pack("<HHH", 0, 1, len(png_frames))
    offset = 6 + 16 * len(png_frames)
    entries = []
    for sz, data in zip(sizes, png_frames):
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        entries.append(struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(data), offset))
        offset += len(data)

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    ico_path.write_bytes(header + b"".join(entries) + b"".join(png_frames))
    _ = app  # keep reference


def find_qt_svg_binaries() -> List[str]:
    """Ensure Qt SVG imageformat plugin & iconengine are bundled for QSS url(*.svg)."""
    extra_bins: List[str] = []
    try:
        import PySide6

        qt_plugins = Path(PySide6.__file__).resolve().parent / "plugins"
        for sub, fname in (
            ("imageformats", "qsvg.dll"),
            ("iconengines", "qsvgicon.dll"),
        ):
            dll = qt_plugins / sub / fname
            if dll.exists():
                extra_bins.append(f"{dll};PySide6/plugins/{sub}")
    except Exception:
        pass
    return extra_bins


def build() -> int:
    ensure_pyinstaller()

    print("[1/4] 正在生成应用图标 app.ico ...")
    generate_app_icon(ICON_PATH)

    print("[2/4] 正在清理旧的构建缓存 ...")
    for d in (BUILD_DIR, DIST_DIR):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    spec_file = ROOT_DIR / f"{APP_EXE_NAME}.spec"
    if spec_file.exists():
        spec_file.unlink()

    cmd: List[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        f"--name={APP_EXE_NAME}",
        f"--icon={ICON_PATH}",
        f"--add-data={ASSETS_DIR};app/ui/assets",
        "--collect-data=certifi",
        "--collect-submodules=mutagen",
    ]
    for b in find_qt_svg_binaries():
        cmd.append(f"--add-binary={b}")
    for hi in HIDDEN_IMPORTS:
        cmd.append(f"--hidden-import={hi}")
    for ex in EXCLUDED_MODULES:
        cmd.append(f"--exclude-module={ex}")
    cmd.append(str(ROOT_DIR / "run.py"))

    print("[3/4] 正在使用 PyInstaller 打包单文件 EXE（首次约需 1~2 分钟）...")
    res = subprocess.run(cmd, cwd=str(ROOT_DIR))
    if res.returncode != 0:
        print(f"[ERROR] 打包失败，退出码: {res.returncode}")
        return res.returncode

    exe_path = DIST_DIR / f"{APP_EXE_NAME}.exe"
    if not exe_path.exists():
        print(f"[ERROR] 未找到输出文件: {exe_path}")
        return 1

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"[4/4] 打包完成！")
    print(f"      输出文件: {exe_path}")
    print(f"      文件大小: {size_mb:.2f} MB")
    print("      说明: 可直接将该单文件 .exe 复制到任意 Windows 电脑双击运行；")
    print("            配置与登录信息会自动保存在系统用户目录 %APPDATA%\\KuGouDownloader\\config.json 中。")
    return 0


if __name__ == "__main__":
    raise SystemExit(build())
