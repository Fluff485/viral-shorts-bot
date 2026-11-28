from __future__ import annotations

import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests
import yt_dlp

if TYPE_CHECKING:
    from gta6_shorts.twitch import TwitchClient

logger = logging.getLogger(__name__)

GOOGLE_TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo={geo}"
GOOGLE_NEWS_TOPICS = {
    "irl": "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=en-US&gl=US&ceid=US:en",
    "sports": "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-US&gl=US&ceid=US:en",
}

# Twitch categories that represent Real-Life / Culture / Events rather than video games
IRL_CATEGORY_NAMES = frozenset(
    {
        "just chatting",
        "irl",
        "talk shows & podcasts",
        "travel & outdoors",
        "food & drink",
        "makers & crafting",
    }
)
EVENT_CATEGORY_NAMES = frozenset({"special events"})
SPORTS_CATEGORY_NAMES = frozenset({"sports", "fitness & health"})
MUSIC_CATEGORY_NAMES = frozenset({"music", "djs"})

# Categories unsuitable for viral Shorts curation
SKIP_TWITCH_CATEGORIES = frozenset(
    {
        "always on",
        "slots",
        "virtual casino",
        "poker",
        "asmr",
        "pools, hot tubs, and beaches",
        "animals, aquariums, and zoos",
        "politics",
        "software and game development",
        "co-working & studying",
        "i'm only sleeping",
    }
)

# Noise headlines in Google Trends / News that aren't clippable entertainment/events
_NOISE_HEADLINE_RE = re.compile(
    r"\b("
    r"wordle|connections\s+hints|strands\s+hints|mini\s+crossword|horoscope|"
    r"lawyer|attorney|mortgage|insurance|stock\s+price|lottery|powerball|"
    r"obituary|weather\s+forecast|traffic\s+update"
    r")\b",
    re.IGNORECASE,
)

