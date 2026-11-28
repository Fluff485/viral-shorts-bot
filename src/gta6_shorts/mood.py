from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable

VALID_MEME_SFX = frozenset(
    {
        "auto",
        "none",
        "fart_reverb",
        "cartoon_bonk",
        "cartoon_boing",
        "slide_whistle",
        "sad_wah",
    }
)

_LAUGH_RE = re.compile(
    r"\b("
    r"lmao+|lmfao+|rofl|kekw|kekl|omegalul|lulw?|bahaha+|haha+|hehe+|"
    r"dead|crying|im\s+weak|hilarious|funny|goofy|clown\w*"
    r")\b|[😂🤣💀☠️]{1,}",
    re.IGNORECASE,
)

_CRUDE_HUMOR_RE = re.compile(
    r"\b("
    r"fart\w*|shart\w*|poop\w*|turd|toilet|diarrhea|stink\w*|smell\w*|"
    r"booty|ass|cheeks|pants|ripped\s+ass|ayo+|pause|sus"
    r")\b|[💨💩🍑]{1,}",
    re.IGNORECASE,
)

_SLAPSTICK_RE = re.compile(
    r"\b("
    r"bonk|boing|ragdoll|flying|launched|yeet\w*|slipped|tripped|fell|"
    r"scooter|crash\w*|wreck\w*|scratch|pancake|folded|flattened|bounce\w*|"
    r"run\s+over|hit\s+by|truck|bear|npc"
    r")\b",
    re.IGNORECASE,
)

_FAIL_RE = re.compile(
    r"\b("
    r"whiff\w*|sold|choked|throw\w*|threw|so\s+bad|ur\s+so\s+ass|trash|"
    r"garb|fail\w*|soft\s*lock\w*|restart|ff|l\s+driver|cooked|rip"
    r")\b",
    re.IGNORECASE,
)

_SERIOUS_OR_SPOILER_RE = re.compile(
    r"\b("
    r"ending|story|sad|cry\w*|sob\w*|biblethump|relationship|opinion|"
    r"drama|politics|serious|emotional|cutscene|credits|died\s+in\s+story"
    r")\b",
    re.IGNORECASE,
)

