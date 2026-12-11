from __future__ import annotations

import base64
import hmac
import hashlib
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
import logging
import os
import re
import tempfile
import urllib.request

import httpx
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

APP_NAME = "SMART MUSIC API"
API_KEY = os.getenv("API_KEY", "").strip()
KEY_MANAGER_ADMIN_TOKEN = os.getenv("KEY_MANAGER_ADMIN_TOKEN", "").strip()
API_KEYS_DB_PATH = Path(os.getenv("API_KEYS_DB_PATH", "/app/data/api_keys.db"))
COOKIES_FILE = Path(os.getenv("YOUTUBE_COOKIES_FILE", "/app/cookies.txt"))
POT_PROVIDER_URL = os.getenv("YTDLP_POT_PROVIDER_URL", "http://bgutil-ytdlp-pot-provider.railway.internal:4416").strip().rstrip("/")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
CHAT_PROVIDER = os.getenv("CHAT_PROVIDER", "openrouter").strip().lower()
CHAT_MODEL = os.getenv("CHAT_MODEL", "gemini-3.5-flash-lite" if CHAT_PROVIDER == "gemini" else "openrouter/auto").strip()
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "250"))
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("smart-music")

_SECRET_PATTERNS = [
    re.compile(r"(?i)(po[_-]?token|visitor[_-]?data|cookie|authorization|sapisid|__secure-[\w-]+|sid|hsid|ssid|apisid|api[_-]?key)(\"?\s*[=:]\s*\"?)[^\s,;&\"']+"),
    re.compile(r"(?i)([?&](?:pot|sig|signature|key|token)=)[^&\s]+"),
]


def redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: m.group(1) + (m.group(2) if m.lastindex and m.lastindex >= 2 else "") + "[REDACTED]", text)
    return text


class YtdlpLogger:
    """Routes yt-dlp messages into our logging with secrets redacted."""

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        if "pot" in msg.lower() or "bgutil" in msg.lower():
            log.info("yt-dlp: %s", redact(msg))

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log.warning("yt-dlp: %s", redact(msg))

    def error(self, msg: str) -> None:
        log.error("yt-dlp: %s", redact(msg))


def check_pot_provider(timeout: float = 3.0) -> dict[str, Any]:
    """Ping the bgutil provider over the private network; never raises."""
    try:
        with urllib.request.urlopen(POT_PROVIDER_URL + "/ping", timeout=timeout) as resp:
            return {"reachable": resp.status == 200}
    except Exception as exc:
        log.warning("PO token provider unreachable at %s: %s", POT_PROVIDER_URL, type(exc).__name__)
        return {"reachable": False, "error": type(exc).__name__}


app = FastAPI(
    title=APP_NAME,
    version="2.0.0",
    description="Audio/video metadata, direct stream URL and download API powered by yt-dlp.",
)

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtube-nocookie.com"}


