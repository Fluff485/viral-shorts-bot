from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from gta6_shorts.ai_curator import run_ai_curated_cycle
from gta6_shorts.cloud_sync import (
    detect_github_repo,
    merge_cloud_uploads_into_local_db,
    push_cloud_snapshot,
)
from gta6_shorts.config import Settings
from gta6_shorts.diagnostics import run_doctor
from gta6_shorts.pipeline import (
    _safe_slug,
    get_bot_status,
    list_candidates_summary,
    publish_candidate_clip,
    render_candidate_clip,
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

logger = logging.getLogger(__name__)

STATIC_UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"

# Whitelisted non-secret .env keys editable from the dashboard UI
EDITABLE_ENV_KEYS: tuple[str, ...] = (
    "GAME_NAME",
    "TREND_GEO",
    "YOUTUBE_SOURCE_ENABLED",
    "PIPELINE_MODE",
    "LOOKBACK_HOURS",
    "MAX_UPLOADS_PER_RUN",
    "CLIP_DURATION_SEC",
    "HOOK_DURATION_SEC",
    "SFX_ENABLED",
    "CTA_ENABLED",
    "MEME_SFX_MODE",
    "MIN_CLIP_VIEWS",
    "SHORTS_LAYOUT",
    "CAM_CORNER",
    "YOUTUBE_PRIVACY",
    "TIKTOK_ENABLED",
    "TIKTOK_MODE",
    "TIKTOK_PRIVACY",
    "INSTAGRAM_ENABLED",
    "INSTAGRAM_SHARE_TO_FEED",
    "GEMINI_MODEL",
    "TARGET_CREATORS",
)

_ENV_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def detect_lan_ips() -> list[str]:
    """Return local LAN IPv4 addresses so the Android APK can connect over Wi-Fi."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass
    try:
        host_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in host_ips:
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


FIREWALL_RULE_NAME = "Viral Shorts Dashboard LAN"


def check_lan_firewall_rule() -> bool:
    """Return True if our inbound LocalSubnet firewall rule is installed on Windows."""
    if sys.platform != "win32":
        return True
    try:
        proc = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE_NAME}"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        return proc.returncode == 0 and FIREWALL_RULE_NAME.lower() in (proc.stdout or "").lower()
    except Exception:
        return True


def enable_lan_firewall_rule() -> bool:
    """Prompt Windows UAC once to allow LocalSubnet TCP 8787-8795 across Public & Private profiles."""
    if sys.platform != "win32":
        return True
    if check_lan_firewall_rule():
        return True
    netsh_args = (
        f'advfirewall firewall add rule name="{FIREWALL_RULE_NAME}" '
        "dir=in action=allow protocol=TCP localport=8787-8795 remoteip=LocalSubnet profile=any"
    )
    ps_cmd = (
        f"Start-Process -FilePath 'netsh.exe' -ArgumentList '{netsh_args}' "
        "-Verb RunAs -WindowStyle Hidden -Wait"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
    )
    if proc.returncode != 0 and not check_lan_firewall_rule():
        raise RuntimeError("Firewall prompt was declined or failed.")
    return check_lan_firewall_rule()


@dataclass
class DashboardJob:
    job_id: str
    kind: str
    title: str
    status: str = "running"  # running | succeeded | failed
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    result: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "params": self.params,
            "logs": self.logs[-120:],
            "result": self.result,
            "error": self.error,
        }


class _ThreadLogCapture(logging.Handler):
    """Capture log lines emitted on one specific worker thread into a DashboardJob."""

    def __init__(self, thread_id: int, job: DashboardJob, lock: threading.Lock) -> None:
        super().__init__(level=logging.INFO)
        self._thread_id = thread_id
        self._job = job
        self._lock = lock
        self.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self._thread_id:
            return
        try:
            msg = self.format(record)
            with self._lock:
                self._job.logs.append(msg)
                if len(self._job.logs) > 250:
                    del self._job.logs[:-200]
        except Exception:
            pass


class JobManager:
    """Runs bot actions asynchronously while capturing live logs and structured results."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: list[DashboardJob] = []
        self._by_id: dict[str, DashboardJob] = {}

    def submit(
        self,
        *,
        kind: str,
        title: str,
        fn: Callable[[], Any],
        params: dict[str, Any] | None = None,
    ) -> DashboardJob:
        job = DashboardJob(
            job_id=uuid.uuid4().hex[:10],
            kind=kind,
            title=title,
            params=params or {},
            logs=[f"{datetime.now().strftime('%H:%M:%S')} | INFO    | Started: {title}"],
        )
        with self._lock:
            self._jobs.insert(0, job)
            self._by_id[job.job_id] = job
            if len(self._jobs) > 40:
                dropped = self._jobs.pop()
                self._by_id.pop(dropped.job_id, None)

        def _worker() -> None:
            tid = threading.get_ident()
            handler = _ThreadLogCapture(tid, job, self._lock)
            root_logger = logging.getLogger()
            root_logger.addHandler(handler)
            try:
                res = fn()
                with self._lock:
                    job.result = res
                    job.status = "succeeded"
                    job.finished_at = datetime.now(timezone.utc).isoformat()
                    job.logs.append(f"{datetime.now().strftime('%H:%M:%S')} | INFO    | Completed successfully.")
            except Exception as exc:
                tb = traceback.format_exc()
                with self._lock:
                    job.error = str(exc)
                    job.status = "failed"
                    job.finished_at = datetime.now(timezone.utc).isoformat()
                    job.logs.append(f"{datetime.now().strftime('%H:%M:%S')} | ERROR   | {exc}")
                    for ln in tb.strip().splitlines()[-6:]:
                        job.logs.append(f"  {ln}")
            finally:
                root_logger.removeHandler(handler)

        t = threading.Thread(target=_worker, name=f"dash-job-{job.job_id}", daemon=True)
        t.start()
        return job

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [j.to_dict() for j in self._jobs[: max(1, limit)]]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._by_id.get(job_id)
            return j.to_dict() if j else None


def _read_tail_lines(path: Path, max_lines: int = 150) -> list[str]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return text.splitlines()[-max(1, max_lines) :]
    except OSError:
        return []


def _enrich_upload_record(rec: dict[str, Any], shorts_dir: Path) -> dict[str, Any]:
    out = dict(rec)
    yt_id = out.get("youtube_video_id")
    out["youtube_url"] = f"https://youtube.com/shorts/{yt_id}" if yt_id else None

    local_short = out.get("local_short_path")
    short_path = Path(local_short) if local_short else None
    if not short_path or not short_path.exists():
        stem = _safe_slug(f"{out.get('broadcaster', '')}_{out.get('source_key', '')}")
        candidate_p = shorts_dir / f"{stem}_short.mp4"
        if candidate_p.exists():
            short_path = candidate_p

    out["preview_url"] = None
    out["video_url"] = None
    out["social_video_url"] = None
    out["social_filename"] = None
    out["caption_text"] = None

    if short_path and short_path.exists():
        out["video_url"] = f"/api/media/shorts/{urllib.parse.quote(short_path.name)}"
        preview_p = short_path.with_name(f"{short_path.stem}_preview.jpg")
        if preview_p.exists():
            out["preview_url"] = f"/api/media/shorts/{urllib.parse.quote(preview_p.name)}"

        base_prefix = short_path.name[: -len("_short.mp4")] if short_path.name.endswith("_short.mp4") else short_path.stem
        social_p = short_path.with_name(f"{base_prefix}_social_short.mp4")
        if social_p.exists():
            out["social_video_url"] = f"/api/media/shorts/{urllib.parse.quote(social_p.name)}"
            out["social_filename"] = social_p.name
            cap_p = social_p.with_suffix(".caption.txt")
            if cap_p.exists():
                try:
                    out["caption_text"] = cap_p.read_text(encoding="utf-8")
                except OSError:
                    pass
    return out


def _read_editable_settings(settings: Settings) -> dict[str, Any]:
    return {
        "GAME_NAME": settings.game_name,
        "TREND_GEO": settings.trend_geo,
        "YOUTUBE_SOURCE_ENABLED": settings.youtube_source_enabled,
        "PIPELINE_MODE": settings.mode,
        "LOOKBACK_HOURS": settings.lookback_hours,
        "MAX_UPLOADS_PER_RUN": settings.max_uploads_per_run,
        "CLIP_DURATION_SEC": settings.clip_duration_sec,
        "HOOK_DURATION_SEC": settings.hook_duration_sec,
        "SFX_ENABLED": settings.sfx_enabled,
        "CTA_ENABLED": settings.cta_enabled,
        "MEME_SFX_MODE": settings.meme_sfx_mode,
        "MIN_CLIP_VIEWS": settings.min_clip_views,
        "SHORTS_LAYOUT": settings.shorts_layout,
        "CAM_CORNER": settings.cam_corner,
        "YOUTUBE_PRIVACY": settings.youtube_privacy,
        "TIKTOK_ENABLED": settings.tiktok_enabled,
        "TIKTOK_MODE": settings.tiktok_mode,
        "TIKTOK_PRIVACY": settings.tiktok_privacy,
        "INSTAGRAM_ENABLED": settings.instagram_enabled,
        "INSTAGRAM_SHARE_TO_FEED": settings.instagram_share_to_feed,
        "GEMINI_MODEL": settings.gemini_model,
        "TARGET_CREATORS": ",".join(settings.target_creators),
    }


def _update_env_file(env_path: Path, updates: dict[str, Any]) -> dict[str, str]:
    """Safely update whitelisted non-secret keys in .env while preserving comments and secrets."""
    sanitized: dict[str, str] = {}
    for k, v in updates.items():
        key = str(k).strip().upper()
        if key not in EDITABLE_ENV_KEYS:
            continue
        if isinstance(v, bool):
            val_str = "true" if v else "false"
        else:
            val_str = str(v).replace("\r", "").replace("\n", "").strip()
        sanitized[key] = val_str

    if not sanitized:
        return {}

    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    replaced: set[str] = set()
    new_lines: list[str] = []
    for ln in lines:
        m = _ENV_LINE_RE.match(ln)
        if m and m.group(1) in sanitized:
            k = m.group(1)
            new_lines.append(f"{k}={sanitized[k]}")
            replaced.add(k)
        else:
            new_lines.append(ln)

    for k, val_str in sanitized.items():
        if k not in replaced:
            new_lines.append(f"{k}={val_str}")
        os.environ[k] = val_str

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return sanitized


class DashboardContext:
    """Shared state and service layer for the Dashboard HTTP server."""

    def __init__(
        self,
        *,
        env_file: Path | None = None,
        host: str = "0.0.0.0",
        port: int = 8787,
        pin: str | None = None,
    ) -> None:
        self.project_root = Path(__file__).resolve().parents[2]
        self.env_file = env_file.resolve() if env_file else (self.project_root / ".env")
        self.host = host
        self.port = port
        self.pin = (pin if pin is not None else os.getenv("DASHBOARD_PIN", "")).strip()
        self.jobs = JobManager()
        self._pipeline_lock = threading.Lock()
        self._tiktok_cache_lock = threading.Lock()
        self._tiktok_cache: dict[str, Any] | None = None
        self._tiktok_cache_ts: float = 0.0
        self.cloud_repo = detect_github_repo(self.project_root)
        threading.Thread(target=self._initial_cloud_merge, name="cloud-merge-init", daemon=True).start()

    def _initial_cloud_merge(self) -> None:
        try:
            merge_cloud_uploads_into_local_db(self.load_settings(), repo=self.cloud_repo)
        except Exception:
            pass

    def trigger_background_cloud_push(self, source: str = "desktop") -> None:
        def _bg() -> None:
            try:
                push_cloud_snapshot(
                    self.load_settings(),
                    project_root=self.project_root,
                    source=source,
                    include_tiktok_live=False,
                )
            except Exception as exc:
                logger.debug("Background cloud-state push skipped: %s", exc)

        threading.Thread(target=_bg, name="cloud-push-bg", daemon=True).start()

    def load_settings(self) -> Settings:
        return Settings.from_env(self.env_file if self.env_file.exists() else None)

    def _load_cached_candidates(self, settings: Settings) -> dict[str, Any]:
        cache_file = settings.db_path.parent / "last_candidates.json"
        if not cache_file.exists():
            return {"game": settings.game_name, "candidates": [], "active_events": [], "top_themes": []}
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            shorts_dir = settings.output_dir / "shorts"
            for cand in data.get("candidates") or []:
                stem = _safe_slug(f"{cand.get('broadcaster', '')}_{cand.get('source_key', '')}")
                prev = shorts_dir / f"{stem}_short_preview.jpg"
                grid = shorts_dir / f"{stem}_short_raw_grid.jpg"
                mp4 = shorts_dir / f"{stem}_short.mp4"
                cand["rendered"] = mp4.exists()
                cand["preview_url"] = f"/api/media/shorts/{urllib.parse.quote(prev.name)}" if prev.exists() else None
                cand["raw_grid_url"] = f"/api/media/shorts/{urllib.parse.quote(grid.name)}" if grid.exists() else None
                cand["video_url"] = f"/api/media/shorts/{urllib.parse.quote(mp4.name)}" if mp4.exists() else None
            return data
        except Exception:
            return {"game": settings.game_name, "candidates": [], "active_events": [], "top_themes": []}

    def get_overview(self) -> dict[str, Any]:
        settings = self.load_settings()
        store = StateStore(settings.db_path)
        status = get_bot_status(settings, limit=25)
        shorts_dir = settings.output_dir / "shorts"
        status["recent_uploads"] = [
            _enrich_upload_record(r, shorts_dir) for r in status.get("recent_uploads") or []
        ]
        status["tiktok_is_sandbox"] = settings.tiktok_client_key.startswith("sbaw")
        incidents = [asdict(i) for i in store.list_incidents(limit=15)]
        quarantined = store.list_quarantined(limit=25)
        wl_path = default_watchlist_path(settings.db_path)
        events = [asdict(e) for e in load_watchlist(wl_path)]
        candidates = self._load_cached_candidates(settings)
        lan_ips = detect_lan_ips()

        with self._tiktok_cache_lock:
            tt_live = self._tiktok_cache

        return {
            "server_time_utc": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "tiktok_live": tt_live,
            "incidents": incidents,
            "quarantined": quarantined,
            "events": events,
            "candidates_cache": candidates,
            "jobs": self.jobs.list_jobs(limit=20),
            "settings": _read_editable_settings(settings),
            "network": {
                "host": self.host,
                "port": self.port,
                "lan_ips": lan_ips,
                "urls": [f"http://{ip}:{self.port}" for ip in lan_ips] or [f"http://127.0.0.1:{self.port}"],
                "pin_required": bool(self.pin),
                "firewall_allowed": check_lan_firewall_rule(),
                "cloud_repo": self.cloud_repo,
            },
        }

    def fetch_tiktok_live_statuses(self, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._tiktok_cache_lock:
            if not force and self._tiktok_cache is not None and (now - self._tiktok_cache_ts) < 25.0:
                return self._tiktok_cache

        settings = self.load_settings()
        if not settings.tiktok_enabled or not settings.tiktok_token_file.exists():
            return {
                "enabled": settings.tiktok_enabled,
                "authenticated": settings.tiktok_token_file.exists(),
                "is_sandbox": settings.tiktok_client_key.startswith("sbaw"),
                "creator": None,
                "statuses": {},
                "pending_inbox_count": 0,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }

        store = StateStore(settings.db_path)
        recent = store.list_recent(limit=15)
        pids = [r.tiktok_publish_id for r in recent if r.tiktok_publish_id][:8]

        creator_info: dict[str, Any] | None = None
        statuses: dict[str, Any] = {}
        error_msg: str | None = None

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
                    creator_info = (ci_resp.json() or {}).get("data")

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
                        statuses[pid] = {"status": "ERROR", "fail_reason": str(exc)}
        except Exception as exc:
            error_msg = str(exc)

        pending_count = sum(1 for v in statuses.values() if v.get("status") == "SEND_TO_USER_INBOX")
        result = {
            "enabled": True,
            "authenticated": True,
            "is_sandbox": settings.tiktok_client_key.startswith("sbaw"),
            "creator": creator_info,
            "statuses": statuses,
            "pending_inbox_count": pending_count,
            "error": error_msg,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._tiktok_cache_lock:
            self._tiktok_cache = result
            self._tiktok_cache_ts = time.time()
        return result


def make_handler(ctx: DashboardContext) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Dashboard-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, default=str).encode("utf-8")
            try:
                self.send_response(status)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _read_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _check_auth(self, parsed: urllib.parse.ParseResult) -> bool:
            if not ctx.pin:
                return True
            hdr = (self.headers.get("X-Dashboard-Token") or "").strip()
            qs = urllib.parse.parse_qs(parsed.query)
            qtok = (qs.get("token", [""])[0] or "").strip()
            return hdr == ctx.pin or qtok == ctx.pin

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC_UI_DIR / clean).resolve()
            if not str(target).startswith(str(STATIC_UI_DIR.resolve())) or not target.is_file():
                target = STATIC_UI_DIR / "index.html"
            if not target.is_file():
                self._send_json({"error": "Dashboard UI assets missing"}, status=404)
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8" if (mime or "").startswith("text/") or mime == "application/javascript" else (mime or "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _serve_media(self, filename: str) -> None:
            settings = ctx.load_settings()
            shorts_dir = (settings.output_dir / "shorts").resolve()
            safe_name = Path(urllib.parse.unquote(filename)).name
            target = (shorts_dir / safe_name).resolve()
            if target.parent != shorts_dir or not target.is_file():
                self._send_json({"error": "Media file not found"}, status=404)
                return

            file_size = target.stat().st_size
            mime, _ = mimetypes.guess_type(str(target))
            content_type = mime or "application/octet-stream"
            range_hdr = self.headers.get("Range")

            if range_hdr and range_hdr.startswith("bytes="):
                spec = range_hdr[len("bytes=") :].split(",")[0].strip()
                parts = spec.split("-")
                try:
                    start = int(parts[0]) if parts[0] else 0
                    end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
                except ValueError:
                    start, end = 0, file_size - 1
                start = max(0, min(start, file_size - 1))
                end = max(start, min(end, file_size - 1))
                chunk_len = end - start + 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self._send_cors_headers()
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(chunk_len))
                self.end_headers()
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        buf = fh.read(min(65536, remaining))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        remaining -= len(buf)
                return

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.end_headers()
            with target.open("rb") as fh:
                while True:
                    buf = fh.read(65536)
                    if not buf:
                        break
                    self.wfile.write(buf)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if not path.startswith("/api/"):
                self._serve_static(path)
                return

            if path == "/api/ping":
                lan_ips = detect_lan_ips()
                self._send_json(
                    {
                        "ok": True,
                        "app": "Viral Shorts Command Center",
                        "version": "0.2.0",
                        "pin_required": bool(ctx.pin),
                        "lan_ips": lan_ips,
                        "urls": [f"http://{ip}:{ctx.port}" for ip in lan_ips],
                    }
                )
                return

            if not self._check_auth(parsed):
                self._send_json({"error": "Unauthorized: invalid dashboard PIN"}, status=401)
                return

            try:
                if path == "/api/overview":
                    self._send_json(ctx.get_overview())
                    return
                if path == "/api/status":
                    settings = ctx.load_settings()
                    limit = int(qs.get("limit", ["25"])[0])
                    status = get_bot_status(settings, limit=limit)
                    shorts_dir = settings.output_dir / "shorts"
                    status["recent_uploads"] = [
                        _enrich_upload_record(r, shorts_dir) for r in status.get("recent_uploads") or []
                    ]
                    self._send_json(status)
                    return
                if path == "/api/uploads":
                    settings = ctx.load_settings()
                    limit = int(qs.get("limit", ["50"])[0])
                    store = StateStore(settings.db_path)
                    shorts_dir = settings.output_dir / "shorts"
                    items = [_enrich_upload_record(asdict(r), shorts_dir) for r in store.list_recent(limit=limit)]
                    self._send_json({"uploads": items})
                    return
                if path == "/api/tiktok/statuses":
                    force = qs.get("force", ["0"])[0] in {"1", "true", "yes"}
                    self._send_json(ctx.fetch_tiktok_live_statuses(force=force))
                    return
                if path == "/api/candidates":
                    self._send_json(ctx._load_cached_candidates(ctx.load_settings()))
                    return
                if path == "/api/jobs":
                    self._send_json({"jobs": ctx.jobs.list_jobs(limit=25)})
                    return
                if path.startswith("/api/jobs/"):
                    jid = path[len("/api/jobs/") :].strip("/")
                    job = ctx.jobs.get_job(jid)
                    if job is None:
                        self._send_json({"error": "Job not found"}, status=404)
                    else:
                        self._send_json(job)
                    return
                if path == "/api/logs":
                    settings = ctx.load_settings()
                    n = int(qs.get("lines", ["180"])[0])
                    lines = _read_tail_lines(settings.db_path.parent / "bot.log", max_lines=n)
                    self._send_json({"lines": lines})
                    return
                if path == "/api/incidents":
                    settings = ctx.load_settings()
                    store = StateStore(settings.db_path)
                    limit = int(qs.get("limit", ["25"])[0])
                    self._send_json(
                        {
                            "incidents": [asdict(i) for i in store.list_incidents(limit=limit)],
                            "quarantined": store.list_quarantined(limit=limit),
                        }
                    )
                    return
                if path == "/api/events":
                    settings = ctx.load_settings()
                    events = load_watchlist(default_watchlist_path(settings.db_path))
                    self._send_json({"events": [asdict(e) for e in events]})
                    return
                if path == "/api/settings":
                    self._send_json({"settings": _read_editable_settings(ctx.load_settings())})
                    return
                if path.startswith("/api/media/shorts/"):
                    self._serve_media(path[len("/api/media/shorts/") :])
                    return
                self._send_json({"error": f"Unknown endpoint: {path}"}, status=404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as exc:
                logger.exception("Dashboard GET %s error", path)
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_auth(parsed):
                self._send_json({"error": "Unauthorized: invalid dashboard PIN"}, status=401)
                return

            body = self._read_json_body()
            try:
                if path == "/api/actions/discover":
                    limit = int(body.get("limit") or 15)
                    game = (body.get("game") or "").strip() or None

                    def _run() -> Any:
                        s = ctx.load_settings()
                        if game:
                            s.game_name = game
                        res = list_candidates_summary(s, limit=limit)
                        ctx.trigger_background_cloud_push("desktop_discover")
                        return res

                    job = ctx.jobs.submit(
                        kind="discover",
                        title=f"Scan Viral Candidates ({game or 'default'})",
                        fn=_run,
                        params={"limit": limit, "game": game},
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/actions/render":
                    selector = str(body.get("selector") or "").strip()
                    if not selector:
                        self._send_json({"error": "Missing selector"}, status=400)
                        return
                    hook = (body.get("hook") or "").strip() or None
                    layout = (body.get("layout") or "").strip() or None
                    meme_sfx = (body.get("meme_sfx") or "").strip() or None
                    cam_crop = (body.get("cam_crop") or "").strip() or None
                    start_sec = float(body["start_sec"]) if body.get("start_sec") not in (None, "") else None
                    no_sfx = bool(body.get("no_sfx", False))
                    no_cta = bool(body.get("no_cta", False))

                    def _run() -> Any:
                        with ctx._pipeline_lock:
                            s = ctx.load_settings()
                            res = render_candidate_clip(
                                s,
                                selector,
                                hook_text=hook,
                                cam_crop=cam_crop,
                                layout=layout,
                                start_sec=start_sec,
                                add_sfx=False if no_sfx else None,
                                add_cta=False if no_cta else None,
                                meme_sfx=meme_sfx,
                            )
                            for key in ("preview_short", "preview_raw", "short_path", "social_short_path"):
                                p = res.get(key)
                                if p and Path(p).exists():
                                    res[f"{key}_url"] = f"/api/media/shorts/{urllib.parse.quote(Path(p).name)}"
                            return res

                    job = ctx.jobs.submit(
                        kind="render",
                        title=f"Render Short ({selector[:28]})",
                        fn=_run,
                        params={"selector": selector, "hook": hook, "layout": layout, "meme_sfx": meme_sfx, "cam_crop": cam_crop},
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path in {"/api/actions/publish", "/api/uploads/retry"}:
                    selector = str(body.get("selector") or body.get("source_key") or "").strip()
                    if not selector:
                        self._send_json({"error": "Missing selector/source_key"}, status=400)
                        return
                    hook = (body.get("hook") or "").strip() or None
                    privacy = (body.get("privacy") or "").strip() or None
                    skip_youtube = bool(body.get("skip_youtube", False))
                    skip_tiktok = bool(body.get("skip_tiktok", False))
                    skip_instagram = bool(body.get("skip_instagram", False))

                    def _run() -> Any:
                        s = ctx.load_settings()
                        res = publish_candidate_clip(
                            s,
                            selector,
                            hook_text=hook,
                            privacy=privacy,
                            skip_youtube=skip_youtube,
                            skip_tiktok=skip_tiktok,
                            skip_instagram=skip_instagram,
                        )
                        with ctx._tiktok_cache_lock:
                            ctx._tiktok_cache = None
                        ctx.trigger_background_cloud_push("desktop_publish")
                        return res

                    job = ctx.jobs.submit(
                        kind="publish",
                        title=f"Publish Short ({selector[:28]})",
                        fn=_run,
                        params={
                            "selector": selector,
                            "hook": hook,
                            "privacy": privacy,
                            "skip_youtube": skip_youtube,
                            "skip_tiktok": skip_tiktok,
                            "skip_instagram": skip_instagram,
                        },
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/network/allow-firewall":
                    ok = enable_lan_firewall_rule()
                    self._send_json({"ok": ok, "firewall_allowed": ok})
                    return

                if path == "/api/actions/sync-cloud":
                    def _run() -> Any:
                        s = ctx.load_settings()
                        merge_cloud_uploads_into_local_db(s, repo=ctx.cloud_repo)
                        return push_cloud_snapshot(
                            s,
                            project_root=ctx.project_root,
                            source="desktop",
                            include_tiktok_live=True,
                        )

                    job = ctx.jobs.submit(
                        kind="sync_cloud",
                        title="Sync State & Previews to 24/7 Cloud",
                        fn=_run,
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/actions/curate":
                    if ctx._pipeline_lock.locked():
                        self._send_json(
                            {"error": "Another Render or AI Curator job is already running — watch progress in Jobs & Live Logs."},
                            status=409,
                        )
                        return
                    limit = int(body.get("limit") or 15)
                    model = (body.get("model") or "").strip() or None
                    game = (body.get("game") or "").strip() or None
                    privacy = (body.get("privacy") or "").strip() or None
                    dry_run = bool(body.get("dry_run", False))
                    skip_youtube = bool(body.get("skip_youtube", False))
                    skip_tiktok = bool(body.get("skip_tiktok", False))
                    skip_instagram = bool(body.get("skip_instagram", False))

                    def _run() -> Any:
                        with ctx._pipeline_lock:
                            s = ctx.load_settings()
                            if game:
                                s.game_name = game
                            res = run_ai_curated_cycle(
                                s,
                                limit=limit,
                                privacy=privacy,
                                dry_run=True if dry_run else None,
                                model_override=model,
                                skip_youtube=skip_youtube,
                                skip_tiktok=skip_tiktok,
                                skip_instagram=skip_instagram,
                            )
                            with ctx._tiktok_cache_lock:
                                ctx._tiktok_cache = None
                            ctx.trigger_background_cloud_push("desktop_curate")
                            return res

                    job = ctx.jobs.submit(
                        kind="curate",
                        title=f"AI Curator Cycle ({'Dry Run' if dry_run else 'Live Publish'})",
                        fn=_run,
                        params={"limit": limit, "model": model, "dry_run": dry_run},
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/actions/doctor":
                    fix = bool(body.get("fix", True))
                    offline = bool(body.get("offline", False))

                    def _run() -> Any:
                        return run_doctor(ctx.load_settings(), fix=fix, probe_network=not offline)

                    job = ctx.jobs.submit(
                        kind="doctor",
                        title="Health Doctor & Auto-Repair" if fix else "Health Doctor Check",
                        fn=_run,
                        params={"fix": fix, "offline": offline},
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/actions/trends":
                    geo = (body.get("geo") or "").strip().upper() or None
                    no_yt = bool(body.get("no_youtube", False))

                    def _run() -> Any:
                        s = ctx.load_settings()
                        tw = (
                            TwitchClient(s.twitch_client_id, s.twitch_client_secret)
                            if (s.twitch_client_id and s.twitch_client_secret)
                            else None
                        )
                        try:
                            rep = build_trend_report(
                                twitch=tw,
                                watchlist_path=default_watchlist_path(s.db_path),
                                include_youtube_scan=not no_yt,
                                geo=geo or s.trend_geo,
                            )
                            return asdict(rep)
                        finally:
                            if tw is not None:
                                tw.close()

                    job = ctx.jobs.submit(
                        kind="trends",
                        title="Scan Global Trends & Live Surges",
                        fn=_run,
                        params={"geo": geo, "no_youtube": no_yt},
                    )
                    self._send_json(job.to_dict(), status=202)
                    return

                if path == "/api/quarantine":
                    source_key = str(body.get("source_key") or "").strip()
                    reason = str(body.get("reason") or "Quarantined from Dashboard").strip()
                    if not source_key:
                        self._send_json({"error": "Missing source_key"}, status=400)
                        return
                    key = source_key if ":" in source_key else f"clip:{source_key}"
                    store = StateStore(ctx.load_settings().db_path)
                    store.record_source_failure(key, reason, force_quarantine=True)
                    self._send_json({"source_key": key, "quarantined": True})
                    return

                if path == "/api/events":
                    name = str(body.get("name") or "").strip()
                    if not name:
                        self._send_json({"error": "Event name is required"}, status=400)
                        return
                    slug = (body.get("id") or "").strip() or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "custom-event"
                    raw_kw = body.get("keywords") or []
                    kws = [k.strip().lower() for k in (raw_kw.split(",") if isinstance(raw_kw, str) else raw_kw) if str(k).strip()] or [name.lower()]
                    raw_cats = body.get("categories") or []
                    cats = [c.strip() for c in (raw_cats.split(",") if isinstance(raw_cats, str) else raw_cats) if str(c).strip()] or ["Just Chatting", "Special Events"]
                    raw_crs = body.get("creators") or []
                    crs = [c.strip().lower() for c in (raw_crs.split(",") if isinstance(raw_crs, str) else raw_crs) if str(c).strip()]
                    niche = str(body.get("niche") or "event").strip().lower()
                    drop_utc = (body.get("drop_time_utc") or "").strip() or None

                    wl_path = default_watchlist_path(ctx.load_settings().db_path)
                    events = [e for e in load_watchlist(wl_path) if e.id != slug]
                    events.append(
                        WatchlistEvent(
                            id=slug,
                            name=name,
                            keywords=kws,
                            categories=cats,
                            creators=crs,
                            niche=niche,
                            drop_time_utc=drop_utc,
                        )
                    )
                    save_watchlist(wl_path, events)
                    self._send_json({"events": [asdict(e) for e in events]})
                    return

                self._send_json({"error": f"Unknown endpoint: {path}"}, status=404)
            except Exception as exc:
                logger.exception("Dashboard POST %s error", path)
                self._send_json({"error": str(exc)}, status=500)

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_auth(parsed):
                self._send_json({"error": "Unauthorized: invalid dashboard PIN"}, status=401)
                return

            if path == "/api/settings":
                body = self._read_json_body()
                updated = _update_env_file(ctx.env_file, body)
                new_settings = ctx.load_settings()
                self._send_json({"updated": updated, "settings": _read_editable_settings(new_settings)})
                return

            self._send_json({"error": f"Unknown endpoint: {path}"}, status=404)

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_auth(parsed):
                self._send_json({"error": "Unauthorized: invalid dashboard PIN"}, status=401)
                return

            try:
                if path.startswith("/api/quarantine/"):
                    raw_key = urllib.parse.unquote(path[len("/api/quarantine/") :]).strip()
                    store = StateStore(ctx.load_settings().db_path)
                    store.clear_quarantine(raw_key)
                    self._send_json({"source_key": raw_key, "quarantined": False})
                    return
                if path.startswith("/api/events/"):
                    ev_id = urllib.parse.unquote(path[len("/api/events/") :]).strip()
                    wl_path = default_watchlist_path(ctx.load_settings().db_path)
                    events = [e for e in load_watchlist(wl_path) if e.id != ev_id]
                    save_watchlist(wl_path, events)
                    self._send_json({"events": [asdict(e) for e in events]})
                    return
                self._send_json({"error": f"Unknown endpoint: {path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return DashboardHandler


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that avoids silent Windows 0.0.0.0 vs 127.0.0.1 port shadowing."""

    allow_reuse_address = False
    daemon_threads = True


def _is_port_busy(port: int) -> bool:
    """Return True if any process is already listening on 127.0.0.1:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _is_our_dashboard_running(port: int) -> bool:
    """Return True only if our own Viral Shorts Command Center responds on 127.0.0.1:port."""
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok")) and "Viral Shorts" in str(data.get("app") or "")
    except Exception:
        return False


def create_dashboard_server(
    *,
    env_file: Path | None = None,
    host: str = "0.0.0.0",
    port: int = 8787,
    pin: str | None = None,
) -> tuple[ThreadingHTTPServer, DashboardContext]:
    if port != 0 and _is_port_busy(port):
        raise OSError(f"Port {port} is already in use on 127.0.0.1")
    ctx = DashboardContext(env_file=env_file, host=host, port=port, pin=pin)
    server = _ExclusiveThreadingHTTPServer((host, port), make_handler(ctx))
    ctx.port = server.server_address[1]
    return server, ctx


def run_dashboard_server(
    *,
    env_file: Path | None = None,
    host: str = "0.0.0.0",
    port: int = 8787,
    pin: str | None = None,
) -> None:
    server, ctx = create_dashboard_server(env_file=env_file, host=host, port=port, pin=pin)
    actual_port = ctx.port
    lan_ips = detect_lan_ips()
    logger.info("Viral Shorts Dashboard server listening on http://127.0.0.1:%d", actual_port)
    for ip in lan_ips:
        logger.info("Android APK / LAN URL: http://%s:%d", ip, actual_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
