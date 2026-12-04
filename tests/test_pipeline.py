from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import requests
from PIL import Image

from gta6_shorts.ai_curator import GeminiCuratorClient, _extract_json_object
from gta6_shorts.chat_hype import (
    ChatMessage,
    detect_hype_spikes,
    is_hype_message,
    score_clip_window,
)
from gta6_shorts.config import Settings
from gta6_shorts.diagnostics import classify_exception, run_doctor
from gta6_shorts.instagram import InstagramUploader, format_instagram_caption
from gta6_shorts.mood import analyze_clip_mood
from gta6_shorts.pipeline import parse_cam_crop_spec
from gta6_shorts.sfx import build_short_sfx_track_wav, synthesize_cta_click_chime, synthesize_meme_sfx
from gta6_shorts.storage import StateStore
from gta6_shorts.tiktok import compute_upload_chunks, format_tiktok_caption
from gta6_shorts.trends import (
    TrendReport,
    TrendSignal,
    WatchlistEvent,
    category_to_hashtag,
    classify_niche,
    evaluate_active_events,
    match_candidate_trends,
    synthesize_trend_themes,
)
from gta6_shorts.twitch import parse_twitch_duration
from gta6_shorts.video import (
    _classify_word_colors,
    build_shorts_ffmpeg_cmd,
    compute_cta_window,
    render_cta_overlay_png,
    render_frame_chrome_png,
    render_hook_overlay_png,
)
from gta6_shorts.youtube import format_short_metadata


def test_parse_twitch_duration() -> None:
    assert parse_twitch_duration("3h12m45s") == 3 * 3600 + 12 * 60 + 45
    assert parse_twitch_duration("45m10s") == 45 * 60 + 10
    assert parse_twitch_duration("58s") == 58
    assert parse_twitch_duration("   ") == 0


def test_is_hype_message() -> None:
    assert is_hype_message("CLIP IT!!!")
    assert is_hype_message("NO WAYYYYY")
    assert is_hype_message("OMEGALUL")
    assert is_hype_message("what???")
    assert not is_hype_message("nice car")
    assert not is_hype_message("where is the map button")


def test_detect_hype_spikes_finds_real_chat_explosion_and_ignores_single_spammer() -> None:
    messages: list[ChatMessage] = []
    for sec in range(0, 480, 2):
        messages.append(ChatMessage(offset_sec=float(sec), author=f"u{sec % 20}", text="chill gameplay"))

    for i in range(40):
        messages.append(ChatMessage(offset_sec=120.0 + i * 0.2, author="bot_spammer", text="OMG CLIP IT"))

    for i in range(50):
        messages.append(
            ChatMessage(
                offset_sec=300.0 + i * 0.2,
                author=f"real_viewer_{i % 30}",
                text="NO WAY GTA 6 IS CRAZY!!!" if i % 2 == 0 else "KEKW CLIP IT",
            )
        )

    spikes = detect_hype_spikes(
        messages,
        vod_duration_sec=480.0,
        clip_duration_sec=20,
        lead_in_sec=4,
        min_zscore=3.0,
        min_peak_mps=2.5,
        min_unique_chatters=5,
    )

    assert len(spikes) == 1
    spike = spikes[0]
    assert 295.0 <= spike.peak_offset_sec <= 315.0
    assert spike.unique_chatters >= 20
    assert spike.clip_end_sec - spike.clip_start_sec == 20.0
    assert spike.clip_start_sec < spike.peak_offset_sec


def test_score_clip_window_caps_single_author_spam() -> None:
    messages = [
        ChatMessage(offset_sec=100.0 + i * 0.25, author=f"viewer_{i % 12}", text="OMG NO WAY!!!")
        for i in range(24)
    ]
    for i in range(50):
        messages.append(ChatMessage(offset_sec=102.0 + i * 0.01, author="spam_bot", text="SPAM"))

    hype_score, peak_mps, unique_chatters, hype_ratio, samples, peak_rel_sec = score_clip_window(
        messages, 100.0, 130.0
    )
    assert hype_score > 0
    assert 4.0 <= peak_mps <= 6.0
    assert unique_chatters == 13
    assert hype_ratio >= 0.85
    assert "OMG NO WAY!!!" in samples
    assert peak_rel_sec >= 0.0


