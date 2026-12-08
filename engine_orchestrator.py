
"""R.A.A ETERYNX V20
Adaptive Hybrid Media Extraction Orchestrator
A1 Express
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp


logger = logging.getLogger("raa.engine")


@dataclass
class EngineHealth:
    name: str
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_error: str | None = None

    @property
    def available(self) -> bool:
        return time.monotonic() >= self.cooldown_until


class ExtractionError(RuntimeError):
    pass


class AdaptiveHybridOrchestrator:

    def __init__(
        self,
        cooldown_seconds: int = 60,
        gallery_timeout: int = 120,
    ):
        self.cooldown_seconds = cooldown_seconds
        self.gallery_timeout = gallery_timeout

        self.health = {
            "yt-dlp": EngineHealth("yt-dlp"),
            "gallery-dl": EngineHealth("gallery-dl"),
        }

    def _success(self, name: str) -> None:
        state = self.health[name]
        state.successes += 1
        state.consecutive_failures = 0
        state.cooldown_until = 0
        state.last_error = None

    def _failure(self, name: str, error: Exception) -> None:
        state = self.health[name]
        state.failures += 1
        state.consecutive_failures += 1
        state.last_error = str(error)[:500]

        if state.consecutive_failures >= 3:
            state.cooldown_until = (
                time.monotonic() + self.cooldown_seconds
            )

        logger.warning(
            "%s extraction failed: %s",
            name,
            state.last_error,
        )

    def inspect_sync(
        self,
        url: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        """Run metadata inspection through the primary engine."""

        try:
            inspect_options = dict(options)
            inspect_options.update({
                "skip_download": True,
                "extract_flat": False,
            })

            with yt_dlp.YoutubeDL(inspect_options) as ydl:
                info = ydl.extract_info(
                    url,
                    download=False,
                )

            if not isinstance(info, dict):
                raise ExtractionError(
                    "Extractor returned invalid media metadata."
                )

            self._success("yt-dlp")
            return info

        except Exception as exc:
            self._failure("yt-dlp", exc)
            raise ExtractionError(
                f"Media inspection failed: {exc}"
            ) from exc

    def download_sync(
        self,
        url: str,
        workdir: Path,
        options: dict[str, Any],
        media_type: str,
        allow_photo_fallback: bool = False,
    ) -> dict[str, Any]:
        """
        Primary: yt-dlp.
        Fallback: gallery-dl for eligible single-photo requests only.

        The caller remains responsible for output validation,
        file-size checks and carousel selection.
        """

        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)

        try:
            with yt_dlp.YoutubeDL(dict(options)) as ydl:
                info = ydl.extract_info(
                    url,
                    download=True,
                )

            if not info:
                raise ExtractionError(
                    "Primary engine returned no media information."
                )

            self._success("yt-dlp")

            return {
                "engine": "yt-dlp",
                "info": info,
            }

        except Exception as primary_error:
            self._failure("yt-dlp", primary_error)

            # Do not use gallery-dl for video/audio or carousel
            # requests. The caller must explicitly authorize fallback.
            if (
                media_type != "photo"
                or not allow_photo_fallback
            ):
                raise ExtractionError(
                    f"Primary extraction failed: {primary_error}"
                ) from primary_error

            gallery = shutil.which("gallery-dl")

            if not gallery:
                raise ExtractionError(
                    f"Primary extraction failed and gallery-dl "
                    f"is unavailable: {primary_error}"
                ) from primary_error

            state = self.health["gallery-dl"]

            if not state.available:
                raise ExtractionError(
                    "Photo fallback is temporarily cooling down."
                ) from primary_error

            fallback_dir = workdir / "gallery-fallback"
            fallback_dir.mkdir(parents=True, exist_ok=True)

            command = [
                gallery,
                "--directory",
                str(fallback_dir),
                "--no-mtime",
                url,
            ]

            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=self.gallery_timeout,
                    check=False,
                )

                if result.returncode != 0:
                    detail = (
                        result.stderr or result.stdout or
                        "gallery-dl returned an error"
                    )[-1000:]

                    raise ExtractionError(detail)

                files = [
                    path for path in fallback_dir.rglob("*")
                    if path.is_file()
                    and path.suffix.lower() in {
                        ".jpg", ".jpeg", ".png", ".webp"
                    }
                ]

                # Never silently return an entire carousel.
                if len(files) != 1:
                    raise ExtractionError(
                        "Photo fallback did not produce exactly "
                        "one image."
                    )

                self._success("gallery-dl")

                return {
                    "engine": "gallery-dl",
                    "info": {},
                    "files": files,
                }

            except Exception as fallback_error:
                self._failure("gallery-dl", fallback_error)

                raise ExtractionError(
                    "Both compatible extraction methods failed."
                ) from fallback_error

    def status(self) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "successes": state.successes,
                "failures": state.failures,
                "consecutive_failures": (
                    state.consecutive_failures
                ),
                "available": state.available,
                "last_error": state.last_error,
            }
            for name, state in self.health.items()
        }


# Shared backend instance
orchestrator = AdaptiveHybridOrchestrator()
