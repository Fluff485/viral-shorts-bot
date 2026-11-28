from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

TWITCH_OAUTH_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_HELIX_BASE = "https://api.twitch.tv/helix"

_DURATION_RE = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def parse_twitch_duration(duration: str) -> int:
    """Convert Twitch duration strings like '3h12m45s' or '45m10s' into seconds."""
    stripped = duration.strip()
    if not stripped:
        return 0
    match = _DURATION_RE.fullmatch(stripped)
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def _build_retry_session(pool_maxsize: int = 12) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.4,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=pool_maxsize, pool_maxsize=pool_maxsize)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


@dataclass(slots=True)
class TwitchVod:
    vod_id: str
    broadcaster_id: str
    broadcaster_name: str
    broadcaster_login: str
    title: str
    url: str
    view_count: int
    duration_sec: int
    created_at: datetime


@dataclass(slots=True)
class TwitchClip:
    clip_id: str
    broadcaster_id: str
    broadcaster_name: str
    title: str
    url: str
    view_count: int
    duration_sec: float
    language: str
    created_at: datetime
    video_id: str | None
    vod_offset: int | None
    game_id: str = ""


class TwitchClient:
    """Resilient, thread-safe Twitch Helix API client using App Access Tokens."""

    def __init__(self, client_id: str, client_secret: str, timeout: int = 20) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._session = _build_retry_session()
        self._access_token: str | None = None
        self._follower_cache: dict[str, int] = {}
        self._game_name_cache: dict[str, str] = {}

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> TwitchClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _authenticate(self) -> str:
        if self._access_token:
            return self._access_token

        resp = self._session.post(
            TWITCH_OAUTH_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        self._access_token = str(payload["access_token"])
        return self._access_token

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        token = self._authenticate()
        headers = {
            "Client-Id": self.client_id,
            "Authorization": f"Bearer {token}",
        }
        resp = self._session.get(
            f"{TWITCH_HELIX_BASE}{path}",
            headers=headers,
            params=params,
            timeout=self.timeout,
        )
        if resp.status_code == 401:
            self._access_token = None
            headers["Authorization"] = f"Bearer {self._authenticate()}"
            resp = self._session.get(
                f"{TWITCH_HELIX_BASE}{path}",
                headers=headers,
                params=params,
                timeout=self.timeout,
            )
        resp.raise_for_status()
        return resp.json()

    def resolve_game_id(self, game_name: str) -> tuple[str, str]:
        """Resolve a Twitch category/game name to (game_id, canonical_name)."""
        exact = self._get("/games", params={"name": game_name}).get("data", [])
        if exact:
            return str(exact[0]["id"]), str(exact[0]["name"])

        search = self._get("/search/categories", params={"query": game_name, "first": 5}).get(
            "data", []
        )
        if search:
            best = search[0]
            logger.info(
                "Exact game match not found for %r; using %r (id=%s)",
                game_name,
                best["name"],
                best["id"],
            )
            return str(best["id"]), str(best["name"])

        raise LookupError(f"Could not find Twitch game/category matching {game_name!r}.")

    def get_top_vods(
        self,
        game_id: str,
        lookback_hours: int = 24,
        limit: int = 5,
    ) -> list[TwitchVod]:
        """Return recent archive VODs for a game sorted by view count."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
        period = "day" if lookback_hours <= 24 else ("week" if lookback_hours <= 168 else "month")
        data = self._get(
            "/videos",
            params={
                "game_id": game_id,
                "type": "archive",
                "sort": "views",
                "period": period,
                "first": min(max(limit * 3, 20), 100),
            },
        ).get("data", [])

        vods: list[TwitchVod] = []
        for item in data:
            created_at = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            if created_at < cutoff:
                continue
            duration_sec = parse_twitch_duration(item.get("duration", ""))
            if duration_sec < 120:
                continue
            vods.append(
                TwitchVod(
                    vod_id=str(item["id"]),
                    broadcaster_id=str(item.get("user_id", "")),
                    broadcaster_name=item.get("user_name") or item.get("user_login", "Unknown"),
                    broadcaster_login=item.get("user_login", ""),
                    title=item.get("title", ""),
                    url=item["url"],
                    view_count=int(item.get("view_count", 0)),
                    duration_sec=duration_sec,
                    created_at=created_at,
                )
            )
            if len(vods) >= limit:
                break
        return vods

    def get_top_clips(
        self,
        game_id: str,
        lookback_hours: int = 168,
        limit: int = 60,
    ) -> list[TwitchClip]:
        """Return recent clips for a game ordered by Twitch's popularity/views."""
        now = datetime.now(timezone.utc)
        started_at = (now - timedelta(hours=lookback_hours)).isoformat().replace("+00:00", "Z")
        ended_at = now.isoformat().replace("+00:00", "Z")

        data = self._get(
            "/clips",
            params={
                "game_id": game_id,
                "started_at": started_at,
                "ended_at": ended_at,
                "first": min(limit, 100),
            },
        ).get("data", [])

        return [self._parse_clip(item) for item in data]

    def resolve_user_ids(self, logins: list[str]) -> dict[str, str]:
        """Resolve Twitch usernames (logins) to {login_lower: user_id}."""
        clean = list(dict.fromkeys(u.strip().lower() for u in logins if u.strip()))
        if not clean:
            return {}
        resolved: dict[str, str] = {}
        for idx in range(0, len(clean), 100):
            batch = clean[idx : idx + 100]
            try:
                data = self._get("/users", params={"login": batch}).get("data", [])
            except Exception as exc:
                logger.debug("Failed resolving user logins %s: %s", batch, exc)
                continue
            for item in data:
                resolved[str(item["login"]).lower()] = str(item["id"])
        return resolved

    def resolve_game_names(self, game_ids: list[str]) -> dict[str, str]:
        """Resolve Twitch game_ids to {game_id: canonical_name} with caching."""
        missing = list(
            dict.fromkeys(
                gid.strip()
                for gid in game_ids
                if gid and gid.strip() and gid.strip() not in self._game_name_cache
            )
        )
        for idx in range(0, len(missing), 100):
            batch = missing[idx : idx + 100]
            try:
                data = self._get("/games", params={"id": batch}).get("data", [])
            except Exception as exc:
                logger.debug("Failed resolving game ids %s: %s", batch, exc)
                continue
            for item in data:
                self._game_name_cache[str(item["id"])] = str(item["name"])
        return dict(self._game_name_cache)

    def get_creator_clips_for_game(
        self,
        broadcaster_ids: list[str],
        game_id: str | None = None,
        lookback_hours: int = 168,
        per_creator: int = 10,
        max_workers: int = 6,
    ) -> list[TwitchClip]:
        """Concurrently fetch top recent clips from target creators (across all categories if game_id is None)."""
        if not broadcaster_ids:
            return []
        # Ensure token is warm before spawning worker threads
        self._authenticate()

        now = datetime.now(timezone.utc)
        started_at = (now - timedelta(hours=lookback_hours)).isoformat().replace("+00:00", "Z")
        ended_at = now.isoformat().replace("+00:00", "Z")
        target_game = str(game_id) if game_id else None

        def _fetch_one(bid: str) -> list[TwitchClip]:
            try:
                data = self._get(
                    "/clips",
                    params={
                        "broadcaster_id": bid,
                        "started_at": started_at,
                        "ended_at": ended_at,
                        "first": min(per_creator, 50),
                    },
                ).get("data", [])
            except Exception as exc:
                logger.debug("Failed fetching clips for broadcaster %s: %s", bid, exc)
                return []
            return [
                self._parse_clip(item)
                for item in data
                if target_game is None or str(item.get("game_id", "")) == target_game
            ]

        clips: list[TwitchClip] = []
        workers = min(max_workers, len(broadcaster_ids))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(_fetch_one, bid) for bid in broadcaster_ids]
            for fut in as_completed(futures):
                clips.extend(fut.result())
        return clips

    @staticmethod
    def _parse_clip(item: dict[str, Any]) -> TwitchClip:
        created_at = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        raw_offset = item.get("vod_offset")
        return TwitchClip(
            clip_id=str(item["id"]),
            broadcaster_id=str(item.get("broadcaster_id", "")),
            broadcaster_name=item.get("broadcaster_name", "Unknown"),
            title=item.get("title", ""),
            url=item["url"],
            view_count=int(item.get("view_count", 0)),
            duration_sec=float(item.get("duration", 30.0)),
            language=str(item.get("language", "")).lower(),
            created_at=created_at,
            video_id=str(item["video_id"]) if item.get("video_id") else None,
            vod_offset=int(raw_offset) if raw_offset is not None else None,
            game_id=str(item.get("game_id") or ""),
        )

    def get_broadcaster_followers(self, broadcaster_id: str) -> int:
        """Return total Twitch follower count for a broadcaster (cached)."""
        if not broadcaster_id:
            return 0
        if broadcaster_id in self._follower_cache:
            return self._follower_cache[broadcaster_id]
        try:
            payload = self._get(
                "/channels/followers",
                params={"broadcaster_id": broadcaster_id, "first": 1},
            )
            total = int(payload.get("total", 0))
        except Exception as exc:
            logger.debug("Failed fetching followers for %s: %s", broadcaster_id, exc)
            total = 0
        self._follower_cache[broadcaster_id] = total
        return total
