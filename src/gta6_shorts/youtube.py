from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from gta6_shorts.trends import category_to_hashtag, classify_niche

logger = logging.getLogger(__name__)

YOUTUBE_UPLOAD_SCOPE = ["https://www.googleapis.com/auth/youtube.upload"]
GAMING_CATEGORY_ID = "20"
NICHE_YOUTUBE_CATEGORY_IDS = {
    "gaming": "20",       # Gaming
    "irl": "24",          # Entertainment
    "event": "24",        # Entertainment
    "sports": "17",       # Sports
    "music": "10",        # Music
}
RESUMABLE_CHUNK_BYTES = 4 * 1024 * 1024
RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})

_HASHTAG_STRIP_RE = re.compile(r"(?:\s+#\w+)+\s*$")


def _clean_hook_for_title(raw_title: str, fallback: str) -> str:
    collapsed = " ".join(raw_title.split())
    stripped = _HASHTAG_STRIP_RE.sub("", collapsed).strip()
    return stripped or fallback


def format_short_metadata(
    *,
    raw_title: str,
    broadcaster: str,
    game_name: str,
    peak_mps: float,
    source_url: str,
    niche: str | None = None,
    matched_trends: list[str] | None = None,
) -> tuple[str, str, list[str]]:
    """Create YouTube Shorts-compliant title (<=100 chars), description, and tags across IRL, Events & Gaming."""
    resolved_niche = niche or classify_niche(game_name, raw_title)
    primary_tag = category_to_hashtag(game_name, resolved_niche)

    if resolved_niche == "gaming":
        secondary_tag = "#Gaming"
    elif resolved_niche == "sports":
        secondary_tag = "#Viral"
    elif resolved_niche == "event":
        secondary_tag = "#Breaking"
    else:
        secondary_tag = "#Viral"

    clean_title = _clean_hook_for_title(raw_title, f"{broadcaster} Goes Viral!")
    suffix_parts = list(dict.fromkeys([primary_tag, secondary_tag, "#Shorts"]))
    suffix = " " + " ".join(suffix_parts)
    prefix = f"{broadcaster}: "
    max_body = 100 - len(suffix)
    candidate = (
        f"{prefix}{clean_title}"
        if broadcaster.lower() not in clean_title.lower()
        else clean_title
    )
    if len(candidate) > max_body:
        candidate = candidate[: max_body - 1].rstrip() + "…"
    title = f"{candidate}{suffix}"

    if resolved_niche == "gaming":
        context_line = (
            f"{broadcaster}'s {game_name} moment went crazy "
            f"(peak {peak_mps:.1f} msgs/sec)!"
            if peak_mps > 0
            else f"Viral {game_name} highlight from {broadcaster}!"
        )
        hash_line = (
            "#GTA6 #GTAVI #GrandTheftAutoVI #Gaming #GamingShorts #TwitchClips #Shorts"
            if primary_tag == "#GTA6"
            else f"{primary_tag} #Gaming #GamingShorts #TwitchClips #Viral #Shorts"
        )
        base_tags = [
            "Shorts",
            game_name,
            primary_tag.lstrip("#"),
            "Twitch Clips",
            broadcaster,
            "Gaming",
        ]
    else:
        context_line = (
            f"The internet lost it during {broadcaster}'s live stream "
            f"(peak {peak_mps:.1f} msgs/sec)!"
            if peak_mps > 0
            else f"Trending viral moment featuring {broadcaster}!"
        )
        hash_line = f"{primary_tag} {secondary_tag} #ViralMoments #StreamerClips #Trending #Shorts"
        base_tags = [
            "Shorts",
            "Viral",
            "Trending",
            primary_tag.lstrip("#"),
            broadcaster,
            "Livestream Moments",
        ]

    for tr in (matched_trends or [])[:2]:
        clean_tr = tr.replace("EVENT:", "").strip()
        if clean_tr:
            base_tags.append(clean_tr[:30])

    description = (
        f"{context_line}\n\n"
        f"Source: {source_url}\n"
        f"Credit: {broadcaster}\n\n"
        f"{hash_line}"
    )

    tags = list(dict.fromkeys(t for t in base_tags if t))
    return title, description, tags


class YouTubeUploader:
    """Uploads formatted vertical clips to YouTube via YouTube Data API v3."""

    def __init__(self, client_secrets_file: Path, token_file: Path) -> None:
        self.client_secrets_file = client_secrets_file
        self.token_file = token_file
        self._service = None

    def authenticate(self) -> Credentials:
        creds: Credentials | None = None
        if self.token_file.exists():
            creds = Credentials.from_authorized_user_file(
                str(self.token_file), YOUTUBE_UPLOAD_SCOPE
            )

        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif not creds or not creds.valid:
            if not self.client_secrets_file.exists():
                raise FileNotFoundError(
                    f"Missing Google OAuth client secrets file: {self.client_secrets_file}. "
                    "Download OAuth Desktop credentials from Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.client_secrets_file), YOUTUBE_UPLOAD_SCOPE
            )
            creds = flow.run_local_server(port=0)

        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(creds.to_json(), encoding="utf-8")
        return creds

    def _get_service(self):
        if self._service is None:
            creds = self.authenticate()
            self._service = build("youtube", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def upload_short(
        self,
        *,
        video_path: Path,
        title: str,
        description: str,
        tags: list[str],
        privacy_status: str = "public",
        category_id: str | None = None,
        niche: str = "gaming",
        max_retries: int = 3,
    ) -> str:
        """Upload a Short MP4 with resumable chunk retry and return the YouTube video ID."""
        service = self._get_service()
        resolved_cat_id = category_id or NICHE_YOUTUBE_CATEGORY_IDS.get(niche, GAMING_CATEGORY_ID)
        body = {
            "snippet": {
                "title": title[:100],
                "description": description,
                "tags": tags,
                "categoryId": resolved_cat_id,
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }
        media = MediaFileUpload(
            str(video_path),
            mimetype="video/mp4",
            chunksize=RESUMABLE_CHUNK_BYTES,
            resumable=True,
        )
        request = service.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        )

        response = None
        attempt = 0
        while response is None:
            try:
                status, response = request.next_chunk()
                if status:
                    logger.info(
                        "YouTube upload progress for %s: %d%%",
                        video_path.name,
                        int(status.progress() * 100),
                    )
            except HttpError as exc:
                if exc.resp.status in RETRYABLE_STATUS_CODES and attempt < max_retries:
                    attempt += 1
                    wait = 2**attempt
                    logger.warning(
                        "Transient YouTube HTTP %d during upload; retrying in %ds (%d/%d)...",
                        exc.resp.status,
                        wait,
                        attempt,
                        max_retries,
                    )
                    time.sleep(wait)
                    continue
                raise

        video_id = str(response["id"])
        logger.info("Uploaded Short: https://youtube.com/shorts/%s", video_id)
        return video_id