def test_word_color_classifier_and_2x_supersampled_overlays(tmp_path: Path) -> None:
    colors = _classify_word_colors(["KAI", "VS", "SPEED", "$1M", "POLICE", "CHASE!"])
    assert len(colors) == 6
    non_white = [c for c in colors if c != (255, 255, 255, 255)]
    assert 1 <= len(non_white) <= 3

    chrome_path = render_frame_chrome_png(
        tmp_path / "chrome.png", layout="split", broadcaster="KaiCenat"
    )
    hook_path = render_hook_overlay_png(
        tmp_path / "hook.png",
        hook_text="KAI VS SPEED $1M GTA 6 POLICE CHASE!",
        sub_text="@KaiCenat | 14.0 chat msgs/sec",
    )

    for p in (chrome_path, hook_path):
        img = Image.open(p)
        assert img.size == (1080, 1920)
        assert img.mode == "RGBA"
        alpha = np.array(img)[:, :, 3]
        assert int(alpha.max()) > 200
        assert float(np.mean(alpha < 30)) > 0.70


def test_build_shorts_ffmpeg_cmd_reels_compliant_and_no_voiceover(tmp_path: Path) -> None:
    src = tmp_path / "in.mp4"
    dst = tmp_path / "out.mp4"

    split_cmd = build_shorts_ffmpeg_cmd(
        src,
        dst,
        ffmpeg_exe="ffmpeg",
        layout="split",
        cam_corner="top-left",
        start_sec=8.5,
        max_duration_sec=20,
        chrome_png=tmp_path / "chrome.png",
        overlay_png=tmp_path / "hook.png",
        overlay_duration_sec=6.5,
        sfx_wav=tmp_path / "sfx.wav",
        input_has_audio=True,
    )
    joined = " ".join(split_cmd)
    assert "vstack=inputs=2" in joined
    assert "flags=lanczos" in joined
    assert "loudnorm=I=-14" in joined
    assert "+cgop" in split_cmd  # Closed GOP for Instagram Reels
    assert "+faststart" in split_cmd
    assert "48000" in split_cmd
    assert "adelay" not in joined  # Voiceover removed

    silent_cmd = build_shorts_ffmpeg_cmd(
        src,
        dst,
        ffmpeg_exe="ffmpeg",
        layout="crop",
        sfx_wav=tmp_path / "sfx.wav",
        input_has_audio=False,
    )
    assert "loudnorm" not in " ".join(silent_cmd)


