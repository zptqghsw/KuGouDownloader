"""KuGouMusicApi (Concept/Lite Edition) HTTP Client."""

from __future__ import annotations

import base64
from datetime import datetime
import html
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

import requests

from app.config_store import ConfigStore
from app.models import Album, Playlist, Track


_HTML_TAG_RE = re.compile(r"</?(?:em|strong|b|i|span|font|br)\b[^>]*>", re.IGNORECASE)
_AUDIO_EXT_SUFFIX_RE = re.compile(r"\.(?:mp3|flac|m4a|ogg|wav|wma|aac|ape|dff|dsf)$", re.IGNORECASE)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    s = _HTML_TAG_RE.sub("", s)
    s = html.unescape(s)
    return s.strip()


def format_cover_url(url: Any, size: int = 500) -> str:
    if not url:
        return ""
    s = str(url).strip()
    if not s:
        return ""
    if s.startswith("//"):
        s = "https:" + s
    if "{size}" in s:
        s = s.replace("{size}", str(size))
    return s


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Sanitize a filename segment safely for Windows/macOS/Linux."""
    cleaned = clean_text(name)
    # Replace Windows forbidden filename characters with full-width or safe equivalents
    replacements = {
        "\\": "＼",
        "/": "／",
        ":": "：",
        "*": "＊",
        "?": "？",
        '"': "＂",
        "<": "＜",
        ">": "＞",
        "|": "｜",
        "\r": " ",
        "\n": " ",
        "\t": " ",
    }
    for bad, good in replacements.items():
        cleaned = cleaned.replace(bad, good)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip(" .")
    return cleaned or "未知"


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (ValueError, TypeError):
        return default


def _parse_timestamp_sec(value: Any) -> int:
    """Parse Unix seconds/ms or datetime string into Unix seconds (0 if unavailable)."""
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        ts = int(value)
        return ts // 1000 if ts > 10_000_000_000 else max(0, ts)
    s = str(value).strip()
    if not s:
        return 0
    if s.isdigit():
        ts = int(s)
        return ts // 1000 if ts > 10_000_000_000 else ts
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s[:19], fmt).timestamp())
        except ValueError:
            continue
    return 0


def _strip_audio_ext(name: str) -> str:
    return _AUDIO_EXT_SUFFIX_RE.sub("", name).strip()


def _split_filename_artist_title(raw_name: str, fallback_artist: str = "") -> Tuple[str, str]:
    """Parse strings like 'BEYOND - 海阔天空' or 'Caro Emerald - Paris.mp3' into (title, artist)."""
    name = _strip_audio_ext(clean_text(raw_name))
    artist = clean_text(fallback_artist)
    if " - " in name:
        left, right = name.split(" - ", 1)
        left, right = left.strip(), _strip_audio_ext(right.strip())
        if left and right:
            return right, artist or left
    return name, artist


def _normalize_duration_sec(value: Any) -> int:
    d = _to_int(value, 0)
    # KuGou returns seconds in some APIs and milliseconds in others (e.g. album/audios returns 326034)
    if d > 10000:
        return round(d / 1000)
    return d


def _is_valid_cookie_value(value: Any) -> bool:
    if value is None:
        return False
    s = str(value).strip().lower()
    return s not in ("", "-", "undefined", "null", "none")


def _parse_cookie_list(set_cookie_headers: List[str]) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for header in set_cookie_headers:
        if not header:
            continue
        first_part = header.split(";", 1)[0]
        if "=" not in first_part:
            continue
        k, v = first_part.split("=", 1)
        k = unquote(k.strip())
        v = unquote(v.strip())
        if k and _is_valid_cookie_value(v):
            parsed[k] = v
    return parsed


def _parse_raw_cookie_header(header_val: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    if not header_val:
        return parsed
    # A single combined Set-Cookie header can contain commas between cookies,
    # while Expires attributes contain a comma after weekday (e.g., "Wed, 21 Oct ...").
    parts = re.split(r",\s*(?=[^;=]+?=)", header_val)
    return _parse_cookie_list(parts)


class ApiError(RuntimeError):
    """Structured API error."""

    def __init__(self, message: str, status_code: int = 0, payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


class AuthExpiredError(ApiError):
    """Raised when user login session/token has expired or become invalid."""


class VerificationRequiredError(ApiError):
    """Raised when the upstream API demands anti-bot / device verification."""


def _is_verify_required_message(message: str) -> bool:
    s = str(message or "")
    return "需要验证" in s or "verify" in s.lower()


_AUTH_EXPIRED_CODES = {20017, 20018, 20019, 30001, 30016, 401}
_AUTH_EXPIRED_KEYWORDS = (
    "请先登录",
    "未登录",
    "登录失效",
    "登录过期",
    "登录已过期",
    "重新登录",
    "token invalid",
    "token expired",
    "token已失效",
    "token失效",
    "token过期",
    "token错误",
    "身份验证失败",
    "凭证失效",
    "login expired",
    "need login",
    "not login",
    "unauthorized",
    "invalid token",
)


class KuGouApiClient:
    """Thread-safe client wrapping a deployed KuGouMusicApi (platform=lite) server."""

    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        config_store: ConfigStore,
        log_callback: Optional[Callable[[str], None]] = None,
        auth_expired_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = config_store
        self._log_cb = log_callback
        self._auth_expired_cb = auth_expired_callback
        self._cookie_lock = threading.Lock()
        self._dev_lock = threading.Lock()
        self._thread_local = threading.local()

    def _notify_auth_expired(self, reason: str) -> None:
        if self._auth_expired_cb:
            self._auth_expired_cb(reason)

    @staticmethod
    def _is_auth_expired_response(path: str, status_code: int, data: Dict[str, Any]) -> Optional[str]:
        """Return a human-readable reason if the API response indicates expired/invalid login."""
        if status_code == 401:
            return "HTTP 401 未授权（登录状态已失效）"

        err_code_raw = data.get("error_code")
        if err_code_raw is None:
            err_code_raw = data.get("errcode")
        err_code = _to_int(err_code_raw, 0)
        msg = str(data.get("error_msg") or data.get("errmsg") or data.get("error") or data.get("msg") or "").strip()
        msg_lower = msg.lower()

        if err_code in _AUTH_EXPIRED_CODES:
            return msg or f"登录凭据失效 (error_code={err_code})"

        for kw in _AUTH_EXPIRED_KEYWORDS:
            if kw in msg_lower:
                return msg or "登录状态已失效"

        # Account/token endpoints returning explicit status=0 / failure with message mentioning token/user/auth
        norm = path.lstrip("/").lower()
        if norm in ("login/token", "user/detail", "user/playlist", "user/vip/detail"):
            st = data.get("status")
            if st == 0 and (err_code != 0 or msg):
                if any(k in msg_lower for k in ("token", "登录", "用户", "验证", "过期", "失效", "权限", "auth", "login")):
                    return msg or f"账号认证失败 (status=0, error_code={err_code})"
        return None

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    @property
    def base_url(self) -> str:
        return (self.store.config.api_base_url or "https://kg-api.hohoo.fun").strip().rstrip("/")

    def _get_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": self.USER_AGENT})
            self._thread_local.session = sess
        return sess

    def _get_cookie_header(self, extra_cookies: Optional[Dict[str, str]] = None) -> str:
        with self._cookie_lock:
            merged = dict(self.store.config.cookies)
        if extra_cookies:
            merged.update({k: str(v) for k, v in extra_cookies.items() if _is_valid_cookie_value(v)})
        return "; ".join(f"{k}={v}" for k, v in merged.items() if k and _is_valid_cookie_value(v))

    def _merge_response_cookies(self, resp: requests.Response, persist: bool = True) -> None:
        new_cookies: Dict[str, str] = {}
        try:
            raw_headers = resp.raw.headers.getlist("Set-Cookie")  # type: ignore[attr-defined]
            if raw_headers:
                new_cookies.update(_parse_cookie_list(raw_headers))
        except Exception:
            pass
        if not new_cookies and "Set-Cookie" in resp.headers:
            new_cookies.update(_parse_raw_cookie_header(resp.headers.get("Set-Cookie", "")))
        for k, v in resp.cookies.items():
            val = unquote(str(v))
            if k and _is_valid_cookie_value(val):
                new_cookies[k] = val

        if not new_cookies:
            return

        changed = False
        with self._cookie_lock:
            for k, v in new_cookies.items():
                if not _is_valid_cookie_value(v):
                    continue
                if self.store.config.cookies.get(k) != v:
                    self.store.config.cookies[k] = v
                    changed = True
        if changed and persist:
            self.store.save()

    _SENSITIVE_PARAM_KEYS = {"token", "cookie", "auth", "vip_token", "accesskey", "p", "key", "timestamp"}

    @classmethod
    def _format_log_params(cls, params: Optional[Dict[str, Any]]) -> str:
        if not params:
            return ""
        parts: List[str] = []
        for k, v in params.items():
            kl = str(k).lower()
            if kl in cls._SENSITIVE_PARAM_KEYS:
                if kl == "timestamp":
                    continue
                parts.append(f"{k}=***")
                continue
            sv = str(v)
            if len(sv) > 28:
                sv = f"{sv[:10]}...{sv[-6:]}"
            parts.append(f"{k}={sv}")
        return ("?" + "&".join(parts)) if parts else ""

    @staticmethod
    def _format_response_summary(path: str, data: Dict[str, Any]) -> str:
        bits: List[str] = []
        if "status" in data:
            bits.append(f"status={data.get('status')}")
        err_code = data.get("error_code")
        if err_code not in (None, 0, "0"):
            bits.append(f"err={err_code}")
        err_msg = data.get("error_msg") or data.get("errmsg") or data.get("error")
        if err_msg:
            bits.append(f"msg={str(err_msg)[:60]}")

        norm_path = path.lstrip("/").lower()
        d = data.get("data")
        if isinstance(d, dict):
            for list_key in ("songs", "info", "lists", "song_list"):
                if isinstance(d.get(list_key), list):
                    bits.append(f"items={len(d[list_key])}")
                    break
            if isinstance(d.get("song_data"), dict) and isinstance(d["song_data"].get("song_list"), list):
                bits.append(f"items={len(d['song_data']['song_list'])}")
            if norm_path == "login/qr/check" and "status" in d:
                bits.append(f"qr_status={d.get('status')}")
        if norm_path in ("playlist/tracks/del", "playlist/tracks/add") and isinstance(d, dict):
            compact = {k: v for k, v in d.items() if k != "token"}
            if compact:
                text = str(compact)
                bits.append(f"data={text[:120]}")
        if norm_path == "song/url":
            ext = data.get("extName") or data.get("ext")
            br = _to_int(data.get("bitRate") or data.get("bitrate"), 0)
            sz = data.get("fileSize") or data.get("filesize")
            if ext:
                bits.append(f"ext={ext}")
            if br:
                bits.append(f"br={br // 1000}k")
            if sz:
                bits.append(f"size={int(sz) / (1024 * 1024):.1f}MB")
            if _to_int(data.get("is_hash_backup"), 0) == 1:
                bits.append("backup=1")
            has_url = bool(data.get("url") or (isinstance(d, dict) and (d.get("url") or d.get("play_url"))))
            bits.append(f"url={'有' if has_url else '空'}")
            if not has_url:
                diag_parts: List[str] = []
                for dk in ("errcode", "fail_process", "priv_status", "msg", "info", "class", "free_part", "status_msg"):
                    dv = data.get(dk)
                    if dv not in (None, "", []):
                        diag_parts.append(f"{dk}={str(dv)[:40]}")
                if isinstance(data.get("trans_param"), dict):
                    tp = data["trans_param"]
                    for tk in ("pay_block_tpl", "musicpack_advance", "display", "classmap"):
                        tv = tp.get(tk)
                        if tv not in (None, "", {}):
                            diag_parts.append(f"tp.{tk}={str(tv)[:30]}")
                if diag_parts:
                    bits.append(", ".join(diag_parts))
        return " | ".join(bits)

    def request(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        method: str = "GET",
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 20,
        no_cache: bool = True,
        extra_cookies: Optional[Dict[str, str]] = None,
        persist_cookies: bool = True,
    ) -> Dict[str, Any]:
        verb = method.upper()
        clean_path = "/" + path.lstrip("/")
        url = f"{self.base_url}{clean_path}"
        req_params: Dict[str, Any] = dict(params or {})
        if no_cache:
            req_params["timestamp"] = int(time.time() * 1000)

        headers: Dict[str, str] = {"User-Agent": self.USER_AGENT}
        cookie_str = self._get_cookie_header(extra_cookies)
        if cookie_str:
            headers["Cookie"] = cookie_str
            # Server also supports Authorization header with cookie pairs (works even if proxy strips Cookie)
            headers["Authorization"] = cookie_str

        log_target = f"{verb} {clean_path}{self._format_log_params(req_params)}"
        retries = max(0, int(self.store.config.max_retries))
        retry_wait_ms = max(0, int(self.store.config.request_interval_ms))
        retry_wait_sec = retry_wait_ms / 1000.0
        session = self._get_session()

        for attempt in range(retries + 1):
            t0 = time.monotonic()
            try:
                if verb == "POST":
                    resp = session.post(url, params=req_params, json=json_body, headers=headers, timeout=timeout)
                else:
                    resp = session.get(url, params=req_params, headers=headers, timeout=timeout)
            except requests.RequestException as exc:
                ms = int((time.monotonic() - t0) * 1000)
                self._log(f"API ✗ {log_target} | {ms} ms | 网络异常: {exc}")
                if attempt < retries:
                    self._log(f"API ↻ 第 {attempt + 1}/{retries} 次重试（等待 {retry_wait_ms} ms）: {clean_path}")
                    if retry_wait_sec > 0:
                        time.sleep(retry_wait_sec)
                    continue
                raise ApiError(f"网络请求失败 ({path}): {exc}") from exc

            ms = int((time.monotonic() - t0) * 1000)
            self._merge_response_cookies(resp, persist=persist_cookies)

            try:
                data = resp.json()
            except ValueError as exc:
                snippet = resp.text[:200].replace("\n", " ")
                self._log(f"API ✗ {log_target} | HTTP {resp.status_code} | {ms} ms | 非JSON响应")
                if attempt < retries and (resp.status_code >= 500 or resp.status_code == 429 or resp.status_code == 200):
                    self._log(f"API ↻ 第 {attempt + 1}/{retries} 次重试（等待 {retry_wait_ms} ms）: {clean_path}")
                    if retry_wait_sec > 0:
                        time.sleep(retry_wait_sec)
                    continue
                raise ApiError(
                    f"API 返回非 JSON 内容 (HTTP {resp.status_code}, {path}): {snippet}",
                    status_code=resp.status_code,
                ) from exc

            if not isinstance(data, dict):
                self._log(f"API ← {log_target} | HTTP {resp.status_code} | {ms} ms")
                return {"raw": data}

            summary = self._format_response_summary(clean_path, data)
            is_qr_endpoint = clean_path.lower().startswith("/login/qr/")
            if not is_qr_endpoint and self.store.config.is_logged_in:
                auth_reason = self._is_auth_expired_response(clean_path, resp.status_code, data)
                if auth_reason:
                    self._log(f"API ✗ {log_target} | HTTP {resp.status_code} | {ms} ms | 登录失效: {auth_reason}")
                    self._notify_auth_expired(auth_reason)
                    raise AuthExpiredError(f"登录已失效 ({path}): {auth_reason}", status_code=resp.status_code, payload=data)

            if resp.status_code >= 400:
                err_msg = data.get("error_msg") or data.get("errmsg") or data.get("error") or f"HTTP {resp.status_code}"
                self._log(f"API ✗ {log_target} | HTTP {resp.status_code} | {ms} ms" + (f" | {summary}" if summary else ""))
                if _is_verify_required_message(err_msg):
                    raise VerificationRequiredError(
                        f"接口错误 ({path}): {err_msg}",
                        status_code=resp.status_code,
                        payload=data,
                    )
                if attempt < retries and (resp.status_code >= 500 or resp.status_code == 429):
                    self._log(f"API ↻ 第 {attempt + 1}/{retries} 次重试（等待 {retry_wait_ms} ms）: {clean_path}")
                    if retry_wait_sec > 0:
                        time.sleep(retry_wait_sec)
                    continue
                raise ApiError(f"接口错误 ({path}): {err_msg}", status_code=resp.status_code, payload=data)

            self._log(f"API ← {log_target} | HTTP {resp.status_code} | {ms} ms" + (f" | {summary}" if summary else ""))
            return data

        raise ApiError(f"接口重试耗尽 ({path})")

    # ------------------------------------------------------------------
    # Health check & device fingerprint (dfid)
    # ------------------------------------------------------------------

    def test_connection(self) -> Tuple[bool, str]:
        """Verify API server connectivity and latency."""
        t0 = time.monotonic()
        try:
            data = self.request("/server/now", timeout=10, no_cache=True, persist_cookies=False)
            ms = int((time.monotonic() - t0) * 1000)
            if data.get("status") in (1, 200) or data.get("error_code") == 0 or "data" in data:
                return True, f"连接成功，响应耗时 {ms} ms"
            return True, f"已连通（耗时 {ms} ms）"
        except ApiError:
            # Fallback to search if /server/now isn't available
            t0 = time.monotonic()
            data = self.request("/search", params={"keywords": "test", "pagesize": 1}, timeout=12, persist_cookies=False)
            ms = int((time.monotonic() - t0) * 1000)
            if data.get("status") == 1:
                return True, f"连接成功，响应耗时 {ms} ms"
            return False, f"接口返回异常: {data}"

    def ensure_device_registered(self, force: bool = False) -> str:
        """Ensure a valid dfid is obtained via /register/dev and persisted locally."""
        with self._dev_lock:
            existing = self.store.config.cookies.get("dfid", "").strip()
            if _is_valid_cookie_value(existing) and not force:
                return existing
            if existing and not _is_valid_cookie_value(existing):
                with self._cookie_lock:
                    self.store.config.cookies.pop("dfid", None)

            self._log("正在向 API 注册设备指纹 (dfid)...")
            data = self.request("/register/dev", timeout=20, no_cache=True)
            dfid = (
                (data.get("data") or {}).get("dfid")
                or data.get("dfid")
                or self.store.config.cookies.get("dfid", "")
            )
            dfid = str(dfid or "").strip()
            if _is_valid_cookie_value(dfid):
                with self._cookie_lock:
                    self.store.config.cookies["dfid"] = dfid
                self.store.save()
                self._log(f"设备指纹注册成功: {dfid[:6]}...{dfid[-4:] if len(dfid) > 10 else ''}")
                return dfid
            self._log("⚠ /register/dev 未返回有效 dfid，将在后续请求中继续重试")
            return ""

    # ------------------------------------------------------------------
    # QR Login & Session Persistence
    # ------------------------------------------------------------------

    def qr_get_key(self) -> str:
        data = self.request("/login/qr/key", params={"type": "web"}, no_cache=True)
        body_data = data.get("data") or {}
        key = body_data.get("qrcode") or body_data.get("key") or data.get("qrcode") or ""
        if not key:
            raise ApiError(f"获取登录二维码 Key 失败: {data}")
        return str(key)

    def qr_create(self, key: str) -> Tuple[str, bytes]:
        """Return (login_url, png_bytes)."""
        data = self.request("/login/qr/create", params={"key": key, "qrimg": 1}, no_cache=True)
        body_data = data.get("data") or {}
        url = str(body_data.get("url") or "")
        b64_data = str(body_data.get("base64") or "")
        if not b64_data:
            raise ApiError(f"生成二维码图片失败: {data}")
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        png_bytes = base64.b64decode(b64_data)
        return url, png_bytes

    def qr_check(self, key: str) -> Dict[str, Any]:
        """Check QR login status.

        Returns dict with keys:
            status: 0=expired, 1=waiting scan, 2=waiting confirm, 4=success
            nickname, pic, token, userid, raw
        """
        data = self.request("/login/qr/check", params={"key": key}, no_cache=True)
        d = data.get("data") or {}
        status = _to_int(d.get("status"), -1)
        result = {
            "status": status,
            "nickname": clean_text(d.get("nickname")),
            "pic": format_cover_url(d.get("pic"), 200),
            "token": str(d.get("token") or ""),
            "userid": str(d.get("userid") or ""),
            "raw": data,
        }
        if status == 4 and result["token"] and result["userid"]:
            with self._cookie_lock:
                self.store.config.cookies["token"] = result["token"]
                self.store.config.cookies["userid"] = result["userid"]
                if result["nickname"]:
                    self.store.config.user_info["nickname"] = result["nickname"]
                if result["pic"]:
                    self.store.config.user_info["pic"] = result["pic"]
                self.store.config.user_info["userid"] = result["userid"]
            self.store.save()
        return result

    def refresh_login_token(self) -> bool:
        """Refresh token using /login/token if logged in."""
        if not self.store.config.is_logged_in:
            return False
        token = self.store.config.cookies.get("token", "")
        userid = self.store.config.cookies.get("userid", "")
        try:
            data = self.request("/login/token", params={"token": token, "userid": userid}, no_cache=True)
            d = data.get("data") or {}
            if data.get("status") == 1 and d.get("token"):
                with self._cookie_lock:
                    self.store.config.cookies["token"] = str(d["token"])
                    if d.get("userid"):
                        self.store.config.cookies["userid"] = str(d["userid"])
                    if d.get("t1"):
                        self.store.config.cookies["t1"] = str(d["t1"])
                    if d.get("vip_type") is not None:
                        self.store.config.cookies["vip_type"] = str(d["vip_type"])
                    if d.get("vip_token"):
                        self.store.config.cookies["vip_token"] = str(d["vip_token"])
                self.store.save()
                self._log("登录凭据已自动刷新并保存到本地")
                return True
        except AuthExpiredError:
            raise
        except ApiError as exc:
            self._log(f"刷新登录凭据失败: {exc}")
        return False

    def fetch_user_profile(self) -> Dict[str, Any]:
        """Fetch user detail and concept-edition VIP status."""
        if not self.store.config.is_logged_in:
            return {}
        info = dict(self.store.config.user_info)
        try:
            data = self.request("/user/detail", no_cache=True)
            d = data.get("data") or {}
            if isinstance(d, dict) and d:
                nickname = clean_text(d.get("nickname") or d.get("username") or info.get("nickname"))
                pic = format_cover_url(d.get("pic") or info.get("pic"), 200)
                userid = str(d.get("userid") or self.store.config.cookies.get("userid") or "")
                info.update({
                    "nickname": nickname,
                    "pic": pic,
                    "userid": userid,
                    "signature": clean_text(d.get("descri") or ""),
                    "p_grade": _to_int(d.get("p_grade"), 0),
                })
                self.store.config.user_info = info
        except ApiError as exc:
            self._log(f"获取用户信息失败: {exc}")

        try:
            vip_resp = self.request("/user/vip/detail", no_cache=True)
            vd = vip_resp.get("data") or {}
            if isinstance(vd, dict) and vd:
                self.store.config.vip_info = vd
                # Save vip_type / vip_token if present for song_url requests
                is_vip = _to_int(vd.get("is_vip"), 0)
                vip_type = vd.get("vip_type")
                if vip_type is None and is_vip:
                    vip_type = 6
                if vip_type is not None:
                    with self._cookie_lock:
                        self.store.config.cookies["vip_type"] = str(vip_type)
                busi_vip = vd.get("busi_vip")
                busi_token = busi_vip[0].get("vip_token") if isinstance(busi_vip, list) and busi_vip and isinstance(busi_vip[0], dict) else None
                vip_token = vd.get("vip_token") or busi_token
                if vip_token:
                    with self._cookie_lock:
                        self.store.config.cookies["vip_token"] = str(vip_token)
        except ApiError as exc:
            self._log(f"获取 VIP 信息失败: {exc}")

        self.store.save()
        return self.store.config.user_info

    def logout(self) -> None:
        with self._cookie_lock:
            for key in ("token", "userid", "t1", "vip_type", "vip_token", "auth"):
                self.store.config.cookies.pop(key, None)
            self.store.config.user_info = {}
            self.store.config.vip_info = {}
        self.store.save()

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    def get_user_playlists(self) -> List[Playlist]:
        if not self.store.config.is_logged_in:
            raise ApiError("请先扫码登录酷狗账号")

        userid = str(self.store.config.cookies.get("userid") or "")
        all_items: List[Dict[str, Any]] = []
        page = 1
        pagesize = 100
        while page <= 10:
            data = self.request(
                "/user/playlist",
                params={"page": page, "pagesize": pagesize},
                no_cache=True,
            )
            d = data.get("data") or {}
            items = d.get("info") or d.get("list") or []
            if not isinstance(items, list) or not items:
                break
            all_items.extend(items)
            total = _to_int(d.get("count") or d.get("total"), len(all_items))
            if len(items) < pagesize or len(all_items) >= total:
                break
            page += 1

        playlists: List[Playlist] = []
        seen_ids = set()
        for item in all_items:
            if not isinstance(item, dict):
                continue
            listid = str(item.get("listid") or item.get("list_create_listid") or item.get("id") or "")
            gid = str(item.get("global_collection_id") or "")
            name = clean_text(item.get("name") or item.get("listname"))
            if not name or (not listid and not gid):
                continue
            # Skip non-playlist items (e.g., collected albums/folders if any with type != song list)
            dedup_key = gid or listid
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)

            creator_id = str(item.get("list_create_userid") or item.get("userid") or "")
            is_created = (creator_id == userid) if creator_id and userid else True
            is_default = _to_int(item.get("is_def"), 0) in (1, 2) or (is_created and name == "我喜欢")
            collect_time = next(
                (
                    ts
                    for key in ("collect_time", "collecttime", "add_time", "addtime", "create_time", "list_create_time", "update_time")
                    if (ts := _parse_timestamp_sec(item.get(key))) > 0
                ),
                0,
            )
            pic = format_cover_url(item.get("pic") or item.get("picurl") or item.get("img"), 300)
            playlists.append(
                Playlist(
                    listid=listid,
                    global_collection_id=gid,
                    name=name,
                    count=_to_int(item.get("count") or item.get("songcount"), 0),
                    cover_url=pic,
                    creator=clean_text(item.get("list_create_username") or item.get("username") or ""),
                    creator_id=creator_id,
                    is_created=is_created,
                    is_default=is_default,
                    collect_time=collect_time,
                )
            )

        # Order: created "我喜欢" -> created playlists -> collected playlists;
        # within each group sort by collect/create time descending.
        def _playlist_sort_key(p: Playlist) -> Tuple[int, int]:
            if p.is_created and p.name == "我喜欢":
                group = 0
            elif p.is_created:
                group = 1
            else:
                group = 2
            return (group, -int(p.collect_time or 0))

        playlists.sort(key=_playlist_sort_key)
        return playlists

    def _parse_playlist_track(self, item: Dict[str, Any], source_tag: str = "") -> Optional[Track]:
        if not isinstance(item, dict):
            return None
        audio_info = item.get("audio_info") if isinstance(item.get("audio_info"), dict) else {}
        base = item.get("base") if isinstance(item.get("base"), dict) else {}
        album_info = item.get("albuminfo") or item.get("album_info") or {}
        if not isinstance(album_info, dict):
            album_info = {}
        trans = item.get("trans_param") if isinstance(item.get("trans_param"), dict) else {}
        relate_goods = item.get("relate_goods") if isinstance(item.get("relate_goods"), list) else []

        song_hash = str(
            item.get("hash")
            or audio_info.get("hash")
            or audio_info.get("hash_128")
            or item.get("FileHash")
            or ""
        ).strip()
        if not song_hash:
            return None

        # Extract artist(s)
        singers_list: List[str] = []
        raw_singers = item.get("singerinfo") or item.get("authors") or item.get("Singers") or []
        if isinstance(raw_singers, list):
            for s in raw_singers:
                if isinstance(s, dict):
                    nm = clean_text(s.get("name") or s.get("author_name"))
                    if nm:
                        singers_list.append(nm)
        fallback_artist = clean_text(
            item.get("singername")
            or base.get("author_name")
            or item.get("author_name")
            or "、".join(singers_list)
        )
        raw_title = clean_text(
            base.get("audio_name")
            or item.get("songname")
            or item.get("audio_name")
            or item.get("name")
            or ""
        )
        title, artist = _split_filename_artist_title(raw_title, fallback_artist)
        if not artist and singers_list:
            artist = "、".join(singers_list)
        if not title:
            title = "未知歌曲"
        if not artist:
            artist = "未知歌手"

        # Extract quality hashes & sizes from audio_info / relate_goods / flat keys
        q_hashes: Dict[str, str] = {"128": song_hash}
        q_sizes: Dict[str, int] = {}

        if audio_info:
            for q_key, h_field, s_field in (
                ("128", "hash_128", "filesize_128"),
                ("320", "hash_320", "filesize_320"),
                ("flac", "hash_flac", "filesize_flac"),
                ("high", "hash_high", "filesize_high"),
                ("super", "hash_super", "filesize_super"),
            ):
                hv = str(audio_info.get(h_field) or "").strip()
                if hv:
                    q_hashes[q_key] = hv
                sv = _to_int(audio_info.get(s_field), 0)
                if sv > 0:
                    q_sizes[q_key] = sv
        if item.get("hash_320"):
            q_hashes["320"] = str(item["hash_320"])
        if item.get("hash_flac"):
            q_hashes["flac"] = str(item["hash_flac"])
        if item.get("hash_high"):
            q_hashes["high"] = str(item["hash_high"])
        for rg in relate_goods:
            if not isinstance(rg, dict):
                continue
            rg_hash = str(rg.get("hash") or "").strip()
            rg_size = _to_int(rg.get("size"), 0)
            lvl = _to_int(rg.get("level"), 0)
            q_name = str(rg.get("quality") or "").lower()
            mapped = ""
            if q_name in ("128", "320", "flac", "high", "super", "viper_tape", "viper_clear", "viper_atmos"):
                mapped = q_name
            elif lvl in (1, 2):
                mapped = "128"
            elif lvl == 4:
                mapped = "320"
            elif lvl == 5:
                mapped = "flac"
            elif lvl == 6:
                mapped = "high"
            elif lvl == 7:
                mapped = "super"
            if mapped:
                if rg_hash:
                    q_hashes[mapped] = rg_hash
                if rg_size > 0:
                    q_sizes[mapped] = rg_size

        # Decode available quality flags from trans_param.qualitymap.attr0 (crucial for /playlist/track/all/new
        # which omits relate_goods and per-quality hashes).
        q_flags: set[str] = set()
        qmap = trans.get("qualitymap") if isinstance(trans.get("qualitymap"), dict) else {}
        attr0 = _to_int(qmap.get("attr0"), 0)
        if attr0:
            if attr0 & 0x40:
                q_flags.add("high")
            if attr0 & 0x20:
                q_flags.add("flac")
            if attr0 & 0x10:
                q_flags.add("320")
            if attr0 & 0x04:
                q_flags.add("128")
        if trans.get("ogg_320_hash") or _to_int(trans.get("ogg_320_filesize"), 0) > 0:
            q_flags.add("320")

        cover = format_cover_url(
            item.get("cover")
            or trans.get("union_cover")
            or album_info.get("cover")
            or album_info.get("sizable_cover")
            or item.get("sizable_cover"),
            500,
        )
        album_name = clean_text(album_info.get("name") or album_info.get("album_name") or item.get("album_name") or item.get("remark") or "")
        album_id = _to_int(base.get("album_id") or item.get("album_id") or album_info.get("id") or album_info.get("album_id"), 0)
        album_audio_id = _to_int(base.get("album_audio_id") or item.get("mixsongid") or item.get("album_audio_id") or item.get("audio_id"), 0)
        duration = _normalize_duration_sec(audio_info.get("duration") or item.get("timelen") or item.get("duration") or 0)
        publish_date = clean_text(item.get("publish_date") or album_info.get("publish_date") or "")

        fileid = _to_int(item.get("fileid") or item.get("file_id") or base.get("fileid"), 0)

        return Track(
            hash=song_hash,
            title=title,
            artist=artist,
            album=album_name,
            album_id=album_id,
            album_audio_id=album_audio_id,
            duration_sec=duration,
            cover_url=cover,
            publish_date=publish_date,
            language=clean_text(trans.get("language") or ""),
            quality_hashes=q_hashes,
            quality_sizes=q_sizes,
            quality_flags=q_flags,
            privilege=_to_int(item.get("privilege"), 0),
            collect_time=_to_int(item.get("collecttime") or item.get("addtime") or item.get("add_time"), 0),
            fileid=fileid,
            source_tag=source_tag,
        )

    def get_playlist_tracks_page(
        self,
        playlist: Playlist,
        page: int = 1,
        pagesize: int = 100,
        endpoint: str = "",
        no_cache: bool = False,
    ) -> Tuple[List[Track], int, bool, str]:
        """Fetch a single page of tracks from a playlist.

        Returns (tracks, total, has_more, used_endpoint).
        used_endpoint is 'all' (/playlist/track/all) or 'new' (/playlist/track/all/new).
        """
        errors: List[str] = []

        order: List[str] = []
        if endpoint in ("all", "new"):
            order = [endpoint]
        else:
            # Prefer /playlist/track/all/new: faster AND returns 100% of tracks without drops
            if playlist.listid:
                order.append("new")
            if playlist.global_collection_id:
                order.append("all")

        for ep in order:
            try:
                if ep == "all":
                    data = self.request(
                        "/playlist/track/all",
                        params={"id": playlist.global_collection_id, "page": page, "pagesize": pagesize},
                        no_cache=no_cache,
                    )
                    d = data.get("data") or {}
                    items = d.get("songs") or d.get("info") or []
                else:
                    data = self.request(
                        "/playlist/track/all/new",
                        params={"listid": playlist.listid, "page": page, "pagesize": pagesize},
                        no_cache=no_cache,
                    )
                    d = data.get("data") or {}
                    items = d.get("songs") or d.get("info") or d.get("list") or []

                if not isinstance(items, list):
                    items = []
                tracks: List[Track] = []
                for it in items:
                    tr = self._parse_playlist_track(it, source_tag=playlist.name)
                    if tr:
                        tracks.append(tr)

                total = _to_int(d.get("count") or d.get("total") or playlist.count, 0)
                if items or page > 1 or ep == order[-1]:
                    loaded_so_far = (page - 1) * pagesize + len(items)
                    has_more = len(items) >= pagesize and (total == 0 or loaded_so_far < total)
                    return tracks, total, has_more, ep
            except ApiError as exc:
                errors.append(str(exc))

        if errors:
            raise ApiError("获取歌单歌曲失败: " + " | ".join(errors))
        return [], playlist.count, False, endpoint or "all"

    def get_playlist_tracks(self, playlist: Playlist, max_pages: int = 20, no_cache: bool = True) -> List[Track]:
        """Fetch all tracks in a playlist once, using parallel 300-track pages.

        Defaults to no_cache=True so refreshes bypass KuGouMusicApi's 2-minute apicache
        after add/delete/upgrade operations (MainWindow maintains its own in-memory cache).
        """
        import math
        from concurrent.futures import ThreadPoolExecutor

        pagesize = 300
        # When playlist.count is known upfront, fire all pages in parallel immediately (no serial page-1 wait)
        if playlist.count > pagesize:
            num_pages = min(max_pages, max(1, math.ceil(playlist.count / pagesize)))
            pref_ep = "new" if playlist.listid else "all"

            def _fetch_ep(pg: int, ep_name: str) -> Tuple[int, List[Track]]:
                batch, _t, _hm, _used = self.get_playlist_tracks_page(
                    playlist, page=pg, pagesize=pagesize, endpoint=ep_name, no_cache=no_cache
                )
                return pg, batch

            try:
                results: Dict[int, List[Track]] = {}
                with ThreadPoolExecutor(max_workers=min(4, num_pages)) as pool:
                    for pg, batch in pool.map(lambda p: _fetch_ep(p, pref_ep), range(1, num_pages + 1)):
                        results[pg] = batch
                all_tracks: List[Track] = []
                for pg in range(1, num_pages + 1):
                    all_tracks.extend(results.get(pg, []))
                if all_tracks:
                    if any(t.collect_time > 0 for t in all_tracks):
                        all_tracks.sort(key=lambda t: t.collect_time, reverse=True)
                    return all_tracks
            except ApiError:
                # Fall through to sequential auto-fallback below
                pass

        first_tracks, total, has_more, ep = self.get_playlist_tracks_page(
            playlist, page=1, pagesize=pagesize, endpoint="", no_cache=no_cache
        )
        if not first_tracks or not has_more:
            if any(t.collect_time > 0 for t in first_tracks):
                first_tracks.sort(key=lambda t: t.collect_time, reverse=True)
            return first_tracks

        est_total = max(total or 0, playlist.count or 0, len(first_tracks))
        num_pages = min(max_pages, max(1, math.ceil(est_total / pagesize)))
        if num_pages <= 1:
            if any(t.collect_time > 0 for t in first_tracks):
                first_tracks.sort(key=lambda t: t.collect_time, reverse=True)
            return first_tracks

        results = {1: first_tracks}
        remaining_pages = list(range(2, num_pages + 1))

        def _fetch(pg: int) -> Tuple[int, List[Track]]:
            batch, _t, _hm, _ep = self.get_playlist_tracks_page(
                playlist, page=pg, pagesize=pagesize, endpoint=ep, no_cache=no_cache
            )
            return pg, batch

        with ThreadPoolExecutor(max_workers=min(4, len(remaining_pages))) as pool:
            for pg, batch in pool.map(_fetch, remaining_pages):
                results[pg] = batch

        all_tracks = []
        for pg in range(1, num_pages + 1):
            all_tracks.extend(results.get(pg, []))
        if any(t.collect_time > 0 for t in all_tracks):
            all_tracks.sort(key=lambda t: t.collect_time, reverse=True)
        return all_tracks

    @staticmethod
    def _clean_playlist_track_field(text: str) -> str:
        # /playlist/tracks/add splits entries on "," and fields on "|" without escaping.
        return clean_text(text).replace(",", "，").replace("|", "｜")

    @staticmethod
    def _extract_playlist_mutation_error(resp: Dict[str, Any]) -> Optional[str]:
        """Return error message if a playlist add/del response indicates failure at top-level or nested data."""
        for obj in (resp, resp.get("data") if isinstance(resp.get("data"), dict) else None):
            if not isinstance(obj, dict):
                continue
            err_code_raw = obj.get("error_code")
            if err_code_raw is None:
                err_code_raw = obj.get("errcode")
            err_code = _to_int(err_code_raw, 0)
            status = obj.get("status")
            if status == 0 or err_code != 0:
                return str(
                    obj.get("error_msg")
                    or obj.get("errmsg")
                    or obj.get("error")
                    or f"status={status}, err={err_code}"
                )
        return None

    def add_tracks_to_playlist(
        self,
        listid: str,
        tracks: List[Track],
        chunk_size: int = 50,
    ) -> Tuple[int, List[str]]:
        """Batch add tracks to a user playlist via /playlist/tracks/add.

        Returns (succeeded_count, error_messages).
        """
        if not self.store.config.is_logged_in:
            raise ApiError("请先扫码登录酷狗账号")
        target_listid = str(listid or "").strip()
        if not target_listid:
            raise ApiError("缺少目标歌单 listid")
        if not tracks:
            return 0, []

        listid_payload: Any = int(target_listid) if target_listid.isdigit() else target_listid
        succeeded = 0
        errors: List[str] = []
        step = max(1, int(chunk_size))
        for i in range(0, len(tracks), step):
            batch = tracks[i : i + step]
            entries: List[str] = []
            for tr in batch:
                if not tr.hash:
                    continue
                display_name = f"{tr.artist} - {tr.title}" if tr.artist else tr.title
                safe_name = self._clean_playlist_track_field(display_name) or "未知歌曲"
                entries.append(f"{safe_name}|{tr.hash}|{int(tr.album_id or 0)}|{int(tr.album_audio_id or 0)}")
            if not entries:
                continue
            try:
                resp = self.request(
                    "/playlist/tracks/add",
                    method="POST",
                    json_body={"listid": listid_payload, "data": ",".join(entries)},
                    no_cache=True,
                    timeout=25,
                )
                err_msg = self._extract_playlist_mutation_error(resp)
                if err_msg:
                    errors.append(f"第 {i // step + 1} 批添加失败: {err_msg}")
                else:
                    succeeded += len(entries)
            except AuthExpiredError:
                raise
            except ApiError as exc:
                errors.append(f"第 {i // step + 1} 批添加失败: {exc}")
        return succeeded, errors

    def remove_tracks_from_playlist(
        self,
        listid: str,
        fileids: List[int],
        chunk_size: int = 50,
    ) -> Tuple[int, List[str]]:
        """Batch remove tracks from a user playlist via /playlist/tracks/del.

        Returns (succeeded_count, error_messages).
        """
        if not self.store.config.is_logged_in:
            raise ApiError("请先扫码登录酷狗账号")
        target_listid = str(listid or "").strip()
        if not target_listid:
            raise ApiError("缺少目标歌单 listid")
        valid_ids = [int(fid) for fid in fileids if int(fid) > 0]
        if not valid_ids:
            return 0, []

        listid_payload: Any = int(target_listid) if target_listid.isdigit() else target_listid
        succeeded = 0
        errors: List[str] = []
        step = max(1, int(chunk_size))
        for i in range(0, len(valid_ids), step):
            batch = valid_ids[i : i + step]
            try:
                resp = self.request(
                    "/playlist/tracks/del",
                    method="POST",
                    json_body={"listid": listid_payload, "fileids": ",".join(str(x) for x in batch)},
                    no_cache=True,
                    timeout=25,
                )
                err_msg = self._extract_playlist_mutation_error(resp)
                if err_msg:
                    errors.append(f"第 {i // step + 1} 批移除失败: {err_msg}")
                else:
                    succeeded += len(batch)
            except AuthExpiredError:
                raise
            except ApiError as exc:
                errors.append(f"第 {i // step + 1} 批移除失败: {exc}")
        return succeeded, errors

    # ------------------------------------------------------------------
    # Search (Songs & Albums)
    # ------------------------------------------------------------------

    def search_songs(self, keywords: str, page: int = 1, pagesize: int = 30) -> Tuple[List[Track], int]:
        kw = keywords.strip()
        if not kw:
            return [], 0
        data = self.request(
            "/search",
            params={"keywords": kw, "type": "song", "page": page, "pagesize": pagesize},
            no_cache=False,
        )
        d = data.get("data") or {}
        lists = d.get("lists") or d.get("info") or []
        total = _to_int(d.get("total"), len(lists))

        tracks: List[Track] = []
        for item in lists:
            if not isinstance(item, dict):
                continue
            song_hash = str(item.get("FileHash") or item.get("hash") or "").strip()
            if not song_hash:
                continue
            singers_list: List[str] = []
            if isinstance(item.get("Singers"), list):
                for s in item["Singers"]:
                    if isinstance(s, dict) and s.get("name"):
                        singers_list.append(clean_text(s["name"]))
            artist = clean_text(item.get("SingerName") or "、".join(singers_list) or "未知歌手")
            title = clean_text(item.get("OriSongName") or item.get("SongName") or "未知歌曲")
            suffix = clean_text(item.get("Suffix") or "")
            if suffix and suffix not in title:
                title = f"{title} {suffix}".strip()

            trans = item.get("trans_param") if isinstance(item.get("trans_param"), dict) else {}
            q_hashes = {"128": song_hash}
            q_sizes = {}
            base_sz = _to_int(item.get("FileSize"), 0)
            if base_sz > 0:
                q_sizes["128"] = base_sz
            for q_key, h_k, s_k in (
                ("320", "HQFileHash", "HQFileSize"),
                ("flac", "SQFileHash", "SQFileSize"),
                ("high", "ResFileHash", "ResFileSize"),
                ("super", "SuperFileHash", "SuperFileSize"),
            ):
                hv = str(item.get(h_k) or "").strip()
                if hv:
                    q_hashes[q_key] = hv
                sv = _to_int(item.get(s_k), 0)
                if sv > 0:
                    q_sizes[q_key] = sv

            tracks.append(
                Track(
                    hash=song_hash,
                    title=title,
                    artist=artist,
                    album=clean_text(item.get("AlbumName") or ""),
                    album_id=_to_int(item.get("AlbumID"), 0),
                    album_audio_id=_to_int(item.get("MixSongID") or item.get("ID") or item.get("Audioid"), 0),
                    duration_sec=_normalize_duration_sec(item.get("Duration") or 0),
                    cover_url=format_cover_url(item.get("Image") or trans.get("union_cover") or item.get("AlbumImage"), 500),
                    publish_date=clean_text(item.get("PublishDate") or item.get("PublishTime") or ""),
                    language=clean_text(trans.get("language") or ""),
                    quality_hashes=q_hashes,
                    quality_sizes=q_sizes,
                    privilege=_to_int(item.get("Privilege"), 0),
                    source_tag=f"搜索:{kw}",
                )
            )
        return tracks, total

    def search_albums(self, keywords: str, page: int = 1, pagesize: int = 20) -> Tuple[List[Album], int]:
        kw = keywords.strip()
        if not kw:
            return [], 0
        data = self.request(
            "/search",
            params={"keywords": kw, "type": "album", "page": page, "pagesize": pagesize},
            no_cache=False,
        )
        d = data.get("data") or {}
        lists = d.get("lists") or []
        total = _to_int(d.get("total"), len(lists))

        albums: List[Album] = []
        for item in lists:
            if not isinstance(item, dict):
                continue
            aid = _to_int(item.get("albumid") or item.get("album_id"), 0)
            if aid <= 0:
                continue
            albums.append(
                Album(
                    album_id=aid,
                    name=clean_text(item.get("albumname") or item.get("album_name") or "未知专辑"),
                    artist=clean_text(item.get("singer") or item.get("author_name") or "未知歌手"),
                    publish_date=clean_text(item.get("publish_time") or item.get("publish_date") or ""),
                    song_count=_to_int(item.get("songcount"), 0),
                    cover_url=format_cover_url(item.get("img") or item.get("sizable_cover"), 500),
                    language=clean_text(item.get("language") or ""),
                    company=clean_text(item.get("company") or ""),
                    intro=clean_text(item.get("intro") or ""),
                )
            )
        return albums, total

    def get_album_tracks(self, album_id: int, album_hint: Optional[Album] = None) -> Tuple[Album, List[Track]]:
        """Fetch full album info and all tracks via /album/audios."""
        tracks: List[Track] = []
        album_obj = album_hint or Album(album_id=album_id, name="", artist="")

        page = 1
        pagesize = 50
        while page <= 20:
            data = self.request(
                "/album/audios",
                params={"id": album_id, "page": page, "pagesize": pagesize},
                no_cache=False,
            )
            d = data.get("data") or {}
            a_info = d.get("album_info") or {}
            if isinstance(a_info, dict) and a_info and page == 1:
                album_obj = Album(
                    album_id=_to_int(a_info.get("album_id"), album_id),
                    name=clean_text(a_info.get("album_name") or album_obj.name or "未知专辑"),
                    artist=clean_text(a_info.get("author_name") or album_obj.artist or "未知歌手"),
                    publish_date=clean_text(a_info.get("publish_date") or album_obj.publish_date),
                    song_count=_to_int((d.get("song_data") or {}).get("total"), album_obj.song_count),
                    cover_url=format_cover_url(a_info.get("sizable_cover") or album_obj.cover_url, 500),
                    language=clean_text(a_info.get("language") or album_obj.language),
                    company=clean_text(a_info.get("publish_company") or album_obj.company),
                    intro=clean_text(a_info.get("intro") or album_obj.intro),
                )

            song_data = d.get("song_data") or {}
            song_list = song_data.get("song_list") or []
            total = _to_int(song_data.get("total"), 0)
            if not isinstance(song_list, list) or not song_list:
                break

            for idx, item in enumerate(song_list, start=len(tracks) + 1):
                if not isinstance(item, dict):
                    continue
                audio_info = item.get("audio_info") or {}
                base = item.get("base") or {}
                ext = item.get("extend") or {}
                trans = item.get("trans_param") or {}
                al_info = item.get("album_info") or {}
                song_hash = str(audio_info.get("hash") or audio_info.get("hash_128") or "").strip()
                if not song_hash:
                    continue

                authors = item.get("authors") or []
                artist = clean_text(
                    base.get("author_name")
                    or "、".join(clean_text(a.get("author_name")) for a in authors if isinstance(a, dict) and a.get("author_name"))
                    or album_obj.artist
                    or "未知歌手"
                )
                title = clean_text(base.get("audio_name") or "未知歌曲")

                q_hashes = {"128": song_hash}
                q_sizes = {}
                for q_key, h_k, s_k in (
                    ("128", "hash_128", "filesize_128"),
                    ("320", "hash_320", "filesize_320"),
                    ("flac", "hash_flac", "filesize_flac"),
                    ("high", "hash_high", "filesize_high"),
                    ("super", "hash_super", "filesize_super"),
                ):
                    hv = str(audio_info.get(h_k) or "").strip()
                    if hv:
                        q_hashes[q_key] = hv
                    sv = _to_int(audio_info.get(s_k), 0)
                    if sv > 0:
                        q_sizes[q_key] = sv

                tracks.append(
                    Track(
                        hash=song_hash,
                        title=title,
                        artist=artist,
                        album=clean_text(al_info.get("album_name") or album_obj.name),
                        album_id=_to_int(base.get("album_id"), album_obj.album_id),
                        album_audio_id=_to_int(base.get("album_audio_id"), 0),
                        duration_sec=_normalize_duration_sec(audio_info.get("duration") or 0),
                        cover_url=format_cover_url(trans.get("union_cover") or al_info.get("cover") or album_obj.cover_url, 500),
                        track_number=_to_int(ext.get("sort"), idx),
                        disc_number=_to_int(ext.get("disc"), 1),
                        publish_date=album_obj.publish_date,
                        language=clean_text(trans.get("language") or album_obj.language),
                        quality_hashes=q_hashes,
                        quality_sizes=q_sizes,
                        privilege=_to_int((item.get("copyright") or {}).get("privilege"), 0),
                        source_tag=f"专辑:{album_obj.name}",
                    )
                )

            if len(song_list) < pagesize or (total > 0 and len(tracks) >= total):
                break
            page += 1

        if album_obj.song_count == 0:
            album_obj.song_count = len(tracks)
        return album_obj, tracks

    # ------------------------------------------------------------------
    # Song URL (listen/play endpoint /song/url)
    # ------------------------------------------------------------------

    def get_song_url(
        self,
        track: Track,
        quality: str = "flac",
        free_part: bool = False,
    ) -> Dict[str, Any]:
        """Call /song/url (behavior=play) to obtain direct playable audio URL(s).

        Returns dict:
            {
              "urls": [...],
              "ext": "flac" | "mp3" | "ogg" | ...,
              "file_size": int,
              "bitrate": int,
              "time_length": int (sec),
              "is_preview": bool,
              "quality": str,
              "raw": dict,
            }
        """
        self.ensure_device_registered()

        # Try base hash first (standard /v5/url behavior); if empty and a quality-specific hash differs, retry with it.
        candidate_hashes = [track.hash]
        q_specific = track.quality_hashes.get(quality)
        if q_specific and q_specific.lower() != track.hash.lower():
            candidate_hashes.append(q_specific)

        last_data: Dict[str, Any] = {}
        dfid_refreshed = False
        for h in candidate_hashes:
            params: Dict[str, Any] = {
                "hash": h,
                "quality": quality,
                "album_id": track.album_id or 0,
                "album_audio_id": track.album_audio_id or 0,
            }
            if free_part:
                params["free_part"] = 1

            try:
                data = self.request("/song/url", params=params, no_cache=True, timeout=25)
            except VerificationRequiredError:
                if dfid_refreshed:
                    raise
                dfid_refreshed = True
                self._log("检测到接口要求验证，正在重新注册设备指纹 (dfid) 并重试一次...")
                self.ensure_device_registered(force=True)
                data = self.request("/song/url", params=params, no_cache=True, timeout=25)
            last_data = data

            # Fallback for proxies returning HTTP 200 with a verification message in body
            err_msg = str(data.get("error_msg") or data.get("errmsg") or data.get("error") or "")
            if _is_verify_required_message(err_msg) and not dfid_refreshed:
                dfid_refreshed = True
                self._log("检测到接口要求验证，正在重新注册设备指纹 (dfid) 并重试一次...")
                self.ensure_device_registered(force=True)
                data = self.request("/song/url", params=params, no_cache=True, timeout=25)
                last_data = data

            urls: List[str] = []
            raw_url = data.get("url")
            if isinstance(raw_url, list):
                urls.extend(str(u) for u in raw_url if u)
            elif isinstance(raw_url, str) and raw_url.strip():
                urls.append(raw_url.strip())

            raw_backup = data.get("backupUrl") or data.get("backup_url")
            if isinstance(raw_backup, list):
                urls.extend(str(u) for u in raw_backup if u and str(u) not in urls)
            elif isinstance(raw_backup, str) and raw_backup.strip() and raw_backup.strip() not in urls:
                urls.append(raw_backup.strip())

            # Some wrapper responses nest under data
            if not urls and isinstance(data.get("data"), dict):
                inner = data["data"]
                iu = inner.get("url") or inner.get("play_url")
                if isinstance(iu, list):
                    urls.extend(str(u) for u in iu if u)
                elif isinstance(iu, str) and iu.strip():
                    urls.append(iu.strip())

            if urls:
                ext = str(data.get("extName") or data.get("ext") or "").strip().lower().lstrip(".")
                file_size = _to_int(data.get("fileSize") or data.get("filesize"), 0)
                bitrate = _to_int(data.get("bitRate") or data.get("bitrate"), 0)
                raw_time = _to_int(data.get("timeLength") or data.get("timelength"), 0)
                time_sec = _normalize_duration_sec(raw_time)
                is_hash_backup = _to_int(data.get("is_hash_backup"), 0) == 1

                # Infer actual returned quality (KuGou /v5/url silently returns 128k mp3 with is_hash_backup=1
                # when a requested higher quality like high/flac does not exist for the track).
                actual_quality = quality
                avg_kbps = 0.0
                if file_size > 0 and time_sec > 0:
                    avg_kbps = (file_size * 8) / time_sec / 1000.0
                if ext in ("mp3", "ogg"):
                    if bitrate >= 256000 or (bitrate == 0 and avg_kbps >= 240):
                        actual_quality = "320"
                    elif bitrate > 0 or avg_kbps > 0:
                        actual_quality = "128"
                elif ext == "flac" and quality in ("viper_tape", "viper_atmos", "viper_clear", "high") and is_hash_backup:
                    actual_quality = "flac"

                # Detect preview / audition clip accurately using response flags & duration
                is_preview = False
                if _to_int(data.get("free_part"), 0) == 1:
                    is_preview = True
                elif track.duration_sec >= 90 and 0 < time_sec <= 65 and time_sec < track.duration_sec * 0.6:
                    is_preview = True
                elif track.duration_sec >= 90 and file_size > 0 and file_size < 550_000:
                    is_preview = True

                return {
                    "urls": urls,
                    "ext": ext,
                    "file_size": file_size,
                    "bitrate": bitrate,
                    "time_length": time_sec,
                    "is_preview": is_preview,
                    "is_hash_backup": is_hash_backup,
                    "quality": quality,
                    "actual_quality": actual_quality,
                    "raw": data,
                }

        status_code = last_data.get("status")
        msg = last_data.get("error_msg") or last_data.get("errmsg") or last_data.get("error") or ""
        if not msg:
            msg = f"未获取到播放地址 (status={status_code}, quality={quality})"
        raise ApiError(msg, payload=last_data)

    # ------------------------------------------------------------------
    # Lyrics & Cover Helpers
    # ------------------------------------------------------------------

    def fetch_lyrics_lrc(self, track: Track) -> str:
        """Search and download plain LRC lyrics if available."""
        try:
            s_data = self.request(
                "/search/lyric",
                params={
                    "keywords": f"{track.artist} - {track.title}",
                    "hash": track.hash,
                    "album_audio_id": track.album_audio_id or 0,
                    "duration": (track.duration_sec * 1000) if track.duration_sec > 0 else 0,
                },
                no_cache=False,
                timeout=12,
            )
            candidates = s_data.get("candidates") or (s_data.get("data") or {}).get("candidates") or []
            if not isinstance(candidates, list) or not candidates:
                return ""
            best = candidates[0]
            lid = best.get("id")
            accesskey = best.get("accesskey")
            if not lid or not accesskey:
                return ""
            l_data = self.request(
                "/lyric",
                params={"id": lid, "accesskey": accesskey, "fmt": "lrc", "decode": "true"},
                no_cache=False,
                timeout=12,
            )
            content = l_data.get("decodeContent") or (l_data.get("data") or {}).get("decodeContent") or ""
            if not content:
                b64 = l_data.get("content") or (l_data.get("data") or {}).get("content") or ""
                if b64:
                    content = base64.b64decode(b64).decode("utf-8", errors="replace")
            return str(content).strip()
        except Exception:
            return ""

    def download_bytes(self, url: str, timeout: int = 12) -> Optional[bytes]:
        if not url:
            return None
        try:
            sess = self._get_session()
            resp = sess.get(url, headers={"User-Agent": self.USER_AGENT}, timeout=timeout)
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception:
            pass
        return None
