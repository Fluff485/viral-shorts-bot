from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from gta6_shorts.trends import category_to_hashtag, classify_niche

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
RUPLOAD_BASE_URL = f"https://rupload.facebook.com/ig-api-upload/{GRAPH_API_VERSION}"

_HASHTAG_STRIP_RE = re.compile(r"(?:\s+#\w+)+\s*$")


def format_instagram_caption(
    *,
    raw_title: str,
    broadcaster: str,
    game_name: str,
    peak_mps: float | None = None,
    niche: str | None = None,
) -> str:
    """Create an Instagram Reels-optimized caption across IRL, Breaking Events & Gaming (<=2200 chars)."""
    resolved_niche = niche or classify_niche(game_name, raw_title)
    primary_tag = category_to_hashtag(game_name, resolved_niche)

    collapsed = " ".join(raw_title.split())
    clean_title = _HASHTAG_STRIP_RE.sub("", collapsed).strip() or f"{broadcaster} went viral!"
    speed_note = f" • Peak chat: {peak_mps:.1f} msgs/sec" if peak_mps else ""
    credit = f"Credit: @{broadcaster}{speed_note}"

    if resolved_niche == "gaming":
        tags = (
            "#GTA6 #GTAVI #GrandTheftAutoVI #Gaming #GamingReels #TwitchClips #Reels"
            if primary_tag == "#GTA6"
            else f"{primary_tag} #Gaming #GamingReels #TwitchClips #ViralReels #Reels"
        )
    else:
        tags = f"{primary_tag} #ViralMoments #StreamerClips #TrendingReels #ExplorePage #Reels"

    max_title = 2200 - len(credit) - len(tags) - 8
    if len(clean_title) > max_title:
        clean_title = clean_title[: max_title - 1].rstrip() + "…"
    return f"{clean_title}\n\n{credit}\n\n{tags}"


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