def test_state_store_quarantine_and_incident_ledger(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    assert store.check_integrity() == "ok"
    assert not store.is_quarantined("clip:bad1")

    # 1st failure increments fail_count without quarantining yet
    assert store.record_source_failure("clip:bad1", "HTTP 403 Forbidden") is False
    assert not store.is_quarantined("clip:bad1")

    # 2nd failure trips the quarantine circuit-breaker
    assert store.record_source_failure("clip:bad1", "HTTP 403 Forbidden") is True
    assert store.is_quarantined("clip:bad1")
    assert len(store.list_quarantined()) == 1

    store.clear_quarantine("clip:bad1")
    assert not store.is_quarantined("clip:bad1")

    inc_id = store.record_incident(
        stage="render",
        category="media_corrupt",
        error_type="RuntimeError",
        message="ffmpeg failed: moov atom not found",
        remediation="Quarantine clip",
        traceback_text="Traceback...",
        source_key="clip:bad1",
    )
    assert inc_id >= 1
    incidents = store.list_incidents(limit=5)
    assert len(incidents) == 1
    assert incidents[0].category == "media_corrupt"

    store.record_processed(
        source_key="clip:abc123",
        source_type="clip",
        broadcaster="KaiCenat",
        title="KaiCenat: Wild GTA 6 moment #GTA6 #Gaming #Shorts",
        source_url="https://clips.twitch.tv/abc123",
        hype_score=420.5,
        peak_mps=14.2,
        local_short_path=tmp_path / "short.mp4",
        youtube_video_id="yt_999",
        tiktok_publish_id="tt_888",
        instagram_media_id="ig_777",
    )
    recent = store.list_recent(limit=5)
    assert recent[0].instagram_media_id == "ig_777"


def test_diagnostics_classifier_and_offline_doctor_self_repair(tmp_path: Path) -> None:
    assert classify_exception(RuntimeError("HttpError 403: quotaExceeded"), stage="youtube").category == "quota_exceeded"
    assert (
        classify_exception(
            RuntimeError("HttpError 400: uploadLimitExceeded - The user has exceeded the number of videos they may upload."),
            stage="youtube",
        ).category
        == "quota_exceeded"
    )
    assert (
        classify_exception(
            RuntimeError("TikTok init failed (400): spam_risk_too_many_pending_share"),
            stage="tiktok",
        ).category
        == "quota_exceeded"
    )
    assert classify_exception(RuntimeError("PersistedQueryNotFound"), stage="discover").category == "gql_schema"
    assert classify_exception(RuntimeError("invalid_grant: Token has been expired or revoked"), stage="youtube").category == "auth_expired"
    assert classify_exception(requests.ConnectionError("DNS timeout"), stage="discover").category == "transient_network"

    corrupt = classify_exception(RuntimeError("ffmpeg failed: moov atom not found"), stage="render")
    assert corrupt.category == "media_corrupt"
    assert corrupt.quarantine_source is True

    bug = classify_exception(KeyError("unexpected_key"), stage="discover")
    assert bug.category == "code_bug"

    # Doctor --fix should clean 0-byte and .part files automatically
    raw_dir = tmp_path / "output" / "raw"
    raw_dir.mkdir(parents=True)
    broken_part = raw_dir / "broken.mp4.part"
    broken_part.write_bytes(b"partial")
    zero_mp4 = raw_dir / "empty.mp4"
    zero_mp4.write_bytes(b"")

    cfg = Settings(
        twitch_client_id="id",
        twitch_client_secret="sec",
        db_path=tmp_path / "data" / "state.db",
        output_dir=tmp_path / "output",
    )
    report = run_doctor(cfg, fix=True, probe_network=False)
    assert report["healthy"] is True
    assert not broken_part.exists()
    assert not zero_mp4.exists()


def test_instagram_resumable_reels_flow_and_caption(tmp_path: Path) -> None:
    caption = format_instagram_caption(
        raw_title="KAI VS SPEED $1M RACE! #GTA6 #Reels",
        broadcaster="KaiCenat",
        game_name="Grand Theft Auto VI",
        peak_mps=14.0,
    )
    assert caption.count("#GTA6") == 1
    assert "#GamingReels" in caption
    assert "@KaiCenat" in caption

    dummy_mp4 = tmp_path / "reel.mp4"
    dummy_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)

    ig = InstagramUploader(
        account_id="17841400000000000",
        access_token="EAAG_TEST_TOKEN",
        token_file=tmp_path / "ig_token.json",
    )

    mock_session = MagicMock()
    # 1. Container init -> 2. rupload binary -> 3. media_publish
    init_resp = MagicMock()
    init_resp.json.return_value = {
        "id": "180999",
        "uri": "https://rupload.facebook.com/ig-api-upload/v21.0/180999",
    }
    rupload_resp = MagicMock()
    rupload_resp.json.return_value = {"success": True}
    publish_resp = MagicMock()
    publish_resp.json.return_value = {"id": "179555"}
    mock_session.post.side_effect = [init_resp, rupload_resp, publish_resp]

    # Poll 1: IN_PROGRESS -> Poll 2: FINISHED -> Permalink GET
    poll_1 = MagicMock()
    poll_1.json.return_value = {"status_code": "IN_PROGRESS"}
    poll_2 = MagicMock()
    poll_2.json.return_value = {"status_code": "FINISHED"}
    perm_resp = MagicMock()
    perm_resp.ok = True
    perm_resp.json.return_value = {"permalink": "https://www.instagram.com/reel/C9xyz/"}
    mock_session.get.side_effect = [poll_1, poll_2, perm_resp]

    ig._session = mock_session
    media_id, permalink = ig.upload_reel(
        video_path=dummy_mp4,
        caption=caption,
        poll_interval_sec=0.01,
    )

    assert media_id == "179555"
    assert permalink == "https://www.instagram.com/reel/C9xyz/"
    # Verify rupload call used Meta's required 'OAuth <token>' header
    rupload_headers = mock_session.post.call_args_list[1].kwargs["headers"]
    assert rupload_headers["Authorization"] == "OAuth EAAG_TEST_TOKEN"
    assert rupload_headers["file_size"] == str(dummy_mp4.stat().st_size)


