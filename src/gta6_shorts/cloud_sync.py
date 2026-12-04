from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from gta6_shorts.config import Settings
from gta6_shorts.pipeline import _safe_slug, get_bot_status
from gta6_shorts.storage import StateStore
from gta6_shorts.tiktok import TikTokUploader
from gta6_shorts.trends import default_watchlist_path, load_watchlist, save_watchlist

logger = logging.getLogger(__name__)

CLOUD_REPO_DEFAULT = "Fluff485/viral-shorts-bot"
CLOUD_BRANCH = "cloud-state"


def _win_kw() -> dict[str, Any]:
    if sys.platform == "win32":
        return {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            "stdin": subprocess.DEVNULL,
        }
    return {"stdin": subprocess.DEVNULL}


def detect_github_repo(project_root: Path | None = None) -> str:
    """Detect owner/repo from GITHUB_REPOSITORY env or git remote origin."""
    env_repo = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    if env_repo and "/" in env_repo:
        return env_repo
    root = project_root or Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            **_win_kw(),
        )
        url = (proc.stdout or "").strip()
        # Handle https://github.com/owner/repo.git or git@github.com:owner/repo.git
        if "github.com" in url:
            tail = url.split("github.com", 1)[1].lstrip(":/")
            if tail.endswith(".git"):
                tail = tail[:-4]
            parts = [p for p in tail.split("/") if p]
            if len(parts) >= 2:
                return f"{parts[0]}/{parts[1]}"
    except Exception:
        pass
    return CLOUD_REPO_DEFAULT


def _sanitize_text(text: str) -> str:
    """Strip local filesystem paths or accidental token-like substrings from public status messages."""
    if not text:
        return ""
    cleaned = text
    for pat in ("act.", "rft.", "EAAG", "AQ.", "ya29.", "ghp_", "github_pat_"):
        if pat in cleaned:
            cleaned = cleaned.split(pat)[0] + "[redacted]"
    return cleaned[:400]


