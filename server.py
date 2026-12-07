
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl
from starlette.background import BackgroundTask

app = FastAPI(title="R.A.A Reels API")

@app.get("/")
def home():
    return FileResponse(
        str(Path(__file__).with_name("index.html")),
        media_type="text/html"
    )

@app.get("/logo.png")
def get_logo():
    return FileResponse(
        str(Path(__file__).with_name("logo.png")),
        media_type="image/png"
    )

origins = [
    x.strip()
    for x in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if x.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

class DownloadRequest(BaseModel):
    url: HttpUrl
    media_type: str = "video"
    quality: int = 1080
    audio_bitrate: int = 192

ALLOWED_HEIGHTS = {
    144, 240, 360, 480, 720,
    1080, 1440, 2160, 4320
}

ALLOWED_BITRATES = {64, 128, 192, 256, 320}


def validate_instagram_url(raw: str) -> str:
    parsed = urlparse(raw)

    if parsed.scheme != "https" or parsed.hostname not in {
        "instagram.com",
        "www.instagram.com"
    }:
        raise HTTPException(
            status_code=400,
            detail="Only HTTPS Instagram URLs are accepted."
        )

    if not re.match(
        r"^/(reel|reels|p)/[A-Za-z0-9_-]+/?$",
        parsed.path
    ):
        raise HTTPException(
            status_code=400,
            detail="Paste a public Instagram Reel or post URL."
        )

    return raw


def validate_youtube_url(raw: str) -> str:
    parsed = urlparse(raw)

    if parsed.scheme != "https" or parsed.hostname not in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "www.youtu.be"
    }:
        raise HTTPException(
            status_code=400,
            detail="Paste a valid HTTPS YouTube URL."
        )

    valid_path = (
        parsed.hostname in {"youtu.be", "www.youtu.be"}
        and bool(parsed.path.strip("/"))
    ) or parsed.path == "/watch" or re.match(
        r"^/(shorts|embed|live)/[A-Za-z0-9_-]+/?$",
        parsed.path
    )

    if not valid_path:
        raise HTTPException(
            status_code=400,
            detail="Paste a valid YouTube video URL."
        )

    return raw


def make_download(
    url: str,
    media_type: str,
    quality: int,
    audio_bitrate: int,
    prefix: str
):
    if media_type not in {"video", "audio"}:
        raise HTTPException(
            status_code=400,
            detail="Choose video or audio."
        )

    if quality not in ALLOWED_HEIGHTS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported video quality."
        )

    if audio_bitrate not in ALLOWED_BITRATES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported audio bitrate."
        )

    temp_dir = tempfile.mkdtemp(prefix=prefix)

    output_template = str(
        Path(temp_dir) / "raa-media.%(ext)s"
    )

    options = {
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 25,
        "retries": 1,
        "extractor_retries": 1,
        "overwrites": True,
    }

    if media_type == "audio":
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(audio_bitrate),
            }],
        })
    else:
        options.update({
            "format": (
                f"bestvideo[height<={quality}]"
                f"+bestaudio/best[height<={quality}]"
            ),
            "merge_output_format": "mp4",
        })

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)

            if not info:
                raise RuntimeError(
                    "Platform returned no media information."
                )

        wanted_exts = (
            {".mp3"}
            if media_type == "audio"
            else {".mp4", ".mkv", ".webm", ".mov"}
        )

        files = [
            p for p in Path(temp_dir).glob("*")
            if p.is_file()
            and p.suffix.lower() in wanted_exts
            and p.stat().st_size > 0
        ]

        if not files:
            raise RuntimeError("No output media file was created.")

        media_file = max(
            files,
            key=lambda p: p.stat().st_size
        )

        if prefix == "raa-yt-":
            filename = (
                "raa-youtube-audio.mp3"
                if media_type == "audio"
                else "raa-youtube-video" + media_file.suffix.lower()
            )
        else:
            filename = (
                "raa-instagram-audio.mp3"
                if media_type == "audio"
                else "raa-instagram-reel" + media_file.suffix.lower()
            )

        media_type_header = (
            "audio/mpeg"
            if media_type == "audio"
            else (
                "video/mp4"
                if media_file.suffix.lower() == ".mp4"
                else "application/octet-stream"
            )
        )

        return FileResponse(
            str(media_file),
            media_type=media_type_header,
            filename=filename,
            background=BackgroundTask(
                lambda: shutil.rmtree(
                    temp_dir,
                    ignore_errors=True
                )
            ),
        )

    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)

        raise HTTPException(
            status_code=422,
            detail=(
                "Could not fetch this media. It may be private, "
                "restricted, unavailable, or the format may not "
                "be offered. Use only content you own or have "
                "permission to download. This service does not "
                "bypass access restrictions."
            ),
        ) from exc


@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "R.A.A Reels API"
    }


@app.post("/api/download")
def download_instagram(payload: DownloadRequest):
    url = validate_instagram_url(str(payload.url))

    return make_download(
        url,
        payload.media_type,
        payload.quality,
        payload.audio_bitrate,
        "raa-ig-"
    )


@app.post("/api/youtube/download")
def download_youtube(payload: DownloadRequest):
    url = validate_youtube_url(str(payload.url))

    return make_download(
        url,
        payload.media_type,
        payload.quality,
        payload.audio_bitrate,
        "raa-yt-"
    )