def test_metadata_formatters_and_settings_validation(tmp_path: Path) -> None:
    title, desc, _ = format_short_metadata(
        raw_title="Insane Escape! #GTA6 #Shorts",
        broadcaster="ViceCityPro",
        game_name="Grand Theft Auto VI",
        peak_mps=9.4,
        source_url="https://twitch.tv/videos/123",
    )
    assert len(title) <= 100
    assert title.count("#GTA6") == 1
    assert "#Gaming" in desc

    tt_cap = format_tiktok_caption(
        raw_title="Crazy car launch! #GTA6 #Gaming",
        broadcaster="Quin69",
        game_name="Grand Theft Auto VI",
        peak_mps=11.4,
        is_funny=True,
    )
    assert tt_cap.count("#GTA6 ") == 1
    assert "#Quin69" in tt_cap
    assert "#FunnyMoments" in tt_cap
    assert "11.4 msgs/sec" in tt_cap

    # TikTok v2 chunking rules: <=64MB single chunk, >64MB floor division (no tiny trailing chunk)
    assert compute_upload_chunks(24_280_206) == (24_280_206, 1)
    assert compute_upload_chunks(64 * 1024 * 1024) == (64 * 1024 * 1024, 1)
    assert compute_upload_chunks(75 * 1024 * 1024) == (10 * 1024 * 1024, 7)

    assert parse_cam_crop_spec("1430,420,475,270") == "crop=475:270:1430:420"
    env_file = tmp_path / ".env.test"
    env_file.write_text(
        "TWITCH_CLIENT_ID=id123\nTWITCH_CLIENT_SECRET=sec456\nLOOKBACK_HOURS=\nINSTAGRAM_ENABLED=false\n",
        encoding="utf-8",
    )
    cfg = Settings.from_env(env_file)
    cfg.validate_for_run()
    assert cfg.instagram_enabled is False


def test_mood_classifier_gates_meme_sfx_to_funny_moments_only() -> None:
    # 1. Crude comedy -> fart_reverb
    crude = analyze_clip_mood(
        title="ayo what was that sound",
        sample_messages=["LMAOOOO", "BRO FARTED 💀", "AYOOO PAUSE", "KEKW"],
    )
    assert crude.is_funny is True
    assert crude.meme_sfx == "fart_reverb"

    # 2. Slapstick crash -> cartoony sound
    slapstick = analyze_clip_mood(
        title="slight scratch on scooter",
        sample_messages=["BAHAHAHA", "OMGGG LMAO", "ragdoll flying", "DEAD 😂"],
        seed_key="clip:slap1",
    )
    assert slapstick.is_funny is True
    assert slapstick.meme_sfx in {"cartoon_bonk", "cartoon_boing", "slide_whistle"}

    # 3. Serious / story ending -> NO meme sound
    serious = analyze_clip_mood(
        title="xQc got the Bonnie and Clyde Ending in GTA 6",
        sample_messages=["sukivtSob", "LMAOOO", "bad ending", "sad cutscene"],
    )
    assert serious.is_funny is False
    assert serious.meme_sfx == "none"

    # 4. Pure clutch / hype without comedy -> NO meme sound
    clutch = analyze_clip_mood(
        title="insane race finish",
        sample_messages=["POGU", "LETSGO", "CLUTCH GOD", "CINEMA", "GOAT"],
    )
    assert clutch.is_funny is False
    assert clutch.meme_sfx == "none"