@contextmanager
def _db():
    API_KEYS_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(API_KEYS_DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS api_keys (
        id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked INTEGER NOT NULL DEFAULT 0,
        key_type TEXT NOT NULL DEFAULT 'music'
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(api_keys)").fetchall()}
    if "key_type" not in columns:
        conn.execute("ALTER TABLE api_keys ADD COLUMN key_type TEXT NOT NULL DEFAULT 'music'")
    conn.commit()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _key_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _managed_key_type(value: str) -> str | None:
    if not value:
        return None
    digest = _key_hash(value)
    with _db() as conn:
        rows = conn.execute("SELECT key_hash, key_type FROM api_keys WHERE revoked=0").fetchall()
    for row in rows:
        if hmac.compare_digest(digest, row["key_hash"]):
            return row["key_type"]
    return None


def _require_admin(token: str | None) -> None:
    if not KEY_MANAGER_ADMIN_TOKEN or not token or not hmac.compare_digest(token, KEY_MANAGER_ADMIN_TOKEN):
        raise HTTPException(status_code=403, detail="Key manager admin authentication failed")


def authorize(x_api_key: str | None, api_key: str | None = None, required_type: str = "music") -> None:
    supplied_key = x_api_key or api_key or ""
    if API_KEY and supplied_key and hmac.compare_digest(supplied_key, API_KEY):
        return
    actual_type = _managed_key_type(supplied_key)
    if actual_type == required_type:
        return
    if actual_type:
        raise HTTPException(status_code=403, detail=f"This API key is for {actual_type}, not {required_type}")
    raise HTTPException(status_code=401, detail="Invalid or missing API key")


def validate_url(url: str) -> str:
    """
    Accept either an 11-character YouTube video ID or a supported YouTube URL.
    The Telegram bot commonly sends bare IDs, so normalize those to watch URLs
    before passing them to yt-dlp.
    """
    value = (url or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="Missing YouTube URL or video ID")

    # YouTube video IDs use exactly 11 URL-safe characters.
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return f"https://www.youtube.com/watch?v={value}"

    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL") from exc

    allowed_host = any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)
    if parsed.scheme.lower() != "https" or not allowed_host:
        raise HTTPException(status_code=400, detail="Provide an 11-character YouTube video ID or an HTTPS YouTube URL")

    video_id = None
    if host in {"youtu.be", "www.youtu.be"}:
        video_id = parsed.path.strip("/").split("/")[0]
    else:
        video_id = __import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(parsed.query).get("v", [None])[0]
        if not video_id:
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"}:
                video_id = parts[1]

    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise HTTPException(status_code=400, detail="Could not find a valid 11-character YouTube video ID in the URL")

    return f"https://www.youtube.com/watch?v={video_id}"


def _redact_access_path(path: str) -> str:
    """Remove credentials from query strings before Uvicorn writes access logs."""
    try:
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        parts = urlsplit(path)
        secret_names = {"api_key", "key", "token", "access_token", "authorization"}
        query = [
            (key, "[REDACTED]" if key.lower() in secret_names else value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    except Exception:
        return "[request path redacted]"


class AccessLogRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            safe_args = list(args)
            safe_args[2] = _redact_access_path(str(safe_args[2]))
            record.args = tuple(safe_args)
        return True


# Legacy clients may still send api_key in the query string. Never write it to logs.
logging.getLogger("uvicorn.access").addFilter(AccessLogRedactionFilter())


# Ordered player-client sets. Each set is tried in turn when the previous one yields no usable
# formats (e.g. SABR-only responses where mweb/web formats have no URL). All names are clients
# supported by yt-dlp; android_vr needs no PO token, the others use the bgutil provider.
CLIENT_CHAINS: list[list[str]] = [
    ["mweb", "tv", "web_safari"],
    ["tv", "web_safari"],
    ["android_vr"],
    ["web_embedded", "tv_simply"],
    ["default"],
]
_custom_clients = [c.strip() for c in os.getenv("YTDLP_PLAYER_CLIENTS", "").split(",") if c.strip()]
if _custom_clients:
    CLIENT_CHAINS.insert(0, _custom_clients)

AUDIO_FORMAT = "bestaudio[vcodec=none]/bestaudio/best"
# Prefer a single combined stream (no merge needed), then best video+audio, then anything.
VIDEO_FORMAT = "best[height<=1080][vcodec!=none][acodec!=none]/bv*[height<=1080]+ba/best[height<=1080]/bv*+ba/best"

NO_FORMAT_MARKERS = (
    "requested format is not available",
    "no video formats found",
    "no formats found",
    "only images are available",
    "sabr",
    "missing a url",
    "po token",
)


def build_options(*, download: bool = False, audio_only: bool = False, output: str | None = None, clients: list[str] | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
        "format": AUDIO_FORMAT if audio_only else VIDEO_FORMAT,
        "logger": YtdlpLogger(),
        "live_from_start": False,
        "outtmpl": output or "%(title).120B-%(id)s.%(ext)s",
        "overwrites": False,
        "restrictfilenames": True,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {"player_client": clients or CLIENT_CHAINS[0]},
            "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]},
        },
    }
    if COOKIES_FILE.is_file():
        opts["cookiefile"] = str(COOKIES_FILE)
    encoded = os.getenv("YOUTUBE_COOKIES_B64", "").strip()
    if encoded and not COOKIES_FILE.is_file():
        try:
            decoded = base64.b64decode(encoded, validate=True)
            if len(decoded) > 2 * 1024 * 1024:
                raise ValueError("cookies file too large")
            temp_cookie_path = Path("/tmp/smart-youtube-cookies.txt")
            temp_cookie_path.write_bytes(decoded)
            opts["cookiefile"] = str(temp_cookie_path)
        except Exception as exc:
            log.error("YOUTUBE_COOKIES_B64 could not be decoded; continuing without cookies")
            raise HTTPException(status_code=500, detail="YOUTUBE_COOKIES_B64 is not valid base64") from exc
    if download and audio_only:
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    return opts


def _usable(info: dict[str, Any], audio_only: bool, download: bool) -> bool:
    if download:
        return True  # yt-dlp already selected and fetched a format
    pool = info.get("requested_formats") or info.get("formats") or []
    if info.get("url") and not pool:
        return True
    for f in pool:
        if not f.get("url"):
            continue
        if audio_only and f.get("acodec") not in (None, "none"):
            return True
        if not audio_only and f.get("vcodec") not in (None, "none"):
            return True
    return False


def extract(url: str, *, download: bool = False, audio_only: bool = False, output: str | None = None) -> dict[str, Any]:
    kind = "audio" if audio_only else "video"
    last_message = ""
    for clients in CLIENT_CHAINS:
        label = "+".join(clients)
        try:
            with yt_dlp.YoutubeDL(build_options(download=download, audio_only=audio_only, output=output, clients=clients)) as ydl:
                info = ydl.extract_info(url, download=download)
            if not info:
                last_message = "yt-dlp returned no media information"
                continue
            if not _usable(info, audio_only, download):
                last_message = f"no usable {kind} formats from client(s) {label}"
                log.warning("%s; trying next client set", last_message)
                continue
            if download and len(CLIENT_CHAINS) > 1:
                info["_smart_clients"] = label
            return info
        except HTTPException:
            raise
        except Exception as exc:
            message = redact(str(exc))
            last_message = message
            lowered = message.lower()
            log.warning("extraction with client(s) %s failed: %s", label, message[:300])
            if "private video" in lowered:
                raise HTTPException(status_code=403, detail="This video is private or unavailable to this server") from exc
            if "video unavailable" in lowered or "this video is not available" in lowered:
                raise HTTPException(status_code=404, detail="This video is unavailable") from exc
            if "exceeds" in lowered and "max" in lowered:
                raise HTTPException(status_code=413, detail=f"Download exceeds {MAX_DOWNLOAD_MB} MB limit") from exc
            # Any other failure (bot check, SABR, missing format/URL) may be client specific: retry.
            continue
    lowered = last_message.lower()
    if "sign in to confirm" in lowered or "bot" in lowered:
        raise HTTPException(status_code=502, detail="YouTube bot check blocked this server on every player client. Check the PO-token provider, or configure cookies as a fallback.")
    if any(m in lowered for m in NO_FORMAT_MARKERS) or "no usable" in lowered:
        raise HTTPException(status_code=502, detail=f"No usable {kind} format is available for this video (tried clients: {', '.join('+'.join(c) for c in CLIENT_CHAINS)}). YouTube may be serving SABR-only streams; check the PO-token provider or configure cookies.")
    raise HTTPException(status_code=502, detail=f"YouTube extraction failed: {last_message[:350]}")


def media_payload(info: dict[str, Any]) -> dict[str, Any]:
    requested = info.get("requested_formats") or []
    formats = info.get("formats") or []
    with_url = [f for f in formats if f.get("url")]
    has_a = lambda f: f.get("acodec") not in (None, "none")
    has_v = lambda f: f.get("vcodec") not in (None, "none")
    audio_only = sorted((f for f in with_url if has_a(f) and not has_v(f)), key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
    combined = sorted((f for f in with_url if has_a(f) and has_v(f)), key=lambda f: f.get("height") or 0, reverse=True)
    video_pool = sorted((f for f in with_url if has_v(f)), key=lambda f: (has_a(f), f.get("height") or 0), reverse=True)
    audio = (audio_only or combined or [None])[0]
    video = (video_pool or [None])[0]
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "description": info.get("description"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader"),
        "webpage_url": info.get("webpage_url"),
        "live_status": info.get("live_status"),
        "is_live": info.get("is_live", False),
        "audio_url": audio.get("url") if audio else None,
        "video_url": video.get("url") if video else None,
        "requested_formats": [
            {"format_id": f.get("format_id"), "ext": f.get("ext"), "url": f.get("url")}
            for f in requested if f.get("url")
        ],
        "note": "Direct media URLs are temporary and may expire. Live streams may be HLS/DASH manifests.",
    }


@app.get("/")
def root() -> dict[str, Any]:
    return {"name": APP_NAME, "version": app.version, "status": "online", "docs": "/docs", "health": "/health"}


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": APP_NAME,
        "yt_dlp_version": yt_dlp.version.__version__,
        "pot_provider": check_pot_provider(),
        "cookies": COOKIES_FILE.is_file() or bool(os.getenv("YOUTUBE_COOKIES_B64", "").strip()),
    }



@app.post("/v1/chat/completions")
async def chat_completions(payload: dict[str, Any], x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    authorize(x_api_key, required_type="chat")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty array")
    if payload.get("stream"):
        raise HTTPException(status_code=400, detail="Streaming is not supported yet; set stream=false")
    model = str(payload.get("model") or CHAT_MODEL)
    if CHAT_PROVIDER == "gemini":
        if not GEMINI_API_KEY:
            raise HTTPException(status_code=503, detail="Gemini chat provider is not configured; set GEMINI_API_KEY")
        system_parts = []
        contents = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = message.get("content", "")
            if isinstance(content, list):
                content = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            content = str(content)
            if role == "system":
                system_parts.append(content)
            else:
                contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": content}]})
        if not contents:
            raise HTTPException(status_code=400, detail="At least one user or assistant message is required")
        gemini_body: dict[str, Any] = {"contents": contents}
        if system_parts:
            gemini_body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        generation_config = {}
        if "temperature" in payload: generation_config["temperature"] = payload["temperature"]
        if "top_p" in payload: generation_config["topP"] = payload["top_p"]
        if "max_tokens" in payload: generation_config["maxOutputTokens"] = payload["max_tokens"]
        if generation_config: gemini_body["generationConfig"] = generation_config
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    elif CHAT_PROVIDER == "openrouter":
        if not OPENROUTER_API_KEY:
            raise HTTPException(status_code=503, detail="OpenRouter chat provider is not configured; set OPENROUTER_API_KEY")
        gemini_body = {"model": model, "messages": messages}
        for field in ("temperature", "top_p", "max_tokens", "stop", "frequency_penalty", "presence_penalty", "response_format"):
            if field in payload: gemini_body[field] = payload[field]
        endpoint = "https://openrouter.ai/api/v1/chat/completions"
        headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json", "X-Title": "SMART Chat API"}
    else:
        raise HTTPException(status_code=503, detail="Unsupported CHAT_PROVIDER; use gemini or openrouter")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
            response = await client.post(endpoint, headers=headers, json=gemini_body)
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Chat provider timed out; please retry") from exc
    except httpx.HTTPError as exc:
        log.warning("Chat provider connection failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Chat provider is temporarily unavailable") from exc
    if response.is_error:
        log.warning("Chat provider returned HTTP %s", response.status_code)
        if response.status_code in (401, 403):
            raise HTTPException(status_code=502, detail="Chat provider authentication failed; check provider API key")
        if response.status_code == 429:
            raise HTTPException(status_code=429, detail="Chat provider rate limit or quota reached")
        raise HTTPException(status_code=502, detail=f"Chat provider request failed with HTTP {response.status_code}")
    try:
        data = response.json()
        if CHAT_PROVIDER == "gemini":
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            answer = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
            if not answer:
                raise HTTPException(status_code=502, detail="Gemini returned no text content")
            return {"id": "smart-chat-" + uuid.uuid4().hex, "object": "chat.completion", "created": int(__import__("time").time()), "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}]}
        return data
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Chat provider returned an invalid response") from exc

@app.post("/admin/keys")
def admin_create_key(payload: dict[str, Any], x_key_manager_token: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(x_key_manager_token)
    label = str(payload.get("label") or "Telegram key").strip()[:80] or "Telegram key"
    key_type = str(payload.get("key_type") or "music").strip().lower()
    if key_type not in {"music", "chat"}:
        raise HTTPException(status_code=400, detail="key_type must be 'music' or 'chat'")
    key = "smk_" + secrets.token_urlsafe(32)
    key_id = uuid.uuid4().hex[:12]
    with _db() as conn:
        conn.execute("INSERT INTO api_keys (id, key_hash, label, key_type) VALUES (?, ?, ?, ?)", (key_id, _key_hash(key), label, key_type))
    return {"status": "ok", "id": key_id, "label": label, "key_type": key_type, "api_key": key}


@app.get("/admin/keys")
def admin_list_keys(x_key_manager_token: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(x_key_manager_token)
    with _db() as conn:
        rows = conn.execute("SELECT id, label, key_type, created_at, revoked FROM api_keys ORDER BY created_at DESC").fetchall()
    return {"status": "ok", "keys": [dict(row) for row in rows]}


@app.delete("/admin/keys/{key_id}")
def admin_revoke_key(key_id: str, x_key_manager_token: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(x_key_manager_token)
    with _db() as conn:
        cur = conn.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND revoked=0", (key_id,))
        conn.commit()
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="Active key ID not found")
    return {"status": "ok", "revoked": key_id}


@app.delete("/admin/keys")
def admin_revoke_all_keys(x_key_manager_token: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(x_key_manager_token)
    with _db() as conn:
        cur = conn.execute("UPDATE api_keys SET revoked=1 WHERE revoked=0")
        conn.commit()
    return {"status": "ok", "revoked_count": cur.rowcount}


@app.get("/info")
def info(
    url: str = Query(..., min_length=8, max_length=2048),
    x_api_key: str | None = Header(default=None),
    api_key: str | None = Query(default=None),
) -> dict[str, Any]:
    authorize(x_api_key, api_key, required_type="music")
    return media_payload(extract(validate_url(url)))


@app.get("/stream")
def stream(
    url: str = Query(..., min_length=8, max_length=2048),
    type: str = Query(default="audio", pattern="^(audio|video)$"),
    x_api_key: str | None = Header(default=None),
    api_key: str | None = Query(default=None),
) -> dict[str, Any]:
    authorize(x_api_key, api_key, required_type="music")
    data = media_payload(extract(validate_url(url), audio_only=(type == "audio")))
    selected = data["audio_url"] if type == "audio" else data["video_url"]
    if not selected and data["requested_formats"]:
        selected = data["requested_formats"][0]["url"]
    if not selected:
        raise HTTPException(status_code=404, detail=f"No {type} stream URL found")
    return {"status": "ok", "type": type, "title": data["title"], "url": selected, "duration": data["duration"], "live_status": data["live_status"], "note": data["note"]}


@app.get("/download")
def download(
    url: str = Query(..., min_length=8, max_length=2048),
    type: str = Query(default="audio", pattern="^(audio|video)$"),
    x_api_key: str | None = Header(default=None),
    api_key: str | None = Query(default=None),
) -> FileResponse:
    authorize(x_api_key, api_key, required_type="music")
    # Keep the file until the response has been sent, then remove its temporary directory.
    persistent_dir = tempfile.mkdtemp(prefix="smart-music-file-")
    output = str(Path(persistent_dir) / "%(title).100B-%(id)s.%(ext)s")
    try:
        info_data = extract(validate_url(url), download=True, audio_only=(type == "audio"), output=output)
        filepath = Path(yt_dlp.YoutubeDL(build_options(download=True, audio_only=(type == "audio"), output=output)).prepare_filename(info_data))
        if type == "audio":
            filepath = filepath.with_suffix(".mp3")
        if not filepath.is_file():
            candidates = list(Path(persistent_dir).glob("*"))
            if not candidates:
                raise HTTPException(status_code=502, detail="Downloaded file was not created")
            filepath = candidates[0]
        if filepath.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"Download exceeds {MAX_DOWNLOAD_MB} MB limit")
        return FileResponse(
            filepath,
            filename=filepath.name,
            media_type="audio/mpeg" if type == "audio" else "application/octet-stream",
            background=BackgroundTask(lambda: __import__("shutil").rmtree(persistent_dir, ignore_errors=True)),
        )
    except Exception:
        __import__("shutil").rmtree(persistent_dir, ignore_errors=True)
        raise


KEY_MANAGER_APPLICATION = None


@app.on_event("startup")
async def log_startup() -> None:
    global KEY_MANAGER_APPLICATION
    state = check_pot_provider()
    log.info("PO token provider %s reachable=%s", POT_PROVIDER_URL, state["reachable"])
    if os.getenv("KEY_MANAGER_BOT_TOKEN", "").strip():
        if not KEY_MANAGER_ADMIN_TOKEN:
            log.error("KEY_MANAGER_ADMIN_TOKEN is missing; Telegram key manager bot will not start")
        else:
            from key_manager_bot import build_application
            KEY_MANAGER_APPLICATION = build_application()
            await KEY_MANAGER_APPLICATION.initialize()
            await KEY_MANAGER_APPLICATION.start()
            await KEY_MANAGER_APPLICATION.updater.start_polling()
            log.info("SMART API KEY MANAGER bot started")


@app.on_event("shutdown")
async def stop_key_manager_bot() -> None:
    global KEY_MANAGER_APPLICATION
    if KEY_MANAGER_APPLICATION is not None:
        await KEY_MANAGER_APPLICATION.updater.stop()
        await KEY_MANAGER_APPLICATION.stop()
        await KEY_MANAGER_APPLICATION.shutdown()
        KEY_MANAGER_APPLICATION = None