# Breaking / Drop-Watch trigger terms indicating an event just dropped or is happening live
_BREAKING_DROP_RE = re.compile(
    r"\b("
    r"official\s+trailer|world\s+premiere|live\s+event|just\s+dropped|breaking|"
    r"knockout|ko\b|buzzer\s+beater|championship|grand\s+final|finals|"
    r"awards|red\s+carpet|reveal|announced|launch\s+day|season\s+finale|"
    r"world\s+record|arrested|confronted|collab|subathon|marathon"
    r")\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "what", "when", "where",
        "who", "why", "how", "are", "was", "were", "been", "have", "has", "had", "not",
        "but", "you", "your", "his", "her", "their", "our", "out", "into", "over", "after",
        "before", "about", "just", "more", "most", "some", "new", "live", "stream", "video",
        "videos", "clip", "clips", "watch", "today", "tonight", "now", "2025", "2026", "2027",
        "says", "said", "gets", "got", "goes", "went", "make", "made", "first", "time", "day",
        "week", "year", "game", "gaming", "twitch", "youtube", "shorts", "viral", "official",
        "news", "yahoo", "espn", "hollywood", "reporter", "times", "post", "daily", "sports",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'+-]{2,}")
_LATIN_RATIO_RE = re.compile(r"[A-Za-z0-9]")

DEFAULT_WATCHLIST_EVENTS: list[dict[str, Any]] = [
    {
        "id": "gta6-drops",
        "name": "GTA 6 Trailers, Leaks & Creator Marathons",
        "keywords": ["gta 6", "gta vi", "rockstar games", "vice city", "lucia", "jason gta"],
        "categories": ["Grand Theft Auto VI"],
        "creators": ["kaicenat", "ishowspeed", "xqc", "jynxzi", "caseoh_"],
        "niche": "gaming",
        "drop_time_utc": None,
        "pre_window_min": 30,
        "post_window_hours": 12,
        "enabled": True,
    },
    {
        "id": "mega-streamer-irl-collabs",
        "name": "Mega-Streamer IRL Tours, Subathons & Celebrity Collabs",
        "keywords": [
            "world tour", "in real life", "subathon", "mafiathon", "streamer awards",
            "celebrity", "collab", "mrbeast", "drake", "kevin hart", "lebron",
        ],
        "categories": ["Just Chatting", "IRL", "Special Events"],
        "creators": [
            "kaicenat", "ishowspeed", "plaqueboymax", "jasontheween",
            "stableronaldo", "lacy", "fanum", "agent00", "extraemily",
        ],
        "niche": "irl",
        "drop_time_utc": None,
        "pre_window_min": 30,
        "post_window_hours": 12,
        "enabled": True,
    },
    {
        "id": "major-sports-combat-events",
        "name": "Major Fight Nights, Knockouts & Championship Finals",
        "keywords": [
            "ufc", "knockout", "boxing", "championship", "super bowl",
            "world cup", "champions league", "nba finals", "pgl", "esports world cup",
        ],
        "categories": ["Sports", "Special Events", "Just Chatting"],
        "creators": ["ishowspeed", "kaicenat", "jynxzi", "hasanabi", "xqc"],
        "niche": "sports",
        "drop_time_utc": None,
        "pre_window_min": 30,
        "post_window_hours": 8,
        "enabled": True,
    },
]


@dataclass(slots=True)
class TrendSignal:
    source: str  # "google_trends" | "breaking_news" | "twitch_live" | "twitch_category" | "youtube_viral"
    title: str
    keywords: list[str]
    score: float
    niche: str  # "irl" | "event" | "sports" | "music" | "gaming"
    url: str = ""
    extra: str = ""


@dataclass(slots=True)
class TrendCluster:
    theme: str
    keywords: list[str]
    sources: list[str]
    niche: str
    heat_score: float
    sample_headlines: list[str] = field(default_factory=list)
    is_breaking_drop: bool = False


@dataclass(slots=True)
class WatchlistEvent:
    id: str
    name: str
    keywords: list[str]
    categories: list[str] = field(default_factory=list)
    creators: list[str] = field(default_factory=list)
    niche: str = "event"
    drop_time_utc: str | None = None
    pre_window_min: int = 30
    post_window_hours: int = 8
    enabled: bool = True


@dataclass(slots=True)
class ActiveEvent:
    id: str
    name: str
    status: str  # "DROP_ACTIVE" | "LIVE_SURGE" | "UPCOMING_SOON" | "WATCHING"
    boost_multiplier: float
    recommended_lookback_hours: int
    keywords: list[str]
    categories: list[str]
    creators: list[str]
    niche: str
    reason: str


@dataclass(slots=True)
class TrendReport:
    generated_at: str
    breaking_drop_mode: bool
    recommended_lookback_hours: int
    active_events: list[ActiveEvent]
    top_themes: list[TrendCluster]
    recommended_categories: list[str]
    youtube_viral_clips: list[dict[str, Any]] = field(default_factory=list)


def classify_niche(category_name: str, text: str = "") -> str:
    """Classify a clip/category into 'irl', 'event', 'sports', 'music', or 'gaming'."""
    cat_low = (category_name or "").strip().lower()
    combined = f"{cat_low} {text}".lower()

    if cat_low in EVENT_CATEGORY_NAMES or re.search(
        r"\b(award|awards|premiere|ceremony|red carpet|halftime|parade|gala|keynote)\b",
        combined,
    ):
        return "event"
    if cat_low in SPORTS_CATEGORY_NAMES or re.search(
        r"\b(ufc|boxing|mma|nba|nfl|fifa|premier league|champions league|world cup|knockout|wwe)\b",
        combined,
    ):
        return "sports"
    if cat_low in MUSIC_CATEGORY_NAMES or re.search(
        r"\b(concert|freestyle|cypher|music video|grammy|album drop)\b", combined
    ):
        return "music"
    if cat_low in IRL_CATEGORY_NAMES or cat_low in {"trending", "youtube", "real life"}:
        return "irl"
    return "gaming"


def category_to_hashtag(category_name: str, niche: str = "gaming") -> str:
    """Map a category or game name to a clean primary hashtag (never hardcoding #GTA6 on non-GTA clips)."""
    low = (category_name or "").strip().lower()
    known = {
        "grand theft auto vi": "#GTA6",
        "grand theft auto v": "#GTAV",
        "just chatting": "#IRL",
        "irl": "#IRL",
        "special events": "#LiveEvent",
        "sports": "#Sports",
        "music": "#Music",
        "talk shows & podcasts": "#PodcastClips",
        "counter-strike": "#CS2",
        "call of duty: warzone": "#Warzone",
        "league of legends": "#LeagueOfLegends",
        "valorant": "#Valorant",
        "fortnite": "#Fortnite",
        "minecraft": "#Minecraft",
        "ea sports fc 26": "#FC26",
        "ea sports fc 25": "#FC25",
        "apex legends": "#ApexLegends",
        "marvel rivals": "#MarvelRivals",
        "roblox": "#Roblox",
    }
    if low in known:
        return known[low]
    if niche == "irl":
        return "#IRL"
    if niche == "event":
        return "#LiveEvent"
    if niche == "sports":
        return "#Sports"
    if niche == "music":
        return "#Music"

    words = re.findall(r"[A-Za-z0-9]+", category_name or "")
    if not words:
        return "#Viral"
    camel = "".join(w if w.isupper() else w.capitalize() for w in words)[:22]
    return f"#{camel}"


def _is_mostly_english(text: str) -> bool:
    stripped = "".join(ch for ch in text if not ch.isspace())
    if not stripped:
        return False
    latin = len(_LATIN_RATIO_RE.findall(stripped))
    return (latin / len(stripped)) >= 0.65


def extract_keywords(text: str) -> list[str]:
    """Extract clean lowercase topical keywords and salient 2-word phrases from a headline/title."""
    clean = re.sub(r"\s+-\s+[A-Z][A-Za-z0-9 .&'-]{2,30}$", "", text.strip())
    words = [
        w.lower().strip("'+-")
        for w in _TOKEN_RE.findall(clean)
        if len(w) >= 3 and w.lower().strip("'+-") not in _STOPWORDS and not w.isdigit()
    ]
    seen: set[str] = set()
    out: list[str] = []
    # Keep salient bigrams first (e.g., "kai cenat", "macy's parade", "bronson reed")
    for i in range(len(words) - 1):
        bg = f"{words[i]} {words[i + 1]}"
        if bg not in seen:
            seen.add(bg)
            out.append(bg)
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out[:10]


def _parse_traffic_estimate(raw: str) -> float:
    clean = (raw or "").upper().replace(",", "").replace("+", "").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KM])?$", clean)
    if not m:
        return 1000.0
    val = float(m.group(1))
    mult = {"K": 1_000.0, "M": 1_000_000.0}.get(m.group(2) or "", 1.0)
    return val * mult