def test_procedural_meme_and_cta_sfx_and_dual_cta_overlays(tmp_path: Path) -> None:
    for kind in ("fart_reverb", "cartoon_boing", "cartoon_bonk", "slide_whistle", "sad_wah"):
        samples = synthesize_meme_sfx(kind)
        assert samples.size > 5000
        assert float(np.max(np.abs(samples))) > 0.25

    click = synthesize_cta_click_chime()
    assert click.size > 10000
    assert float(np.max(np.abs(click))) > 0.25

    c_start, c_end = compute_cta_window(20)
    assert 14.0 <= c_start <= 15.5
    assert c_end > c_start

    wav_path = build_short_sfx_track_wav(
        tmp_path / "sfx.wav",
        duration_sec=20,
        include_intro=True,
        include_cta_click=True,
        cta_time_sec=c_start,
        meme_sfx="cartoon_bonk",
        meme_time_sec=3.8,
    )
    assert wav_path.exists() and wav_path.stat().st_size > 100_000

    yt_cta = render_cta_overlay_png(tmp_path / "cta_yt.png", platform="youtube")
    tt_cta = render_cta_overlay_png(tmp_path / "cta_tt.png", platform="tiktok")
    for p in (yt_cta, tt_cta):
        img = Image.open(p)
        assert img.size == (1080, 1920)
        assert int(np.array(img)[:, :, 3].max()) > 220

    dual_cmd = build_shorts_ffmpeg_cmd(
        tmp_path / "in.mp4",
        tmp_path / "yt_out.mp4",
        social_output_path=tmp_path / "social_out.mp4",
        ffmpeg_exe="ffmpeg",
        layout="split",
        cta_youtube_png=yt_cta,
        cta_social_png=tt_cta,
        cta_start_sec=c_start,
        sfx_wav=wav_path,
        input_has_audio=True,
    )
    joined = " ".join(dual_cmd)
    assert "split=2[v_pre_yt][v_pre_soc]" in joined
    assert "asplit=2[a_yt][a_soc]" in joined
    assert str(tmp_path / "yt_out.mp4") in dual_cmd
    assert str(tmp_path / "social_out.mp4") in dual_cmd


def test_global_trend_clustering_event_drop_anticipation_and_irl_metadata() -> None:
    from datetime import datetime, timezone

    # 1. Cross-platform signals converging on a common real-life / collab theme
    signals = [
        TrendSignal(
            source="google_trends",
            title="IShowSpeed World Tour",
            keywords=["ishowspeed world", "world tour", "ishowspeed"],
            score=88.0,
            niche="irl",
        ),
        TrendSignal(
            source="twitch_live",
            title="IShowSpeed (65,000 live): WORLD TOUR LIVE EVENT IN TOKYO",
            keywords=["ishowspeed", "world tour", "tokyo"],
            score=96.0,
            niche="irl",
            extra="IRL",
        ),
        TrendSignal(
            source="youtube_viral",
            title="IShowSpeed World Tour Crowd Goes Crazy!",
            keywords=["ishowspeed", "world tour", "crowd"],
            score=82.0,
            niche="irl",
        ),
    ]
    clusters = synthesize_trend_themes(signals, max_themes=5)
    assert len(clusters) >= 1
    top = clusters[0]
    assert len(top.sources) >= 2
    assert top.niche == "irl"
    assert top.heat_score >= 90.0

    # 2. Event Anticipation / Drop-Watch engine triggers DROP_ACTIVE right when an event drops
    watchlist = [
        WatchlistEvent(
            id="streamer-awards-live",
            name="The Streamer Awards Live Ceremony",
            keywords=["streamer awards", "red carpet", "qtcinderella"],
            categories=["Special Events", "Just Chatting"],
            creators=["kaicenat", "ishowspeed"],
            niche="event",
            drop_time_utc="2026-12-05T23:00:00Z",
            pre_window_min=30,
            post_window_hours=6,
        )
    ]
    drop_now = datetime(2026, 12, 5, 23, 15, tzinfo=timezone.utc)
    active = evaluate_active_events(watchlist, signals, now=drop_now)
    drop_ev = next(e for e in active if e.id == "streamer-awards-live")
    assert drop_ev.status == "DROP_ACTIVE"
    assert drop_ev.boost_multiplier >= 3.0
    assert drop_ev.recommended_lookback_hours <= 4

    report = TrendReport(
        generated_at=drop_now.isoformat(),
        breaking_drop_mode=True,
        recommended_lookback_hours=4,
        active_events=active,
        top_themes=clusters,
        recommended_categories=["Just Chatting", "IRL", "Special Events"],
    )
    mult, matched, is_brk = match_candidate_trends(
        title="Kai Cenat wins Streamer of the Year at Streamer Awards!",
        broadcaster="KaiCenat",
        category_name="Special Events",
        report=report,
    )
    assert mult >= 3.0
    assert is_brk is True
    assert any("Streamer Awards" in m for m in matched)

    # 3. IRL / Sports / Event metadata never leaks #GTA6 onto non-GTA clips
    assert classify_niche("Just Chatting", "Kai and Kevin Hart IRL") == "irl"
    assert classify_niche("Special Events", "Red Carpet") == "event"
    assert classify_niche("Sports", "UFC Knockout") == "sports"
    assert category_to_hashtag("Just Chatting", "irl") == "#IRL"

    irl_title, irl_desc, irl_tags = format_short_metadata(
        raw_title="IShowSpeed Backflips Over Car IRL!",
        broadcaster="IShowSpeed",
        game_name="IRL",
        peak_mps=18.5,
        source_url="https://clips.twitch.tv/irl123",
        niche="irl",
        matched_trends=["World Tour"],
    )
    assert "#IRL" in irl_title
    assert "#GTA6" not in irl_title
    assert "#GTA6" not in irl_desc
    assert "World Tour" in irl_tags

    irl_tt = format_tiktok_caption(
        raw_title="IShowSpeed Backflips Over Car IRL!",
        broadcaster="IShowSpeed",
        game_name="IRL",
        peak_mps=18.5,
        is_funny=True,
        niche="irl",
        matched_trends=["World Tour"],
    )
    assert "#IRL" in irl_tt
    assert "#WorldTour" in irl_tt
    assert "#GTA6" not in irl_tt

    irl_ig = format_instagram_caption(
        raw_title="IShowSpeed Backflips Over Car IRL!",
        broadcaster="IShowSpeed",
        game_name="IRL",
        peak_mps=18.5,
        niche="irl",
    )
    assert "#IRL" in irl_ig
    assert "#GTA6" not in irl_ig


