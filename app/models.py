"""Core data models for KuGou Concept Batch Music Downloader."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


QUALITY_OPTIONS: List[tuple[str, str]] = [
    ("viper_tape", "臻品母带 (超级VIP)"),
    ("viper_atmos", "臻品全景声 (超级VIP)"),
    ("viper_clear", "臻品音质 (超级VIP)"),
    ("high", "Hi-Res 高解析无损"),
    ("flac", "SQ 无损 FLAC"),
    ("320", "HQ 高品质 320k MP3"),
    ("128", "标准音质 128k"),
]

QUALITY_FALLBACK_ORDER: List[str] = [
    "viper_tape",
    "viper_atmos",
    "viper_clear",
    "high",
    "flac",
    "320",
    "128",
]

QUALITY_LABELS: Dict[str, str] = {k: v for k, v in QUALITY_OPTIONS}
QUALITY_LABELS["super"] = "DSD 超高无损"


def default_download_dir() -> str:
    music_dir = Path.home() / "Music" / "KuGouDownloads"
    return str(music_dir)


@dataclass
class AppConfig:
    api_base_url: str = "https://kg-api.hohoo.fun"
    download_dir: str = field(default_factory=default_download_dir)
    quality: str = "flac"
    auto_fallback_quality: bool = True
    concurrency: int = 5
    request_interval_ms: int = 500
    max_retries: int = 5
    skip_existing: bool = True
    album_subfolder: bool = True
    embed_cover: bool = True
    embed_lyrics: bool = True
    save_lrc_file: bool = False
    allow_free_part: bool = False
    cookies: Dict[str, str] = field(default_factory=dict)
    user_info: Dict[str, Any] = field(default_factory=dict)
    vip_info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        valid_fields = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        cfg = cls(**filtered)
        cfg.api_base_url = (cfg.api_base_url or "https://kg-api.hohoo.fun").strip().rstrip("/")
        cfg.concurrency = max(1, min(8, int(cfg.concurrency or 5)))
        cfg.request_interval_ms = max(0, min(10000, int(cfg.request_interval_ms or 0)))
        cfg.max_retries = max(0, min(10, int(5 if cfg.max_retries is None else cfg.max_retries)))
        if cfg.quality not in QUALITY_FALLBACK_ORDER:
            cfg.quality = "flac"
        if not cfg.download_dir:
            cfg.download_dir = default_download_dir()
        if not isinstance(cfg.cookies, dict):
            cfg.cookies = {}
        if not isinstance(cfg.user_info, dict):
            cfg.user_info = {}
        if not isinstance(cfg.vip_info, dict):
            cfg.vip_info = {}
        return cfg

    @property
    def is_logged_in(self) -> bool:
        return bool(self.cookies.get("token") and self.cookies.get("userid") and str(self.cookies.get("userid")) != "0")


@dataclass
class Track:
    hash: str
    title: str
    artist: str
    album: str = ""
    album_id: int = 0
    album_audio_id: int = 0
    duration_sec: int = 0
    cover_url: str = ""
    track_number: int = 0
    disc_number: int = 0
    publish_date: str = ""
    language: str = ""
    quality_hashes: Dict[str, str] = field(default_factory=dict)
    quality_sizes: Dict[str, int] = field(default_factory=dict)
    quality_flags: set[str] = field(default_factory=set)
    privilege: int = 0
    collect_time: int = 0
    source_tag: str = ""  # e.g., playlist name / album name

    @property
    def duration_text(self) -> str:
        if self.duration_sec <= 0:
            return "--:--"
        m, s = divmod(int(self.duration_sec), 60)
        return f"{m:02d}:{s:02d}"

    @property
    def max_quality_badge(self) -> str:
        if self.quality_hashes.get("high") or self.quality_sizes.get("high", 0) > 0 or "high" in self.quality_flags:
            return "Hi-Res"
        if self.quality_hashes.get("flac") or self.quality_sizes.get("flac", 0) > 0 or "flac" in self.quality_flags:
            return "SQ"
        if self.quality_hashes.get("320") or self.quality_sizes.get("320", 0) > 0 or "320" in self.quality_flags:
            return "HQ"
        return "标准"


@dataclass
class Playlist:
    listid: str
    global_collection_id: str
    name: str
    count: int = 0
    cover_url: str = ""
    creator: str = ""
    creator_id: str = ""
    is_created: bool = True
    is_default: bool = False


@dataclass
class Album:
    album_id: int
    name: str
    artist: str
    publish_date: str = ""
    song_count: int = 0
    cover_url: str = ""
    language: str = ""
    company: str = ""
    intro: str = ""


@dataclass
class DownloadTask:
    task_id: str
    track: Track
    requested_quality: str
    output_dir: str
    status: str = "等待中"  # 等待中 / 下载中 / 写入标签 / 已完成 / 已跳过 / 失败 / 已取消
    progress: int = 0  # 0..100
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    actual_quality: str = ""
    ext: str = ""
    file_path: str = ""
    message: str = ""
    is_preview: bool = False
