from __future__ import annotations

import logging
import math
import re
import statistics
import time
from dataclasses import dataclass
from typing import Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# Twitch public web GQL endpoint & public web client ID used by VOD chat replay tools.
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_PUBLIC_WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
COMMENTS_SHA256 = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"

HYPE_PATTERN = re.compile(
    r"\b("
    r"lulw?|omegalul|kekw|pog(?:gers|u|champ)?|clip\s*it|no\s*way|wtf|omg|bro+|"
    r"insane|crazy|wild|sheesh|ayo+|what+|nah+|holy|goat|w+|l+|lmao+|lmfao+|"
    r"dead|crying|cooked|cinema|peak|gta\s*6|vice\s*city|jason|lucia"
    r")\b|[!?]{3,}",
    re.IGNORECASE,
)

MAX_MSGS_PER_AUTHOR_PER_WINDOW = 2


@dataclass(slots=True)
class ChatMessage:
    offset_sec: float
    author: str
    text: str


@dataclass(slots=True)
class HypeSpike:
    peak_offset_sec: float
    clip_start_sec: float
    clip_end_sec: float
    peak_mps: float
    baseline_mps: float
    z_score: float
    hype_score: float
    unique_chatters: int
    hype_ratio: float
    sample_messages: list[str]


def is_hype_message(text: str) -> bool:
    """Detect whether a Twitch chat message expresses excitement/reaction."""
    stripped = text.strip()
    if not stripped:
        return False
    if HYPE_PATTERN.search(stripped):
        return True
    # ALL-CAPS reaction (e.g. "OH MY GOD", "WAIT WHAT", "NOOOO")
    letters = [ch for ch in stripped if ch.isalpha()]
    if len(letters) >= 4 and sum(1 for ch in letters if ch.isupper()) / len(letters) >= 0.8:
        return True
    return False


def _cap_author_spam(messages: Iterable[ChatMessage], cap: int = MAX_MSGS_PER_AUTHOR_PER_WINDOW) -> tuple[list[ChatMessage], int]:
    """Filter a window of messages so no single spammer/bot contributes more than `cap` messages."""
    per_author: dict[str, int] = {}
    filtered: list[ChatMessage] = []
    for msg in messages:
        seen = per_author.get(msg.author, 0)
        if seen < cap:
            per_author[msg.author] = seen + 1
            filtered.append(msg)
    return filtered, len(per_author)


def _build_gql_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


def fetch_vod_chat(
    vod_id: str,
    start_sec: int = 0,
    end_sec: int | None = None,
    max_pages: int = 250,
    timeout: int = 15,
    pause_sec: float = 0.05,
) -> list[ChatMessage]:
    """Fetch VOD chat replay messages from Twitch's GQL comments endpoint.

    Returns an empty list if chat replay is unavailable or disabled for the VOD.
    """
    headers = {
        "Client-ID": TWITCH_PUBLIC_WEB_CLIENT_ID,
        "Content-Type": "application/json",
    }

    messages: list[ChatMessage] = []
    seen_ids: set[str] = set()
    next_offset = max(0, int(start_sec))

    with _build_gql_session() as session:
        for page in range(max_pages):
            payload = {
                "operationName": "VideoCommentsByOffsetOrCursor",
                "variables": {
                    "videoID": str(vod_id),
                    "contentOffsetSeconds": next_offset,
                },
                "extensions": {
                    "persistedQuery": {
                        "version": 1,
                        "sha256Hash": COMMENTS_SHA256,
                    }
                },
            }

            try:
                resp = session.post(TWITCH_GQL_URL, json=payload, headers=headers, timeout=timeout)
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                logger.warning("Failed fetching chat page %d for VOD %s: %s", page, vod_id, exc)
                break

            if data.get("errors"):
                logger.warning("Twitch GQL error for VOD %s: %s", vod_id, data["errors"])
                break

            video = (data.get("data") or {}).get("video")
            if not video:
                break
            comments = video.get("comments")
            if not comments:
                break

            edges = comments.get("edges") or []
            if not edges:
                break

            reached_end = False
            last_offset = next_offset
            for edge in edges:
                node = edge.get("node") or {}
                msg_id = str(node.get("id") or "")
                offset = float(node.get("contentOffsetSeconds") or 0.0)
                last_offset = max(last_offset, int(offset))
                if end_sec is not None and offset > end_sec:
                    reached_end = True
                    break
                if offset < start_sec:
                    continue
                if msg_id and msg_id in seen_ids:
                    continue
                if msg_id:
                    seen_ids.add(msg_id)

                commenter = node.get("commenter") or {}
                author = (
                    commenter.get("login")
                    or commenter.get("displayName")
                    or f"anon_{msg_id}"
                )
                fragments = (node.get("message") or {}).get("fragments") or []
                text = "".join(str(frag.get("text") or "") for frag in fragments).strip()
                if text:
                    messages.append(ChatMessage(offset_sec=offset, author=str(author), text=text))

            if reached_end:
                break

            page_info = comments.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break

            # Advance by contentOffsetSeconds instead of cursor to avoid Twitch GQL IntegrityCheckFailed
            next_offset = last_offset + 1 if last_offset >= next_offset else next_offset + 1

            if pause_sec > 0:
                time.sleep(pause_sec)

    return messages


