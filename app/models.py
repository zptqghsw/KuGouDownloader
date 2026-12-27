"""Core data models for KuGou Concept Batch Music Downloader."""

from __future__ import annotations

import re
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

VIPER_QUALITIES: tuple[str, ...] = (
    "viper_tape",
    "viper_atmos",
    "viper_clear",
)

QUALITY_LABELS: Dict[str, str] = {k: v for k, v in QUALITY_OPTIONS}
QUALITY_LABELS["super"] = "DSD 超高无损"


def quality_rank(quality: str) -> int:
    """Return ordinal rank for a quality key (smaller number = higher quality)."""
    try:
        return QUALITY_FALLBACK_ORDER.index(quality)
    except ValueError:
        return len(QUALITY_FALLBACK_ORDER)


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
    fileid: int = 0
    source_tag: str = ""  # e.g., playlist name / album name

    @property
    def duration_text(self) -> str:
        if self.duration_sec <= 0:
            return "--:--"
        m, s = divmod(int(self.duration_sec), 60)
        return f"{m:02d}:{s:02d}"

    def has_quality(self, quality: str) -> bool:
        """Return True if track metadata reports the given quality tier as available."""
        return bool(
            self.quality_hashes.get(quality)
            or self.quality_sizes.get(quality, 0) > 0
            or quality in self.quality_flags
        )

    @property
    def has_quality_metadata(self) -> bool:
        """Return True if track metadata contains explicit quality availability info."""
        if self.quality_flags:
            return True
        if any(sz > 0 for sz in self.quality_sizes.values()):
            return True
        return any(q != "128" and bool(h) for q, h in self.quality_hashes.items())

    @property
    def max_quality(self) -> str:
        """Return the highest quality key reported by track metadata within QUALITY_FALLBACK_ORDER."""
        for q in QUALITY_FALLBACK_ORDER:
            if q != "128" and self.has_quality(q):
                return q
        return "128"

    @property
    def max_quality_badge(self) -> str:
        mq = self.max_quality
        if mq == "viper_tape":
            return "臻品母带"
        if mq == "viper_atmos":
            return "臻品全景声"
        if mq == "viper_clear":
            return "臻品音质"
        if mq == "high":
            return "Hi-Res"
        if mq == "flac":
            return "SQ"
        if mq == "320":
            return "HQ"
        return "标准"


def song_identity_key(track: Track) -> tuple[str, str]:
    """Return normalized (title, artists) key treating same title+artist as the same song across albums."""
    title = re.sub(r"\s+", " ", (track.title or "").replace("\u3000", " ")).strip().lower()
    raw_artist = re.sub(r"\s+", " ", (track.artist or "").replace("\u3000", " ")).strip().lower()
    if not title or not raw_artist:
        return ("", "")
    artists = sorted({p.strip() for p in raw_artist.split("、") if p.strip()})
    return (title, "、".join(artists) if artists else raw_artist)


def resolve_target_quality(track: Track, requested_quality: str) -> str:
    """Resolve effective download quality: min(requested_quality, track.max_quality).

    When track metadata lacks explicit quality info, keep requested_quality so the API
    decides. When a viper_* quality is requested and the track only carries standard
    metadata (most list/search/album endpoints omit viper_* fields), keep requested_quality
    for lossless/Hi-Res tracks so /song/url is still attempted for viper tiers.
    """
    if requested_quality not in QUALITY_FALLBACK_ORDER:
        return requested_quality
    if not track.has_quality_metadata:
        return requested_quality

    max_q = track.max_quality
    req_idx = QUALITY_FALLBACK_ORDER.index(requested_quality)
    max_idx = QUALITY_FALLBACK_ORDER.index(max_q)

    # Search, album, and /playlist/track/all/new omit viper_* metadata even when a lossless
    # track supports viper tiers on /song/url.
    has_viper_meta = any(track.has_quality(q) for q in VIPER_QUALITIES)
    if requested_quality in VIPER_QUALITIES and not has_viper_meta and max_q in ("high", "flac"):
        return requested_quality

    if max_idx > req_idx:
        return max_q
    return requested_quality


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
    collect_time: int = 0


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
    target_quality: str = ""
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
