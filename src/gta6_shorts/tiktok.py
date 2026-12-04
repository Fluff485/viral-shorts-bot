from __future__ import annotations

import hashlib
import http.server
import json
import logging
import re
import secrets
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from gta6_shorts.trends import category_to_hashtag, classify_niche

logger = logging.getLogger(__name__)

TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_INBOX_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
TIKTOK_DIRECT_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
TIKTOK_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"

SINGLE_UPLOAD_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_CHUNK_BYTES = 10 * 1024 * 1024


def compute_upload_chunks(video_size: int) -> tuple[int, int]:
    """Return (chunk_size, total_chunk_count) obeying TikTok Content Posting API v2 rules.

    - Files <= 64 MB upload in a single chunk (chunk_size == video_size, total_chunk_count == 1).
    - Files > 64 MB split into DEFAULT_CHUNK_BYTES (10 MB) chunks with floor division so the
      final chunk absorbs any remainder (10 MB .. <20 MB, well under TikTok's 128 MB cap).
    """
    if video_size <= 0:
        raise ValueError(f"Video file is empty ({video_size} bytes)")
    if video_size <= SINGLE_UPLOAD_MAX_BYTES:
        return video_size, 1
    chunk_size = DEFAULT_CHUNK_BYTES
    total_chunks = max(1, video_size // chunk_size)
    return chunk_size, total_chunks

_HASHTAG_STRIP_RE = re.compile(r"(?:\s+#\w+)+\s*$")


_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")


def format_tiktok_caption(
    *,
    raw_title: str,
    broadcaster: str,
    game_name: str,
    peak_mps: float | None = None,
    is_funny: bool = False,
    niche: str | None = None,
    matched_trends: list[str] | None = None,
) -> str:
    """Create a rich TikTok description + dynamic IRL/Event/Gaming hashtags (max 2,200 chars)."""
    resolved_niche = niche or classify_niche(game_name, raw_title)
    primary_tag = category_to_hashtag(game_name, resolved_niche)

    collapsed = " ".join(raw_title.split())
    clean_title = _HASHTAG_STRIP_RE.sub("", collapsed).strip() or f"{broadcaster} went viral!"

    creator_clean = _NON_ALNUM_RE.sub("", broadcaster)
    tag_list: list[str] = [primary_tag]
    if primary_tag == "#GTA6":
        tag_list.append("#GTAVI")
    if creator_clean:
        tag_list.append(f"#{creator_clean}")

    for tr in (matched_trends or [])[:2]:
        tr_clean = _NON_ALNUM_RE.sub("", tr.replace("EVENT:", ""))
        if 3 <= len(tr_clean) <= 24:
            tag_list.append(f"#{tr_clean}")

    if resolved_niche == "gaming":
        if primary_tag == "#GTA6":
            tag_list.append("#GTA6Clips")
        tag_list.extend(["#TwitchClips", "#Gaming"])
        if is_funny:
            tag_list.extend(["#FunnyMoments", "#GamingMemes"])
        else:
            tag_list.append("#TwitchMoments")
    elif resolved_niche == "sports":
        tag_list.extend(["#SportsMoments", "#Highlights", "#ViralClips"])
        if is_funny:
            tag_list.append("#FunnyMoments")
    elif resolved_niche == "event":
        tag_list.extend(["#Breaking", "#PopCulture", "#ViralMoments"])
    else:
        tag_list.extend(["#StreamerClips", "#ViralMoments", "#PopCulture"])
        if is_funny:
            tag_list.extend(["#FunnyMoments", "#Comedy"])

    tag_list.extend(["#Trending", "#Viral", "#FYP"])

    seen_lower: set[str] = set()
    unique_tags: list[str] = []
    for t in tag_list:
        tl = t.lower()
        if tl not in seen_lower:
            seen_lower.add(tl)
            unique_tags.append(t)
    tags_str = " ".join(unique_tags)

    if resolved_niche == "gaming":
        if peak_mps and peak_mps >= 2.0:
            desc_line = (
                f"Twitch chat exploded at {peak_mps:.1f} msgs/sec watching @{broadcaster} in {game_name}! "
                f"Follow for daily viral clips."
            )
        else:
            desc_line = f"@{broadcaster} in {game_name}! Follow for daily viral clips."
    else:
        if peak_mps and peak_mps >= 2.0:
            desc_line = (
                f"Chat went crazy at {peak_mps:.1f} msgs/sec watching @{broadcaster}! "
                f"Follow for the biggest viral moments & breaking drops."
            )
        else:
            desc_line = f"@{broadcaster} went viral! Follow for daily trending moments & breaking drops."

    suffix = f"\n\n{desc_line}\n\n{tags_str}"
    max_title_len = 2200 - len(suffix) - 2
    if len(clean_title) > max_title_len:
        clean_title = clean_title[: max_title_len - 1].rstrip() + "…"
    return f"{clean_title}{suffix}"


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.4,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST", "PUT"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class TikTokUploader:
    """Uploads rendered vertical MP4s to TikTok via Content Posting API v2."""

    def __init__(
        self,
        *,
        client_key: str,
        client_secret: str,
        token_file: Path,
        redirect_uri: str | None = None,
        redirect_port: int = 3455,
        timeout: int = 30,
    ) -> None:
        self.client_key = client_key
        self.client_secret = client_secret
        self.token_file = token_file
        self._custom_redirect_uri = (redirect_uri or "").strip() or None
        self.redirect_port = redirect_port
        self.timeout = timeout
        self._session = _build_session()

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> TikTokUploader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def redirect_uri(self) -> str:
        return self._custom_redirect_uri or f"http://127.0.0.1:{self.redirect_port}/callback/"

    def _load_token(self) -> dict[str, Any] | None:
        if not self.token_file.exists():
            return None
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_token(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        if "expires_in" in payload:
            payload["expires_at"] = now + int(payload["expires_in"]) - 60
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return payload

    def _refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        resp = self._session.post(
            TIKTOK_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": self.client_key,
                "client_secret": self.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"TikTok token refresh failed: {data}")
        return self._save_token(data)

    def authenticate(self, scopes: tuple[str, ...] = ("video.upload", "video.publish")) -> str:
        """Return a valid access token, running OAuth2 + PKCE browser flow if needed."""
        if not self.client_key or not self.client_secret:
            raise ValueError(
                "Missing TIKTOK_CLIENT_KEY or TIKTOK_CLIENT_SECRET in .env. "
                "Create an app at https://developers.tiktok.com/ first."
            )

        existing = self._load_token()
        now = int(time.time())
        if existing and existing.get("access_token"):
            if existing.get("expires_at", 0) > now:
                return str(existing["access_token"])
            if existing.get("refresh_token"):
                refreshed = self._refresh_access_token(str(existing["refresh_token"]))
                return str(refreshed["access_token"])

        code_verifier = secrets.token_urlsafe(64)
        code_challenge = hashlib.sha256(code_verifier.encode("utf-8")).hexdigest()
        state = secrets.token_urlsafe(24)

        result: dict[str, str] = {}

        class _CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if "code" in qs:
                    result["code"] = qs["code"][0]
                    result["state"] = qs.get("state", [""])[0]
                    body = b"<h2>TikTok authorization complete! You can close this tab.</h2>"
                    self.send_response(200)
                else:
                    result["error"] = qs.get("error", ["unknown_error"])[0]
                    body = b"<h2>TikTok authorization failed. Check your terminal.</h2>"
                    self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        try:
            server = http.server.HTTPServer(("127.0.0.1", self.redirect_port), _CallbackHandler)
        except OSError:
            server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)

        actual_port = server.server_address[1]
        active_redirect_uri = (
            self._custom_redirect_uri or f"http://127.0.0.1:{actual_port}/callback/"
        )

        auth_params = urllib.parse.urlencode(
            {
                "client_key": self.client_key,
                "scope": ",".join(scopes),
                "response_type": "code",
                "redirect_uri": active_redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{TIKTOK_AUTH_URL}?{auth_params}"
        logger.info("Please visit this URL to authorize TikTok: %s", auth_url)
        webbrowser.open(auth_url)

        while "code" not in result and "error" not in result:
            server.handle_request()
        server.server_close()

        if "error" in result:
            raise RuntimeError(f"TikTok OAuth failed: {result['error']}")
        if result.get("state") != state:
            raise RuntimeError("TikTok OAuth state mismatch.")

        token_resp = self._session.post(
            TIKTOK_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": self.client_key,
                "client_secret": self.client_secret,
                "code": result["code"],
                "grant_type": "authorization_code",
                "redirect_uri": active_redirect_uri,
                "code_verifier": code_verifier,
            },
            timeout=self.timeout,
        )
        token_resp.raise_for_status()
        token_data = token_resp.json()
        if "access_token" not in token_data:
            raise RuntimeError(f"TikTok token exchange failed: {token_data}")
        saved = self._save_token(token_data)
        return str(saved["access_token"])

    def fetch_publish_status(
        self,
        publish_id: str,
        *,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Query TikTok's Content Posting API status for a publish_id."""
        token = access_token or self.authenticate(scopes=("video.upload", "video.publish"))
        resp = self._session.post(
            TIKTOK_STATUS_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={"publish_id": publish_id},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def upload_video(
        self,
        *,
        video_path: Path,
        caption: str,
        mode: str = "direct",
        privacy_level: str = "SELF_ONLY",
        verify_status: bool = True,
        poll_interval_sec: float = 2.0,
        max_poll_attempts: int = 6,
    ) -> str:
        """Upload a local MP4 to TikTok (inbox drafts or direct post) and return publish_id."""
        access_token = self.authenticate(
            scopes=("video.upload",) if mode == "inbox" else ("video.publish",)
        )
        video_size = video_path.stat().st_size
        chunk_size, total_chunks = compute_upload_chunks(video_size)

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        source_info = {
            "source": "FILE_UPLOAD",
            "video_size": video_size,
            "chunk_size": chunk_size,
            "total_chunk_count": total_chunks,
        }

        # Persist a sidecar .caption.txt beside the MP4 so the full description + hashtags are
        # always preserved on disk even if Sandbox falls back to 'inbox' (which strips post_info).
        if caption:
            try:
                caption_path = video_path.with_suffix(".caption.txt")
                caption_path.write_text(caption[:2200], encoding="utf-8")
            except OSError:
                pass

        if mode == "inbox":
            init_url = TIKTOK_INBOX_INIT_URL
            payload: dict[str, Any] = {"source_info": source_info}
        elif mode == "direct":
            init_url = TIKTOK_DIRECT_INIT_URL
            payload = {
                "post_info": {
                    "title": caption[:2200],
                    "privacy_level": privacy_level,
                    "disable_duet": False,
                    "disable_comment": False,
                    "disable_stitch": False,
                    "video_cover_timestamp_ms": 1200,
                },
                "source_info": source_info,
            }
        else:
            raise ValueError(f"Invalid TikTok mode: {mode!r}. Expected 'inbox' or 'direct'.")

        init_resp = self._session.post(
            init_url, headers=headers, json=payload, timeout=self.timeout
        )
        if not init_resp.ok:
            if (
                mode == "direct"
                and "unaudited_client_can_only_post_to_private_accounts" in init_resp.text
            ):
                logger.warning(
                    "TikTok direct post blocked (app unaudited & account is public). "
                    "Falling back to 'inbox' mode automatically."
                )
                return self.upload_video(
                    video_path=video_path,
                    caption=caption,
                    mode="inbox",
                    privacy_level=privacy_level,
                    verify_status=verify_status,
                    poll_interval_sec=poll_interval_sec,
                    max_poll_attempts=max_poll_attempts,
                )
            if "spam_risk_too_many_pending_share" in init_resp.text:
                raise RuntimeError(
                    "TikTok init failed (400): spam_risk_too_many_pending_share — "
                    "TikTok limits accounts to 5 pending Inbox shares per rolling 24h window. "
                    "Open the TikTok mobile app -> Inbox -> System Notifications to post/clear pending drafts "
                    "(and ensure local + GitHub Actions aren't double-uploading), or wait for the 24h window to reset."
                )
            raise RuntimeError(
                f"TikTok init failed ({init_resp.status_code}): {init_resp.text}"
            )
        init_json = init_resp.json()
        err = init_json.get("error") or {}
        if err.get("code") not in (None, "ok"):
            raise RuntimeError(f"TikTok init failed: {init_json}")

        data = init_json.get("data") or {}
        publish_id = str(data["publish_id"])
        upload_url = str(data["upload_url"])

        with video_path.open("rb") as fh:
            for chunk_idx in range(total_chunks):
                start_byte = chunk_idx * chunk_size
                if chunk_idx == total_chunks - 1:
                    buf = fh.read(video_size - start_byte)
                else:
                    buf = fh.read(chunk_size)
                end_byte = start_byte + len(buf) - 1
                put_resp = self._session.put(
                    upload_url,
                    headers={
                        "Content-Range": f"bytes {start_byte}-{end_byte}/{video_size}",
                        "Content-Length": str(len(buf)),
                        "Content-Type": "video/mp4",
                    },
                    data=buf,
                    timeout=180,
                )
                if put_resp.status_code not in (200, 201, 206):
                    raise RuntimeError(
                        f"TikTok upload chunk {chunk_idx + 1}/{total_chunks} failed "
                        f"({put_resp.status_code}): {put_resp.text}"
                    )

        final_status = "UPLOADED"
        if verify_status:
            for _ in range(max(1, max_poll_attempts)):
                try:
                    status_json = self.fetch_publish_status(publish_id, access_token=access_token)
                except Exception as exc:
                    logger.debug("TikTok status poll error for %s: %s", publish_id, exc)
                    break
                s_data = status_json.get("data") or {}
                status = str(s_data.get("status") or "")
                if status == "FAILED":
                    fail_reason = s_data.get("fail_reason") or status_json
                    raise RuntimeError(
                        f"TikTok processing failed for {publish_id}: {fail_reason}"
                    )
                if status in {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"}:
                    final_status = status
                    break
                if status:
                    final_status = status
                time.sleep(poll_interval_sec)

        logger.info("Uploaded to TikTok (%s, status=%s): publish_id=%s", mode, final_status, publish_id)
        return publish_id