def test_gemini_curator_client_json_parsing_and_model_fallback(tmp_path: Path) -> None:
    parsed = _extract_json_object('```json\n{"source_key": "clip:123", "hook": "INSANE IRL MOMENT!"}\n```')
    assert parsed["source_key"] == "clip:123"
    assert parsed["hook"] == "INSANE IRL MOMENT!"

    # Simulate primary model 404 -> automatic fallback to second model in chain
    client = GeminiCuratorClient(
        api_key="AIza_TEST_KEY",
        model="gemini-3-pro-preview",
        fallback_models=("gemini-2.5-pro", "gemini-2.5-flash"),
    )
    mock_session = MagicMock()
    not_found = MagicMock(status_code=404, text="model not found")
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": '{"approved": true, "notes": "Clean framing"}'}]}}
        ]
    }
    mock_session.post.side_effect = [not_found, ok_resp]
    client._session = mock_session

    img = tmp_path / "preview.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)

    result, model_used = client.generate_json("Check framing", images=[img])
    assert result["approved"] is True
    assert model_used == "gemini-2.5-pro"
    # Verify API key passed via x-goog-api-key header (never leaked in URL query string)
    call_kwargs = mock_session.post.call_args_list[1].kwargs
    assert call_kwargs["headers"]["x-goog-api-key"] == "AIza_TEST_KEY"
    assert len(call_kwargs["json"]["contents"][0]["parts"]) == 2


