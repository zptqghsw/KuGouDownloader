"""Concurrent batch download manager with rate-limit throttling, retries, and Qt signals."""

from __future__ import annotations

import os
import random
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from PySide6.QtCore import QObject, Signal

from app.api_client import ApiError, AuthExpiredError, KuGouApiClient, VerificationRequiredError, sanitize_filename
from app.config_store import ConfigStore
from app.metadata import detect_audio_extension, write_audio_metadata
from app.models import (
    DownloadTask,
    QUALITY_FALLBACK_ORDER,
    QUALITY_LABELS,
    Track,
    VIPER_QUALITIES,
    resolve_target_quality,
)


class DownloadManager(QObject):
    """Manages queued music downloads with adjustable concurrency and anti-risk-control throttling."""

    task_added = Signal(object)      # DownloadTask
    task_updated = Signal(object)    # DownloadTask
    queue_changed = Signal()
    log_message = Signal(str)

    def __init__(self, api_client: KuGouApiClient, config_store: ConfigStore, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.api = api_client
        self.store = config_store
        self._lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._last_request_ts: float = 0.0
        self._tasks: List[DownloadTask] = []
        self._task_map: Dict[str, DownloadTask] = {}
        self._futures: Dict[str, Future] = {}
        self._paused = threading.Event()
        self._paused.set()  # set = running, clear = paused
        self._cancelled = False
        self._max_workers = max(1, min(8, self.store.config.concurrency))
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="kg-dl")
        self._pending_ids: List[str] = []
        self._active_count = 0

    def _emit_log(self, msg: str) -> None:
        self.log_message.emit(msg)

    @property
    def tasks(self) -> List[DownloadTask]:
        with self._lock:
            return list(self._tasks)

    @property
    def is_paused(self) -> bool:
        return not self._paused.is_set()

    def set_concurrency(self, concurrency: int) -> None:
        new_val = max(1, min(8, int(concurrency)))
        with self._lock:
            self._max_workers = new_val
        # Dispatch queued tasks if we raised concurrency
        self._dispatch()

    @staticmethod
    def _track_stem(track: Track) -> str:
        return f"{sanitize_filename(track.title, 70)}-{sanitize_filename(track.artist, 50)}"

    def add_tracks(
        self,
        tracks: List[Track],
        quality: Optional[str] = None,
        output_dir: Optional[str] = None,
        subfolder_name: str = "",
    ) -> Tuple[int, int, int]:
        """Queue tracks while immediately skipping duplicates and existing local files.

        Returns (added_count, skipped_local_count, skipped_dup_count).
        """
        cfg = self.store.config
        req_q = quality or cfg.quality
        base_out = Path(output_dir or cfg.download_dir)
        if subfolder_name:
            base_out = base_out / sanitize_filename(subfolder_name, max_len=80)
        out_key = str(base_out).lower()

        added = 0
        capped = 0
        skipped_local = 0
        skipped_dup = 0
        with self._lock:
            active_hashes = {
                (t.track.hash.lower(), t.output_dir.lower())
                for t in self._tasks
                if t.status in ("等待中", "下载中", "写入标签")
            }
            active_stems = {
                (self._track_stem(t.track).lower(), t.output_dir.lower())
                for t in self._tasks
                if t.status in ("等待中", "下载中", "写入标签")
            }
            seen_batch_hashes = set(active_hashes)
            seen_batch_stems = set(active_stems)

            for tr in tracks:
                stem = self._track_stem(tr)
                h_key = (tr.hash.lower(), out_key)
                s_key = (stem.lower(), out_key)

                # Skip duplicate already queued/downloading or duplicated inside the same batch
                if h_key in seen_batch_hashes or s_key in seen_batch_stems:
                    skipped_dup += 1
                    continue
                seen_batch_hashes.add(h_key)
                seen_batch_stems.add(s_key)

                target_q = resolve_target_quality(tr, req_q)

                # Pre-check local disk before queuing so duplicate files never waste API calls
                if cfg.skip_existing:
                    existing = self._find_existing_file(base_out, stem)
                    if existing is not None:
                        skip_task = DownloadTask(
                            task_id=uuid.uuid4().hex[:10],
                            track=tr,
                            requested_quality=req_q,
                            target_quality=target_q,
                            output_dir=str(base_out),
                            status="已跳过",
                            progress=100,
                            ext=existing.suffix.lstrip("."),
                            file_path=str(existing),
                            message="本地已存在，已跳过",
                        )
                        self._tasks.append(skip_task)
                        self._task_map[skip_task.task_id] = skip_task
                        skipped_local += 1
                        self.task_added.emit(skip_task)
                        self.task_updated.emit(skip_task)
                        continue

                if target_q != req_q:
                    capped += 1
                    wait_msg = f"等待下载（最高音质: {QUALITY_LABELS.get(target_q, target_q)}）"
                else:
                    wait_msg = "等待下载"

                task = DownloadTask(
                    task_id=uuid.uuid4().hex[:10],
                    track=tr,
                    requested_quality=req_q,
                    target_quality=target_q,
                    output_dir=str(base_out),
                    status="等待中",
                    progress=0,
                    message=wait_msg,
                )
                self._tasks.append(task)
                self._task_map[task.task_id] = task
                self._pending_ids.append(task.task_id)
                added += 1
                self.task_added.emit(task)

        if added or skipped_local:
            self.queue_changed.emit()
        if added or skipped_local or skipped_dup:
            parts = []
            if added:
                msg = f"加入队列 {added} 首（目标音质: {QUALITY_LABELS.get(req_q, req_q)}"
                if capped:
                    msg += f"，其中 {capped} 首自动按歌曲最高音质下载"
                msg += "）"
                parts.append(msg)
            if skipped_local:
                parts.append(f"本地已存在跳过 {skipped_local} 首")
            if skipped_dup:
                parts.append(f"重复歌曲跳过 {skipped_dup} 首")
            self._emit_log("，".join(parts))
        if added:
            self._dispatch()
        return added, skipped_local, skipped_dup

    def pause(self) -> None:
        self._paused.clear()
        self._emit_log("下载队列已暂停（当前正在传输的任务会暂停写入或完成后停止）")
        self.queue_changed.emit()

    def resume(self) -> None:
        self._paused.set()
        self._emit_log("下载队列已恢复")
        self.queue_changed.emit()
        self._dispatch()

    def cancel_pending(self) -> None:
        with self._lock:
            for tid in self._pending_ids:
                task = self._task_map.get(tid)
                if task and task.status == "等待中":
                    task.status = "已取消"
                    task.message = "用户取消"
                    self.task_updated.emit(task)
            self._pending_ids.clear()
        self.queue_changed.emit()
        self._emit_log("已取消所有等待中的任务")

    def retry_failed(self) -> int:
        retried = 0
        with self._lock:
            for task in self._tasks:
                if task.status in ("失败", "已取消"):
                    task.status = "等待中"
                    task.progress = 0
                    task.downloaded_bytes = 0
                    task.total_bytes = 0
                    task.speed_bps = 0.0
                    task.message = "等待重试"
                    task.is_preview = False
                    if task.task_id not in self._pending_ids:
                        self._pending_ids.append(task.task_id)
                    self.task_updated.emit(task)
                    retried += 1
        if retried:
            self._paused.set()
            self.queue_changed.emit()
            self._emit_log(f"已重新加入 {retried} 个失败/取消的任务")
            self._dispatch()
        return retried

    def clear_finished(self) -> int:
        removed = 0
        with self._lock:
            keep: List[DownloadTask] = []
            for task in self._tasks:
                if task.status in ("已完成", "已跳过", "已取消"):
                    self._task_map.pop(task.task_id, None)
                    removed += 1
                else:
                    keep.append(task)
            self._tasks = keep
        if removed:
            self.queue_changed.emit()
        return removed

    def remove_tasks(self, task_ids: List[str]) -> int:
        """Remove specific non-active tasks (e.g. replaced failed tasks) from the queue."""
        target_ids = set(task_ids)
        if not target_ids:
            return 0
        removed = 0
        with self._lock:
            keep: List[DownloadTask] = []
            for task in self._tasks:
                if task.task_id in target_ids and task.status not in ("下载中", "写入标签"):
                    self._task_map.pop(task.task_id, None)
                    if task.task_id in self._pending_ids:
                        self._pending_ids.remove(task.task_id)
                    removed += 1
                else:
                    keep.append(task)
            self._tasks = keep
        if removed:
            self.queue_changed.emit()
        return removed

    def shutdown(self) -> None:
        self._cancelled = True
        self._paused.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            s = {"total": len(self._tasks), "pending": 0, "active": 0, "done": 0, "skipped": 0, "failed": 0}
            for t in self._tasks:
                if t.status == "等待中":
                    s["pending"] += 1
                elif t.status in ("下载中", "写入标签"):
                    s["active"] += 1
                elif t.status == "已完成":
                    s["done"] += 1
                elif t.status == "已跳过":
                    s["skipped"] += 1
                elif t.status == "失败":
                    s["failed"] += 1
            return s

    # ------------------------------------------------------------------
    # Internal Scheduler
    # ------------------------------------------------------------------

    def _dispatch(self) -> None:
        if self._cancelled or not self._paused.is_set():
            return
        with self._lock:
            while self._pending_ids and self._active_count < self._max_workers:
                tid = self._pending_ids.pop(0)
                task = self._task_map.get(tid)
                if not task or task.status != "等待中":
                    continue
                self._active_count += 1
                fut = self._executor.submit(self._run_task, tid)
                self._futures[tid] = fut

    def _throttle_api_call(self) -> None:
        """Space out API /song/url calls according to configured interval with slight jitter."""
        interval_ms = self.store.config.request_interval_ms
        if interval_ms <= 0:
            return
        base_sec = interval_ms / 1000.0
        jitter = random.uniform(0.0, min(0.35, base_sec * 0.35))
        target_gap = base_sec + jitter
        with self._rate_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            wait = target_gap - elapsed
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts = time.monotonic()

    def _find_existing_file(self, out_dir: Path, stem: str) -> Optional[Path]:
        if not out_dir.exists():
            return None
        for ext in ("flac", "mp3", "m4a", "ogg", "wav", "aac", "ape", "dff", "dsf"):
            candidate = out_dir / f"{stem}.{ext}"
            if candidate.exists() and candidate.stat().st_size > 16 * 1024:
                return candidate
        return None

    def _resolve_unique_path(self, out_dir: Path, stem: str, ext: str, overwrite: bool = False) -> Path:
        candidate = out_dir / f"{stem}.{ext}"
        if overwrite or not candidate.exists():
            return candidate
        idx = 2
        while True:
            alt = out_dir / f"{stem} ({idx}).{ext}"
            if not alt.exists():
                return alt
            idx += 1

    @staticmethod
    def _lower_available_qualities(track: Optional[Track], quality: str) -> List[str]:
        if quality not in QUALITY_FALLBACK_ORDER:
            return []
        start = QUALITY_FALLBACK_ORDER.index(quality) + 1
        result: List[str] = []
        if track is not None and track.has_quality_metadata:
            for q in QUALITY_FALLBACK_ORDER[start:]:
                if q == "128" or track.has_quality(q):
                    result.append(q)
            return result
        return list(QUALITY_FALLBACK_ORDER[start:])

    def _quality_candidates(
        self,
        requested: str,
        auto_fallback: bool,
        track: Optional[Track] = None,
    ) -> List[str]:
        target = resolve_target_quality(track, requested) if track is not None else requested
        if not auto_fallback:
            return [target]
        if target not in QUALITY_FALLBACK_ORDER:
            return [target, "flac", "320", "128"]

        candidates: List[str] = [target]
        if track is not None and track.has_quality_metadata and target in VIPER_QUALITIES:
            has_viper_meta = any(track.has_quality(q) for q in VIPER_QUALITIES)
            max_q = track.max_quality
            if not has_viper_meta and max_q in ("high", "flac"):
                # Endpoints omit viper_* metadata, so try lower viper tiers first then all known lower tiers.
                req_idx = QUALITY_FALLBACK_ORDER.index(target)
                for q in QUALITY_FALLBACK_ORDER[req_idx + 1 :]:
                    if q in VIPER_QUALITIES and q not in candidates:
                        candidates.append(q)
                if max_q not in candidates:
                    candidates.append(max_q)
                for q in self._lower_available_qualities(track, max_q):
                    if q not in candidates:
                        candidates.append(q)
                return candidates

        # Try target quality first, then fall back through all lower available tiers to get the highest playable one.
        for q in self._lower_available_qualities(track, target):
            if q not in candidates:
                candidates.append(q)
        return candidates

    def _run_task(self, task_id: str) -> None:
        try:
            task = self._task_map.get(task_id)
            if not task or self._cancelled:
                return

            # Wait if paused
            while not self._paused.is_set() and not self._cancelled:
                time.sleep(0.2)
            if self._cancelled:
                return

            cfg = self.store.config
            tr = task.track
            out_dir = Path(task.output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            stem = f"{sanitize_filename(tr.title, 70)}-{sanitize_filename(tr.artist, 50)}"

            # Skip if already exists
            if cfg.skip_existing:
                existing = self._find_existing_file(out_dir, stem)
                if existing is not None:
                    task.status = "已跳过"
                    task.progress = 100
                    task.file_path = str(existing)
                    task.ext = existing.suffix.lstrip(".")
                    task.message = "本地文件已存在"
                    self.task_updated.emit(task)
                    self.queue_changed.emit()
                    self._emit_log(f"跳过已存在: {existing.name}")
                    return

            task.status = "下载中"
            task.message = "正在请求听歌接口..."
            task.progress = 0
            self.task_updated.emit(task)
            self.queue_changed.emit()

            # Resolve URL with quality fallback & retry
            url_info, last_err = self._fetch_url_with_fallback(task)
            if not url_info:
                raise RuntimeError(last_err or "未获取到可下载的音频地址")

            if url_info["is_preview"] and not cfg.allow_free_part:
                raise RuntimeError("接口仅返回试听片段（当前账号无该歌曲完整版权限或需要 VIP）")

            task.actual_quality = url_info.get("actual_quality") or url_info["quality"]
            task.is_preview = bool(url_info["is_preview"])
            task.total_bytes = url_info["file_size"] or 0

            # Stream audio to temp file
            part_path, header_bytes, used_url = self._download_stream_with_retry(task, url_info["urls"])
            if not part_path:
                raise RuntimeError("音频文件下载失败")

            # Determine actual extension safely
            ext = detect_audio_extension(header_bytes, url_info.get("ext", ""), used_url)
            task.ext = ext
            if cfg.skip_existing:
                existing = self._find_existing_file(out_dir, stem)
                if existing is not None:
                    try:
                        part_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    task.status = "已跳过"
                    task.progress = 100
                    task.speed_bps = 0.0
                    task.file_path = str(existing)
                    task.ext = existing.suffix.lstrip(".")
                    task.message = "检测到重复文件，已跳过"
                    self.task_updated.emit(task)
                    self.queue_changed.emit()
                    self._emit_log(f"跳过重复文件: {existing.name}")
                    return
            final_path = self._resolve_unique_path(out_dir, stem, ext, overwrite=False)
            os.replace(part_path, final_path)
            task.file_path = str(final_path)

            # Write metadata & cover & optional lyrics
            task.status = "写入标签"
            task.progress = 98
            task.speed_bps = 0.0
            task.message = "正在写入歌曲属性与封面..."
            self.task_updated.emit(task)

            cover_bytes: Optional[bytes] = None
            if cfg.embed_cover and tr.cover_url:
                cover_bytes = self.api.download_bytes(tr.cover_url, timeout=12)

            lyrics_text = ""
            if cfg.embed_lyrics or cfg.save_lrc_file:
                lyrics_text = self.api.fetch_lyrics_lrc(tr)

            if cfg.save_lrc_file and lyrics_text:
                try:
                    lrc_path = final_path.with_suffix(".lrc")
                    lrc_path.write_text(lyrics_text, encoding="utf-8")
                except OSError:
                    pass

            tagged = write_audio_metadata(final_path, tr, cover_bytes=cover_bytes, lyrics_text=lyrics_text if cfg.embed_lyrics else "")

            q_note = QUALITY_LABELS.get(task.actual_quality, task.actual_quality)
            notes = [q_note]
            try:
                sz_bytes = final_path.stat().st_size
                if sz_bytes > 0:
                    notes.append(f"{sz_bytes / (1024 * 1024):.1f} MB")
            except OSError:
                pass
            target_q = task.target_quality or task.requested_quality
            if task.actual_quality != task.requested_quality:
                if target_q != task.requested_quality and task.actual_quality == target_q:
                    notes.append("已按最高音质下载")
                else:
                    notes.append("已降级")
            if task.is_preview:
                notes.append("试听片段")
            if not tagged:
                notes.append("格式暂不支持写入标签")

            task.status = "已完成"
            task.progress = 100
            task.speed_bps = 0.0
            task.message = " / ".join(notes)
            self.task_updated.emit(task)
            self._emit_log(f"完成: {final_path.name} [{task.message}]")

        except Exception as exc:
            task = self._task_map.get(task_id)
            if task:
                task.status = "失败"
                task.speed_bps = 0.0
                task.message = str(exc)
                self.task_updated.emit(task)
                self._emit_log(f"失败: {task.track.title}-{task.track.artist} -> {exc}")
        finally:
            with self._lock:
                self._active_count = max(0, self._active_count - 1)
                self._futures.pop(task_id, None)
            self.queue_changed.emit()
            self._dispatch()

    def _fetch_url_with_fallback(self, task: DownloadTask) -> Tuple[Optional[dict], str]:
        cfg = self.store.config
        target_q = resolve_target_quality(task.track, task.requested_quality)
        task.target_quality = target_q
        if target_q != task.requested_quality:
            req_label = QUALITY_LABELS.get(task.requested_quality, task.requested_quality)
            tgt_label = QUALITY_LABELS.get(target_q, target_q)
            self._emit_log(
                f"自动匹配最高音质: {task.track.title}-{task.track.artist} "
                f"[所选 {req_label} > 最高 {tgt_label}，按 {tgt_label} 下载]"
            )
        candidates = self._quality_candidates(
            task.requested_quality,
            cfg.auto_fallback_quality,
            track=task.track,
        )
        last_err = ""
        for idx, q in enumerate(candidates):
            if self._cancelled:
                return None, "已取消"
            if idx > 0:
                prev_label = QUALITY_LABELS.get(candidates[idx - 1], candidates[idx - 1])
                next_label = QUALITY_LABELS.get(q, q)
                self._emit_log(f"降级尝试: {task.track.title}-{task.track.artist} [{prev_label} → {next_label}]")
            try:
                self._throttle_api_call()
                # api.get_song_url already auto-retries via KuGouApiClient.request()
                info = self.api.get_song_url(task.track, quality=q, free_part=cfg.allow_free_part)
                if info.get("is_preview") and not cfg.allow_free_part:
                    last_err = f"音质 {q} 仅返回试听片段"
                    continue
                # Reject silent lower-tier backup (e.g. KuGou returns 128k mp3 with is_hash_backup=1 for missing Hi-Res/FLAC)
                actual_q = info.get("actual_quality") or q
                if q != "128" and (info.get("is_hash_backup") or actual_q != q):
                    req_label = QUALITY_LABELS.get(q, q)
                    act_label = QUALITY_LABELS.get(actual_q, actual_q)
                    last_err = f"歌曲暂无 {req_label}（接口仅返回回退音质 {act_label}）"
                    self._emit_log(f"跳过回退音质: {task.track.title}-{task.track.artist} [请求 {req_label}，返回 {act_label}]")
                    continue
                return info, ""
            except (AuthExpiredError, VerificationRequiredError) as exc:
                return None, str(exc)
            except ApiError as exc:
                last_err = str(exc)
                continue
        if len(candidates) > 1:
            tried = " / ".join(QUALITY_LABELS.get(c, c) for c in candidates)
            return None, f"目标及降级音质均无法获取（已尝试: {tried}）：{last_err}"
        return None, last_err

    def _download_stream_with_retry(self, task: DownloadTask, urls: List[str]) -> Tuple[Optional[Path], bytes, str]:
        cfg = self.store.config
        out_dir = Path(task.output_dir)
        tmp_path = out_dir / f".{task.task_id}.part"
        last_err = ""

        for url in urls:
            for attempt in range(max(1, cfg.max_retries + 1)):
                try:
                    headers = {
                        "User-Agent": KuGouApiClient.USER_AGENT,
                        "Accept": "*/*",
                    }
                    with requests.get(url, headers=headers, stream=True, timeout=(12, 30)) as resp:
                        resp.raise_for_status()
                        content_len = int(resp.headers.get("Content-Length") or 0)
                        if content_len > 0:
                            task.total_bytes = content_len

                        downloaded = 0
                        header_bytes = b""
                        t_start = time.monotonic()
                        last_emit = t_start

                        with open(tmp_path, "wb") as fp:
                            for chunk in resp.iter_content(chunk_size=64 * 1024):
                                if self._cancelled:
                                    raise RuntimeError("用户已退出")
                                while not self._paused.is_set() and not self._cancelled:
                                    time.sleep(0.2)
                                if not chunk:
                                    continue
                                if len(header_bytes) < 32:
                                    header_bytes += chunk[: 32 - len(header_bytes)]
                                fp.write(chunk)
                                downloaded += len(chunk)
                                task.downloaded_bytes = downloaded

                                now = time.monotonic()
                                if now - last_emit >= 0.15:
                                    elapsed = max(0.001, now - t_start)
                                    task.speed_bps = downloaded / elapsed
                                    if task.total_bytes > 0:
                                        task.progress = min(97, int(downloaded * 97 / task.total_bytes))
                                        mb_done = downloaded / (1024 * 1024)
                                        mb_tot = task.total_bytes / (1024 * 1024)
                                        task.message = f"{mb_done:.1f}/{mb_tot:.1f} MB"
                                    else:
                                        task.progress = 50
                                        task.message = f"{downloaded / (1024 * 1024):.1f} MB"
                                    self.task_updated.emit(task)
                                    last_emit = now

                        if downloaded < 1024:
                            raise RuntimeError(f"下载内容异常过小 ({downloaded} 字节)")
                        return tmp_path, header_bytes, url
                except Exception as exc:
                    last_err = str(exc)
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    if attempt < cfg.max_retries and not self._cancelled:
                        wait_sec = max(0, cfg.request_interval_ms) / 1000.0
                        if wait_sec > 0:
                            time.sleep(wait_sec)
                        continue
                    break

        if last_err:
            raise RuntimeError(f"音频下载失败: {last_err}")
        return None, b"", ""