def _query_tiktok_snapshot(settings: Settings, store: StateStore) -> dict[str, Any] | None:
    if not settings.tiktok_enabled or not settings.tiktok_token_file.exists():
        return None
    recent = store.list_recent(limit=15)
    pids = [r.tiktok_publish_id for r in recent if r.tiktok_publish_id][:8]
    creator_info: dict[str, Any] | None = None
    statuses: dict[str, Any] = {}
    try:
        with TikTokUploader(
            client_key=settings.tiktok_client_key,
            client_secret=settings.tiktok_client_secret,
            redirect_uri=settings.tiktok_redirect_uri,
            token_file=settings.tiktok_token_file,
            timeout=15,
        ) as tt:
            token = tt.authenticate(scopes=("video.upload", "video.publish"))
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            }
            ci_resp = tt._session.post(
                "https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
                headers=headers,
                json={},
                timeout=15,
            )
            if ci_resp.ok:
                raw_ci = (ci_resp.json() or {}).get("data") or {}
                creator_info = {
                    "creator_username": raw_ci.get("creator_username"),
                    "creator_nickname": raw_ci.get("creator_nickname"),
                }
            for pid in pids:
                try:
                    st = tt.fetch_publish_status(pid, access_token=token)
                    sdata = st.get("data") or {}
                    post_ids = sdata.get("publicaly_available_post_id") or []
                    post_url = None
                    if post_ids and creator_info and creator_info.get("creator_username"):
                        post_url = f"https://www.tiktok.com/@{creator_info['creator_username']}/video/{post_ids[0]}"
                    statuses[pid] = {
                        "status": sdata.get("status") or "UNKNOWN",
                        "post_ids": post_ids,
                        "post_url": post_url,
                        "fail_reason": sdata.get("fail_reason"),
                    }
                except Exception as exc:
                    statuses[pid] = {"status": "ERROR", "fail_reason": _sanitize_text(str(exc))}
    except Exception as exc:
        logger.debug("Cloud snapshot TikTok status query skipped: %s", exc)
        return None

    pending = sum(1 for v in statuses.values() if v.get("status") == "SEND_TO_USER_INBOX")
    return {
        "enabled": True,
        "authenticated": True,
        "is_sandbox": settings.tiktok_client_key.startswith("sbaw"),
        "creator": creator_info,
        "statuses": statuses,
        "pending_inbox_count": pending,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_remote_cloud_snapshot(repo: str | None = None, timeout: int = 8) -> dict[str, Any] | None:
    """Fetch the latest published dashboard_snapshot.json from the cloud-state branch."""
    slug = repo or detect_github_repo()
    url = f"https://raw.githubusercontent.com/{slug}/{CLOUD_BRANCH}/dashboard_snapshot.json?t={int(datetime.now().timestamp())}"
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.ok:
            data = resp.json()
            return data if isinstance(data, dict) else None
    except Exception:
        pass
    return None


def fetch_remote_cloud_config(repo: str | None = None, timeout: int = 8) -> dict[str, Any]:
    """Fetch optional non-secret cloud_config.json overrides edited from the mobile APK."""
    slug = repo or detect_github_repo()
    url = f"https://raw.githubusercontent.com/{slug}/{CLOUD_BRANCH}/cloud_config.json?t={int(datetime.now().timestamp())}"
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.ok:
            data = resp.json()
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def apply_remote_cloud_overrides(settings: Settings, repo: str | None = None) -> dict[str, Any]:
    """Apply mobile-edited settings & watchlist from cloud_config.json before a cloud run."""
    cfg = fetch_remote_cloud_config(repo=repo)
    env_overrides = cfg.get("settings")
    if isinstance(env_overrides, dict):
        if env_overrides.get("GAME_NAME"):
            settings.game_name = str(env_overrides["GAME_NAME"]).strip()
        if env_overrides.get("TREND_GEO"):
            settings.trend_geo = str(env_overrides["TREND_GEO"]).strip().upper()
        if env_overrides.get("PIPELINE_MODE") in {"clips", "vods", "both"}:
            settings.mode = str(env_overrides["PIPELINE_MODE"])
        if env_overrides.get("SHORTS_LAYOUT") in {"split", "crop", "blur"}:
            settings.shorts_layout = str(env_overrides["SHORTS_LAYOUT"])
        if env_overrides.get("CLIP_DURATION_SEC"):
            try:
                settings.clip_duration_sec = max(10, min(59, int(env_overrides["CLIP_DURATION_SEC"])))
            except ValueError:
                pass
        if env_overrides.get("HOOK_DURATION_SEC"):
            try:
                settings.hook_duration_sec = max(1.5, min(59.0, float(env_overrides["HOOK_DURATION_SEC"])))
            except ValueError:
                pass
        if env_overrides.get("MEME_SFX_MODE"):
            settings.meme_sfx_mode = str(env_overrides["MEME_SFX_MODE"]).strip().lower()
        if env_overrides.get("YOUTUBE_PRIVACY") in {"public", "unlisted", "private"}:
            settings.youtube_privacy = str(env_overrides["YOUTUBE_PRIVACY"])
        if "TIKTOK_ENABLED" in env_overrides:
            settings.tiktok_enabled = str(env_overrides["TIKTOK_ENABLED"]).lower() in {"true", "1", "yes"}
        if env_overrides.get("TIKTOK_MODE") in {"direct", "inbox"}:
            settings.tiktok_mode = str(env_overrides["TIKTOK_MODE"])
        if env_overrides.get("TIKTOK_PRIVACY") in {"SELF_ONLY", "PUBLIC_TO_EVERYONE"}:
            settings.tiktok_privacy = str(env_overrides["TIKTOK_PRIVACY"])
        if "INSTAGRAM_ENABLED" in env_overrides:
            settings.instagram_enabled = str(env_overrides["INSTAGRAM_ENABLED"]).lower() in {"true", "1", "yes"}
        if "SFX_ENABLED" in env_overrides:
            settings.sfx_enabled = str(env_overrides["SFX_ENABLED"]).lower() in {"true", "1", "yes"}
        if "CTA_ENABLED" in env_overrides:
            settings.cta_enabled = str(env_overrides["CTA_ENABLED"]).lower() in {"true", "1", "yes"}
        if env_overrides.get("GEMINI_MODEL"):
            settings.gemini_model = str(env_overrides["GEMINI_MODEL"]).strip()
        if env_overrides.get("TARGET_CREATORS"):
            crs = tuple(
                dict.fromkeys(
                    c.strip().lower() for c in str(env_overrides["TARGET_CREATORS"]).split(",") if c.strip()
                )
            )
            if crs:
                settings.target_creators = crs

    # Merge mobile-added quarantines & unbans
    store = StateStore(settings.db_path)
    for q_key in cfg.get("quarantine_add") or []:
        if isinstance(q_key, str) and q_key.strip():
            store.record_source_failure(q_key.strip(), "Quarantined from Mobile Cloud Dashboard", force_quarantine=True)
    for u_key in cfg.get("quarantine_remove") or []:
        if isinstance(u_key, str) and u_key.strip():
            store.clear_quarantine(u_key.strip())

    # Merge mobile-edited watchlist events if present
    remote_events = cfg.get("events")
    if isinstance(remote_events, list) and remote_events:
        from gta6_shorts.trends import WatchlistEvent

        wl_path = default_watchlist_path(settings.db_path)
        parsed_events: list[WatchlistEvent] = []
        for ev in remote_events:
            if isinstance(ev, dict) and ev.get("id") and ev.get("name"):
                parsed_events.append(
                    WatchlistEvent(
                        id=str(ev["id"]),
                        name=str(ev["name"]),
                        keywords=list(ev.get("keywords") or [str(ev["name"]).lower()]),
                        categories=list(ev.get("categories") or ["Just Chatting"]),
                        creators=list(ev.get("creators") or []),
                        niche=str(ev.get("niche") or "event"),
                        drop_time_utc=ev.get("drop_time_utc"),
                    )
                )
        if parsed_events:
            save_watchlist(wl_path, parsed_events)
    return cfg


def merge_cloud_uploads_into_local_db(settings: Settings, repo: str | None = None) -> int:
    """Import any uploads recorded in cloud-state into local SQLite so PC & Cloud stay unified."""
    snap = fetch_remote_cloud_snapshot(repo=repo)
    if not snap:
        return 0
    remote_uploads = (snap.get("status") or {}).get("recent_uploads") or []
    if not remote_uploads:
        return 0
    store = StateStore(settings.db_path)
    imported = 0
    for u in remote_uploads:
        skey = str(u.get("source_key") or "").strip()
        if not skey:
            continue
        existing = store.get_processed(skey)
        yt_id = u.get("youtube_video_id")
        tt_id = u.get("tiktok_publish_id")
        ig_id = u.get("instagram_media_id")
        if existing is None or (yt_id and not existing.youtube_video_id) or (tt_id and not existing.tiktok_publish_id):
            store.record_processed(
                source_key=skey,
                source_type=str(u.get("source_type") or "clip"),
                broadcaster=str(u.get("broadcaster") or "Creator"),
                title=str(u.get("title") or "Viral Short"),
                source_url=str(u.get("source_url") or ""),
                hype_score=float(u.get("hype_score") or 0.0),
                peak_mps=float(u.get("peak_mps") or 0.0),
                local_short_path=None,
                youtube_video_id=yt_id,
                tiktok_publish_id=tt_id,
                instagram_media_id=ig_id,
            )
            imported += 1
    return imported


def build_cloud_snapshot(
    settings: Settings,
    *,
    repo: str | None = None,
    source: str = "cloud",
    include_tiktok_live: bool = True,
) -> tuple[dict[str, Any], list[Path]]:
    """Build a 100% secret-free dashboard JSON snapshot and list of preview JPEGs to publish."""
    slug = repo or detect_github_repo()
    raw_base = f"https://raw.githubusercontent.com/{slug}/{CLOUD_BRANCH}"

    # Merge any previous cloud uploads first so neither PC nor Actions loses history
    merge_cloud_uploads_into_local_db(settings, repo=slug)

    store = StateStore(settings.db_path)
    status = get_bot_status(settings, limit=30)
    status.pop("instagram_account_id", None)
    status["tiktok_is_sandbox"] = settings.tiktok_client_key.startswith("sbaw")

    shorts_dir = settings.output_dir / "shorts"
    preview_files: list[Path] = []
    seen_previews: set[str] = set()

    def _stage_preview(p: Path) -> str | None:
        if not p.exists() or not p.is_file():
            return None
        if p.name not in seen_previews and len(preview_files) < 40:
            seen_previews.add(p.name)
            preview_files.append(p)
        return f"{raw_base}/previews/{urllib.parse.quote(p.name)}"

    # Also preserve previous cloud preview URLs if the JPEG wasn't rendered on this machine
    prev_snap = fetch_remote_cloud_snapshot(repo=slug) or {}
    prev_upload_map = {
        u.get("source_key"): u
        for u in ((prev_snap.get("status") or {}).get("recent_uploads") or [])
        if isinstance(u, dict) and u.get("source_key")
    }

    enriched_uploads: list[dict[str, Any]] = []
    for r in status.get("recent_uploads") or []:
        item = dict(r)
        item.pop("local_short_path", None)
        yt_id = item.get("youtube_video_id")
        item["youtube_url"] = f"https://youtube.com/shorts/{yt_id}" if yt_id else None

        stem = _safe_slug(f"{item.get('broadcaster', '')}_{item.get('source_key', '')}")
        prev_jpg = shorts_dir / f"{stem}_short_preview.jpg"
        soc_cap = shorts_dir / f"{stem}_social_short.caption.txt"

        old_u = prev_upload_map.get(item.get("source_key")) or {}
        item["preview_url"] = _stage_preview(prev_jpg) or old_u.get("preview_url")
        item["video_url"] = None
        item["social_video_url"] = None
        if soc_cap.exists():
            try:
                item["caption_text"] = soc_cap.read_text(encoding="utf-8")[:2200]
            except OSError:
                item["caption_text"] = old_u.get("caption_text")
        else:
            item["caption_text"] = old_u.get("caption_text")
        enriched_uploads.append(item)

    status["recent_uploads"] = enriched_uploads

    # Candidates cache
    cache_path = settings.db_path.parent / "last_candidates.json"
    candidates_cache: dict[str, Any] = (
        prev_snap.get("candidates_cache")
        if isinstance(prev_snap.get("candidates_cache"), dict)
        else {"game": settings.game_name, "candidates": [], "active_events": [], "top_themes": []}
    )
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            for cand in loaded.get("candidates") or []:
                stem = _safe_slug(f"{cand.get('broadcaster', '')}_{cand.get('source_key', '')}")
                p_short = shorts_dir / f"{stem}_short_preview.jpg"
                p_grid = shorts_dir / f"{stem}_short_raw_grid.jpg"
                cand["preview_url"] = _stage_preview(p_short)
                cand["raw_grid_url"] = _stage_preview(p_grid)
                cand["rendered"] = p_short.exists()
            candidates_cache = loaded
        except Exception:
            pass

    incidents = []
    for inc in store.list_incidents(limit=15):
        d = asdict(inc)
        d["message"] = _sanitize_text(d.get("message") or "")
        d["remediation"] = _sanitize_text(d.get("remediation") or "")
        d.pop("traceback_text", None)
        incidents.append(d)

    quarantined = [
        {
            "source_key": q["source_key"],
            "fail_count": q["fail_count"],
            "quarantined": q["quarantined"],
            "last_error": _sanitize_text(q.get("last_error") or ""),
            "updated_at": q["updated_at"],
        }
        for q in store.list_quarantined(limit=25)
    ]

    events = [asdict(e) for e in load_watchlist(default_watchlist_path(settings.db_path))]
    tt_live = _query_tiktok_snapshot(settings, store) if include_tiktok_live else prev_snap.get("tiktok_live")

    editable_settings = {
        "GAME_NAME": settings.game_name,
        "TREND_GEO": settings.trend_geo,
        "PIPELINE_MODE": settings.mode,
        "LOOKBACK_HOURS": settings.lookback_hours,
        "CLIP_DURATION_SEC": settings.clip_duration_sec,
        "HOOK_DURATION_SEC": settings.hook_duration_sec,
        "SFX_ENABLED": settings.sfx_enabled,
        "CTA_ENABLED": settings.cta_enabled,
        "MEME_SFX_MODE": settings.meme_sfx_mode,
        "SHORTS_LAYOUT": settings.shorts_layout,
        "YOUTUBE_PRIVACY": settings.youtube_privacy,
        "TIKTOK_ENABLED": settings.tiktok_enabled,
        "TIKTOK_MODE": settings.tiktok_mode,
        "TIKTOK_PRIVACY": settings.tiktok_privacy,
        "INSTAGRAM_ENABLED": settings.instagram_enabled,
        "GEMINI_MODEL": settings.gemini_model,
        "TARGET_CREATORS": ",".join(settings.target_creators),
    }

    snapshot = {
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
        "cloud_mode": True,
        "cloud_repo": slug,
        "snapshot_source": source,
        "status": status,
        "tiktok_live": tt_live,
        "incidents": incidents,
        "quarantined": quarantined,
        "events": events,
        "candidates_cache": candidates_cache,
        "jobs": [],
        "settings": editable_settings,
        "network": {
            "mode": "cloud",
            "repo": slug,
            "branch": CLOUD_BRANCH,
            "firewall_allowed": True,
        },
    }
    return snapshot, preview_files


def push_cloud_snapshot(
    settings: Settings,
    *,
    project_root: Path | None = None,
    source: str = "cloud",
    include_tiktok_live: bool = True,
) -> dict[str, Any]:
    """Build and push dashboard_snapshot.json + preview JPEGs to origin/cloud-state."""
    root = project_root or Path(__file__).resolve().parents[2]
    repo_slug = detect_github_repo(root)
    snapshot, preview_files = build_cloud_snapshot(
        settings, repo=repo_slug, source=source, include_tiktok_live=include_tiktok_live
    )

    remote_proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=5,
        **_win_kw(),
    )
    remote_url = (remote_proc.stdout or "").strip()
    if not remote_url:
        raise RuntimeError("No git remote 'origin' configured.")

    # In GitHub Actions, authenticate push with GITHUB_TOKEN if remote url doesn't already carry credentials
    gh_token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if gh_token and remote_url.startswith("https://github.com/"):
        remote_url = remote_url.replace(
            "https://github.com/", f"https://x-access-token:{gh_token}@github.com/", 1
        )

    with tempfile.TemporaryDirectory() as tmp:
        wt = Path(tmp) / "cloud_state_repo"
        wt.mkdir(parents=True, exist_ok=True)

        def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", *args],
                cwd=str(wt),
                capture_output=True,
                text=True,
                timeout=45,
                check=check,
                **_win_kw(),
            )

        _git("init")
        _git("config", "user.name", "viral-shorts-bot")
        _git("config", "user.email", "actions@users.noreply.github.com")
        _git("remote", "add", "origin", remote_url)

        # Fetch existing cloud-state so we preserve cloud_config.json and older preview JPEGs
        fetched = _git("fetch", "--depth=1", "origin", CLOUD_BRANCH, check=False)
        if fetched.returncode == 0:
            _git("checkout", "-B", CLOUD_BRANCH, "FETCH_HEAD")
        else:
            _git("checkout", "--orphan", CLOUD_BRANCH)

        prev_dir = wt / "previews"
        prev_dir.mkdir(parents=True, exist_ok=True)
        for p in preview_files:
            shutil.copy2(p, prev_dir / p.name)

        # Ensure cloud_config.json exists so mobile APK can inspect/patch it cleanly
        cfg_file = wt / "cloud_config.json"
        if not cfg_file.exists():
            cfg_file.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "settings": {},
                        "quarantine_add": [],
                        "quarantine_remove": [],
                        "events": snapshot["events"],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

        (wt / "dashboard_snapshot.json").write_text(
            json.dumps(snapshot, indent=2) + "\n", encoding="utf-8"
        )
        (wt / "README.md").write_text(
            "# Viral Shorts Bot — Cloud Dashboard State\n\n"
            "Automated public-safe telemetry & preview thumbnails for the Android & Desktop Command Center.\n"
            "(Contains zero API keys or OAuth tokens.)\n",
            encoding="utf-8",
        )

        _git("add", "-A")
        diff = _git("status", "--porcelain", check=False)
        if diff.stdout.strip():
            _git("commit", "-m", f"Sync dashboard state ({source})")
            push_res = _git("push", "-u", "origin", f"{CLOUD_BRANCH}:{CLOUD_BRANCH}", "--force", check=False)
            if push_res.returncode != 0:
                raise RuntimeError(f"git push to {CLOUD_BRANCH} failed: {push_res.stderr.strip()}")

    return {
        "ok": True,
        "repo": repo_slug,
        "branch": CLOUD_BRANCH,
        "uploads_synced": len(snapshot["status"]["recent_uploads"]),
        "previews_synced": len(preview_files),
        "generated_at": snapshot["server_time_utc"],
    }
