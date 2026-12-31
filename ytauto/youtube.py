"""Step 5: YouTube sign-in and upload (video, thumbnail, subtitles)."""

from __future__ import annotations

import logging
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from .common import Config, PipelineError, Script

log = logging.getLogger(__name__)
# The narrowest single scope that covers video, thumbnail and caption uploads.
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
CLIENT_SECRET = Path("client_secret.json")
TOKEN = Path("token.json")
MAX_RETRIES = 8


class UploadRejected(PipelineError):
    """YouTube definitely refused the video, so nothing was created."""


def _save(creds: Credentials) -> None:
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())


def sign_in() -> None:
    """Interactive browser sign-in; needed once."""
    if not CLIENT_SECRET.exists():
        raise PipelineError(f"{CLIENT_SECRET} not found; see 'YouTube access' in README.md")
    _save(InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES).run_local_server(port=0))


def credentials() -> Credentials:
    """Stored credentials, refreshed. Never opens a browser, so it is safe under cron."""
    again = "run: python -m ytauto auth"
    if not TOKEN.exists():
        raise PipelineError(f"Not signed in to YouTube; {again}")
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise PipelineError(f"YouTube sign-in has expired ({e}); {again}") from None
        except GoogleAuthError as e:
            raise PipelineError(f"Could not reach Google to refresh the sign-in: {e}") from e
        _save(creds)
    return creds


# -------------------------------------------------------------------- metadata
def parse_publish_at(value: str) -> str:
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise PipelineError(f"--publish-at {value!r} is not an ISO time like 2027-01-15T18:00+05:30") from None
    if when.tzinfo is None:
        raise PipelineError("--publish-at needs a UTC offset, e.g. 2027-01-15T18:00+05:30")
    if when <= datetime.now(timezone.utc):
        raise PipelineError("--publish-at must be in the future")
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def chapters(headings: list[str], starts: list[float], end: float) -> str:
    """YouTube only shows chapters when there are 3+, each at least 10 seconds long."""
    bounds = [*starts, end]
    if len(starts) < 3 or any(b - a < 10 for a, b in zip(bounds, bounds[1:])):
        return ""

    def stamp(s: float) -> str:
        h, m, sec = int(s) // 3600, int(s) // 60 % 60, int(s) % 60
        return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"

    return "\n".join(f"{stamp(s)} {h}" for s, h in zip(starts, headings))


def trim_tags(tags: list[str]) -> list[str]:
    """YouTube allows 500 characters in total; a tag with spaces costs 2 more for quotes."""
    kept, used = [], 0
    for tag in dict.fromkeys(t.strip().replace("<", "").replace(">", "").replace(",", " ") for t in tags):
        cost = len(tag) + (2 if " " in tag else 0) + (1 if kept else 0)
        if tag and used + cost <= 500:
            kept.append(tag)
            used += cost
    return kept


def build_metadata(cfg: Config, script: Script, extra: list[str], publish_at: str | None) -> dict:
    def safe(text: str) -> str:
        return text.replace("<", "").replace(">", "").strip()

    description = safe("\n\n".join(part for part in [script.description, *extra] if part))
    title = safe(script.title)
    if len(title) > 100:
        title = title[:100].rsplit(" ", 1)[0]
    status = {
        # YouTube only accepts publishAt on private videos; it turns them public at that time.
        "privacyStatus": "private" if publish_at else cfg.upload.privacy,
        "selfDeclaredMadeForKids": cfg.upload.made_for_kids,
        "containsSyntheticMedia": cfg.upload.contains_synthetic_media,
    }
    if publish_at:
        status["publishAt"] = publish_at
    return {
        "snippet": {
            "title": title,
            # The limit is 5000 bytes, not characters.
            "description": description.encode()[:5000].decode(errors="ignore"),
            "tags": trim_tags(script.tags),
            "categoryId": cfg.upload.category_id,
        },
        "status": status,
    }


# ---------------------------------------------------------------------- upload
def upload_video(youtube, video: Path, metadata: dict) -> str:
    request = youtube.videos().insert(
        part="snippet,status",
        body=metadata,
        media_body=MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 << 20, resumable=True),
    )
    failures, response = 0, None
    while response is None:
        try:
            progress, response = request.next_chunk()
            failures = 0
            if progress:
                log.info("  uploaded %d%%", progress.progress() * 100)
            continue
        except HttpError as e:
            if e.resp.status < 500:
                raise UploadRejected(f"YouTube refused the upload: {e.reason} ({e.resp.status})") from e
            error: Exception = e
        except (OSError, GoogleAuthError) as e:
            error = e
        failures += 1
        if failures > MAX_RETRIES:
            raise PipelineError(f"Upload kept failing: {error}") from error
        delay = random.uniform(0.5, 1) * min(2**failures, 60)
        log.warning("  upload interrupted (%s); resuming in %.0fs", error, delay)
        time.sleep(delay)
    return response["id"]


def upload_extras(cfg: Config, youtube, video_id: str, thumbnail: Path | None, srt: Path) -> None:
    """The video is already up at this point, so problems here are warnings only."""
    if thumbnail:
        try:
            youtube.thumbnails().set(
                videoId=video_id, media_body=MediaFileUpload(str(thumbnail), mimetype="image/jpeg")
            ).execute(num_retries=3)
        except (HttpError, OSError) as e:
            log.warning("Thumbnail not set (custom thumbnails need a phone-verified channel): %s", e)
    try:
        youtube.captions().insert(
            part="snippet",
            body={"snippet": {"videoId": video_id, "language": cfg.upload.caption_language, "name": ""}},
            media_body=MediaFileUpload(str(srt), mimetype="application/octet-stream"),
        ).execute(num_retries=3)
    except (HttpError, OSError) as e:
        log.warning("Subtitles not uploaded: %s", e)


def client():
    return build("youtube", "v3", credentials=credentials(), cache_discovery=False)