def fetch_google_trends_signals(geo: str = "US", timeout: int = 8) -> list[TrendSignal]:
    """Fetch real-time trending searches & associated news context from Google Trends RSS."""
    url = GOOGLE_TRENDS_RSS_URL.format(geo=geo)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ViralTrendRadar/2.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if not resp.ok:
            return []
        root = ET.fromstring(resp.text)
    except Exception as exc:
        logger.debug("Google Trends RSS fetch failed: %s", exc)
        return []

    ns = {"ht": "https://trends.google.com/trending/rss"}
    signals: list[TrendSignal] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        if not title or not _is_mostly_english(title) or _NOISE_HEADLINE_RE.search(title):
            continue
        traffic_raw = item.findtext("ht:approx_traffic", default="1000+", namespaces=ns)
        news_titles = [
            (el.text or "").strip()
            for el in item.findall("ht:news_item/ht:news_item_title", namespaces=ns)
            if (el.text or "").strip()
        ]
        context_headline = news_titles[0] if news_titles else title
        if _NOISE_HEADLINE_RE.search(context_headline):
            continue

        traffic = _parse_traffic_estimate(traffic_raw)
        score = min(100.0, 22.0 + math.log10(max(100.0, traffic)) * 13.0)
        combined_text = f"{title} {context_headline}"
        kws = extract_keywords(combined_text)
        if title.lower() not in kws:
            kws.insert(0, title.lower())

        signals.append(
            TrendSignal(
                source="google_trends",
                title=title,
                keywords=kws[:10],
                score=round(score, 2),
                niche=classify_niche("trending", combined_text),
                extra=context_headline,
            )
        )
    return signals


