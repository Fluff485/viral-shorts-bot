from __future__ import annotations

import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gta6_shorts.chat_hype import detect_hype_spikes, fetch_vod_chat, score_clip_window
from gta6_shorts.config import Settings
from gta6_shorts.diagnostics import classify_exception
from gta6_shorts.instagram import InstagramUploader, format_instagram_caption
from gta6_shorts.mood import analyze_clip_mood
from gta6_shorts.storage import StateStore
from gta6_shorts.tiktok import TikTokUploader, format_tiktok_caption
from gta6_shorts.trends import (
    SKIP_TWITCH_CATEGORIES,
    TrendReport,
    build_trend_report,
    classify_niche,
    default_watchlist_path,
    match_candidate_trends,
)
from gta6_shorts.twitch import TwitchClient, TwitchClip
from gta6_shorts.video import (
    download_clip,
    download_vod_segment,
    extract_preview_frames,
    format_as_short,
)
from gta6_shorts.youtube import YouTubeUploader, format_short_metadata

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CandidateMoment:
    source_key: str
    source_type: str  # "clip" | "vod_spike" | "youtube_clip"
    broadcaster: str
    title: str
    source_url: str
    hype_score: float
    peak_mps: float
    unique_chatters: int
    hype_ratio: float
    sample_messages: list[str]
    view_count: int = 0
    start_sec: float | None = None
    end_sec: float | None = None
    clip_trim_start_sec: float | None = None
    category_name: str = ""
    niche: str = "gaming"
    views_per_hour: float = 0.0
    matched_trends: list[str] = field(default_factory=list)
    is_breaking_event: bool = False


@dataclass(slots=True)
class ProcessedResult:
    candidate: CandidateMoment
    short_path: Path
    youtube_video_id: str | None
    tiktok_publish_id: str | None = None
    instagram_media_id: str | None = None