def _robust_baseline(values: list[float]) -> tuple[float, float]:
    """Compute (center, spread) robustly using median + MAD so spikes don't distort baseline."""
    if not values:
        return 0.0, 1.0
    if len(values) == 1:
        return values[0], 1.0

    median = statistics.median(values)
    abs_devs = [abs(v - median) for v in values]
    mad = statistics.median(abs_devs)
    robust_std = 1.4826 * mad
    if robust_std > 1e-6:
        return median, robust_std

    std = statistics.pstdev(values)
    return median, max(std, 0.25)


def detect_hype_spikes(
    messages: Iterable[ChatMessage],
    *,
    vod_duration_sec: float | None = None,
    window_sec: int = 10,
    step_sec: int = 5,
    clip_duration_sec: int = 20,
    lead_in_sec: int = 4,
    min_zscore: float = 3.0,
    min_peak_mps: float = 2.5,
    min_unique_chatters: int = 5,
    max_spikes: int = 5,
) -> list[HypeSpike]:
    """Find moments where Twitch chat suddenly explodes with excitement.

    Uses sliding-window message velocity weighted by hype reactions & unique chatter
    diversity, scored against a robust (median/MAD) baseline so huge spikes stand out.
    """
    sorted_msgs = sorted(messages, key=lambda m: m.offset_sec)
    if len(sorted_msgs) < min_unique_chatters:
        return []

    min_t = sorted_msgs[0].offset_sec
    max_t = vod_duration_sec if vod_duration_sec is not None else sorted_msgs[-1].offset_sec
    if max_t <= min_t + window_sec:
        return []

    windows: list[dict[str, object]] = []
    left = 0
    right = 0
    n = len(sorted_msgs)

    t = math.floor(min_t)
    end_limit = math.ceil(max_t - window_sec)
    while t <= end_limit:
        win_end = t + window_sec
        while left < n and sorted_msgs[left].offset_sec < t:
            left += 1
        while right < n and sorted_msgs[right].offset_sec < win_end:
            right += 1

        effective_msgs, unique_authors = _cap_author_spam(sorted_msgs[left:right])
        count = len(effective_msgs)
        mps = count / window_sec
        hype_msgs = [m.text for m in effective_msgs if is_hype_message(m.text)]
        hype_ratio = (len(hype_msgs) / count) if count else 0.0

        diversity = min(1.0, unique_authors / max(1, min_unique_chatters))
        weighted_rate = mps * (1.0 + 0.75 * hype_ratio) * diversity
        samples = hype_msgs[:8] if hype_msgs else [m.text for m in effective_msgs[:8]]

        windows.append(
            {
                "start": float(t),
                "center": float(t + window_sec / 2.0),
                "mps": mps,
                "unique_chatters": unique_authors,
                "hype_ratio": hype_ratio,
                "weighted_rate": weighted_rate,
                "sample_messages": samples,
            }
        )
        t += step_sec

    if not windows:
        return []

    rates = [float(w["weighted_rate"]) for w in windows]
    raw_mps_values = [float(w["mps"]) for w in windows]
    baseline_rate, spread = _robust_baseline(rates)
    baseline_mps = statistics.median(raw_mps_values)

    candidates: list[HypeSpike] = []
    for w in windows:
        mps = float(w["mps"])
        unique_chatters = int(w["unique_chatters"])
        weighted_rate = float(w["weighted_rate"])
        hype_ratio = float(w["hype_ratio"])

        if mps < min_peak_mps or unique_chatters < min_unique_chatters:
            continue

        z_score = (weighted_rate - baseline_rate) / spread
        if z_score < min_zscore:
            continue

        peak_t = float(w["center"])
        clip_start = max(0.0, peak_t - lead_in_sec)
        clip_end = clip_start + clip_duration_sec
        if vod_duration_sec is not None and clip_end > vod_duration_sec:
            clip_end = float(vod_duration_sec)
            clip_start = max(0.0, clip_end - clip_duration_sec)

        hype_score = round(z_score * math.log1p(mps) * (1.0 + hype_ratio), 3)
        candidates.append(
            HypeSpike(
                peak_offset_sec=peak_t,
                clip_start_sec=clip_start,
                clip_end_sec=clip_end,
                peak_mps=round(mps, 2),
                baseline_mps=round(baseline_mps, 2),
                z_score=round(z_score, 2),
                hype_score=hype_score,
                unique_chatters=unique_chatters,
                hype_ratio=round(hype_ratio, 2),
                sample_messages=list(w["sample_messages"]),
            )
        )

    candidates.sort(key=lambda s: s.hype_score, reverse=True)
    selected: list[HypeSpike] = []
    for cand in candidates:
        overlaps = any(
            not (
                cand.clip_end_sec <= existing.clip_start_sec
                or cand.clip_start_sec >= existing.clip_end_sec
            )
            for existing in selected
        )
        if not overlaps:
            selected.append(cand)
        if len(selected) >= max_spikes:
            break

    return selected