def fetch_breaking_news_signals(timeout: int = 8) -> list[TrendSignal]:
    """Fetch breaking Entertainment, Pop-Culture & Sports RSS headlines."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ViralTrendRadar/2.0"}
    signals: list[TrendSignal] = []
    for default_niche, url in GOOGLE_NEWS_TOPICS.items():
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if not resp.ok:
                continue
            root = ET.fromstring(resp.text)
        except Exception as exc:
            logger.debug("Google News RSS fetch failed (%s): %s", default_niche, exc)
            continue

        for rank, item in enumerate(root.findall(".//item")[:12]):
            raw_title = (item.findtext("title") or "").strip()
            if not raw_title or not _is_mostly_english(raw_title) or _NOISE_HEADLINE_RE.search(raw_title):
                continue
            clean_title = re.sub(r"\s+-\s+[^-]+$", "", raw_title).strip()
            kws = extract_keywords(clean_title)
            if not kws:
                continue
            base_score = max(25.0, 62.0 - rank * 3.0)
            if _BREAKING_DROP_RE.search(clean_title):
                base_score += 18.0
            signals.append(
                TrendSignal(
                    source="breaking_news",
                    title=clean_title,
                    keywords=kws,
                    score=round(min(95.0, base_score), 2),
                    niche=classify_niche(default_niche, clean_title),
                    url=(item.findtext("link") or "").strip(),
                )
            )
    return signals


def fetch_twitch_live_signals(
    twitch: TwitchClient,
) -> tuple[list[TrendSignal], list[str]]:
    """Inspect Twitch's global top categories & top live streams to detect IRL/Event/Gaming surges."""
    signals: list[TrendSignal] = []
    recommended_cats: list[str] = []

    # Always anchor core IRL + Live Event categories so real-life moments are first-class
    core_anchors = ["Just Chatting", "IRL", "Special Events", "Grand Theft Auto VI"]
    for c in core_anchors:
        recommended_cats.append(c)

    try:
        top_games = twitch._get("/games/top", params={"first": 20}).get("data", [])
        for rank, g in enumerate(top_games):
            name = str(g.get("name") or "").strip()
            if not name or name.lower() in SKIP_TWITCH_CATEGORIES:
                continue
            if name not in recommended_cats and len(recommended_cats) < 9:
                recommended_cats.append(name)
            niche = classify_niche(name)
            score = max(30.0, 82.0 - rank * 3.2)
            signals.append(
                TrendSignal(
                    source="twitch_category",
                    title=name,
                    keywords=[name.lower(), *extract_keywords(name)],
                    score=round(score, 2),
                    niche=niche,
                )
            )
    except Exception as exc:
        logger.debug("Twitch /games/top probe failed: %s", exc)

    try:
        streams = twitch._get("/streams", params={"first": 30, "language": "en"}).get("data", [])
        for s in streams:
            viewers = int(s.get("viewer_count") or 0)
            if viewers < 8_000:
                continue
            streamer = str(s.get("user_name") or "").strip()
            game_name = str(s.get("game_name") or "Just Chatting").strip()
            if game_name.lower() in SKIP_TWITCH_CATEGORIES:
                continue
            st_title = str(s.get("title") or "").strip()
            combined = f"{streamer} {st_title} {game_name}"
            kws = [streamer.lower(), *extract_keywords(st_title)]
            surge_score = min(98.0, 35.0 + math.log10(max(1000, viewers)) * 14.0)
            if viewers >= 35_000 or _BREAKING_DROP_RE.search(st_title):
                surge_score = min(100.0, surge_score + 12.0)
            signals.append(
                TrendSignal(
                    source="twitch_live",
                    title=f"{streamer} ({viewers:,} live): {st_title[:80]}",
                    keywords=kws[:10],
                    score=round(surge_score, 2),
                    niche=classify_niche(game_name, st_title),
                    extra=game_name,
                )
            )
    except Exception as exc:
        logger.debug("Twitch /streams probe failed: %s", exc)

    return signals, recommended_cats


def fetch_youtube_viral_signals_and_clips(
    queries: list[str],
    *,
    per_query: int = 5,
) -> tuple[list[TrendSignal], list[dict[str, Any]]]:
    """Scan YouTube via zero-quota yt-dlp flat search for viral themes & short clippable videos."""
    signals: list[TrendSignal] = []
    short_clips: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    ydl_opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    clean_queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))[:3]
    if not clean_queries:
        return signals, short_clips

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            for q in clean_queries:
                try:
                    info = ydl.extract_info(f"ytsearch{per_query}:{q}", download=False)
                except Exception as exc:
                    logger.debug("yt-dlp search failed for %r: %s", q, exc)
                    continue
                for entry in (info or {}).get("entries") or []:
                    url = str(entry.get("url") or "").strip()
                    title = str(entry.get("title") or "").strip()
                    if not url or not title or url in seen_urls or not _is_mostly_english(title):
                        continue
                    seen_urls.add(url)
                    duration = float(entry.get("duration") or 0.0)
                    views = int(entry.get("view_count") or 0)
                    channel = str(
                        entry.get("channel") or entry.get("uploader") or "YouTubeCreator"
                    ).strip()

                    kws = extract_keywords(title)
                    score = min(92.0, 42.0 + (math.log10(max(100, views)) * 9.0 if views else 12.0))
                    niche = classify_niche("youtube", f"{title} {q}")
                    signals.append(
                        TrendSignal(
                            source="youtube_viral",
                            title=title,
                            keywords=kws,
                            score=round(score, 2),
                            niche=niche,
                            url=url,
                            extra=channel,
                        )
                    )

                    # Short-form or crisp highlight videos (12s..95s) can be directly clipped!
                    if 12.0 <= duration <= 95.0 and not _NOISE_HEADLINE_RE.search(title):
                        short_clips.append(
                            {
                                "video_id": str(entry.get("id") or ""),
                                "title": title,
                                "channel": channel,
                                "url": url,
                                "duration_sec": duration,
                                "view_count": views,
                                "niche": niche,
                                "query": q,
                            }
                        )
    except Exception as exc:
        logger.debug("YouTube viral scan error: %s", exc)

    return signals, short_clips