def _safe_slug(value: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_")
    return (slug or "moment")[:max_len]


def _format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _record_stage_exception(
    store: StateStore,
    exc: BaseException,
    *,
    stage: str,
    source_key: str | None = None,
    auto_recovered: bool = False,
) -> None:
    diag = classify_exception(exc, stage=stage)
    quarantined = False
    if source_key and diag.quarantine_source and not auto_recovered:
        quarantined = store.record_source_failure(source_key, diag.message)
    store.record_incident(
        stage=stage,
        category=diag.category,
        error_type=diag.error_type,
        message=diag.message,
        remediation=diag.remediation,
        traceback_text=diag.traceback_text,
        source_key=source_key,
        auto_recovered=auto_recovered,
        context={"quarantined": quarantined},
    )


def _is_omni_trending_mode(game_name: str) -> bool:
    return (game_name or "").strip().lower() in {"trending", "all", "auto", "*", "viral"}


def _build_sub_text(candidate: CandidateMoment) -> str:
    if candidate.peak_mps > 0:
        return f"@{candidate.broadcaster} | {candidate.peak_mps:.1f} chat msgs/sec"
    cat_label = candidate.category_name or candidate.niche.upper()
    if candidate.view_count > 0:
        return f"@{candidate.broadcaster} | {candidate.view_count:,} views • {cat_label}"
    return f"@{candidate.broadcaster} | Trending {cat_label}"


def _score_single_clip(
    clip: TwitchClip,
    settings: Settings,
    is_target: bool,
    *,
    category_name: str = "",
    trend_report: TrendReport | None = None,
) -> CandidateMoment | None:
    now = datetime.now(timezone.utc)
    age_hours = max(0.35, (now - clip.created_at).total_seconds() / 3600.0)
    views_per_hour = round(clip.view_count / age_hours, 1)

    hype_score = 0.0
    peak_mps = 0.0
    unique_chatters = 0
    hype_ratio = 0.0
    samples: list[str] = []
    peak_rel_sec = min(6.0, clip.duration_sec * 0.25)

    if clip.video_id and clip.vod_offset is not None:
        start = max(0, clip.vod_offset - 5)
        end = int(clip.vod_offset + clip.duration_sec + 10)
        try:
            messages = fetch_vod_chat(
                clip.video_id,
                start_sec=start,
                end_sec=end,
                max_pages=8,
            )
        except Exception:
            messages = []
        if messages:
            hype_score, peak_mps, unique_chatters, hype_ratio, samples, peak_rel_sec = score_clip_window(
                messages,
                clip_start_sec=float(clip.vod_offset),
                clip_end_sec=float(clip.vod_offset + clip.duration_sec),
            )

    # Fallback for IRL / Special Events / DMCA-protected streams where Twitch VOD chat is unpublished
    used_velocity_fallback = False
    if peak_mps < settings.min_peak_mps or unique_chatters < settings.min_unique_chatters:
        min_fallback_views = max(1200, settings.min_clip_views) if not is_target else max(600, settings.min_clip_views // 2)
        if clip.view_count >= min_fallback_views or views_per_hour >= 300.0:
            used_velocity_fallback = True
            hype_score = max(
                hype_score,
                8.0 + math.log1p(views_per_hour) * 3.8 + math.log1p(clip.view_count) * 1.4,
            )
        else:
            return None

    resolved_cat = category_name or settings.game_name
    niche = classify_niche(resolved_cat, clip.title)
    trend_mult, matched_trends, is_breaking = match_candidate_trends(
        title=clip.title,
        broadcaster=clip.broadcaster_name,
        category_name=resolved_cat,
        report=trend_report,
    )

    # Freshness / view-velocity surge boost (anticipating & catching breaking moments early)
    velocity_mult = 1.0
    if views_per_hour >= 2000:
        velocity_mult = 1.85
    elif views_per_hour >= 750:
        velocity_mult = 1.45
    elif views_per_hour >= 250:
        velocity_mult = 1.20
    if age_hours <= 4.0 and clip.view_count >= 500:
        velocity_mult = min(2.2, velocity_mult * 1.25)

    # Slight dampening on pure velocity fallback vs verified chat explosion unless trending/target
    chat_confidence = 0.78 if used_velocity_fallback else 1.0
    creator_mult = 2.4 if is_target else 1.0

    viral_score = round(
        hype_score
        * math.log1p(max(1, clip.view_count))
        * creator_mult
        * velocity_mult
        * trend_mult
        * chat_confidence,
        2,
    )

    clip_trim_start: float | None = None
    if clip.duration_sec > settings.clip_duration_sec:
        max_trim_start = max(0.0, clip.duration_sec - settings.clip_duration_sec)
        clip_trim_start = round(
            min(max_trim_start, max(0.0, peak_rel_sec - settings.lead_in_sec)),
            2,
        )

    return CandidateMoment(
        source_key=f"clip:{clip.clip_id}",
        source_type="clip",
        broadcaster=clip.broadcaster_name,
        title=clip.title,
        source_url=clip.url,
        hype_score=viral_score,
        peak_mps=peak_mps,
        unique_chatters=unique_chatters,
        hype_ratio=hype_ratio,
        sample_messages=samples,
        view_count=clip.view_count,
        clip_trim_start_sec=clip_trim_start,
        category_name=resolved_cat,
        niche=niche,
        views_per_hour=views_per_hour,
        matched_trends=matched_trends,
        is_breaking_event=is_breaking,
    )


def discover_candidates(
    settings: Settings,
    twitch: TwitchClient,
    store: StateStore,
    *,
    trend_report: TrendReport | None = None,
) -> tuple[str, list[CandidateMoment]]:
    """Find the most viral IRL, Breaking-Event, Pop-Culture & Gaming moments across Twitch & YouTube."""
    omni_mode = _is_omni_trending_mode(settings.game_name)
    if trend_report is None:
        trend_report = build_trend_report(
            twitch=twitch,
            watchlist_path=default_watchlist_path(settings.db_path),
            include_youtube_scan=omni_mode and settings.youtube_source_enabled,
            geo=settings.trend_geo,
        )

    candidates: list[CandidateMoment] = []
    effective_lookback = settings.lookback_hours
    if omni_mode and trend_report.breaking_drop_mode:
        # Still scan full lookback for creator gems, while breaking items get 3x surge priority
        logger.info(
            "BREAKING EVENT DROP MODE ACTIVE — prioritizing fresh drops (recommended window %dh)",
            trend_report.recommended_lookback_hours,
        )

    if omni_mode:
        canonical_scope = "Trending (IRL, Events & Gaming)"
        resolved_categories: list[tuple[str, str]] = []
        seen_gids: set[str] = set()
        for cat_name in trend_report.recommended_categories[:7]:
            try:
                gid, cname = twitch.resolve_game_id(cat_name)
                if gid not in seen_gids and cname.lower() not in SKIP_TWITCH_CATEGORIES:
                    seen_gids.add(gid)
                    resolved_categories.append((gid, cname))
            except Exception as exc:
                logger.debug("Skipping unresolved category %r: %s", cat_name, exc)
    else:
        gid, canonical_scope = twitch.resolve_game_id(settings.game_name)
        resolved_categories = [(gid, canonical_scope)]
        logger.info("Resolved Twitch category %r -> id=%s", canonical_scope, gid)

    if settings.mode in {"clips", "both"}:
        creator_map = twitch.resolve_user_ids(list(settings.target_creators))
        target_ids = set(creator_map.values())

        # In omni-trending mode, pull top creators' viral clips across ALL categories (IRL, Events, Games)!
        creator_clips = twitch.get_creator_clips_for_game(
            list(target_ids),
            game_id=None if omni_mode else resolved_categories[0][0],
            lookback_hours=effective_lookback,
            per_creator=12 if omni_mode else 10,
        )

        per_cat_limit = (
            max(15, settings.max_clips_to_scan // max(1, len(resolved_categories)))
            if omni_mode
            else settings.max_clips_to_scan
        )
        category_clips: list[TwitchClip] = []
        for gid, cname in resolved_categories:
            twitch._game_name_cache[gid] = cname
            try:
                category_clips.extend(
                    twitch.get_top_clips(
                        game_id=gid,
                        lookback_hours=effective_lookback,
                        limit=per_cat_limit,
                    )
                )
            except Exception as exc:
                logger.debug("Failed fetching clips for category %s: %s", cname, exc)

        seen_clip_ids: set[str] = set()
        merged_clips: list[TwitchClip] = []
        for clip in [*creator_clips, *category_clips]:
            if clip.clip_id not in seen_clip_ids:
                seen_clip_ids.add(clip.clip_id)
                merged_clips.append(clip)

        # Resolve human-readable category names for all discovered clips
        game_name_map = twitch.resolve_game_names([c.game_id for c in merged_clips if c.game_id])

        now_utc = datetime.now(timezone.utc)
        merged_clips.sort(
            key=lambda c: (
                1
                if (
                    c.broadcaster_id in target_ids
                    or c.broadcaster_name.lower() in settings.target_creators
                )
                else 0,
                c.view_count / max(0.5, (now_utc - c.created_at).total_seconds() / 3600.0),
            ),
            reverse=True,
        )

        logger.info(
            "Fetched %d target-creator clips + %d category clips (%d unique) across %d categories",
            len(creator_clips),
            len(category_clips),
            len(merged_clips),
            len(resolved_categories),
        )

        shortlist_cap = 32 if omni_mode else 24
        shortlist: list[tuple[TwitchClip, bool, str]] = []
        for clip in merged_clips:
            if len(shortlist) >= shortlist_cap:
                break
            source_key = f"clip:{clip.clip_id}"
            if store.is_processed(source_key) or store.is_quarantined(source_key):
                continue

            cat_name = game_name_map.get(clip.game_id, "" if omni_mode else canonical_scope)
            if cat_name.lower() in SKIP_TWITCH_CATEGORIES:
                continue

            is_target = (
                clip.broadcaster_id in target_ids
                or clip.broadcaster_name.lower() in settings.target_creators
            )
            if (
                settings.clip_language
                and not is_target
                and clip.language
                and clip.language != settings.clip_language
            ):
                continue

            min_views = max(250, settings.min_clip_views // 4) if is_target else settings.min_clip_views
            if clip.view_count < min_views:
                continue

            if not is_target and settings.min_broadcaster_followers > 0:
                followers = twitch.get_broadcaster_followers(clip.broadcaster_id)
                if followers < settings.min_broadcaster_followers:
                    continue

            shortlist.append((clip, is_target, cat_name or "Just Chatting"))

        if shortlist:
            workers = min(8, len(shortlist))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(
                        _score_single_clip,
                        clip,
                        settings,
                        is_target,
                        category_name=cat_name,
                        trend_report=trend_report,
                    )
                    for clip, is_target, cat_name in shortlist
                ]
                for fut in as_completed(futures):
                    try:
                        cand = fut.result()
                        if cand is not None:
                            candidates.append(cand)
                    except Exception as exc:
                        _record_stage_exception(store, exc, stage="discover")

        # Also surface short viral YouTube IRL/Trend clips discovered by TrendRadar
        if omni_mode and settings.youtube_source_enabled:
            for yt_item in trend_report.youtube_viral_clips:
                vid = yt_item.get("video_id") or ""
                if not vid:
                    continue
                source_key = f"yt:{vid}"
                if store.is_processed(source_key) or store.is_quarantined(source_key):
                    continue
                views = int(yt_item.get("view_count") or 0)
                if views < max(5_000, settings.min_clip_views * 3):
                    continue
                yt_title = str(yt_item.get("title") or "")
                yt_channel = str(yt_item.get("channel") or "YouTubeCreator")
                yt_niche = str(yt_item.get("niche") or "irl")
                trend_mult, matched_tr, is_brk = match_candidate_trends(
                    title=yt_title,
                    broadcaster=yt_channel,
                    category_name="Trending",
                    report=trend_report,
                )
                yt_score = round(14.0 * math.log1p(views) * trend_mult, 2)
                dur = float(yt_item.get("duration_sec") or 20.0)
                candidates.append(
                    CandidateMoment(
                        source_key=source_key,
                        source_type="youtube_clip",
                        broadcaster=yt_channel,
                        title=yt_title,
                        source_url=str(yt_item["url"]),
                        hype_score=yt_score,
                        peak_mps=0.0,
                        unique_chatters=0,
                        hype_ratio=0.0,
                        sample_messages=[],
                        view_count=views,
                        clip_trim_start_sec=0.0 if dur > settings.clip_duration_sec else None,
                        category_name="Real Life / YouTube Viral",
                        niche=yt_niche,
                        views_per_hour=0.0,
                        matched_trends=matched_tr,
                        is_breaking_event=is_brk,
                    )
                )

    if settings.mode in {"vods", "both"} and resolved_categories:
        vod_gid, vod_cat_name = resolved_categories[0]
        vods = twitch.get_top_vods(
            game_id=vod_gid,
            lookback_hours=settings.lookback_hours,
            limit=settings.max_vods_to_scan,
        )
        logger.info("Fetched %d recent VODs for %s", len(vods), vod_cat_name)
        for vod in vods:
            if settings.min_broadcaster_followers > 0:
                followers = twitch.get_broadcaster_followers(vod.broadcaster_id)
                if followers < settings.min_broadcaster_followers:
                    continue

            messages = fetch_vod_chat(vod.vod_id, start_sec=0, end_sec=vod.duration_sec)
            if not messages:
                continue

            spikes = detect_hype_spikes(
                messages,
                vod_duration_sec=float(vod.duration_sec),
                clip_duration_sec=settings.clip_duration_sec,
                lead_in_sec=settings.lead_in_sec,
                min_zscore=settings.min_chat_zscore,
                min_peak_mps=settings.min_peak_mps,
                min_unique_chatters=settings.min_unique_chatters,
                max_spikes=settings.max_uploads_per_run,
            )
            for spike in spikes:
                bucket = int(spike.peak_offset_sec // 60)
                source_key = f"vod:{vod.vod_id}:m{bucket}"
                if store.is_processed(source_key) or store.is_quarantined(source_key):
                    continue
                ts_url = f"{vod.url}?t={_format_mmss(spike.clip_start_sec)}"
                niche = classify_niche(vod_cat_name, vod.title)
                t_mult, m_trends, is_brk = match_candidate_trends(
                    title=vod.title,
                    broadcaster=vod.broadcaster_name,
                    category_name=vod_cat_name,
                    report=trend_report,
                )
                candidates.append(
                    CandidateMoment(
                        source_key=source_key,
                        source_type="vod_spike",
                        broadcaster=vod.broadcaster_name,
                        title=f"Chat Lost It on {vod.broadcaster_name}'s Stream! ({vod.title})",
                        source_url=ts_url,
                        hype_score=round(spike.hype_score * t_mult, 2),
                        peak_mps=spike.peak_mps,
                        unique_chatters=spike.unique_chatters,
                        hype_ratio=spike.hype_ratio,
                        sample_messages=spike.sample_messages,
                        view_count=vod.view_count,
                        start_sec=spike.clip_start_sec,
                        end_sec=spike.clip_end_sec,
                        category_name=vod_cat_name,
                        niche=niche,
                        matched_trends=m_trends,
                        is_breaking_event=is_brk,
                    )
                )

    candidates.sort(key=lambda c: (1 if c.is_breaking_event else 0, c.hype_score), reverse=True)
    return canonical_scope, candidates


def _build_instagram_uploader(settings: Settings) -> InstagramUploader:
    return InstagramUploader(
        account_id=settings.instagram_account_id,
        access_token=settings.instagram_access_token,
        app_id=settings.instagram_app_id,
        app_secret=settings.instagram_app_secret,
        token_file=settings.instagram_token_file,
    )


def run_pipeline(settings: Settings) -> list[ProcessedResult]:
    """End-to-end self-healing run: discover -> download -> render -> publish (YT / TikTok / IG)."""
    settings.validate_for_run()

    store = StateStore(settings.db_path)
    with TwitchClient(settings.twitch_client_id, settings.twitch_client_secret) as twitch:
        canonical_game, candidates = discover_candidates(settings, twitch, store)

    if not candidates:
        logger.info("No new hype moments met the chat-explosion thresholds.")
        return []

    uploader = (
        None
        if settings.dry_run
        else YouTubeUploader(
            client_secrets_file=settings.youtube_client_secrets_file,
            token_file=settings.youtube_token_file,
        )
    )
    tiktok_uploader = (
        TikTokUploader(
            client_key=settings.tiktok_client_key,
            client_secret=settings.tiktok_client_secret,
            redirect_uri=settings.tiktok_redirect_uri,
            token_file=settings.tiktok_token_file,
        )
        if (not settings.dry_run and settings.tiktok_enabled)
        else None
    )
    instagram_uploader = (
        _build_instagram_uploader(settings)
        if (not settings.dry_run and settings.instagram_enabled)
        else None
    )

    raw_dir = settings.output_dir / "raw"
    shorts_dir = settings.output_dir / "shorts"
    results: list[ProcessedResult] = []
    seen_broadcasters: set[str] = set()

    # Iterate through candidates dynamically so if one candidate fails download/render,
    # it is quarantined and the loop seamlessly heals by picking the next best candidate!
    ordered: list[CandidateMoment] = []
    for cand in candidates:
        if cand.broadcaster.lower() not in seen_broadcasters:
            ordered.append(cand)
            seen_broadcasters.add(cand.broadcaster.lower())
    for cand in candidates:
        if cand not in ordered:
            ordered.append(cand)

    try:
        for candidate in ordered:
            if len(results) >= settings.max_uploads_per_run:
                break

            file_stem = _safe_slug(f"{candidate.broadcaster}_{candidate.source_key}")
            raw_path = raw_dir / f"{file_stem}.mp4"
            short_path = shorts_dir / f"{file_stem}_short.mp4"
            social_short_path = shorts_dir / f"{file_stem}_social_short.mp4"

            try:
                if not raw_path.exists():
                    if candidate.source_type in {"clip", "youtube_clip"}:
                        download_clip(candidate.source_url, raw_path)
                    else:
                        assert candidate.start_sec is not None and candidate.end_sec is not None
                        base_vod_url = candidate.source_url.split("?")[0]
                        download_vod_segment(
                            base_vod_url, candidate.start_sec, candidate.end_sec, raw_path
                        )
            except Exception as exc:
                logger.warning("Download failed for %s; recording incident & moving to next: %s", candidate.source_key, exc)
                _record_stage_exception(store, exc, stage="download", source_key=candidate.source_key)
                continue

            effective_cat = candidate.category_name or canonical_game
            raw_hook = " ".join(candidate.title.split())
            if len(raw_hook) < 6:
                raw_hook = f"{candidate.broadcaster.upper()} GOES VIRAL!"
            sub_text = _build_sub_text(candidate)

            mood_info = analyze_clip_mood(
                title=candidate.title,
                sample_messages=candidate.sample_messages,
                clip_duration_sec=settings.clip_duration_sec,
                lead_in_sec=float(settings.lead_in_sec),
                seed_key=candidate.source_key,
            )
            chosen_meme_sfx = (
                mood_info.meme_sfx if settings.meme_sfx_mode == "auto" else settings.meme_sfx_mode
            )
            logger.info(
                "Clip mood for %s: %s (funny=%s, score=%.2f) -> meme_sfx=%s",
                candidate.source_key,
                mood_info.mood,
                mood_info.is_funny,
                mood_info.comedy_score,
                chosen_meme_sfx,
            )

            need_social_variant = settings.cta_enabled and (
                settings.tiktok_enabled or settings.instagram_enabled or settings.dry_run
            )

            try:
                format_as_short(
                    raw_path,
                    short_path,
                    social_output_path=social_short_path if need_social_variant else None,
                    layout=settings.shorts_layout,
                    cam_corner=settings.cam_corner,
                    start_sec=candidate.clip_trim_start_sec,
                    max_duration_sec=min(59, settings.clip_duration_sec),
                    hook_text=raw_hook,
                    sub_text=sub_text,
                    broadcaster=candidate.broadcaster,
                    overlay_duration_sec=settings.hook_duration_sec,
                    add_sfx=settings.sfx_enabled,
                    add_cta=settings.cta_enabled,
                    meme_sfx=chosen_meme_sfx,
                    meme_sfx_time_sec=mood_info.sfx_offset_sec or 3.8,
                    niche=candidate.niche,
                )
            except Exception as exc:
                logger.warning("Render failed for %s; recording incident & moving to next: %s", candidate.source_key, exc)
                _record_stage_exception(store, exc, stage="render", source_key=candidate.source_key)
                continue

            social_upload_target = (
                social_short_path if social_short_path.exists() else short_path
            )

            video_id: str | None = None
            tiktok_publish_id: str | None = None
            instagram_media_id: str | None = None

            if not settings.dry_run:
                title, description, tags = format_short_metadata(
                    raw_title=candidate.title,
                    broadcaster=candidate.broadcaster,
                    game_name=effective_cat,
                    peak_mps=candidate.peak_mps,
                    source_url=candidate.source_url,
                    niche=candidate.niche,
                    matched_trends=candidate.matched_trends,
                )
                if uploader is not None:
                    if store.count_youtube_uploads_today_pt() >= 6:
                        logger.warning("Skipping YouTube upload: daily 6-video quota already reached.")
                    else:
                        try:
                            video_id = uploader.upload_short(
                                video_path=short_path,
                                title=title,
                                description=description,
                                tags=tags,
                                privacy_status=settings.youtube_privacy,
                                niche=candidate.niche,
                            )
                        except Exception as exc:
                            logger.warning("YouTube upload failed (continuing): %s", exc)
                            _record_stage_exception(store, exc, stage="youtube", source_key=candidate.source_key)

                if tiktok_uploader is not None:
                    tt_caption = format_tiktok_caption(
                        raw_title=candidate.title,
                        broadcaster=candidate.broadcaster,
                        game_name=effective_cat,
                        peak_mps=candidate.peak_mps,
                        is_funny=mood_info.is_funny,
                        niche=candidate.niche,
                        matched_trends=candidate.matched_trends,
                    )
                    try:
                        tiktok_publish_id = tiktok_uploader.upload_video(
                            video_path=social_upload_target,
                            caption=tt_caption,
                            mode=settings.tiktok_mode,
                            privacy_level=settings.tiktok_privacy,
                        )
                    except Exception as exc:
                        logger.warning("TikTok upload failed (continuing): %s", exc)
                        _record_stage_exception(store, exc, stage="tiktok", source_key=candidate.source_key)

                if instagram_uploader is not None:
                    ig_caption = format_instagram_caption(
                        raw_title=candidate.title,
                        broadcaster=candidate.broadcaster,
                        game_name=effective_cat,
                        peak_mps=candidate.peak_mps,
                        niche=candidate.niche,
                    )
                    try:
                        instagram_media_id, _ = instagram_uploader.upload_reel(
                            video_path=social_upload_target,
                            caption=ig_caption,
                            share_to_feed=settings.instagram_share_to_feed,
                        )
                    except Exception as exc:
                        logger.warning("Instagram Reel upload failed (continuing): %s", exc)
                        _record_stage_exception(store, exc, stage="instagram", source_key=candidate.source_key)

                if video_id or tiktok_publish_id or instagram_media_id:
                    store.record_processed(
                        source_key=candidate.source_key,
                        source_type=candidate.source_type,
                        broadcaster=candidate.broadcaster,
                        title=title,
                        source_url=candidate.source_url,
                        hype_score=candidate.hype_score,
                        peak_mps=candidate.peak_mps,
                        local_short_path=short_path,
                        youtube_video_id=video_id,
                        tiktok_publish_id=tiktok_publish_id,
                        instagram_media_id=instagram_media_id,
                    )
            else:
                logger.info("[DRY RUN] Short saved locally at %s (not uploaded)", short_path)

            results.append(
                ProcessedResult(
                    candidate=candidate,
                    short_path=short_path,
                    youtube_video_id=video_id,
                    tiktok_publish_id=tiktok_publish_id,
                    instagram_media_id=instagram_media_id,
                )
            )
    finally:
        if tiktok_uploader is not None:
            tiktok_uploader.close()
        if instagram_uploader is not None:
            instagram_uploader.close()

    return results


def _candidates_cache_path(settings: Settings) -> Path:
    return settings.db_path.parent / "last_candidates.json"


def _load_cached_candidate(settings: Settings, selector: str) -> tuple[str, CandidateMoment]:
    cache_path = _candidates_cache_path(settings)
    if not cache_path.exists():
        raise FileNotFoundError(
            f"Candidate cache not found at {cache_path}. Run 'gta6-shorts list-candidates' first."
        )
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    canonical_game = str(payload.get("game") or settings.game_name)
    items = payload.get("candidates") or []

    chosen: dict[str, Any] | None = None
    if selector.isdigit():
        idx = int(selector) - 1
        if 0 <= idx < len(items):
            chosen = items[idx]
    if chosen is None:
        for item in items:
            if item.get("source_key") == selector or item.get("source_key") == f"clip:{selector}":
                chosen = item
                break
    if chosen is None:
        # Fallback to SQLite processed_moments so historical uploads can be retried from Dashboard
        store = StateStore(settings.db_path)
        rec = store.get_processed(selector) or store.get_processed(f"clip:{selector}")
        if rec is not None:
            return canonical_game, CandidateMoment(
                source_key=rec.source_key,
                source_type=rec.source_type,
                broadcaster=rec.broadcaster,
                title=rec.title,
                source_url=rec.source_url,
                hype_score=rec.hype_score,
                peak_mps=rec.peak_mps,
                unique_chatters=0,
                hype_ratio=0.0,
                sample_messages=[],
                view_count=0,
                category_name=canonical_game,
                niche=classify_niche(canonical_game, rec.title),
            )
        raise LookupError(f"Candidate {selector!r} not found in {cache_path}.")

    return canonical_game, CandidateMoment(
        source_key=str(chosen["source_key"]),
        source_type=str(chosen["source_type"]),
        broadcaster=str(chosen["broadcaster"]),
        title=str(chosen["title"]),
        source_url=str(chosen["source_url"]),
        hype_score=float(chosen["hype_score"]),
        peak_mps=float(chosen["peak_mps"]),
        unique_chatters=int(chosen["unique_chatters"]),
        hype_ratio=float(chosen["hype_ratio"]),
        sample_messages=list(chosen.get("sample_messages") or []),
        view_count=int(chosen.get("view_count") or 0),
        start_sec=chosen.get("start_sec"),
        end_sec=chosen.get("end_sec"),
        clip_trim_start_sec=chosen.get("clip_trim_start_sec"),
        category_name=str(chosen.get("category_name") or ""),
        niche=str(chosen.get("niche") or classify_niche(str(chosen.get("category_name") or canonical_game), str(chosen["title"]))),
        views_per_hour=float(chosen.get("views_per_hour") or 0.0),
        matched_trends=list(chosen.get("matched_trends") or []),
        is_breaking_event=bool(chosen.get("is_breaking_event") or False),
    )


def list_candidates_summary(settings: Settings, limit: int = 12) -> dict[str, Any]:
    """Discover live global trends + top unprocessed viral candidates across IRL, Events & Gaming."""
    settings.validate_for_run()
    store = StateStore(settings.db_path)
    omni = _is_omni_trending_mode(settings.game_name)
    with TwitchClient(settings.twitch_client_id, settings.twitch_client_secret) as twitch:
        trend_report = build_trend_report(
            twitch=twitch,
            watchlist_path=default_watchlist_path(settings.db_path),
            include_youtube_scan=omni and settings.youtube_source_enabled,
            geo=settings.trend_geo,
        )
        canonical_game, candidates = discover_candidates(
            settings, twitch, store, trend_report=trend_report
        )

    yt_today = store.count_youtube_uploads_today_pt()
    top = candidates[: max(1, limit)]
    serialized = []
    for idx, cand in enumerate(top, 1):
        mood_info = analyze_clip_mood(
            title=cand.title,
            sample_messages=cand.sample_messages,
            clip_duration_sec=settings.clip_duration_sec,
            lead_in_sec=float(settings.lead_in_sec),
            seed_key=cand.source_key,
        )
        row = asdict(cand)
        row["index"] = idx
        row["mood"] = mood_info.mood
        row["is_funny"] = mood_info.is_funny
        row["comedy_score"] = mood_info.comedy_score
        row["recommended_meme_sfx"] = mood_info.meme_sfx
        row["mood_reason"] = mood_info.reason
        serialized.append(row)

    payload = {
        "game": canonical_game,
        "breaking_drop_mode": trend_report.breaking_drop_mode,
        "active_events": [asdict(ev) for ev in trend_report.active_events[:6]],
        "top_themes": [asdict(th) for th in trend_report.top_themes[:8]],
        "youtube_uploads_today_pt": yt_today,
        "youtube_quota_remaining": max(0, 6 - yt_today),
        "tiktok_enabled": settings.tiktok_enabled,
        "instagram_enabled": settings.instagram_enabled,
        "candidates": serialized,
    }
    cache_path = _candidates_cache_path(settings)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def parse_cam_crop_spec(spec: str | None) -> str | None:
    """Convert 'x,y,w,h' or 'crop=w:h:x:y' into an ffmpeg crop filter string."""
    if not spec:
        return None
    clean = spec.strip()
    if clean.startswith("crop="):
        return clean
    parts = [p.strip() for p in clean.split(",")]
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        x, y, w, h = parts
        return f"crop={w}:{h}:{x}:{y}"
    raise ValueError(f"Invalid cam_crop {spec!r}. Expected 'x,y,w,h' or 'crop=w:h:x:y'.")


def render_candidate_clip(
    settings: Settings,
    selector: str,
    *,
    hook_text: str | None = None,
    sub_text: str | None = None,
    cam_crop: str | None = None,
    layout: str | None = None,
    start_sec: float | None = None,
    hook_duration_sec: float | None = None,
    add_sfx: bool | None = None,
    add_cta: bool | None = None,
    meme_sfx: str | None = None,
) -> dict[str, Any]:
    """Download, render (YT + TikTok/IG CTA variants), and extract visual inspection previews."""
    canonical_game, candidate = _load_cached_candidate(settings, selector)
    store = StateStore(settings.db_path)
    raw_dir = settings.output_dir / "raw"
    shorts_dir = settings.output_dir / "shorts"
    file_stem = _safe_slug(f"{candidate.broadcaster}_{candidate.source_key}")
    raw_path = raw_dir / f"{file_stem}.mp4"
    short_path = shorts_dir / f"{file_stem}_short.mp4"
    social_short_path = shorts_dir / f"{file_stem}_social_short.mp4"

    try:
        if not raw_path.exists():
            if candidate.source_type in {"clip", "youtube_clip"}:
                download_clip(candidate.source_url, raw_path)
            else:
                assert candidate.start_sec is not None and candidate.end_sec is not None
                base_vod_url = candidate.source_url.split("?")[0]
                download_vod_segment(base_vod_url, candidate.start_sec, candidate.end_sec, raw_path)
    except Exception as exc:
        _record_stage_exception(store, exc, stage="download", source_key=candidate.source_key)
        raise

    chosen_hook = (
        (hook_text or "").strip()
        or " ".join(candidate.title.split())
        or f"{candidate.broadcaster.upper()} GOES VIRAL!"
    )
    chosen_sub = (sub_text or "").strip() or _build_sub_text(candidate)
    chosen_start = start_sec if start_sec is not None else candidate.clip_trim_start_sec
    chosen_layout = layout or settings.shorts_layout
    crop_filter = parse_cam_crop_spec(cam_crop)

    mood_info = analyze_clip_mood(
        title=candidate.title,
        sample_messages=candidate.sample_messages,
        clip_duration_sec=settings.clip_duration_sec,
        lead_in_sec=float(settings.lead_in_sec),
        seed_key=candidate.source_key,
    )
    sfx_mode = (meme_sfx or settings.meme_sfx_mode).strip().lower()
    chosen_meme_sfx = mood_info.meme_sfx if sfx_mode == "auto" else sfx_mode
    use_cta = settings.cta_enabled if add_cta is None else add_cta

    try:
        format_as_short(
            raw_path,
            short_path,
            social_output_path=social_short_path if use_cta else None,
            layout=chosen_layout,
            cam_crop=crop_filter,
            cam_corner=settings.cam_corner,
            start_sec=chosen_start,
            max_duration_sec=min(59, settings.clip_duration_sec),
            hook_text=chosen_hook,
            sub_text=chosen_sub,
            broadcaster=candidate.broadcaster,
            overlay_duration_sec=(
                hook_duration_sec if hook_duration_sec is not None else settings.hook_duration_sec
            ),
            add_sfx=settings.sfx_enabled if add_sfx is None else add_sfx,
            add_cta=use_cta,
            meme_sfx=chosen_meme_sfx,
            meme_sfx_time_sec=mood_info.sfx_offset_sec or 3.8,
            niche=candidate.niche,
        )
        preview_short, preview_raw = extract_preview_frames(
            raw_path,
            short_path,
            start_sec=chosen_start or 0.0,
        )
    except Exception as exc:
        _record_stage_exception(store, exc, stage="render", source_key=candidate.source_key)
        raise

    return {
        "source_key": candidate.source_key,
        "broadcaster": candidate.broadcaster,
        "hook_text": chosen_hook,
        "mood": mood_info.mood,
        "is_funny": mood_info.is_funny,
        "comedy_score": mood_info.comedy_score,
        "meme_sfx_applied": chosen_meme_sfx,
        "raw_path": str(raw_path.resolve()),
        "short_path": str(short_path.resolve()),
        "social_short_path": str(social_short_path.resolve()) if social_short_path.exists() else None,
        "preview_short": str(preview_short.resolve()),
        "preview_raw": str(preview_raw.resolve()),
    }


def publish_candidate_clip(
    settings: Settings,
    selector: str,
    *,
    video_path: Path | None = None,
    hook_text: str | None = None,
    privacy: str | None = None,
    skip_youtube: bool = False,
    skip_tiktok: bool = False,
    skip_instagram: bool = False,
) -> dict[str, Any]:
    """Upload a visually verified Short to YouTube, TikTok, and Instagram Reels."""
    canonical_game, candidate = _load_cached_candidate(settings, selector)
    store = StateStore(settings.db_path)

    file_stem = _safe_slug(f"{candidate.broadcaster}_{candidate.source_key}")
    if video_path is None:
        video_path = settings.output_dir / "shorts" / f"{file_stem}_short.mp4"
    if not video_path.exists():
        raise FileNotFoundError(
            f"Rendered Short not found at {video_path}. Run 'render-clip' first."
        )
    social_candidate = settings.output_dir / "shorts" / f"{file_stem}_social_short.mp4"
    social_video_path = social_candidate if social_candidate.exists() else video_path

    effective_title = (hook_text or "").strip() or candidate.title
    effective_cat = candidate.category_name or canonical_game
    yt_title, yt_desc, yt_tags = format_short_metadata(
        raw_title=effective_title,
        broadcaster=candidate.broadcaster,
        game_name=effective_cat,
        peak_mps=candidate.peak_mps,
        source_url=candidate.source_url,
        niche=candidate.niche,
        matched_trends=candidate.matched_trends,
    )

    youtube_video_id: str | None = None
    youtube_error: str | None = None
    if not skip_youtube:
        if store.count_youtube_uploads_today_pt() >= 6:
            youtube_error = "Skipped YouTube: daily 6-upload quota already reached."
            logger.warning(youtube_error)
        else:
            try:
                yt = YouTubeUploader(
                    client_secrets_file=settings.youtube_client_secrets_file,
                    token_file=settings.youtube_token_file,
                )
                youtube_video_id = yt.upload_short(
                    video_path=video_path,
                    title=yt_title,
                    description=yt_desc,
                    tags=yt_tags,
                    privacy_status=privacy or settings.youtube_privacy,
                    niche=candidate.niche,
                )
            except Exception as exc:
                youtube_error = str(exc)
                logger.warning("YouTube upload failed: %s", exc)
                _record_stage_exception(store, exc, stage="youtube", source_key=candidate.source_key)

    tiktok_publish_id: str | None = None
    tiktok_error: str | None = None
    if not skip_tiktok and settings.tiktok_enabled:
        try:
            with TikTokUploader(
                client_key=settings.tiktok_client_key,
                client_secret=settings.tiktok_client_secret,
                redirect_uri=settings.tiktok_redirect_uri,
                token_file=settings.tiktok_token_file,
            ) as tt:
                mood_for_caption = analyze_clip_mood(
                    title=effective_title,
                    sample_messages=candidate.sample_messages,
                    seed_key=candidate.source_key,
                )
                tt_caption = format_tiktok_caption(
                    raw_title=effective_title,
                    broadcaster=candidate.broadcaster,
                    game_name=effective_cat,
                    peak_mps=candidate.peak_mps,
                    is_funny=mood_for_caption.is_funny,
                    niche=candidate.niche,
                    matched_trends=candidate.matched_trends,
                )
                tiktok_publish_id = tt.upload_video(
                    video_path=social_video_path,
                    caption=tt_caption,
                    mode=settings.tiktok_mode,
                    privacy_level=settings.tiktok_privacy,
                )
        except Exception as exc:
            tiktok_error = str(exc)
            logger.warning("TikTok upload failed: %s", exc)
            _record_stage_exception(store, exc, stage="tiktok", source_key=candidate.source_key)

    instagram_media_id: str | None = None
    instagram_permalink: str | None = None
    instagram_error: str | None = None
    if not skip_instagram and settings.instagram_enabled:
        try:
            with _build_instagram_uploader(settings) as ig:
                ig_caption = format_instagram_caption(
                    raw_title=effective_title,
                    broadcaster=candidate.broadcaster,
                    game_name=effective_cat,
                    peak_mps=candidate.peak_mps,
                    niche=candidate.niche,
                )
                instagram_media_id, instagram_permalink = ig.upload_reel(
                    video_path=social_video_path,
                    caption=ig_caption,
                    share_to_feed=settings.instagram_share_to_feed,
                )
        except Exception as exc:
            instagram_error = str(exc)
            logger.warning("Instagram Reel upload failed: %s", exc)
            _record_stage_exception(store, exc, stage="instagram", source_key=candidate.source_key)

    if youtube_video_id or tiktok_publish_id or instagram_media_id:
        store.record_processed(
            source_key=candidate.source_key,
            source_type=candidate.source_type,
            broadcaster=candidate.broadcaster,
            title=yt_title,
            source_url=candidate.source_url,
            hype_score=candidate.hype_score,
            peak_mps=candidate.peak_mps,
            local_short_path=video_path,
            youtube_video_id=youtube_video_id,
            tiktok_publish_id=tiktok_publish_id,
            instagram_media_id=instagram_media_id,
        )

    return {
        "source_key": candidate.source_key,
        "broadcaster": candidate.broadcaster,
        "title": yt_title,
        "youtube_url": f"https://youtube.com/shorts/{youtube_video_id}" if youtube_video_id else None,
        "youtube_error": youtube_error,
        "tiktok_publish_id": tiktok_publish_id,
        "tiktok_error": tiktok_error,
        "instagram_media_id": instagram_media_id,
        "instagram_permalink": instagram_permalink,
        "instagram_error": instagram_error,
    }


def get_bot_status(settings: Settings, limit: int = 10) -> dict[str, Any]:
    """Return quota status, credential readiness, quarantines, and recent processed uploads."""
    store = StateStore(settings.db_path)
    yt_today = store.count_youtube_uploads_today_pt()
    recent = [asdict(r) for r in store.list_recent(limit=limit)]
    quarantined = store.list_quarantined(limit=10)
    return {
        "game_name": settings.game_name,
        "shorts_layout": settings.shorts_layout,
        "clip_duration_sec": settings.clip_duration_sec,
        "hook_duration_sec": settings.hook_duration_sec,
        "sfx_enabled": settings.sfx_enabled,
        "youtube_authenticated": settings.youtube_token_file.exists(),
        "youtube_privacy": settings.youtube_privacy,
        "youtube_uploads_today_pt": yt_today,
        "youtube_quota_remaining": max(0, 6 - yt_today),
        "tiktok_enabled": settings.tiktok_enabled,
        "tiktok_authenticated": settings.tiktok_token_file.exists(),
        "tiktok_mode": settings.tiktok_mode,
        "instagram_enabled": settings.instagram_enabled,
        "instagram_authenticated": bool(
            settings.instagram_access_token or settings.instagram_token_file.exists()
        ),
        "instagram_account_id": settings.instagram_account_id or None,
        "quarantined_count": len(quarantined),
        "recent_uploads": recent,
    }