class InstagramUploader:
    """Publishes local 9:16 MP4 files to Instagram Reels via Meta's Resumable Graph API.

    Uses `upload_type=resumable` + `rupload.facebook.com` so local MP4 files upload directly
    from disk without requiring an external public S3/cloud URL.
    """

    def __init__(
        self,
        *,
        account_id: str,
        access_token: str = "",
        app_id: str = "",
        app_secret: str = "",
        token_file: Path = Path("instagram_token.json"),
        timeout: int = 30,
    ) -> None:
        self.account_id = account_id.strip()
        self._env_access_token = access_token.strip()
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.token_file = token_file
        self.timeout = timeout
        self._session = _build_session()

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> InstagramUploader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _load_token_data(self) -> dict[str, Any] | None:
        if not self.token_file.exists():
            return None
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_token_data(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        expires_in = int(payload.get("expires_in") or 5184000)  # default 60 days
        payload["expires_at"] = now + expires_in
        if self.account_id and not payload.get("account_id"):
            payload["account_id"] = self.account_id
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return payload

    def exchange_for_long_lived_token(self, short_or_current_token: str) -> dict[str, Any]:
        """Exchange a Meta User Access Token for a 60-day long-lived token and persist it."""
        if not self.app_id or not self.app_secret:
            # Save as-is if app_id/app_secret not supplied
            return self._save_token_data({"access_token": short_or_current_token.strip()})

        resp = self._session.get(
            f"{GRAPH_BASE_URL}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": self.app_id,
                "client_secret": self.app_secret,
                "fb_exchange_token": short_or_current_token.strip(),
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"Instagram token exchange failed: {data}")
        return self._save_token_data(data)

    def get_access_token(self) -> str:
        """Resolve valid access token, auto-refreshing 60-day tokens within 7 days of expiry."""
        stored = self._load_token_data()
        now = int(time.time())

        if stored and stored.get("access_token"):
            token = str(stored["access_token"])
            expires_at = int(stored.get("expires_at") or 0)
            if not self.account_id and stored.get("account_id"):
                self.account_id = str(stored["account_id"])
            # Refresh proactively if within 7 days of expiry and app credentials exist
            if expires_at and (expires_at - now) < 7 * 86400 and self.app_id and self.app_secret:
                try:
                    refreshed = self.exchange_for_long_lived_token(token)
                    return str(refreshed["access_token"])
                except Exception as exc:
                    logger.warning("Instagram token proactive refresh failed: %s", exc)
            if not expires_at or expires_at > now:
                return token

        if self._env_access_token:
            return self._env_access_token

        raise ValueError(
            "Missing Instagram credentials. Set INSTAGRAM_ACCOUNT_ID and INSTAGRAM_ACCESS_TOKEN "
            "in .env (or run 'gta6-shorts auth-instagram --token <TOKEN>')."
        )

    def discover_account_info(self, token: str | None = None) -> dict[str, Any]:
        """Auto-discover linked Instagram Professional Account ID & username from Facebook Pages."""
        active_token = (token or "").strip() or self.get_access_token()

        if self.account_id:
            resp = self._session.get(
                f"{GRAPH_BASE_URL}/{self.account_id}",
                params={"fields": "id,username,name", "access_token": active_token},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            return resp.json()

        pages_resp = self._session.get(
            f"{GRAPH_BASE_URL}/me/accounts",
            params={
                "fields": "id,name,instagram_business_account{id,username,name}",
                "access_token": active_token,
            },
            timeout=self.timeout,
        )
        pages_resp.raise_for_status()
        pages = (pages_resp.json() or {}).get("data") or []
        for page in pages:
            ig = page.get("instagram_business_account")
            if ig and ig.get("id"):
                self.account_id = str(ig["id"])
                return {
                    "id": str(ig["id"]),
                    "username": ig.get("username"),
                    "name": ig.get("name"),
                    "facebook_page": page.get("name"),
                }
        raise LookupError(
            "No linked Instagram Professional (Creator/Business) account found on your Facebook Pages. "
            "Switch your Instagram account to Creator/Business and link it to a Facebook Page."
        )

    def upload_reel(
        self,
        *,
        video_path: Path,
        caption: str,
        share_to_feed: bool = True,
        poll_interval_sec: float = 5.0,
        max_poll_wait_sec: float = 150.0,
    ) -> tuple[str, str | None]:
        """Upload a local MP4 as an Instagram Reel and return (media_id, permalink)."""
        access_token = self.get_access_token()
        if not self.account_id:
            info = self.discover_account_info(access_token)
            self.account_id = str(info["id"])

        file_size = video_path.stat().st_size

        # Step 1: Initialize resumable REELS container
        init_resp = self._session.post(
            f"{GRAPH_BASE_URL}/{self.account_id}/media",
            data={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption[:2200],
                "share_to_feed": "true" if share_to_feed else "false",
                "access_token": access_token,
            },
            timeout=self.timeout,
        )
        init_resp.raise_for_status()
        init_data = init_resp.json()
        if "id" not in init_data:
            raise RuntimeError(f"Instagram Reels container init failed: {init_data}")

        container_id = str(init_data["id"])
        upload_uri = str(init_data.get("uri") or f"{RUPLOAD_BASE_URL}/{container_id}")

        # Step 2: Upload raw MP4 binary to rupload.facebook.com (requires 'OAuth <token>' header)
        with video_path.open("rb") as fh:
            rupload_resp = self._session.post(
                upload_uri,
                headers={
                    "Authorization": f"OAuth {access_token}",
                    "offset": "0",
                    "file_size": str(file_size),
                    "Content-Type": "video/mp4",
                },
                data=fh,
                timeout=180,
            )
        rupload_resp.raise_for_status()
        rupload_json = rupload_resp.json()
        if rupload_json.get("success") is False:
            raise RuntimeError(f"Instagram binary upload rejected: {rupload_json}")

        # Step 3: Poll container processing status until FINISHED
        deadline = time.monotonic() + max_poll_wait_sec
        status_code = "IN_PROGRESS"
        while time.monotonic() < deadline:
            status_resp = self._session.get(
                f"{GRAPH_BASE_URL}/{container_id}",
                params={"fields": "status_code,status", "access_token": access_token},
                timeout=self.timeout,
            )
            status_resp.raise_for_status()
            status_data = status_resp.json()
            status_code = str(status_data.get("status_code") or "")
            if status_code == "FINISHED":
                break
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"Instagram Reel processing failed ({status_code}): {status_data}")
            time.sleep(poll_interval_sec)
        else:
            raise TimeoutError(
                f"Instagram container {container_id} did not reach FINISHED within {max_poll_wait_sec:.0f}s "
                f"(last status={status_code!r})."
            )

        # Step 4: Publish the processed Reel container
        pub_resp = self._session.post(
            f"{GRAPH_BASE_URL}/{self.account_id}/media_publish",
            data={
                "creation_id": container_id,
                "access_token": access_token,
            },
            timeout=self.timeout,
        )
        pub_resp.raise_for_status()
        pub_data = pub_resp.json()
        if "id" not in pub_data:
            raise RuntimeError(f"Instagram media_publish failed: {pub_data}")

        media_id = str(pub_data["id"])
        permalink: str | None = None
        try:
            perm_resp = self._session.get(
                f"{GRAPH_BASE_URL}/{media_id}",
                params={"fields": "permalink", "access_token": access_token},
                timeout=15,
            )
            if perm_resp.ok:
                permalink = perm_resp.json().get("permalink")
        except Exception:
            pass

        logger.info("Uploaded Instagram Reel: id=%s permalink=%s", media_id, permalink or "(n/a)")
        return media_id, permalink