def synthesize_trend_themes(signals: list[TrendSignal], max_themes: int = 12) -> list[TrendCluster]:
    """Cluster multi-platform signals to surface common viral themes & cross-platform surges."""
    if not signals:
        return []

    kw_buckets: dict[str, list[TrendSignal]] = defaultdict(list)
    for sig in signals:
        for kw in sig.keywords[:6]:
            if len(kw) >= 4:
                kw_buckets[kw].append(sig)

    # Score candidate anchor keywords by weighted signal strength + multi-source convergence
    scored_anchors: list[tuple[tuple[int, float], float, str, list[TrendSignal]]] = []
    for kw, sigs in kw_buckets.items():
        unique_sources = sorted({s.source for s in sigs})
        convergence_mult = 1.0 + 0.55 * (len(unique_sources) - 1)
        specificity = 1.15 if " " in kw else 1.0
        base = sum(s.score for s in sigs[:4]) / max(1, min(len(sigs), 2))
        raw_heat = base * convergence_mult * specificity
        display_heat = min(100.0, raw_heat)
        sort_key = (1 if len(unique_sources) >= 2 else 0, raw_heat)
        scored_anchors.append((sort_key, display_heat, kw, sigs))

    scored_anchors.sort(key=lambda item: item[0], reverse=True)

    clusters: list[TrendCluster] = []
    covered_tokens: set[str] = set()

    for _, heat, anchor_kw, sigs in scored_anchors:
        anchor_parts = set(anchor_kw.split())
        if anchor_parts and anchor_parts.issubset(covered_tokens) and len(sigs) < 3:
            continue

        covered_tokens.update(anchor_parts)
        sources = sorted({s.source for s in sigs})
        headlines = list(dict.fromkeys(s.title for s in sigs))[:3]

        # Pick dominant niche among supporting signals
        niche_counts: dict[str, int] = defaultdict(int)
        for s in sigs:
            niche_counts[s.niche] += 1
        dominant_niche = max(niche_counts.items(), key=lambda kv: kv[1])[0]

        related_kws: list[str] = [anchor_kw]
        for s in sigs:
            for k in s.keywords[:4]:
                if k not in related_kws:
                    related_kws.append(k)

        is_drop = any(_BREAKING_DROP_RE.search(f"{s.title} {s.extra}") for s in sigs)
        pretty_theme = anchor_kw.title() if len(anchor_kw) <= 32 else anchor_kw[:32].title()

        clusters.append(
            TrendCluster(
                theme=pretty_theme,
                keywords=related_kws[:8],
                sources=sources,
                niche=dominant_niche,
                heat_score=round(heat, 2),
                sample_headlines=headlines,
                is_breaking_drop=is_drop,
            )
        )
        if len(clusters) >= max_themes:
            break

    return clusters


def default_watchlist_path(db_path: Path) -> Path:
    return db_path.parent / "events_watchlist.json"


def load_watchlist(path: Path) -> list[WatchlistEvent]:
    """Load anticipated events watchlist from disk, seeding defaults if absent."""
    if not path.exists():
        events = [WatchlistEvent(**item) for item in DEFAULT_WATCHLIST_EVENTS]
        save_watchlist(path, events)
        return events
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [WatchlistEvent(**item) for item in (raw.get("events") or [])]
    except Exception as exc:
        logger.warning("Failed reading watchlist %s (%s); using defaults.", path, exc)
        return [WatchlistEvent(**item) for item in DEFAULT_WATCHLIST_EVENTS]