def score_clip_window(
    messages: Iterable[ChatMessage],
    clip_start_sec: float,
    clip_end_sec: float,
) -> tuple[float, float, int, float, list[str], float]:
    """Score how crazy chat was during an existing Twitch clip's VOD window.

    Applies per-author anti-spam capping so single-user spam doesn't inflate clip scores.
    Returns (hype_score, peak_mps, unique_chatters, hype_ratio, sample_messages, peak_rel_sec).
    """
    duration = max(1.0, clip_end_sec - clip_start_sec)
    raw_window = sorted(
        (m for m in messages if clip_start_sec <= m.offset_sec <= clip_end_sec),
        key=lambda m: m.offset_sec,
    )
    if not raw_window:
        return 0.0, 0.0, 0, 0.0, [], 0.0

    # Measure peak 5-second burst inside the clip with per-author spam cap
    burst_window = min(5.0, duration)
    best_burst = 0
    best_burst_end = raw_window[0].offset_sec
    left = 0
    for right, msg in enumerate(raw_window):
        while raw_window[left].offset_sec < msg.offset_sec - burst_window:
            left += 1
        capped_burst, _ = _cap_author_spam(raw_window[left : right + 1])
        if len(capped_burst) > best_burst:
            best_burst = len(capped_burst)
            best_burst_end = msg.offset_sec

    dedup_window, unique_chatters = _cap_author_spam(raw_window, cap=3)
    peak_mps = round(best_burst / burst_window, 2)
    hype_msgs = [m.text for m in dedup_window if is_hype_message(m.text)]
    hype_ratio = round(len(hype_msgs) / max(1, len(dedup_window)), 2)

    hype_score = round(peak_mps * math.log1p(unique_chatters) * (1.0 + hype_ratio), 3)
    samples = hype_msgs[:8] if hype_msgs else [m.text for m in dedup_window[:8]]
    peak_rel_sec = max(0.0, best_burst_end - clip_start_sec)
    return hype_score, peak_mps, unique_chatters, hype_ratio, samples, peak_rel_sec
