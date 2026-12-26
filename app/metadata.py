"""Audio file metadata/tag writer powered by mutagen."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Optional

from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, USLT
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggvorbis import OggVorbis

from app.models import Track


def detect_audio_extension(header_bytes: bytes, declared_ext: str = "", url: str = "") -> str:
    """Detect the true audio file extension via magic bytes, declared ext, or URL."""
    ext = (declared_ext or "").strip().lower().lstrip(".")

    # Trust magic bytes first to avoid saving e.g. OGG stream as .mp3
    if len(header_bytes) >= 12:
        if header_bytes[:4] == b"fLaC":
            return "flac"
        if header_bytes[:4] == b"OggS":
            return "ogg"
        if header_bytes[4:8] == b"ftyp":
            return "m4a"
        if header_bytes[:3] == b"ID3" or (header_bytes[0] == 0xFF and (header_bytes[1] & 0xE0) == 0xE0):
            return "mp3"
        if header_bytes[:4] == b"RIFF" and header_bytes[8:12] == b"WAVE":
            return "wav"
        if header_bytes[:4] == b"FRM8":
            return "dff"

    if ext in ("mp3", "flac", "m4a", "ogg", "wav", "aac", "ape", "dff", "dsf"):
        return ext

    if url:
        clean_path = url.split("?", 1)[0].split("#", 1)[0]
        suffix = Path(clean_path).suffix.lower().lstrip(".")
        if suffix in ("mp3", "flac", "m4a", "ogg", "wav", "aac", "ape", "dff", "dsf"):
            return suffix

    return ext or "mp3"


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and b"WEBP" in image_bytes[:16]:
        return "image/webp"
    return "image/jpeg"


def write_audio_metadata(
    file_path: Path,
    track: Track,
    cover_bytes: Optional[bytes] = None,
    lyrics_text: str = "",
) -> bool:
    """Write song tags (title, artist, album, track/disc, date, cover, lyrics) to audio file.

    Returns True if tags were written, False if format is unsupported or tagging failed.
    """
    ext = file_path.suffix.lower().lstrip(".")
    try:
        if ext == "mp3":
            _tag_mp3(file_path, track, cover_bytes, lyrics_text)
            return True
        if ext == "flac":
            _tag_flac(file_path, track, cover_bytes, lyrics_text)
            return True
        if ext in ("m4a", "mp4"):
            _tag_mp4(file_path, track, cover_bytes, lyrics_text)
            return True
        if ext == "ogg":
            _tag_ogg(file_path, track, cover_bytes, lyrics_text)
            return True
    except Exception:
        return False
    return False


def _tag_mp3(
    file_path: Path,
    track: Track,
    cover_bytes: Optional[bytes],
    lyrics_text: str,
) -> None:
    try:
        audio = MP3(str(file_path), ID3=ID3)
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
    except ID3NoHeaderError:
        tags = ID3()
        audio = None

    assert tags is not None
    tags.delall("TIT2")
    tags.add(TIT2(encoding=3, text=track.title))

    tags.delall("TPE1")
    tags.add(TPE1(encoding=3, text=track.artist))

    if track.album:
        tags.delall("TALB")
        tags.add(TALB(encoding=3, text=track.album))
        tags.delall("TPE2")
        tags.add(TPE2(encoding=3, text=track.artist))

    if track.track_number > 0:
        tags.delall("TRCK")
        tags.add(TRCK(encoding=3, text=str(track.track_number)))

    if track.disc_number > 0:
        tags.delall("TPOS")
        tags.add(TPOS(encoding=3, text=str(track.disc_number)))

    if track.publish_date:
        year = track.publish_date[:10]
        tags.delall("TDRC")
        tags.add(TDRC(encoding=3, text=year))

    if cover_bytes:
        tags.delall("APIC")
        tags.add(
            APIC(
                encoding=3,
                mime=_detect_image_mime(cover_bytes),
                type=3,  # Front cover
                desc="Cover",
                data=cover_bytes,
            )
        )

    if lyrics_text:
        tags.delall("USLT")
        tags.add(USLT(encoding=3, lang="chi", desc="", text=lyrics_text))

    if audio is not None:
        audio.save(v2_version=3)
    else:
        tags.save(str(file_path), v2_version=3)


def _tag_flac(
    file_path: Path,
    track: Track,
    cover_bytes: Optional[bytes],
    lyrics_text: str,
) -> None:
    audio = FLAC(str(file_path))
    audio["title"] = track.title
    audio["artist"] = track.artist
    if track.album:
        audio["album"] = track.album
        audio["albumartist"] = track.artist
    if track.track_number > 0:
        audio["tracknumber"] = str(track.track_number)
    if track.disc_number > 0:
        audio["discnumber"] = str(track.disc_number)
    if track.publish_date:
        audio["date"] = track.publish_date[:10]
    if lyrics_text:
        audio["lyrics"] = lyrics_text

    if cover_bytes:
        audio.clear_pictures()
        pic = Picture()
        pic.type = 3  # Front cover
        pic.mime = _detect_image_mime(cover_bytes)
        pic.desc = "Cover"
        pic.data = cover_bytes
        audio.add_picture(pic)

    audio.save()


def _tag_mp4(
    file_path: Path,
    track: Track,
    cover_bytes: Optional[bytes],
    lyrics_text: str,
) -> None:
    audio = MP4(str(file_path))
    audio["\xa9nam"] = [track.title]
    audio["\xa9ART"] = [track.artist]
    if track.album:
        audio["\xa9alb"] = [track.album]
        audio["aART"] = [track.artist]
    if track.track_number > 0:
        audio["trkn"] = [(track.track_number, 0)]
    if track.disc_number > 0:
        audio["disk"] = [(track.disc_number, 0)]
    if track.publish_date:
        audio["\xa9day"] = [track.publish_date[:10]]
    if lyrics_text:
        audio["\xa9lyr"] = [lyrics_text]

    if cover_bytes:
        mime = _detect_image_mime(cover_bytes)
        img_fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        audio["covr"] = [MP4Cover(cover_bytes, imageformat=img_fmt)]

    audio.save()


def _tag_ogg(
    file_path: Path,
    track: Track,
    cover_bytes: Optional[bytes],
    lyrics_text: str,
) -> None:
    audio = OggVorbis(str(file_path))
    audio["title"] = [track.title]
    audio["artist"] = [track.artist]
    if track.album:
        audio["album"] = [track.album]
        audio["albumartist"] = [track.artist]
    if track.track_number > 0:
        audio["tracknumber"] = [str(track.track_number)]
    if track.disc_number > 0:
        audio["discnumber"] = [str(track.disc_number)]
    if track.publish_date:
        audio["date"] = [track.publish_date[:10]]
    if lyrics_text:
        audio["lyrics"] = [lyrics_text]

    if cover_bytes:
        pic = Picture()
        pic.type = 3
        pic.mime = _detect_image_mime(cover_bytes)
        pic.desc = "Cover"
        pic.data = cover_bytes
        encoded = base64.b64encode(pic.write()).decode("ascii")
        audio["metadata_block_picture"] = [encoded]

    audio.save()