def save_watchlist(path: Path, events: list[WatchlistEvent]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"events": [asdict(ev) for ev in events]}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def evaluate_active_events(
    watchlist: list[WatchlistEvent],
    signals: list[TrendSignal],
    *,
    now: datetime | None = None,
) -> list[ActiveEvent]:
    """Detect scheduled event drops AND spontaneous live surges happening right now."""
    current = now or datetime.now(timezone.utc)
    active: list[ActiveEvent] = []
    signal_corpus = " | ".join(f"{s.title} {s.extra}".lower() for s in signals)

    for ev in watchlist:
        if not ev.enabled:
            continue

        matched_kws = [kw for kw in ev.keywords if kw.lower() in signal_corpus]
        if ev.drop_time_utc:
            try:
                drop_dt = datetime.fromisoformat(ev.drop_time_utc.replace("Z", "+00:00"))
                if drop_dt.tzinfo is None:
                    drop_dt = drop_dt.replace(tzinfo=timezone.utc)
                window_start = drop_dt - timedelta(minutes=ev.pre_window_min)
                window_end = drop_dt + timedelta(hours=ev.post_window_hours)

                if window_start <= current <= window_end:
                    mins_since = int((current - drop_dt).total_seconds() / 60)
                    active.append(
                        ActiveEvent(
                            id=ev.id,
                            name=ev.name,
                            status="DROP_ACTIVE",
                            boost_multiplier=3.2,
                            recommended_lookback_hours=4,
                            keywords=[k.lower() for k in ev.keywords],
                            categories=list(ev.categories),
                            creators=[c.lower() for c in ev.creators],
                            niche=ev.niche,
                            reason=f"Scheduled drop active ({mins_since:+d} min from drop time) — ultra-fresh clipping engaged.",
                        )
                    )
                    continue
                if timedelta(0) < (window_start - current) <= timedelta(hours=6):
                    hrs_until = round((drop_dt - current).total_seconds() / 3600, 1)
                    active.append(
                        ActiveEvent(
                            id=ev.id,
                            name=ev.name,
                            status="UPCOMING_SOON",
                            boost_multiplier=1.6,
                            recommended_lookback_hours=12,
                            keywords=[k.lower() for k in ev.keywords],
                            categories=list(ev.categories),
                            creators=[c.lower() for c in ev.creators],
                            niche=ev.niche,
                            reason=f"Drops in ~{hrs_until}h — pre-drop hype monitoring active.",
                        )
                    )
                    continue
            except ValueError:
                pass

        if matched_kws:
            active.append(
                ActiveEvent(
                    id=ev.id,
                    name=ev.name,
                    status="LIVE_SURGE" if len(matched_kws) >= 2 else "WATCHING",
                    boost_multiplier=2.4 if len(matched_kws) >= 2 else 1.5,
                    recommended_lookback_hours=12 if len(matched_kws) >= 2 else 48,
                    keywords=[k.lower() for k in ev.keywords],
                    categories=list(ev.categories),
                    creators=[c.lower() for c in ev.creators],
                    niche=ev.niche,
                    reason=f"Live signals matched watchlist keywords: {matched_kws[:4]}",
                )
            )

    # Also auto-detect unscheduled live mega-streams (>= 35,000 live viewers on Twitch)
    for sig in signals:
        if sig.source == "twitch_live" and sig.score >= 95.0:
            active.append(
                ActiveEvent(
                    id=f"live-surge-{sig.keywords[0] if sig.keywords else 'stream'}",
                    name=f"Live Stream Surge: {sig.title[:65]}",
                    status="LIVE_SURGE",
                    boost_multiplier=2.6,
                    recommended_lookback_hours=6,
                    keywords=sig.keywords[:5],
                    categories=[sig.extra] if sig.extra else ["Just Chatting"],
                    creators=[sig.keywords[0]] if sig.keywords else [],
                    niche=sig.niche,
                    reason="High-concurrency live broadcast surge detected on Twitch.",
                )
            )

    return active


