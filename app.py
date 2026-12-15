#!/usr/bin/env python3
"""Svidious - a tiny, old-Invidious-like YouTube frontend.

Design goals (the whole point of this project):
  * Python 3.9+ standard library only. No web framework, no database,
    no account system, no transcoding, no JavaScript required.
  * yt-dlp is the only external runtime dependency; it does the hard
    work of talking to YouTube. Keep it updated (YouTube changes often).
  * Small enough to run on a weak home server / VPS next to other things.

This is original code written for personal / LAN use. It is not
affiliated with YouTube, Google, or the Invidious project.
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# Constants / validation
# --------------------------------------------------------------------------

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")

COOKIE_NAME = "svidious_subs"
MAX_SUBSCRIPTIONS = 50
MAX_QUERY_LENGTH = 200
USER_AGENT = "Svidious/0.1 (+personal use)"


def is_valid_video_id(value: object) -> bool:
    return isinstance(value, str) and bool(VIDEO_ID_RE.match(value))


def is_valid_channel_id(value: object) -> bool:
    return isinstance(value, str) and bool(CHANNEL_ID_RE.match(value))


def is_valid_format_id(value: object) -> bool:
    return isinstance(value, str) and bool(FORMAT_ID_RE.match(value))


def esc(value: object) -> str:
    """Escape anything for HTML text or attribute context."""
    return html.escape("" if value is None else str(value), quote=True)


class AppError(Exception):
    """An error that maps cleanly onto a friendly Japanese error page."""

    def __init__(self, status: int, title: str, message: str):
        super().__init__(message)
        self.status = status
        self.title = title
        self.message = message


# --------------------------------------------------------------------------
# Configuration (environment variables only; no config file needed)
# --------------------------------------------------------------------------

def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"環境変数 {name} は整数で指定してください: {raw!r}")
    return max(lo, min(hi, value))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    host: str = "127.0.0.1"          # set HOST=0.0.0.0 to expose on LAN
    port: int = 8080
    max_height: int = 720            # progressive formats only (see README)
    cache_ttl: int = 300             # seconds
    cache_max_entries: int = 128
    search_results: int = 20
    ytdlp_bin: str = "yt-dlp"
    ytdlp_cookies: str = ""          # optional cookies.txt path
    # Fallback player clients tried (in order) when watch extraction is
    # blocked or yields no playable format. Datacenter IPs often get 403
    # on the default client while another client still works.
    ytdlp_player_clients: list = field(
        default_factory=lambda: ["tv", "android_vr", "web_embedded", "ios"])
    ytdlp_extra_args: list = field(default_factory=list)  # pass-through
    ytdlp_timeout: int = 30          # seconds per yt-dlp run
    max_concurrent_ytdlp: int = 2    # protect a weak server
    proxy_stream: bool = True        # PROXY_STREAM=0 -> redirect instead
    cookie_secure: bool = False      # set 1 when behind HTTPS
    verbose: bool = False
    # Internal/testing hooks (not read from the environment):
    extra_allowed_stream_hosts: frozenset = frozenset()
    rss_base_url: str = "https://www.youtube.com/feeds/videos.xml"

    @classmethod
    def from_env(cls) -> "Config":
        extra_raw = os.environ.get("YTDLP_EXTRA_ARGS", "")
        try:
            extra = shlex.split(extra_raw)
        except ValueError as exc:
            raise SystemExit(f"YTDLP_EXTRA_ARGS を解析できません: {exc}")
        # Render sets RENDER=true and injects PORT; bind publicly there
        # even if HOST was not configured.
        on_render = os.environ.get("RENDER", "").strip().lower() == "true"
        clients_raw = os.environ.get("YTDLP_PLAYER_CLIENTS")
        if clients_raw is None:
            clients = ["tv", "android_vr", "web_embedded", "ios"]
        else:
            clients = [c.strip() for c in clients_raw.split(",")
                       if re.fullmatch(r"[a-z0-9_]+", c.strip())]
        return cls(
            host=os.environ.get("HOST", "0.0.0.0" if on_render else "127.0.0.1"),
            port=_env_int("PORT", 8080, 1, 65535),
            max_height=_env_int("MAX_HEIGHT", 720, 144, 4320),
            cache_ttl=_env_int("CACHE_TTL", 300, 0, 86400),
            cache_max_entries=_env_int("CACHE_MAX_ENTRIES", 128, 1, 10000),
            search_results=_env_int("SEARCH_RESULTS", 20, 1, 50),
            ytdlp_bin=os.environ.get("YTDLP_BIN", "yt-dlp"),
            ytdlp_cookies=os.environ.get("YTDLP_COOKIES", ""),
            ytdlp_player_clients=clients,
            ytdlp_extra_args=extra,
            ytdlp_timeout=_env_int("YTDLP_TIMEOUT", 30, 5, 300),
            max_concurrent_ytdlp=_env_int("MAX_CONCURRENT_YTDLP", 2, 1, 16),
            proxy_stream=_env_bool("PROXY_STREAM", True),
            cookie_secure=_env_bool("COOKIE_SECURE", on_render),
            verbose=_env_bool("VERBOSE", False),
        )


# --------------------------------------------------------------------------
# Bounded in-memory TTL cache (no database, ever)
# --------------------------------------------------------------------------

class TTLCache:
    def __init__(self, ttl: int, max_entries: int):
        self.ttl = ttl
        self.max_entries = max_entries
        self._data: "OrderedDict[object, tuple[float, object]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        if self.ttl <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires, value = item
            if expires <= now:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key, value) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            self._data[key] = (time.monotonic() + self.ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def delete(self, key) -> None:
        with self._lock:
            self._data.pop(key, None)


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def format_duration(seconds) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total < 0:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_views(count) -> str:
    try:
        n = int(count)
    except (TypeError, ValueError):
        return ""
    if n >= 100_000_000:
        text = f"{n / 100_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{text}億回視聴"
    if n >= 10_000:
        text = f"{n / 10_000:.1f}".rstrip("0").rstrip(".")
        return f"{text}万回視聴"
    return f"{n:,}回視聴"


def format_upload_date(value) -> str:
    """yt-dlp gives YYYYMMDD; RSS gives ISO-8601. Render YYYY/MM/DD."""
    if not value:
        return ""
    text = str(value)
    if re.fullmatch(r"\d{8}", text):
        return f"{text[0:4]}/{text[4:6]}/{text[6:8]}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return ""


def _timestamp_to_date(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y/%m/%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


# --------------------------------------------------------------------------
# yt-dlp output parsing (pure functions; easy to unit-test)
# --------------------------------------------------------------------------

def normalize_entry(entry) -> dict | None:
    """Normalize one flat-playlist entry (search / channel) or return None."""
    if not isinstance(entry, dict):
        return None
    video_id = entry.get("id")
    if not is_valid_video_id(video_id):
        return None
    channel_id = entry.get("channel_id") or entry.get("uploader_id")
    date = format_upload_date(entry.get("upload_date"))
    if not date and entry.get("timestamp"):
        date = _timestamp_to_date(entry.get("timestamp"))
    return {
        "id": video_id,
        "title": entry.get("title") or "(タイトル不明)",
        "channel": entry.get("channel") or entry.get("uploader") or "",
        "channel_id": channel_id if is_valid_channel_id(channel_id) else "",
        "duration": entry.get("duration"),
        "view_count": entry.get("view_count"),
        "date": date,
        "is_live": bool(entry.get("is_live") or entry.get("live_status") == "is_live"),
    }


def parse_entries(data) -> list:
    entries = []
    if isinstance(data, dict):
        for raw in data.get("entries") or []:
            item = normalize_entry(raw)
            if item:
                entries.append(item)
    return entries


def _normalize_format(fmt) -> dict | None:
    if not isinstance(fmt, dict):
        return None
    format_id = str(fmt.get("format_id") or "")
    url = fmt.get("url")
    if not is_valid_format_id(format_id) or not isinstance(url, str) or not url:
        return None
    headers = fmt.get("http_headers") or {}
    if not isinstance(headers, dict):
        headers = {}
    # Only forward a small, safe subset of headers upstream.
    safe_headers = {
        k: str(v) for k, v in headers.items()
        if isinstance(k, str) and k.lower() in ("user-agent", "accept-language")
    }
    height = fmt.get("height")
    try:
        height = int(height) if height else None
    except (TypeError, ValueError):
        height = None
    return {
        "format_id": format_id,
        "url": url,
        "ext": str(fmt.get("ext") or ""),
        "height": height,
        "width": fmt.get("width"),
        "fps": fmt.get("fps"),
        "tbr": fmt.get("tbr"),
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
        "vcodec": fmt.get("vcodec"),
        "acodec": fmt.get("acodec"),
        "http_headers": safe_headers,
    }


def select_progressive_formats(formats, max_height: int) -> list:
    """Pick formats a plain <video> tag can play: audio+video in one file.

    Higher qualities on YouTube are normally DASH (separate audio and
    video streams that a player must mux in JS). Supporting that would
    need a JS player and much more bandwidth/CPU, so it is deliberately
    out of scope for lightness. In practice progressive usually means
    up to 720p (format 22) / 360p (format 18).
    """
    picked = []
    seen_ids = set()
    for raw in formats or []:
        fmt = _normalize_format(raw)
        if fmt is None or fmt["format_id"] in seen_ids:
            continue
        seen_ids.add(fmt["format_id"])
        if not fmt["vcodec"] or fmt["vcodec"] == "none":
            continue
        if not fmt["acodec"] or fmt["acodec"] == "none":
            continue
        if fmt["height"] is not None and fmt["height"] > max_height:
            continue
        picked.append(fmt)

    def sort_key(fmt):
        return (
            fmt["height"] or 0,
            1 if fmt["ext"] == "mp4" else 0,
            fmt["tbr"] or 0,
        )

    picked.sort(key=sort_key, reverse=True)
    # Keep only the best format per (height, ext) so the quality list
    # stays short and readable.
    deduped = []
    seen_keys = set()
    for fmt in picked:
        key = (fmt["height"], fmt["ext"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(fmt)
    return deduped


def parse_watch_metadata(data, requested_id: str, max_height: int) -> dict:
    if not isinstance(data, dict):
        raise AppError(502, "動画情報を取得できませんでした",
                       "yt-dlp の出力形式が想定と違いました。yt-dlp を更新してみてください。")
    video_id = data.get("id") if is_valid_video_id(data.get("id")) else requested_id
    channel_id = data.get("channel_id") or data.get("uploader_id")
    all_formats = {}
    for raw in data.get("formats") or []:
        fmt = _normalize_format(raw)
        if fmt:
            all_formats[fmt["format_id"]] = fmt
    return {
        "id": video_id,
        "title": data.get("title") or "(タイトル不明)",
        "channel": data.get("channel") or data.get("uploader") or "",
        "channel_id": channel_id if is_valid_channel_id(channel_id) else "",
        "view_count": data.get("view_count"),
        "date": format_upload_date(data.get("upload_date")),
        "duration": data.get("duration"),
        "description": data.get("description") or "",
        "is_live": bool(data.get("is_live")),
        "formats": select_progressive_formats(data.get("formats"), max_height),
        # Every format yt-dlp reported, keyed by id. /stream only ever
        # proxies URLs found here -- never a URL supplied by the client.
        "all_formats": all_formats,
    }


# --------------------------------------------------------------------------
# RSS parsing (subscriptions feed; no API key, no account)
# --------------------------------------------------------------------------

_ATOM = "{http://www.w3.org/2005/Atom}"
_YT = "{http://www.youtube.com/xml/schemas/2015}"


def parse_rss(xml_bytes: bytes, fallback_channel_id: str = "") -> list:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"RSS を解析できません: {exc}") from exc
    items = []
    for entry in root.findall(f"{_ATOM}entry"):
        video_id = entry.findtext(f"{_YT}videoId") or ""
        if not is_valid_video_id(video_id):
            continue
        channel_id = entry.findtext(f"{_YT}channelId") or fallback_channel_id
        published = entry.findtext(f"{_ATOM}published") or ""
        timestamp = 0.0
        try:
            timestamp = datetime.fromisoformat(
                published.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        items.append({
            "id": video_id,
            "title": entry.findtext(f"{_ATOM}title") or "(タイトル不明)",
            "channel": entry.findtext(f"{_ATOM}author/{_ATOM}name") or "",
            "channel_id": channel_id if is_valid_channel_id(channel_id) else "",
            "duration": None,
            "view_count": None,
            "date": format_upload_date(published),
            "timestamp": timestamp,
            "is_live": False,
        })
    return items


# --------------------------------------------------------------------------
# Subscriptions in a cookie (no DB, no accounts)
# --------------------------------------------------------------------------

def decode_subscriptions(cookie_header: str | None) -> list:
    if not cookie_header:
        return []
    value = ""
    for part in cookie_header.split(";"):
        name, _, val = part.strip().partition("=")
        if name == COOKIE_NAME:
            value = urllib.parse.unquote(val.strip().strip('"'))
            break
    subs = []
    for channel_id in value.split(","):
        channel_id = channel_id.strip()
        if is_valid_channel_id(channel_id) and channel_id not in subs:
            subs.append(channel_id)
        if len(subs) >= MAX_SUBSCRIPTIONS:
            break
    return subs


def encode_subscriptions(subs: list) -> str:
    clean = []
    for channel_id in subs:
        if is_valid_channel_id(channel_id) and channel_id not in clean:
            clean.append(channel_id)
    return ",".join(clean[:MAX_SUBSCRIPTIONS])


# --------------------------------------------------------------------------
# Stream URL safety (anti-SSRF / no open proxy)
# --------------------------------------------------------------------------

def is_allowed_stream_url(url: str, extra_hosts: frozenset = frozenset()) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host or parsed.username or parsed.password:
        return False
    if host in extra_hosts:
        return parsed.scheme in ("http", "https")
    if parsed.scheme != "https":
        return False
    if parsed.port not in (None, 443):
        return False
    return (
        host == "googlevideo.com" or host.endswith(".googlevideo.com")
        or host == "youtube.com" or host.endswith(".youtube.com")
    )


# --------------------------------------------------------------------------
# Application core: yt-dlp runner + cached queries
# --------------------------------------------------------------------------

class App:
    def __init__(self, config: Config):
        self.config = config
        self.cache = TTLCache(config.cache_ttl, config.cache_max_entries)
        self._ytdlp_semaphore = threading.BoundedSemaphore(
            max(1, config.max_concurrent_ytdlp))
        # Test hooks: callables replacing network fetches.
        self.rss_fetcher = None        # fn(channel_id) -> list[dict]
        self.thumbnail_fetcher = None  # fn(video_id) -> (bytes, content_type)

    # -- yt-dlp -----------------------------------------------------------

    def run_ytdlp(self, args: list, extra_args: list = None) -> dict:
        cfg = self.config
        cmd = [cfg.ytdlp_bin, "--no-warnings", "--skip-download"]
        if cfg.ytdlp_cookies:
            cmd += ["--cookies", cfg.ytdlp_cookies]
        cmd += list(cfg.ytdlp_extra_args)
        cmd += list(extra_args or [])
        cmd += args
        if not self._ytdlp_semaphore.acquire(timeout=cfg.ytdlp_timeout):
            raise AppError(503, "混雑しています",
                           "同時に処理できる数を超えています。少し待ってから再試行してください。")
        try:
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=cfg.ytdlp_timeout)
            except FileNotFoundError:
                raise AppError(
                    503, "yt-dlp が見つかりません",
                    "サーバーに yt-dlp がインストールされていません。"
                    "「pip install -U yt-dlp」でインストールし、"
                    "必要なら環境変数 YTDLP_BIN でパスを指定してください。")
            except subprocess.TimeoutExpired:
                raise AppError(
                    504, "タイムアウトしました",
                    "YouTube からの情報取得に時間がかかりすぎました。"
                    "しばらくしてから再試行してください。")
        finally:
            self._ytdlp_semaphore.release()

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            if cfg.verbose:
                print(f"[yt-dlp] exit={proc.returncode}: {stderr[:2000]}",
                      file=sys.stderr)
            lowered = stderr.lower()
            if any(word in lowered for word in (
                    "sign in to confirm", "not a bot", "bot check",
                    "po token", "po_token", "403")):
                raise AppError(
                    502, "YouTube にブロックされた可能性があります",
                    "bot チェックや PO トークンの問題で取得できませんでした。"
                    "yt-dlp を最新版に更新し、それでも駄目なら cookies ファイル"
                    "（YTDLP_COOKIES）や PO トークンプロバイダ"
                    "（YTDLP_EXTRA_ARGS 経由）の設定を検討してください。")
            if "private video" in lowered or "video unavailable" in lowered:
                raise AppError(404, "動画が見つかりません",
                               "非公開・削除済み・地域制限などの理由で取得できませんでした。")
            raise AppError(
                502, "動画情報を取得できませんでした",
                "yt-dlp の実行に失敗しました。yt-dlp を最新版に更新して"
                "再試行してください（YouTube の仕様変更で古い yt-dlp は"
                "よく壊れます）。")
        try:
            return json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            raise AppError(502, "動画情報を取得できませんでした",
                           "yt-dlp の出力を解析できませんでした。yt-dlp を更新してみてください。")

    def _cached(self, key, fetcher):
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        value = fetcher()
        self.cache.set(key, value)
        return value

    # -- queries ----------------------------------------------------------

    def search(self, query: str) -> list:
        query = " ".join(query.split())[:MAX_QUERY_LENGTH]
        key = ("search", query.lower())
        return self._cached(key, lambda: parse_entries(self.run_ytdlp([
            "--flat-playlist", "--dump-single-json",
            f"ytsearch{self.config.search_results}:{query}",
        ])))

    def watch(self, video_id: str) -> dict:
        key = ("watch", video_id)
        return self._cached(key, lambda: self._fetch_watch(video_id))

    def _fetch_watch(self, video_id: str) -> dict:
        """Extract watch metadata, falling back across player clients.

        Search often works from datacenter IPs (Render etc.) while the
        default client's format extraction gets 403 / PO-token errors.
        Another client may still return playable progressive formats,
        so try them in order before giving up.
        """
        attempts = [None] + list(self.config.ytdlp_player_clients)
        fallback_info = None
        last_error = None
        for client in attempts:
            extra = []
            if client:
                extra = ["--extractor-args",
                         f"youtube:player_client={client}"]
            try:
                info = parse_watch_metadata(
                    self.run_ytdlp([
                        "--no-playlist", "-j",
                        f"https://www.youtube.com/watch?v={video_id}",
                    ], extra_args=extra),
                    video_id, self.config.max_height)
            except AppError as exc:
                if exc.status == 404:
                    raise
                last_error = exc
                continue
            if info["formats"]:
                return info
            # Metadata arrived but nothing playable (e.g. SABR-only or
            # PO-token-gated formats): keep it and try the next client.
            fallback_info = fallback_info or info
        if fallback_info is not None:
            return fallback_info
        if last_error is not None:
            tried = ", ".join(c or "default" for c in attempts)
            raise AppError(
                last_error.status, last_error.title,
                last_error.message
                + f"（試した player_client: {tried}）")
        raise AppError(502, "動画情報を取得できませんでした",
                       "yt-dlp の実行に失敗しました。")

    def invalidate_watch(self, video_id: str) -> None:
        self.cache.delete(("watch", video_id))

    def channel(self, channel_id: str) -> dict:
        key = ("channel", channel_id)

        def fetch():
            data = self.run_ytdlp([
                "--flat-playlist", "--dump-single-json",
                "--playlist-end", "30",
                f"https://www.youtube.com/channel/{channel_id}/videos",
            ])
            name = ""
            if isinstance(data, dict):
                name = (data.get("channel") or data.get("uploader")
                        or data.get("title") or "")
                # Playlist titles look like "Channel Name - Videos".
                name = re.sub(r"\s*-\s*(Videos|動画)\s*$", "", name)
            return {"id": channel_id, "name": name,
                    "videos": parse_entries(data)}

        return self._cached(key, fetch)

    def rss_entries(self, channel_id: str) -> list:
        key = ("rss", channel_id)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        if self.rss_fetcher is not None:
            entries = self.rss_fetcher(channel_id)
        else:
            url = (self.config.rss_base_url + "?channel_id="
                   + urllib.parse.quote(channel_id))
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=10) as response:
                entries = parse_rss(response.read(2_000_000), channel_id)
        self.cache.set(key, entries)
        return entries

    def home_feed(self, subscriptions: list) -> tuple:
        """Return (videos, failed_channel_count). Failures are tolerated."""
        videos = []
        failed = 0
        for channel_id in subscriptions[:30]:
            try:
                videos.extend(self.rss_entries(channel_id))
            except Exception:
                failed += 1
        videos.sort(key=lambda v: v.get("timestamp") or 0, reverse=True)
        return videos[:50], failed


# --------------------------------------------------------------------------
# HTML rendering (server-side only; zero JavaScript)
# --------------------------------------------------------------------------

CSS = """
:root{color-scheme:light dark;--bg:#f9f9f9;--fg:#111;--muted:#666;
--card:#fff;--border:#ddd;--accent:#c00;--link:#06c}
@media (prefers-color-scheme:dark){:root{--bg:#0f0f0f;--fg:#eee;
--muted:#aaa;--card:#1c1c1c;--border:#333;--link:#6cb4ff}}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"Hiragino Sans",
"Noto Sans JP",sans-serif;background:var(--bg);color:var(--fg);
line-height:1.6}
header{display:flex;flex-wrap:wrap;gap:.75rem;align-items:center;
padding:.6rem 1rem;border-bottom:1px solid var(--border);
background:var(--card);position:sticky;top:0}
.logo{font-weight:700;font-size:1.25rem;color:var(--fg);text-decoration:none}
.logo span{color:var(--accent)}
header form{flex:1;display:flex;gap:.4rem;min-width:200px;max-width:640px}
input[type=search]{flex:1;padding:.45rem .6rem;border:1px solid var(--border);
border-radius:4px;background:var(--bg);color:var(--fg);font-size:1rem}
button{padding:.45rem .9rem;border:1px solid var(--border);border-radius:4px;
background:var(--card);color:var(--fg);cursor:pointer;font-size:.95rem}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
main{max-width:1100px;margin:0 auto;padding:1rem}
a{color:var(--link);text-decoration:none}
a:hover{text-decoration:underline}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));
gap:1rem}
.card{background:var(--card);border:1px solid var(--border);border-radius:8px;
overflow:hidden}
.card img{width:100%;aspect-ratio:16/9;object-fit:cover;display:block;
background:#000}
.card .body{padding:.6rem .75rem}
.card .title{font-weight:600;color:var(--fg);display:block}
.meta{color:var(--muted);font-size:.85rem}
video{width:100%;max-height:75vh;background:#000;border-radius:8px}
.desc{white-space:pre-wrap;word-break:break-word;background:var(--card);
border:1px solid var(--border);border-radius:8px;padding:.75rem 1rem;
font:inherit;font-size:.95rem}
.qualities li{margin:.25rem 0}
.notice{background:var(--card);border:1px solid var(--border);
border-radius:8px;padding:1rem}
footer{color:var(--muted);font-size:.85rem;text-align:center;padding:2rem 1rem}
.inline-form{display:inline}
"""


def layout(title: str, body: str, query: str = "") -> str:
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} - Svidious</title>
<style>{CSS}</style>
</head>
<body>
<header>
<a class="logo" href="/">S<span>vidious</span></a>
<form action="/search" method="get">
<input type="search" name="q" value="{esc(query)}" placeholder="検索"
 aria-label="検索" maxlength="{MAX_QUERY_LENGTH}">
<button type="submit">検索</button>
</form>
</header>
<main>
{body}
</main>
<footer>Svidious — 軽量な個人用 YouTube フロントエンド（非公式）</footer>
</body>
</html>
"""


def meta_line(video: dict) -> str:
    parts = []
    if video.get("is_live"):
        parts.append("ライブ配信中")
    duration = format_duration(video.get("duration"))
    if duration:
        parts.append(duration)
    views = format_views(video.get("view_count"))
    if views:
        parts.append(views)
    if video.get("date"):
        parts.append(video["date"])
    return " ・ ".join(parts)


def video_card(video: dict) -> str:
    channel_html = ""
    if video.get("channel"):
        if video.get("channel_id"):
            channel_html = (
                f'<div class="meta"><a href="/channel?id={esc(video["channel_id"])}">'
                f'{esc(video["channel"])}</a></div>')
        else:
            channel_html = f'<div class="meta">{esc(video["channel"])}</div>'
    return f"""<div class="card">
<a href="/watch?v={esc(video['id'])}">
<img src="/thumb?v={esc(video['id'])}" alt="" loading="lazy"></a>
<div class="body">
<a class="title" href="/watch?v={esc(video['id'])}">{esc(video['title'])}</a>
{channel_html}
<div class="meta">{esc(meta_line(video))}</div>
</div>
</div>"""


def video_grid(videos: list, empty_message: str) -> str:
    if not videos:
        return f'<div class="notice">{esc(empty_message)}</div>'
    cards = "\n".join(video_card(v) for v in videos)
    return f'<div class="grid">\n{cards}\n</div>'


def subscribe_button(channel_id: str, subscribed: bool) -> str:
    if subscribed:
        return f"""<form class="inline-form" action="/unsubscribe" method="post">
<input type="hidden" name="channel_id" value="{esc(channel_id)}">
<button type="submit">登録解除</button></form>"""
    return f"""<form class="inline-form" action="/subscribe" method="post">
<input type="hidden" name="channel_id" value="{esc(channel_id)}">
<button type="submit" class="primary">チャンネル登録</button></form>"""


def error_body(title: str, message: str) -> str:
    return f"""<div class="notice">
<h1>{esc(title)}</h1>
<p>{esc(message)}</p>
<p><a href="/">トップへ戻る</a></p>
</div>"""


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Svidious/0.1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # -- plumbing ---------------------------------------------------------

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    @property
    def config(self) -> Config:
        return self.app.config

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        if self.config.verbose:
            sys.stderr.write("%s - %s\n" % (self.address_string(),
                                            format % args))

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle(head_only=True)

    def do_POST(self):
        self._handle()

    def _security_headers(self):
        media_src = "'self'" if self.config.proxy_stream else \
            "'self' https://*.googlevideo.com https://*.youtube.com"
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self'; "
            f"media-src {media_src}; style-src 'unsafe-inline'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send(self, status, body: bytes, content_type, head_only=False,
              extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        for name, value in (extra_headers or []):
            self.send_header(name, value)
        self.end_headers()
        self._headers_sent = True
        if not head_only and body:
            self.wfile.write(body)

    def _send_html(self, status, html_text, head_only=False, extra_headers=None):
        headers = [("Cache-Control", "private, no-cache")]
        headers.extend(extra_headers or [])
        self._send(status, html_text.encode("utf-8"),
                   "text/html; charset=utf-8", head_only, headers)

    def _redirect(self, location, extra_headers=None):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self._security_headers()
        for name, value in (extra_headers or []):
            self.send_header(name, value)
        self.end_headers()
        self._headers_sent = True

    def _subscriptions(self) -> list:
        return decode_subscriptions(self.headers.get("Cookie"))

    def _handle(self, head_only=False):
        self._headers_sent = False
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            params = urllib.parse.parse_qs(parsed.query)
            if self.command == "POST":
                self._handle_post(path)
                return
            routes = {
                "/": self._home,
                "/search": self._search,
                "/watch": self._watch,
                "/channel": self._channel,
                "/stream": self._stream,
                "/thumb": self._thumb,
                "/healthz": self._healthz,
            }
            handler = routes.get(path)
            if handler is None:
                raise AppError(404, "ページが見つかりません",
                               "URL を確認してください。")
            handler(params, head_only)
        except AppError as exc:
            if not self._headers_sent:
                self._send_html(exc.status, layout(
                    exc.title, error_body(exc.title, exc.message)), head_only)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # last-resort friendly 500
            print(f"[error] {self.command} {self.path}: {exc!r}",
                  file=sys.stderr)
            if not self._headers_sent:
                try:
                    self._send_html(500, layout(
                        "エラーが発生しました",
                        error_body("エラーが発生しました",
                                   "サーバー内部で問題が発生しました。"
                                   "しばらくしてから再試行してください。")),
                        head_only)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    # -- pages ------------------------------------------------------------

    def _healthz(self, params, head_only):
        self._send(200, b'{"status":"ok"}', "application/json", head_only,
                   [("Cache-Control", "no-store")])

    def _home(self, params, head_only):
        subs = self._subscriptions()
        if not subs:
            body = """<div class="notice">
<h1>Svidious へようこそ</h1>
<p>データベースもアカウントも不要の、軽量な個人用 YouTube フロントエンドです。
上の検索欄から動画を探し、気に入ったチャンネルを登録すると、
ここに新着動画のフィードが表示されます（登録情報はこのブラウザの
Cookie にだけ保存されます）。</p>
</div>"""
            self._send_html(200, layout("ホーム", body), head_only)
            return
        videos, failed = self.app.home_feed(subs)
        parts = ["<h1>登録チャンネルの新着</h1>"]
        if failed:
            parts.append(
                f'<p class="meta">{failed} 件のチャンネルのフィードを'
                "取得できませんでした。</p>")
        parts.append(video_grid(
            videos, "新着動画を取得できませんでした。しばらくしてから再試行してください。"))
        self._send_html(200, layout("ホーム", "\n".join(parts)), head_only)

    def _search(self, params, head_only):
        query = (params.get("q") or [""])[0].strip()
        if not query:
            self._redirect("/")
            return
        videos = self.app.search(query)
        body = (f"<h1>「{esc(query)}」の検索結果</h1>\n"
                + video_grid(videos, "検索結果がありませんでした。"))
        self._send_html(200, layout(f"{query} の検索結果", body, query),
                        head_only)

    def _watch(self, params, head_only):
        video_id = (params.get("v") or [""])[0]
        if not is_valid_video_id(video_id):
            raise AppError(400, "動画 ID が不正です",
                           "動画 ID の形式が正しくありません。")
        info = self.app.watch(video_id)
        formats = info["formats"]
        wanted = (params.get("format") or [""])[0]
        selected = next((f for f in formats if f["format_id"] == wanted),
                        formats[0] if formats else None)

        parts = []
        if selected:
            src = (f"/stream?v={esc(video_id)}"
                   f"&amp;format={esc(selected['format_id'])}")
            parts.append(
                f'<video controls preload="metadata" playsinline '
                f'poster="/thumb?v={esc(video_id)}" src="{src}"></video>')
        else:
            parts.append(
                '<div class="notice">この動画には、ブラウザでそのまま再生できる'
                f'形式（音声+映像一体型、{self.config.max_height}p 以下）が'
                "見つかりませんでした。MAX_HEIGHT を上げるか、別の動画を"
                "お試しください。</div>")
        parts.append(f"<h1>{esc(info['title'])}</h1>")

        channel_html = ""
        if info["channel"]:
            if info["channel_id"]:
                channel_html = (
                    f'<a href="/channel?id={esc(info["channel_id"])}">'
                    f'{esc(info["channel"])}</a> ')
                channel_html += subscribe_button(
                    info["channel_id"],
                    info["channel_id"] in self._subscriptions())
            else:
                channel_html = esc(info["channel"])
        meta = " ・ ".join(x for x in [
            format_views(info["view_count"]), info["date"],
            format_duration(info["duration"])] if x)
        parts.append(f'<p>{channel_html}</p><p class="meta">{esc(meta)}</p>')

        if formats:
            items = []
            for fmt in formats:
                label = f"{fmt['height']}p" if fmt["height"] else "不明"
                if fmt["ext"]:
                    label += f" ({fmt['ext']})"
                if fmt.get("fps"):
                    label += f" {fmt['fps']}fps"
                current = selected and fmt["format_id"] == selected["format_id"]
                link = (f"/watch?v={esc(video_id)}"
                        f"&amp;format={esc(fmt['format_id'])}")
                items.append(
                    f'<li><a href="{link}">{esc(label)}</a>'
                    + (" ← 再生中" if current else "") + "</li>")
            parts.append(
                "<h2>画質</h2><ul class=\"qualities\">" + "".join(items)
                + "</ul><p class=\"meta\">これより高画質は通常、音声と映像が"
                "分離した DASH 形式のため、軽量さ優先で対応していません。</p>")

        if info["description"]:
            parts.append(
                f'<h2>概要</h2><div class="desc">{esc(info["description"])}</div>')
        self._send_html(200, layout(info["title"], "\n".join(parts)), head_only)

    def _channel(self, params, head_only):
        channel_id = (params.get("id") or [""])[0]
        if not is_valid_channel_id(channel_id):
            raise AppError(400, "チャンネル ID が不正です",
                           "チャンネル ID（UC から始まる形式）を確認してください。")
        info = self.app.channel(channel_id)
        name = info["name"] or "チャンネル"
        subscribed = channel_id in self._subscriptions()
        body = (f"<h1>{esc(name)}</h1>"
                f"<p>{subscribe_button(channel_id, subscribed)}</p>"
                + video_grid(info["videos"], "動画が見つかりませんでした。"))
        self._send_html(200, layout(name, body), head_only)

    # -- subscribe / unsubscribe (POST, cookie only) -----------------------

    def _handle_post(self, path):
        if path not in ("/subscribe", "/unsubscribe"):
            raise AppError(404, "ページが見つかりません",
                           "URL を確認してください。")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > 8192:
            raise AppError(413, "リクエストが大きすぎます", "")
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        form = urllib.parse.parse_qs(raw)
        channel_id = (form.get("channel_id") or [""])[0]
        if not is_valid_channel_id(channel_id):
            raise AppError(400, "チャンネル ID が不正です",
                           "チャンネル ID の形式が正しくありません。")
        subs = self._subscriptions()
        if path == "/subscribe" and channel_id not in subs:
            subs.append(channel_id)
        if path == "/unsubscribe":
            subs = [c for c in subs if c != channel_id]
        cookie = (f"{COOKIE_NAME}={encode_subscriptions(subs)}; Path=/; "
                  f"Max-Age={365 * 24 * 3600}; SameSite=Lax; HttpOnly")
        if self.config.cookie_secure:
            cookie += "; Secure"
        self._redirect(f"/channel?id={channel_id}",
                       [("Set-Cookie", cookie)])

    # -- streaming / thumbnails -------------------------------------------

    def _resolve_format(self, video_id, format_id):
        """Only ever return a URL that yt-dlp itself reported for this video."""
        info = self.app.watch(video_id)
        fmt = info["all_formats"].get(format_id)
        if fmt is None:
            raise AppError(404, "形式が見つかりません",
                           "指定された画質形式はこの動画に存在しません。")
        if not is_allowed_stream_url(
                fmt["url"], self.config.extra_allowed_stream_hosts):
            raise AppError(403, "再生できません",
                           "配信元 URL が許可リストにありません。")
        return fmt

    def _stream(self, params, head_only):
        video_id = (params.get("v") or [""])[0]
        format_id = (params.get("format") or [""])[0]
        if not is_valid_video_id(video_id):
            raise AppError(400, "動画 ID が不正です",
                           "動画 ID の形式が正しくありません。")
        if not is_valid_format_id(format_id):
            raise AppError(400, "形式 ID が不正です",
                           "画質形式の指定が正しくありません。")
        # NOTE: any client-supplied "url" parameter is deliberately
        # ignored. The upstream URL comes only from yt-dlp metadata.
        fmt = self._resolve_format(video_id, format_id)

        if not self.config.proxy_stream:
            self.send_response(302)
            self.send_header("Location", fmt["url"])
            self.send_header("Content-Length", "0")
            self._security_headers()
            self.end_headers()
            self._headers_sent = True
            return

        range_header = self.headers.get("Range")
        for attempt in (1, 2):
            headers = {"User-Agent": USER_AGENT}
            headers.update(fmt.get("http_headers") or {})
            if range_header:
                headers["Range"] = range_header
            request = urllib.request.Request(fmt["url"], headers=headers)
            try:
                upstream = urllib.request.urlopen(request, timeout=30)
            except urllib.error.HTTPError as exc:
                # Signed googlevideo URLs expire. On 403/410, drop the
                # cached metadata, re-extract once, and retry.
                if exc.code in (403, 410) and attempt == 1:
                    self.app.invalidate_watch(video_id)
                    fmt = self._resolve_format(video_id, format_id)
                    continue
                raise AppError(502, "再生できませんでした",
                               f"配信元がエラー（{exc.code}）を返しました。"
                               "再読み込みしてみてください。")
            except (urllib.error.URLError, TimeoutError, OSError):
                raise AppError(502, "再生できませんでした",
                               "配信元に接続できませんでした。再読み込みしてみてください。")
            with upstream:
                status = getattr(upstream, "status", 200) or 200
                self.send_response(status)
                for name in ("Content-Type", "Content-Length",
                             "Content-Range", "Accept-Ranges"):
                    value = upstream.headers.get(name)
                    if value:
                        self.send_header(name, value)
                if not upstream.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "private, no-store")
                self._security_headers()
                self.end_headers()
                self._headers_sent = True
                if head_only:
                    return
                while True:
                    chunk = upstream.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)  # stream; never buffer whole file
            return

    def _thumb(self, params, head_only):
        video_id = (params.get("v") or [""])[0]
        if not is_valid_video_id(video_id):
            raise AppError(400, "動画 ID が不正です",
                           "動画 ID の形式が正しくありません。")
        # URL is derived from the validated ID only; no arbitrary URL input.
        if self.app.thumbnail_fetcher is not None:
            data, content_type = self.app.thumbnail_fetcher(video_id)
        else:
            url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    data = response.read(2_000_000)
                    content_type = response.headers.get(
                        "Content-Type", "image/jpeg")
            except (urllib.error.URLError, TimeoutError, OSError):
                raise AppError(502, "サムネイルを取得できませんでした", "")
        self._send(200, data, content_type, head_only,
                   [("Cache-Control", "public, max-age=86400")])


# --------------------------------------------------------------------------
# Server bootstrap
# --------------------------------------------------------------------------

def make_server(config: Config, app: App | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((config.host, config.port), Handler)
    server.daemon_threads = True
    server.app = app or App(config)  # type: ignore[attr-defined]
    return server


def main() -> None:
    config = Config.from_env()
    server = make_server(config)
    host, port = server.server_address[:2]
    print(f"Svidious を起動しました: http://{host}:{port}/ "
          f"(MAX_HEIGHT={config.max_height}, yt-dlp={config.ytdlp_bin})",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n終了します。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
