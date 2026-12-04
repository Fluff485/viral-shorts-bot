from __future__ import annotations

import logging
import subprocess
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from gta6_shorts.chat_hype import COMMENTS_SHA256, TWITCH_GQL_URL, TWITCH_PUBLIC_WEB_CLIENT_ID
from gta6_shorts.config import Settings
from gta6_shorts.storage import StateStore
from gta6_shorts.twitch import TwitchClient
from gta6_shorts.video import _resolve_ytdlp_ffmpeg_location, _resolve_yunet_model, resolve_ffmpeg_exe

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FailureDiagnosis:
    category: str  # transient_network | auth_expired | quota_exceeded | media_corrupt | gql_schema | config_missing | code_bug
    stage: str
    error_type: str
    message: str
    remediation: str
    quarantine_source: bool
    traceback_text: str


@dataclass(slots=True)
class CheckItem:
    name: str
    status: str  # "ok" | "repaired" | "warning" | "error" | "disabled"
    detail: str
    remediation: str | None = None


def classify_exception(exc: BaseException, *, stage: str) -> FailureDiagnosis:
    """Classify an exception from an autonomous procedure into an actionable remediation plan."""
    msg = str(exc)
    low = msg.lower()
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    err_type = type(exc).__name__

    if (
        "quotaexceeded" in low
        or "uploadlimitexceeded" in low
        or "exceeded the number of videos" in low
        or "spam_risk_too_many_pending_share" in low
        or "spam_risk" in low
        or "daily 6-upload quota" in low
        or "rate limit" in low
        or "429" in low
    ):
        return FailureDiagnosis(
            category="quota_exceeded",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation=(
                f"Skip {stage} for the remainder of the quota window (e.g. --skip-{stage}) "
                "and continue publishing to healthy platforms."
            ),
            quarantine_source=False,
            traceback_text=tb,
        )

    if "persistedquerynotfound" in low or "integritycheckfailed" in low:
        return FailureDiagnosis(
            category="gql_schema",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation=(
                "Twitch rotated its GQL persisted query or integrity requirement in chat_hype.py. "
                "Update COMMENTS_SHA256 / offset paging in src/gta6_shorts/chat_hype.py and verify with pytest."
            ),
            quarantine_source=False,
            traceback_text=tb,
        )

    if any(
        tok in low
        for tok in (
            "invalid_grant",
            "invalid_client",
            "401",
            "token has been expired or revoked",
            "oauth",
            "unauthorized",
        )
    ):
        return FailureDiagnosis(
            category="auth_expired",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation=(
                f"Authentication token for {stage} expired or was revoked. "
                f"Re-authenticate via 'gta6-shorts auth-{stage}' (or skip {stage} until refreshed)."
            ),
            quarantine_source=False,
            traceback_text=tb,
        )

    if isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError)):
        return FailureDiagnosis(
            category="transient_network",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation="Transient network timeout; safe to retry after backoff.",
            quarantine_source=False,
            traceback_text=tb,
        )

    if stage in {"download", "render"} and any(
        tok in low
        for tok in (
            "downloaderror",
            "403",
            "404",
            "not found",
            "subscriber-only",
            "ffmpeg failed",
            "moov atom not found",
            "invalid data found",
        )
    ):
        return FailureDiagnosis(
            category="media_corrupt",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation=(
                "Source clip/VOD is unavailable, sub-locked, or corrupted. "
                "Quarantine this source_key and select the next candidate."
            ),
            quarantine_source=True,
            traceback_text=tb,
        )

    if isinstance(exc, (FileNotFoundError, ValueError)) and "missing" in low:
        return FailureDiagnosis(
            category="config_missing",
            stage=stage,
            error_type=err_type,
            message=msg,
            remediation="Check .env credentials and token files via 'gta6-shorts status'.",
            quarantine_source=False,
            traceback_text=tb,
        )

    return FailureDiagnosis(
        category="code_bug",
        stage=stage,
        error_type=err_type,
        message=msg,
        remediation=(
            "Inspect traceback in src/gta6_shorts/, apply a minimal targeted fix, "
            "run '.venv\\Scripts\\pytest.exe -v' to verify all tests pass, and retry once."
        ),
        quarantine_source=(stage in {"download", "render"}),
        traceback_text=tb,
    )


