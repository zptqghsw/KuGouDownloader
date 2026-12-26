"""Local persistent storage for app settings and KuGou auth credentials."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import List, Optional

from app.models import AppConfig


APP_DATA_FOLDER_NAME = "KuGouDownloader"


def _legacy_config_candidates() -> List[Path]:
    """Check old project/exe-adjacent config locations for one-time migration."""
    candidates: List[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "data" / "config.json")
    candidates.append(Path(__file__).resolve().parent.parent / "data" / "config.json")
    return candidates


def get_data_dir() -> Path:
    """Return persistent per-user configuration directory in the OS user profile."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else (Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        root = Path(xdg) if xdg else (Path.home() / ".config")
    data_dir = root / APP_DATA_FOLDER_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_config_path() -> Path:
    cfg_path = get_data_dir() / "config.json"
    if not cfg_path.exists():
        # One-time migration from legacy data/config.json so user doesn't lose login
        for legacy in _legacy_config_candidates():
            try:
                if legacy.exists() and legacy.resolve() != cfg_path.resolve() and legacy.stat().st_size > 2:
                    shutil.copy2(legacy, cfg_path)
                    break
            except OSError:
                continue
    return cfg_path


class ConfigStore:
    """Thread-safe JSON config persistence."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or get_config_path()
        self._lock = threading.Lock()
        self.config: AppConfig = self.load()

    def load(self) -> AppConfig:
        with self._lock:
            if not self.path.exists():
                return AppConfig()
            try:
                raw = self.path.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict):
                    return AppConfig.from_dict(data)
            except Exception:
                # Preserve corrupted file for recovery instead of silently overwriting blindly
                backup = self.path.with_suffix(".bak")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
            return AppConfig()

    def save(self, config: Optional[AppConfig] = None) -> None:
        with self._lock:
            if config is not None:
                self.config = config
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            payload = json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