def build_trend_report(
    *,
    twitch: TwitchClient | None = None,
    watchlist_path: Path | None = None,
    include_youtube_scan: bool = True,
    geo: str = "US",
) -> TrendReport:
    """Gather all external & live-stream trend signals into a unified TrendReport."""
    signals: list[TrendSignal] = []
    recommended_categories = ["Just Chatting", "IRL", "Special Events", "Grand Theft Auto VI"]

    # Fetch Google Trends + Breaking News concurrently
    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_gt = pool.submit(fetch_google_trends_signals, geo)
        fut_news = pool.submit(fetch_breaking_news_signals)
        fut_tw = pool.submit(fetch_twitch_live_signals, twitch) if twitch is not None else None

        signals.extend(fut_gt.result())
        signals.extend(fut_news.result())
        if fut_tw is not None:
            tw_sigs, tw_cats = fut_tw.result()
            signals.extend(tw_sigs)
            recommended_categories = tw_cats

    prelim_themes = synthesize_trend_themes(signals, max_themes=8)

    yt_clips: list[dict[str, Any]] = []
    if include_youtube_scan:
        yt_queries: list[str] = ["ishowspeed kai cenat viral clip"]
        for th in prelim_themes[:2]:
            yt_queries.append(f"{th.theme} viral moment shorts")
        yt_sigs, yt_clips = fetch_youtube_viral_signals_and_clips(yt_queries, per_query=5)
        signals.extend(yt_sigs)

    top_themes = synthesize_trend_themes(signals, max_themes=12)
    watchlist = load_watchlist(watchlist_path) if watchlist_path is not None else [
        WatchlistEvent(**item) for item in DEFAULT_WATCHLIST_EVENTS
    ]
    active_events = evaluate_active_events(watchlist, signals)

    # Merge any active event categories into recommended Twitch categories
    for ev in active_events:
        if ev.status in {"DROP_ACTIVE", "LIVE_SURGE"}:
            for cat in ev.categories:
                if cat not in recommended_categories:
                    recommended_categories.insert(0, cat)

    breaking_mode = any(ev.status == "DROP_ACTIVE" for ev in active_events) or any(
        t.is_breaking_drop and t.heat_score >= 75.0 for t in top_themes[:4]
    )
    rec_lookback = min(
        [ev.recommended_lookback_hours for ev in active_events],
        default=24 if breaking_mode else 72,
    )

    return TrendReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        breaking_drop_mode=breaking_mode,
        recommended_lookback_hours=rec_lookback,
        active_events=active_events,
        top_themes=top_themes,
        recommended_categories=recommended_categories[:10],
        youtube_viral_clips=yt_clips,
    )


def match_candidate_trends(
    *,
    title: str,
    broadcaster: str,
    category_name: str,
    report: TrendReport | None,
) -> tuple[float, list[str], bool]:
    """Score how strongly a candidate clip aligns with active breaking events & common viral themes."""
    if report is None:
        return 1.0, [], False

    haystack = f"{title} {broadcaster} {category_name}".lower()
    bcast_low = broadcaster.lower()
    cat_low = category_name.lower()

    multiplier = 1.0
    matched_labels: list[str] = []
    is_breaking = False

    # 1. Check active anticipated / live-surge events first
    for ev in report.active_events:
        kw_hit = any(kw in haystack for kw in ev.keywords)
        creator_hit = bcast_low in ev.creators
        cat_hit = any(c.lower() == cat_low for c in ev.categories)
        if kw_hit or (creator_hit and cat_hit and ev.status == "DROP_ACTIVE"):
            multiplier = max(multiplier, ev.boost_multiplier)
            matched_labels.append(f"EVENT:{ev.name}")
            if ev.status in {"DROP_ACTIVE", "LIVE_SURGE"}:
                is_breaking = True

    # 2. Check common cross-platform viral theme clusters
    theme_hits = 0
    for cluster in report.top_themes:
        if any(kw in haystack for kw in cluster.keywords[:5]):
            theme_hits += 1
            matched_labels.append(cluster.theme)
            cluster_boost = 1.15 + min(0.65, (cluster.heat_score / 100.0) * 0.55)
            if len(cluster.sources) >= 2:
                cluster_boost += 0.20
            multiplier = max(multiplier, cluster_boost)
            if cluster.is_breaking_drop:
                is_breaking = True

    if theme_hits >= 2:
        multiplier = min(3.5, multiplier + 0.25)

    if _BREAKING_DROP_RE.search(title):
        is_breaking = True
        multiplier = max(multiplier, 1.45)

    return round(min(3.5, multiplier), 2), list(dict.fromkeys(matched_labels))[:4], is_breaking