def _prune_broken_and_stale_files(output_dir: Path, max_age_days: int = 7) -> tuple[int, int]:
    """Delete 0-byte / leftover .part files and raw clips older than max_age_days."""
    removed_broken = 0
    removed_stale = 0
    cutoff = time.time() - max_age_days * 86400

    for sub in ("raw", "shorts"):
        folder = output_dir / sub
        if not folder.exists():
            continue
        for p in folder.iterdir():
            if not p.is_file():
                continue
            try:
                size = p.stat().st_size
                mtime = p.stat().st_mtime
                if p.suffix == ".part" or p.name.endswith(".ytdl") or size == 0:
                    p.unlink(missing_ok=True)
                    removed_broken += 1
                elif sub == "raw" and mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed_stale += 1
            except OSError:
                continue
    return removed_broken, removed_stale


def run_doctor(
    settings: Settings,
    *,
    fix: bool = False,
    probe_network: bool = True,
) -> dict[str, Any]:
    """Run autonomous preflight diagnostics and optional self-repair (`fix=True`)."""
    checks: list[CheckItem] = []

    # 1. SQLite WAL & Integrity Check
    try:
        store = StateStore(settings.db_path)
        integrity = store.check_integrity()
        if integrity == "ok":
            checks.append(CheckItem("sqlite_db", "ok", f"Healthy WAL ledger at {settings.db_path}"))
        else:
            checks.append(
                CheckItem(
                    "sqlite_db",
                    "error",
                    f"Integrity check returned: {integrity}",
                    "Backup and recreate data/state.db.",
                )
            )
    except Exception as exc:
        checks.append(CheckItem("sqlite_db", "error", str(exc), "Check permissions on data/ directory."))

    # 2. FFmpeg binary & yt-dlp shim check
    try:
        ff = resolve_ffmpeg_exe()
        if fix:
            _resolve_ytdlp_ffmpeg_location()
        win_kw = (
            {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
            if subprocess.os.name == "nt"
            else {}
        )
        proc = subprocess.run([ff, "-version"], capture_output=True, text=True, timeout=10, **win_kw)
        if proc.returncode == 0:
            first_line = (proc.stdout.splitlines() or ["ffmpeg ok"])[0]
            checks.append(CheckItem("ffmpeg", "ok", first_line))
        else:
            checks.append(CheckItem("ffmpeg", "error", f"Exit {proc.returncode}", "Reinstall imageio-ffmpeg."))
    except Exception as exc:
        checks.append(CheckItem("ffmpeg", "error", str(exc), "Run 'uv sync' to restore imageio-ffmpeg."))

    # 3. YuNet neural face model check
    yunet_expected = Path(__file__).resolve().parent / "assets" / "face_detection_yunet_2023mar.onnx"
    if yunet_expected.exists() and yunet_expected.stat().st_size > 100_000:
        checks.append(CheckItem("yunet_face_model", "ok", f"{yunet_expected.stat().st_size} bytes"))
    elif fix and probe_network:
        repaired = _resolve_yunet_model()
        if repaired is not None:
            checks.append(CheckItem("yunet_face_model", "repaired", f"Re-downloaded {repaired.name}"))
        else:
            checks.append(
                CheckItem(
                    "yunet_face_model",
                    "warning",
                    "YuNet ONNX missing; using Canny webcam fallback.",
                )
            )
    else:
        checks.append(
            CheckItem(
                "yunet_face_model",
                "warning",
                "YuNet ONNX missing; pass --fix to auto-download.",
                "Run 'gta6-shorts doctor --fix'.",
            )
        )

    # 4. Cache & broken .part cleanup
    if fix:
        broken, stale = _prune_broken_and_stale_files(settings.output_dir)
        status = "repaired" if (broken or stale) else "ok"
        checks.append(
            CheckItem(
                "media_cache",
                status,
                f"Cleaned {broken} broken/.part file(s) and {stale} stale raw clip(s).",
            )
        )

    # 5. Network probes (Twitch Helix + Twitch GQL)
    if probe_network:
        if settings.twitch_client_id and settings.twitch_client_secret:
            try:
                with TwitchClient(settings.twitch_client_id, settings.twitch_client_secret, timeout=12) as tc:
                    gid, gname = tc.resolve_game_id(settings.game_name)
                    vods = tc.get_top_vods(gid, lookback_hours=168, limit=1)
                checks.append(CheckItem("twitch_helix", "ok", f"Authenticated; {gname} -> id={gid}"))

                # Probe Twitch GQL persisted query health if a VOD exists
                if vods:
                    gql_resp = requests.post(
                        TWITCH_GQL_URL,
                        headers={"Client-ID": TWITCH_PUBLIC_WEB_CLIENT_ID},
                        json={
                            "operationName": "VideoCommentsByOffsetOrCursor",
                            "variables": {"videoID": vods[0].vod_id, "contentOffsetSeconds": 60},
                            "extensions": {
                                "persistedQuery": {"version": 1, "sha256Hash": COMMENTS_SHA256}
                            },
                        },
                        timeout=10,
                    ).json()
                    if gql_resp.get("errors"):
                        checks.append(
                            CheckItem(
                                "twitch_gql_chat",
                                "error",
                                f"GQL error: {gql_resp['errors']}",
                                "Update COMMENTS_SHA256 or GQL variables in src/gta6_shorts/chat_hype.py.",
                            )
                        )
                    else:
                        checks.append(CheckItem("twitch_gql_chat", "ok", "GQL VOD chat replay operational"))
            except Exception as exc:
                checks.append(
                    CheckItem(
                        "twitch_helix",
                        "error",
                        str(exc),
                        "Verify TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env.",
                    )
                )
        else:
            checks.append(
                CheckItem(
                    "twitch_helix",
                    "error",
                    "Missing Twitch credentials",
                    "Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env.",
                )
            )

    # 6. Platform publishing readiness
    if settings.youtube_token_file.exists():
        checks.append(CheckItem("youtube_auth", "ok", f"Token present ({settings.youtube_token_file.name})"))
    else:
        checks.append(
            CheckItem(
                "youtube_auth",
                "warning",
                "youtube_token.json missing",
                "Run 'gta6-shorts auth-youtube'.",
            )
        )

    if settings.tiktok_enabled:
        if settings.tiktok_token_file.exists():
            checks.append(CheckItem("tiktok_auth", "ok", f"Enabled ({settings.tiktok_mode})"))
        else:
            checks.append(
                CheckItem(
                    "tiktok_auth",
                    "error",
                    "TIKTOK_ENABLED=true but tiktok_token.json missing",
                    "Run 'gta6-shorts auth-tiktok'.",
                )
            )
    else:
        checks.append(CheckItem("tiktok_auth", "disabled", "TIKTOK_ENABLED=false"))

    if settings.instagram_enabled:
        has_ig_creds = bool(settings.instagram_access_token or settings.instagram_token_file.exists())
        if has_ig_creds and settings.instagram_account_id:
            checks.append(CheckItem("instagram_auth", "ok", f"Enabled (account_id={settings.instagram_account_id})"))
        elif has_ig_creds:
            checks.append(
                CheckItem(
                    "instagram_auth",
                    "warning",
                    "Token present; INSTAGRAM_ACCOUNT_ID will auto-discover on first run or via auth-instagram.",
                )
            )
        else:
            checks.append(
                CheckItem(
                    "instagram_auth",
                    "error",
                    "INSTAGRAM_ENABLED=true but token missing",
                    "Set INSTAGRAM_ACCESS_TOKEN & INSTAGRAM_ACCOUNT_ID in .env or run 'gta6-shorts auth-instagram'.",
                )
            )
    else:
        checks.append(
            CheckItem(
                "instagram_auth",
                "disabled",
                "Prepared & ready (set INSTAGRAM_ENABLED=true when account is linked)",
            )
        )

    overall_healthy = all(c.status in {"ok", "repaired", "disabled", "warning"} for c in checks) and not any(
        c.status == "error" for c in checks
    )
    return {
        "healthy": overall_healthy,
        "fix_applied": fix,
        "checks": [asdict(c) for c in checks],
    }
