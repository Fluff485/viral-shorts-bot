from __future__ import annotations

import argparse
import json
import logging
import random
import sys
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from pathlib import Path

from gta6_shorts.ai_curator import run_ai_curated_cycle
from gta6_shorts.chat_hype import ChatMessage, detect_hype_spikes
from gta6_shorts.config import Settings
from gta6_shorts.diagnostics import run_doctor
from gta6_shorts.instagram import InstagramUploader
from gta6_shorts.pipeline import (
    get_bot_status,
    list_candidates_summary,
    publish_candidate_clip,
    render_candidate_clip,
    run_pipeline,
)
from gta6_shorts.storage import StateStore
from gta6_shorts.tiktok import TikTokUploader
from gta6_shorts.trends import (
    WatchlistEvent,
    build_trend_report,
    default_watchlist_path,
    load_watchlist,
    save_watchlist,
)
from gta6_shorts.twitch import TwitchClient
from gta6_shorts.youtube import YouTubeUploader


def _configure_logging(verbose: bool, log_file: Path | None = None) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level)
    console.setFormatter(fmt)
    root.addHandler(console)

    if log_file is not None:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(
                log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            fh.setLevel(level)
            fh.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
            )
            root.addHandler(fh)
        except OSError:
            pass


def _cmd_demo() -> int:
    """Offline synthetic demo showing chat-explosion spike detection in action."""
    rng = random.Random(42)
    messages: list[ChatMessage] = []

    normal_lines = ["nice driving", "where is the mission?", "looks clean", "what graphics card?", "hi chat"]
    for sec in range(0, 600):
        if rng.random() < 0.6:
            messages.append(
                ChatMessage(
                    offset_sec=sec + rng.random(),
                    author=f"viewer_{rng.randint(1, 25)}",
                    text=rng.choice(normal_lines),
                )
            )

    hype_lines = [
        "NO WAYYYY",
        "CLIP IT!!!",
        "OH MY GOD WHAT JUST HAPPENED",
        "KEKW",
        "OMEGALUL",
        "GTA 6 IS INSANE",
        "BROOOOO",
        "W CINEMA",
    ]
    for i in range(72):
        messages.append(
            ChatMessage(
                offset_sec=220.0 + (i / 72.0) * 12.0,
                author=f"hype_user_{i % 35}",
                text=rng.choice(hype_lines),
            )
        )

    spikes = detect_hype_spikes(messages, vod_duration_sec=600.0)
    print(f"Scanned {len(messages)} chat messages across a 10-minute simulated GTA 6 VOD.")
    print(f"Detected {len(spikes)} chat explosion(s):\n")
    for idx, spike in enumerate(spikes, 1):
        print(
            f"  #{idx} Peak @ {spike.peak_offset_sec:.1f}s -> "
            f"Short window [{spike.clip_start_sec:.1f}s .. {spike.clip_end_sec:.1f}s]\n"
            f"      Peak chat speed : {spike.peak_mps:.1f} msgs/sec (baseline {spike.baseline_mps:.1f})\n"
            f"      Z-score / Hype  : z={spike.z_score:.1f} | score={spike.hype_score:.2f} | "
            f"chatters={spike.unique_chatters} | hype_ratio={spike.hype_ratio:.0%}\n"
            f"      Sample chat     : {spike.sample_messages[:4]}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gta6-shorts",
        description="Curate viral GTA 6 Twitch moments, render 9:16 Shorts with 3D typography, and publish to YouTube, TikTok & Instagram Reels.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    parser.add_argument("--env-file", type=Path, default=None, help="Path to custom .env file.")

    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the automated Twitch -> Shorts -> YouTube/TikTok/Instagram pipeline.")
    run_p.add_argument("--game", default=None, help="Twitch game/category name (default: Grand Theft Auto VI).")
    run_p.add_argument("--mode", choices=["vods", "clips", "both"], default=None, help="Discovery mode.")
    run_p.add_argument("--max-clips", type=int, default=None, help="Max Shorts to produce per run.")
    run_p.add_argument("--lookback-hours", type=int, default=None, help="How far back to search Twitch.")
    run_p.add_argument("--layout", choices=["split", "crop", "blur"], default=None, help="9:16 Shorts layout (default: split).")
    run_p.add_argument("--cam-corner", choices=["top-left", "top-right", "bottom-left", "bottom-right"], default=None)
    run_p.add_argument("--duration", type=int, default=None, help="Target Short duration in seconds (default: 20).")
    run_p.add_argument("--hook-duration", type=float, default=None, help="Seconds to display the 3D hook overlay (default: 6.5).")
    run_p.add_argument("--no-sfx", action="store_true", help="Disable intro & meme sound effects.")
    run_p.add_argument("--no-cta", action="store_true", help="Disable 3/4 Subscribe/Follow CTA pop-up & click chime.")
    run_p.add_argument(
        "--meme-sfx",
        choices=["auto", "none", "fart_reverb", "cartoon_bonk", "cartoon_boing", "slide_whistle", "sad_wah"],
        default=None,
        help="Mood-based funny meme sound mode (default: auto; 'none' disables).",
    )
    run_p.add_argument("--min-followers", type=int, default=None, help="Minimum broadcaster followers (default: 100000).")
    run_p.add_argument("--min-views", type=int, default=None, help="Minimum clip views (default: 1000).")
    run_p.add_argument("--creators", default=None, help="Comma-separated Twitch usernames to prioritize.")
    run_p.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None, help="YouTube privacy status.")
    run_p.add_argument("--dry-run", action="store_true", help="Render Shorts locally without uploading.")

    list_p = sub.add_parser("list-candidates", help="List top unprocessed viral clips (IRL, Events & Gaming) as JSON.")
    list_p.add_argument("--limit", type=int, default=12, help="Max candidates to output (default: 12).")
    list_p.add_argument("--game", default=None, help="Override scope ('trending' or specific category name).")

    trends_p = sub.add_parser(
        "trends",
        help="Scan live global trends (Google Trends, Breaking News, Twitch Live, YouTube Viral & Event Drops).",
    )
    trends_p.add_argument("--geo", default=None, help="Google Trends country code (default: US).")
    trends_p.add_argument("--no-youtube", action="store_true", help="Skip YouTube viral search scan.")

    events_p = sub.add_parser(
        "events",
        help="Manage the Event Anticipation / Drop-Watch calendar so breaking drops get clipped immediately.",
    )
    events_p.add_argument("--add", default=None, help="Name of anticipated event to watch/clip on drop.")
    events_p.add_argument("--id", default=None, help="Optional custom slug ID for --add or --remove.")
    events_p.add_argument("--keywords", default="", help="Comma-separated keywords triggering the event boost.")
    events_p.add_argument("--categories", default="", help="Comma-separated Twitch categories to monitor.")
    events_p.add_argument("--creators", default="", help="Comma-separated creators to prioritize.")
    events_p.add_argument(
        "--niche",
        choices=["irl", "event", "sports", "music", "gaming"],
        default="event",
        help="Event niche classification.",
    )
    events_p.add_argument(
        "--drop-utc",
        default=None,
        help="Expected ISO-8601 UTC drop timestamp (e.g. '2026-12-05T14:00:00Z') for automatic drop-window surge.",
    )
    events_p.add_argument("--remove", default=None, help="Remove watchlist event by ID.")

    render_p = sub.add_parser("render-clip", help="Render one curated candidate Short and extract preview frames.")
    render_p.add_argument("selector", help="Candidate index (1..N) or source_key from list-candidates.")
    render_p.add_argument("--hook", default=None, help="Custom 3D viral hook headline text.")
    render_p.add_argument("--sub", default=None, help="Optional subtitle / @creator | msgs/sec string.")
    render_p.add_argument("--cam-crop", default=None, help="Manual webcam crop as 'x,y,w,h' if override needed.")
    render_p.add_argument("--layout", choices=["split", "crop", "blur"], default=None, help="9:16 layout override.")
    render_p.add_argument("--start-sec", type=float, default=None, help="Optional trim start offset in seconds.")
    render_p.add_argument("--hook-duration", type=float, default=None, help="Seconds to show hook overlay (default: 6.5).")
    render_p.add_argument("--no-sfx", action="store_true", help="Disable intro & meme sound effects.")
    render_p.add_argument("--no-cta", action="store_true", help="Disable 3/4 Subscribe/Follow CTA pop-up & click chime.")
    render_p.add_argument(
        "--meme-sfx",
        choices=["auto", "none", "fart_reverb", "cartoon_bonk", "cartoon_boing", "slide_whistle", "sad_wah"],
        default=None,
        help="Meme SFX override ('auto' detects mood; or pick fart_reverb/cartoon_bonk/cartoon_boing/slide_whistle/sad_wah/none).",
    )

    pub_p = sub.add_parser("publish", help="Upload a verified Short to YouTube, TikTok, and Instagram Reels.")
    pub_p.add_argument("selector", help="Candidate index (1..N) or source_key from list-candidates.")
    pub_p.add_argument("--video", type=Path, default=None, help="Path to rendered Short MP4.")
    pub_p.add_argument("--hook", default=None, help="Title/hook text for platform metadata.")
    pub_p.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None, help="YouTube privacy override.")
    pub_p.add_argument("--skip-youtube", action="store_true", help="Skip YouTube upload.")
    pub_p.add_argument("--skip-tiktok", action="store_true", help="Skip TikTok upload.")
    pub_p.add_argument("--skip-instagram", action="store_true", help="Skip Instagram Reels upload.")

    status_p = sub.add_parser("status", help="Show quota usage, auth status, and recent uploads as JSON.")
    status_p.add_argument("--limit", type=int, default=10, help="Number of recent uploads to show.")

    doc_p = sub.add_parser("doctor", help="Run autonomous health diagnostics and optional self-repair.")
    doc_p.add_argument("--fix", action="store_true", help="Auto-repair shims, YuNet weights, and broken/stale cache files.")
    doc_p.add_argument("--offline", action="store_true", help="Skip external network API probes.")

    inc_p = sub.add_parser("incidents", help="Inspect structured autonomous error & remediation log as JSON.")
    inc_p.add_argument("--limit", type=int, default=10, help="Max incidents to output (default: 10).")

    quar_p = sub.add_parser("quarantine", help="Quarantine or clear a broken Twitch source_key.")
    quar_p.add_argument("source_key", help="Source key (e.g. 'clip:ABC123') to quarantine or clear.")
    quar_p.add_argument("--reason", default="Manually quarantined by autonomous triage", help="Failure reason.")
    quar_p.add_argument("--clear", action="store_true", help="Remove source_key from quarantine.")

    ig_auth_p = sub.add_parser("auth-instagram", help="Validate/exchange Meta token & discover Instagram Account ID.")
    ig_auth_p.add_argument("--token", default=None, help="Short- or long-lived Meta User Access Token.")

    curate_p = sub.add_parser(
        "curate",
        help="Run the 24/7 autonomous Gemini Pro + Vision AI Curator (discover -> pick -> render -> vision QA -> publish).",
    )
    curate_p.add_argument("--limit", type=int, default=15, help="Number of candidates for Gemini to evaluate (default: 15).")
    curate_p.add_argument("--model", default=None, help="Gemini model override (default: GEMINI_MODEL / gemini-4-carbon).")
    curate_p.add_argument("--game", default=None, help="Override scope ('trending' or specific category).")
    curate_p.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None, help="YouTube privacy override.")
    curate_p.add_argument("--skip-youtube", action="store_true", help="Skip YouTube upload.")
    curate_p.add_argument("--skip-tiktok", action="store_true", help="Skip TikTok upload.")
    curate_p.add_argument("--skip-instagram", action="store_true", help="Skip Instagram Reels upload.")
    curate_p.add_argument("--dry-run", action="store_true", help="Run AI pick + render + Vision QA without uploading.")

    sub.add_parser("auth-youtube", help="Run the one-time YouTube OAuth sign-in flow.")
    sub.add_parser("auth-tiktok", help="Run the one-time TikTok OAuth sign-in flow.")
    sub.add_parser("demo", help="Run an offline chat-explosion detection demo (no API keys needed).")

    dash_p = sub.add_parser("dashboard", help="Run the HTTP dashboard API & Web UI server (for Desktop & Android APK).")
    dash_p.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0 for LAN/Android access).")
    dash_p.add_argument("--port", type=int, default=8787, help="Port to listen on (default: 8787).")
    dash_p.add_argument("--pin", default=None, help="Optional PIN protecting dashboard API requests.")

    desk_p = sub.add_parser("desktop", help="Launch the native Windows Desktop Dashboard App (+ LAN server for Android APK).")
    desk_p.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0 for LAN/Android access).")
    desk_p.add_argument("--port", type=int, default=8787, help="Port to listen on (default: 8787).")
    desk_p.add_argument("--pin", default=None, help="Optional PIN protecting dashboard API requests.")
    desk_p.add_argument("--browser", action="store_true", help="Open in default browser instead of native WebView2 window.")

    sync_p = sub.add_parser("sync-cloud", help="Sync public-safe dashboard snapshot & previews to origin/cloud-state.")
    sync_p.add_argument("--apply-remote", action="store_true", help="Apply mobile cloud_config.json overrides before syncing.")
    sync_p.add_argument("--only-apply", action="store_true", help="Only pull & apply mobile cloud_config.json + cloud uploads into local DB.")
    sync_p.add_argument("--source", default="cloud", help="Snapshot source label (e.g. 'github_actions' or 'desktop').")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        _configure_logging(args.verbose)
        return _cmd_demo()

    settings = Settings.from_env(args.env_file)
    _configure_logging(args.verbose, log_file=settings.db_path.parent / "bot.log")

    if args.command == "status":
        print(json.dumps(get_bot_status(settings, limit=args.limit), indent=2))
        return 0

    if args.command == "dashboard":
        from gta6_shorts.dashboard_server import run_dashboard_server

        run_dashboard_server(env_file=args.env_file, host=args.host, port=args.port, pin=args.pin)
        return 0

    if args.command == "desktop":
        from gta6_shorts.desktop_app import launch_desktop_app

        return launch_desktop_app(
            env_file=args.env_file,
            host=args.host,
            port=args.port,
            pin=args.pin,
            use_browser_fallback=args.browser,
        )

    if args.command == "sync-cloud":
        from gta6_shorts.cloud_sync import (
            apply_remote_cloud_overrides,
            merge_cloud_uploads_into_local_db,
            push_cloud_snapshot,
        )

        applied = {}
        if args.apply_remote or args.only_apply:
            applied = apply_remote_cloud_overrides(settings)
            merge_cloud_uploads_into_local_db(settings)
        if args.only_apply:
            print(json.dumps({"ok": True, "applied": bool(applied)}, indent=2))
            return 0
        res = push_cloud_snapshot(settings, source=args.source)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "doctor":
        report = run_doctor(settings, fix=args.fix, probe_network=not args.offline)
        print(json.dumps(report, indent=2))
        return 0 if report["healthy"] else 1

    if args.command == "incidents":
        store = StateStore(settings.db_path)
        payload = {
            "incidents": [asdict(i) for i in store.list_incidents(limit=args.limit)],
            "quarantined_sources": store.list_quarantined(limit=args.limit),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "quarantine":
        store = StateStore(settings.db_path)
        key = args.source_key if ":" in args.source_key else f"clip:{args.source_key}"
        if args.clear:
            store.clear_quarantine(key)
            print(json.dumps({"source_key": key, "quarantined": False}, indent=2))
        else:
            store.record_source_failure(key, args.reason, force_quarantine=True)
            print(json.dumps({"source_key": key, "quarantined": True, "reason": args.reason}, indent=2))
        return 0

    if args.command == "list-candidates":
        if args.game:
            settings.game_name = args.game
        summary = list_candidates_summary(settings, limit=args.limit)
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "trends":
        tw = (
            TwitchClient(settings.twitch_client_id, settings.twitch_client_secret)
            if (settings.twitch_client_id and settings.twitch_client_secret)
            else None
        )
        try:
            report = build_trend_report(
                twitch=tw,
                watchlist_path=default_watchlist_path(settings.db_path),
                include_youtube_scan=not args.no_youtube,
                geo=(args.geo or settings.trend_geo).upper(),
            )
        finally:
            if tw is not None:
                tw.close()
        print(json.dumps(asdict(report), indent=2))
        return 0

    if args.command == "events":
        wl_path = default_watchlist_path(settings.db_path)
        events = load_watchlist(wl_path)
        if args.remove:
            events = [e for e in events if e.id != args.remove]
            save_watchlist(wl_path, events)
        elif args.add:
            import re as _re

            slug = args.id or _re.sub(r"[^a-z0-9]+", "-", args.add.lower()).strip("-") or "custom-event"
            kws = [k.strip().lower() for k in args.keywords.split(",") if k.strip()] or [args.add.lower()]
            cats = [c.strip() for c in args.categories.split(",") if c.strip()] or ["Just Chatting", "Special Events"]
            crs = [c.strip().lower() for c in args.creators.split(",") if c.strip()]
            events = [e for e in events if e.id != slug]
            events.append(
                WatchlistEvent(
                    id=slug,
                    name=args.add,
                    keywords=kws,
                    categories=cats,
                    creators=crs,
                    niche=args.niche,
                    drop_time_utc=args.drop_utc,
                )
            )
            save_watchlist(wl_path, events)
        print(json.dumps({"watchlist_file": str(wl_path), "events": [asdict(e) for e in events]}, indent=2))
        return 0

    if args.command == "render-clip":
        result = render_candidate_clip(
            settings,
            args.selector,
            hook_text=args.hook,
            sub_text=args.sub,
            cam_crop=args.cam_crop,
            layout=args.layout,
            start_sec=args.start_sec,
            hook_duration_sec=args.hook_duration,
            add_sfx=False if args.no_sfx else None,
            add_cta=False if args.no_cta else None,
            meme_sfx=args.meme_sfx,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "publish":
        result = publish_candidate_clip(
            settings,
            args.selector,
            video_path=args.video,
            hook_text=args.hook,
            privacy=args.privacy,
            skip_youtube=args.skip_youtube,
            skip_tiktok=args.skip_tiktok,
            skip_instagram=args.skip_instagram,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "curate":
        if args.game:
            settings.game_name = args.game
        result = run_ai_curated_cycle(
            settings,
            limit=args.limit,
            privacy=args.privacy,
            dry_run=True if args.dry_run else None,
            model_override=args.model,
            skip_youtube=args.skip_youtube,
            skip_tiktok=args.skip_tiktok,
            skip_instagram=args.skip_instagram,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "auth-youtube":
        uploader = YouTubeUploader(
            client_secrets_file=settings.youtube_client_secrets_file,
            token_file=settings.youtube_token_file,
        )
        uploader.authenticate()
        print(f"YouTube OAuth complete. Token saved to {settings.youtube_token_file}")
        return 0

    if args.command == "auth-tiktok":
        with TikTokUploader(
            client_key=settings.tiktok_client_key,
            client_secret=settings.tiktok_client_secret,
            redirect_uri=settings.tiktok_redirect_uri,
            token_file=settings.tiktok_token_file,
        ) as tt:
            tt.authenticate()
        print(f"TikTok OAuth complete. Token saved to {settings.tiktok_token_file}")
        return 0

    if args.command == "auth-instagram":
        with InstagramUploader(
            account_id=settings.instagram_account_id,
            access_token=args.token or settings.instagram_access_token,
            app_id=settings.instagram_app_id,
            app_secret=settings.instagram_app_secret,
            token_file=settings.instagram_token_file,
        ) as ig:
            raw_tok = (args.token or settings.instagram_access_token).strip()
            if raw_tok:
                saved = ig.exchange_for_long_lived_token(raw_tok)
                info = ig.discover_account_info(str(saved["access_token"]))
            else:
                info = ig.discover_account_info()
            # Persist discovered account_id into instagram_token.json too
            existing = ig._load_token_data() or {}
            if existing:
                existing["account_id"] = info.get("id")
                ig.token_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        print(json.dumps({"status": "ok", "instagram_account": info, "token_file": str(settings.instagram_token_file)}, indent=2))
        return 0

    if args.command == "run":
        if args.game:
            settings.game_name = args.game
        if args.mode:
            settings.mode = args.mode
        if args.max_clips is not None:
            settings.max_uploads_per_run = args.max_clips
        if args.lookback_hours is not None:
            settings.lookback_hours = args.lookback_hours
        if args.layout:
            settings.shorts_layout = args.layout
        if args.cam_corner:
            settings.cam_corner = args.cam_corner
        if args.duration is not None:
            settings.clip_duration_sec = args.duration
        if args.hook_duration is not None:
            settings.hook_duration_sec = args.hook_duration
        if args.no_sfx:
            settings.sfx_enabled = False
        if args.no_cta:
            settings.cta_enabled = False
        if args.meme_sfx:
            settings.meme_sfx_mode = args.meme_sfx
        if args.min_followers is not None:
            settings.min_broadcaster_followers = args.min_followers
        if args.min_views is not None:
            settings.min_clip_views = args.min_views
        if args.creators is not None:
            settings.target_creators = tuple(
                c.strip().lower() for c in args.creators.split(",") if c.strip()
            )
        if args.privacy:
            settings.youtube_privacy = args.privacy
        if args.dry_run:
            settings.dry_run = True

        results = run_pipeline(settings)
        print(f"\nDone! Processed {len(results)} Short(s):")
        for res in results:
            yt_url = (
                f"https://youtube.com/shorts/{res.youtube_video_id}"
                if res.youtube_video_id
                else "(skipped/dry-run)"
            )
            tt_str = res.tiktok_publish_id or "(skipped/dry-run)"
            ig_str = res.instagram_media_id or "(skipped/dry-run)"
            print(
                f"  - {res.candidate.broadcaster} | peak {res.candidate.peak_mps:.1f} msg/s "
                f"| file: {res.short_path} | YouTube: {yt_url} | TikTok: {tt_str} | IG: {ig_str}"
            )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
