from __future__ import annotations

import base64
import hmac
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

APP_NAME = "SMART MUSIC API"
API_KEY = os.getenv("API_KEY", "").strip()
COOKIES_FILE = Path(os.getenv("YOUTUBE_COOKIES_FILE", "/app/cookies.txt"))
POT_PROVIDER_URL = os.getenv("YTDLP_POT_PROVIDER_URL", "http://bgutil-provider:4416").rstrip("/")
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "250"))
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024

app = FastAPI(
    title=APP_NAME,
    version="2.0.0",
    description="Audio/video metadata, direct stream URL and download API powered by yt-dlp.",
)

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtube-nocookie.com"}


def authorize(x_api_key: str | None) -> None:
    if API_KEY and not hmac.compare_digest(x_api_key or "", API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def validate_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS):
        raise HTTPException(status_code=400, detail="Only HTTPS YouTube URLs are supported")
    return url.strip()


def build_options(*, download: bool = False, audio_only: bool = False, output: str | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
        "format": "bestaudio/best" if audio_only else "best[height<=1080]/best",
        "outtmpl": output or "%(title).120B-%(id)s.%(ext)s",
        "overwrites": False,
        "restrictfilenames": True,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "extractor_args": {
            "youtube": {"player_client": ["mweb", "tv", "web_safari"]},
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
            raise HTTPException(status_code=500, detail="YOUTUBE_COOKIES_B64 is not valid base64") from exc
    if download and audio_only:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    return opts


def extract(url: str, *, download: bool = False, audio_only: bool = False, output: str | None = None) -> dict[str, Any]:
    try:
        with yt_dlp.YoutubeDL(build_options(download=download, audio_only=audio_only, output=output)) as ydl:
            info = ydl.extract_info(url, download=download)
            if not info:
                raise HTTPException(status_code=502, detail="yt-dlp returned no media information")
            return info
    except HTTPException:
        raise
    except Exception as exc:
        message = str(exc)
        if "Sign in to confirm" in message or "bot" in message.lower():
            raise HTTPException(status_code=502, detail="YouTube bot check blocked this server. Check cookies and PO-token provider, or try another permitted network.") from exc
        if "Private video" in message:
            raise HTTPException(status_code=403, detail="This video is private or unavailable to this server") from exc
        raise HTTPException(status_code=502, detail=f"YouTube extraction failed: {message[:350]}") from exc


def media_payload(info: dict[str, Any]) -> dict[str, Any]:
    requested = info.get("requested_formats") or []
    formats = info.get("formats") or []
    audio = next((f for f in formats if f.get("acodec") not in (None, "none") and f.get("url")), None)
    video = next((f for f in formats if f.get("vcodec") not in (None, "none") and f.get("url")), None)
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
    return {"status": "ok", "service": APP_NAME, "yt_dlp_version": yt_dlp.version.__version__}


@app.get("/info")
def info(url: str = Query(..., min_length=8, max_length=2048), x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    authorize(x_api_key)
    return media_payload(extract(validate_url(url)))


@app.get("/stream")
def stream(
    url: str = Query(..., min_length=8, max_length=2048),
    type: str = Query(default="audio", pattern="^(audio|video)$"),
    x_api_key: str | None = Header(default=None),
) -> dict[str, Any]:
    authorize(x_api_key)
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
) -> FileResponse:
    authorize(x_api_key)
    suffix = ".%(ext)s"
    with tempfile.TemporaryDirectory(prefix="smart-music-") as temp_dir:
        template = str(Path(temp_dir) / "%(title).100B-%(id)s" + Path(suffix))
        # Download to a persistent temporary directory; response cleanup removes it afterwards.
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