_PURE_HYPE_RE = re.compile(
    r"\b("
    r"pog(?:gers|u|champ)?|lets\s*go+|clutch|god\s*tier|goat|cinema|peak|world\s*record|insane\s+win"
    r")\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class MoodAnalysis:
    mood: str  # comedy_crude | comedy_slapstick | comedy_fail | hype_clutch | serious_or_story | neutral_hype
    is_funny: bool
    comedy_score: float  # 0.0 .. 1.0
    laugh_ratio: float
    meme_sfx: str  # "none" | "fart_reverb" | "cartoon_bonk" | "cartoon_boing" | "slide_whistle" | "sad_wah"
    sfx_offset_sec: float
    reason: str


def _pick_deterministic_variant(seed_key: str, choices: tuple[str, ...]) -> str:
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    return choices[digest[0] % len(choices)]


def compute_safe_meme_sfx_time(
    *,
    clip_duration_sec: int = 20,
    lead_in_sec: float = 4.0,
    cta_start_sec: float | None = None,
) -> float:
    """Place the meme sound right on the comedic climax while avoiding intro & 3/4 CTA windows."""
    # Comedic action usually lands ~0.4s before chat starts spamming reactions (lead_in_sec)
    target = max(1.8, min(float(clip_duration_sec) - 3.0, float(lead_in_sec) - 0.2))
    cta_t = cta_start_sec if cta_start_sec is not None else round(clip_duration_sec * 0.72, 2)
    # Keep at least 1.4s clearance from the 3/4 CTA click sound
    if abs(target - cta_t) < 1.4:
        target = max(1.8, cta_t - 2.0)
    return round(target, 2)


def analyze_clip_mood(
    *,
    title: str,
    sample_messages: Iterable[str],
    clip_duration_sec: int = 20,
    lead_in_sec: float = 4.0,
    seed_key: str = "",
) -> MoodAnalysis:
    """Detect the comedic vs. serious/hype mood of a Twitch clip from chat reactions & title.

    Only assigns funny meme SFX (cartoony bonk/boing/slide-whistle, fail wah, or reverb fart)
    when genuine humor signals dominate and no serious/emotional/ending context is present.
    """
    msgs = [m.strip() for m in sample_messages if m and m.strip()]
    clean_title = " ".join(title.split())
    combined_corpus = [clean_title, *msgs]
    total_msgs = max(1, len(msgs))

    # 1. Hard veto on serious, emotional, or story-ending moments
    serious_hits = sum(1 for line in combined_corpus if _SERIOUS_OR_SPOILER_RE.search(line))
    if _SERIOUS_OR_SPOILER_RE.search(clean_title) or serious_hits >= max(2, len(combined_corpus) // 3):
        return MoodAnalysis(
            mood="serious_or_story",
            is_funny=False,
            comedy_score=0.05,
            laugh_ratio=0.0,
            meme_sfx="none",
            sfx_offset_sec=0.0,
            reason="Story/emotional/serious context detected; keeping audio clean.",
        )

    laugh_hits = sum(1 for m in msgs if _LAUGH_RE.search(m))
    crude_hits = sum(1 for line in combined_corpus if _CRUDE_HUMOR_RE.search(line))
    slapstick_hits = sum(1 for line in combined_corpus if _SLAPSTICK_RE.search(line))
    fail_hits = sum(1 for line in combined_corpus if _FAIL_RE.search(line))
    pure_hype_hits = sum(1 for m in msgs if _PURE_HYPE_RE.search(m))

    title_funny_cue = bool(
        _LAUGH_RE.search(clean_title)
        or _SLAPSTICK_RE.search(clean_title)
        or _FAIL_RE.search(clean_title)
        or _CRUDE_HUMOR_RE.search(clean_title)
        or clean_title.lower() in {"lol", "lmao", "bruh", "rip", "oh no"}
    )

    laugh_ratio = round(laugh_hits / total_msgs, 2)
    raw_comedy = (
        laugh_ratio * 0.65
        + min(0.30, (crude_hits + slapstick_hits + fail_hits) * 0.10)
        + (0.18 if title_funny_cue else 0.0)
        - min(0.25, (pure_hype_hits / total_msgs) * 0.35)
    )
    comedy_score = round(max(0.0, min(1.0, raw_comedy)), 2)

    sfx_time = compute_safe_meme_sfx_time(
        clip_duration_sec=clip_duration_sec,
        lead_in_sec=lead_in_sec,
    )
    key = seed_key or clean_title or "clip"

    # Require genuine comedic signal (comedy_score >= 0.42 and at least some laugh/humor cue)
    if comedy_score < 0.42 or (laugh_hits == 0 and not title_funny_cue and crude_hits == 0):
        mood = "hype_clutch" if pure_hype_hits >= 2 else "neutral_hype"
        return MoodAnalysis(
            mood=mood,
            is_funny=False,
            comedy_score=comedy_score,
            laugh_ratio=laugh_ratio,
            meme_sfx="none",
            sfx_offset_sec=0.0,
            reason=f"Hype/excitement clip (comedy_score={comedy_score:.2f}); skipping meme SFX.",
        )

    # Route to the funniest matching meme sound category
    if crude_hits >= 1 and (laugh_hits >= 1 or title_funny_cue):
        return MoodAnalysis(
            mood="comedy_crude",
            is_funny=True,
            comedy_score=comedy_score,
            laugh_ratio=laugh_ratio,
            meme_sfx="fart_reverb",
            sfx_offset_sec=sfx_time,
            reason=f"Crude/toilet/ayo humor in chat & title (comedy_score={comedy_score:.2f}) -> fart_reverb.",
        )

    if slapstick_hits >= fail_hits and slapstick_hits >= 1:
        chosen = _pick_deterministic_variant(
            key, ("cartoon_bonk", "cartoon_boing", "slide_whistle")
        )
        return MoodAnalysis(
            mood="comedy_slapstick",
            is_funny=True,
            comedy_score=comedy_score,
            laugh_ratio=laugh_ratio,
            meme_sfx=chosen,
            sfx_offset_sec=sfx_time,
            reason=f"Slapstick/crash/ragdoll comedy (comedy_score={comedy_score:.2f}) -> {chosen}.",
        )

    if fail_hits >= 1:
        chosen = _pick_deterministic_variant(key, ("sad_wah", "cartoon_bonk", "slide_whistle"))
        return MoodAnalysis(
            mood="comedy_fail",
            is_funny=True,
            comedy_score=comedy_score,
            laugh_ratio=laugh_ratio,
            meme_sfx=chosen,
            sfx_offset_sec=sfx_time,
            reason=f"Funny whiff/fail reaction (comedy_score={comedy_score:.2f}) -> {chosen}.",
        )

    # High-laughter general comedy
    chosen = _pick_deterministic_variant(
        key, ("cartoon_boing", "cartoon_bonk", "fart_reverb", "slide_whistle")
    )
    return MoodAnalysis(
        mood="comedy_slapstick",
        is_funny=True,
        comedy_score=comedy_score,
        laugh_ratio=laugh_ratio,
        meme_sfx=chosen,
        sfx_offset_sec=sfx_time,
        reason=f"High chat laughter ({laugh_ratio:.0%}, score={comedy_score:.2f}) -> {chosen}.",
    )
