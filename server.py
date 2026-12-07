
import os
import re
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

def validate_public_reel(raw: str) -> str:
    parsed = urlparse(raw)

    if parsed.scheme != "https" or parsed.hostname not in {
        "instagram.com", "www.instagram.com"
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

@app.get("/health")
def health():
    return {"ok": True, "service": "R.A.A Reels API"}

@app.post("/api/download")
def download_reel(payload: DownloadRequest):
    url = validate_public_reel(str(payload.url))
    temp_dir = tempfile.mkdtemp(prefix="raa-reel-")
    output_template = str(Path(temp_dir) / "raa-reel.%(ext)s")

    options = {
        "outtmpl": output_template,
        "format": "best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 25,
        "retries": 1,
        "extractor_retries": 1,
    }

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)

            if not info:
                raise RuntimeError(
                    "Instagram did not return video information."
                )

            requested = Path(ydl.prepare_filename(info))
            candidates = list(Path(temp_dir).glob("*"))

            video = next(
                (
                    p for p in candidates
                    if p.is_file()
                    and p.suffix.lower() in {
                        ".mp4", ".mkv", ".webm", ".mov"
                    }
                ),
                None
            )

            if not video:
                video = requested if requested.exists() else None

            if not video or not video.exists() or video.stat().st_size == 0:
                raise RuntimeError(
                    "No downloadable video file was produced."
                )

        safe_name = "raa-instagram-reel" + (
            ".mp4" if video.suffix.lower() == ".mp4"
            else video.suffix.lower()
        )

        return FileResponse(
            str(video),
            media_type=(
                "video/mp4"
                if video.suffix.lower() == ".mp4"
                else "application/octet-stream"
            ),
            filename=safe_name,
            background=BackgroundTask(
                lambda: __import__("shutil").rmtree(
                    temp_dir, ignore_errors=True
                )
            ),
        )

    except HTTPException:
        __import__("shutil").rmtree(temp_dir, ignore_errors=True)
        raise

    except Exception as exc:
        __import__("shutil").rmtree(temp_dir, ignore_errors=True)

        raise HTTPException(
            status_code=422,
            detail=(
                "Instagram could not provide this Reel. It may be private, "
                "login-gated, unavailable, or unsupported. Try a public "
                "Reel that is accessible without signing in."
            )
        ) from exc