def test_dashboard_server_api_auth_settings_and_media_range(tmp_path: Path) -> None:
    import threading
    from gta6_shorts.dashboard_server import create_dashboard_server

    env_file = tmp_path / ".env"
    env_file.write_text(
        "TWITCH_CLIENT_ID=secret_id\n"
        "TWITCH_CLIENT_SECRET=secret_val\n"
        "GAME_NAME=trending\n"
        "SHORTS_LAYOUT=split\n"
        f"DB_PATH={tmp_path / 'data' / 'state.db'}\n"
        f"OUTPUT_DIR={tmp_path / 'output'}\n",
        encoding="utf-8",
    )
    shorts_dir = tmp_path / "output" / "shorts"
    shorts_dir.mkdir(parents=True)
    sample_mp4 = shorts_dir / "sample_short.mp4"
    sample_mp4.write_bytes(b"0123456789ABCDEFGHIJ")

    store = StateStore(tmp_path / "data" / "state.db")
    store.record_processed(
        source_key="clip:merge1",
        source_type="clip",
        broadcaster="xQc",
        title="xQc test",
        source_url="https://twitch.tv/xqc/clip/merge1",
        hype_score=100.0,
        peak_mps=10.0,
        local_short_path=sample_mp4,
        youtube_video_id=None,
        tiktok_publish_id="tt_keep_me",
    )
    # Re-recording with only YouTube ID must preserve existing tiktok_publish_id
    store.record_processed(
        source_key="clip:merge1",
        source_type="clip",
        broadcaster="xQc",
        title="xQc test",
        source_url="https://twitch.tv/xqc/clip/merge1",
        hype_score=100.0,
        peak_mps=10.0,
        local_short_path=sample_mp4,
        youtube_video_id="yt_added",
        tiktok_publish_id=None,
    )
    merged = store.get_processed("clip:merge1")
    assert merged is not None
    assert merged.youtube_video_id == "yt_added"
    assert merged.tiktok_publish_id == "tt_keep_me"

    server, _ctx = create_dashboard_server(env_file=env_file, host="127.0.0.1", port=0, pin="4321")
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert requests.get(f"{base}/api/ping", timeout=5).json()["ok"] is True
        assert requests.get(f"{base}/api/overview", timeout=5).status_code == 401

        hdr = {"X-Dashboard-Token": "4321"}
        ov = requests.get(f"{base}/api/overview", headers=hdr, timeout=5)
        assert ov.status_code == 200
        body = ov.json()
        assert body["status"]["recent_uploads"][0]["youtube_video_id"] == "yt_added"
        # Secrets must never be exposed in /api/overview settings
        assert "TWITCH_CLIENT_SECRET" not in body["settings"]

        # Settings PATCH updates whitelisted keys only
        patch = requests.patch(
            f"{base}/api/settings",
            headers=hdr,
            json={"SHORTS_LAYOUT": "blur", "TWITCH_CLIENT_SECRET": "HACKED"},
            timeout=5,
        )
        assert patch.status_code == 200
        assert patch.json()["updated"] == {"SHORTS_LAYOUT": "blur"}
        assert "TWITCH_CLIENT_SECRET=secret_val" in env_file.read_text(encoding="utf-8")

        # HTTP Range streaming for video scrubbing on Desktop & Android
        rng = requests.get(
            f"{base}/api/media/shorts/sample_short.mp4?token=4321",
            headers={"Range": "bytes=0-9"},
            timeout=5,
        )
        assert rng.status_code == 206
        assert rng.content == b"0123456789"
    finally:
        server.shutdown()
        server.server_close()


def test_cloud_snapshot_never_exposes_secrets(tmp_path: Path) -> None:
    import json
    from gta6_shorts.cloud_sync import build_cloud_snapshot

    shorts_dir = tmp_path / "output" / "shorts"
    shorts_dir.mkdir(parents=True)
    prev = shorts_dir / "xQc_clip_test123_short_preview.jpg"
    prev.write_bytes(b"\xff\xd8\xff\xe0JPEG")

    store = StateStore(tmp_path / "data" / "state.db")
    store.record_processed(
        source_key="clip:test123",
        source_type="clip",
        broadcaster="xQc",
        title="xQc Cloud Test",
        source_url="https://twitch.tv/xqc/clip/test123",
        hype_score=500.0,
        peak_mps=12.0,
        local_short_path=shorts_dir / "xQc_clip_test123_short.mp4",
        youtube_video_id="yt_cloud_1",
        tiktok_publish_id="tt_cloud_1",
    )

    cfg = Settings(
        twitch_client_id="SUPER_SECRET_TWITCH_ID",
        twitch_client_secret="SUPER_SECRET_TWITCH_SECRET",
        tiktok_client_key="sbaw_secret_key",
        tiktok_client_secret="SUPER_SECRET_TT_SECRET",
        gemini_api_key="AQ.SUPER_SECRET_GEMINI",
        db_path=tmp_path / "data" / "state.db",
        output_dir=tmp_path / "output",
    )
    snap, previews = build_cloud_snapshot(
        cfg,
        repo="Fluff485/viral-shorts-bot",
        source="unit_test",
        include_tiktok_live=False,
    )
    raw_dump = json.dumps(snap)
    assert "SUPER_SECRET" not in raw_dump
    assert "sbaw_secret_key" not in raw_dump
    assert snap["cloud_mode"] is True
    assert len(previews) == 1
    assert "raw.githubusercontent.com/Fluff485/viral-shorts-bot/cloud-state/previews/" in (
        snap["status"]["recent_uploads"][0]["preview_url"] or ""
    )
