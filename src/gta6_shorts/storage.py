from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

QUARANTINE_FAILURE_THRESHOLD = 2


@dataclass(slots=True)
class ProcessedRecord:
    source_key: str
    source_type: str
    broadcaster: str
    title: str
    source_url: str
    hype_score: float
    peak_mps: float
    local_short_path: str | None
    youtube_video_id: str | None
    tiktok_publish_id: str | None
    instagram_media_id: str | None
    created_at: str


@dataclass(slots=True)
class IncidentRecord:
    incident_id: int
    created_at: str
    stage: str
    category: str
    error_type: str
    message: str
    remediation: str
    source_key: str | None
    auto_recovered: bool
    traceback_text: str


class StateStore:
    """WAL-backed SQLite ledger tracking uploads, quotas, clip quarantines, and autonomous incidents."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_moments (
                    source_key TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    broadcaster TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    hype_score REAL NOT NULL,
                    peak_mps REAL NOT NULL,
                    local_short_path TEXT,
                    youtube_video_id TEXT,
                    tiktok_publish_id TEXT,
                    instagram_media_id TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(processed_moments)").fetchall()}
            if "tiktok_publish_id" not in cols:
                conn.execute("ALTER TABLE processed_moments ADD COLUMN tiktok_publish_id TEXT")
            if "instagram_media_id" not in cols:
                conn.execute("ALTER TABLE processed_moments ADD COLUMN instagram_media_id TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_processed_created_at ON processed_moments(created_at)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quarantined_sources (
                    source_key TEXT PRIMARY KEY,
                    fail_count INTEGER NOT NULL DEFAULT 1,
                    quarantined INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    category TEXT NOT NULL,
                    error_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    remediation TEXT NOT NULL,
                    source_key TEXT,
                    auto_recovered INTEGER NOT NULL DEFAULT 0,
                    traceback_text TEXT NOT NULL,
                    context_json TEXT
                )
                """
            )
            conn.commit()

    def check_integrity(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return str(row[0]) if row else "unknown"

    def is_processed(self, source_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_moments WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            return row is not None

    def is_quarantined(self, source_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT quarantined FROM quarantined_sources WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            return bool(row and int(row[0]) == 1)

    def record_source_failure(
        self,
        source_key: str,
        reason: str,
        *,
        force_quarantine: bool = False,
    ) -> bool:
        """Increment failure counter for a source_key; return True if now quarantined."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT fail_count, quarantined FROM quarantined_sources WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            fail_count = (int(row[0]) + 1) if row else 1
            quarantined = (
                1
                if (force_quarantine or fail_count >= QUARANTINE_FAILURE_THRESHOLD or (row and int(row[1]) == 1))
                else 0
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO quarantined_sources (
                    source_key, fail_count, quarantined, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (source_key, fail_count, quarantined, reason[:500], now_iso),
            )
            conn.commit()
            return bool(quarantined)

    def clear_quarantine(self, source_key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM quarantined_sources WHERE source_key = ?", (source_key,))
            conn.commit()

    def list_quarantined(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_key, fail_count, quarantined, last_error, updated_at
                FROM quarantined_sources
                WHERE quarantined = 1
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [
            {
                "source_key": str(r[0]),
                "fail_count": int(r[1]),
                "quarantined": bool(r[2]),
                "last_error": str(r[3]),
                "updated_at": str(r[4]),
            }
            for r in rows
        ]

    def record_incident(
        self,
        *,
        stage: str,
        category: str,
        error_type: str,
        message: str,
        remediation: str,
        traceback_text: str,
        source_key: str | None = None,
        auto_recovered: bool = False,
        context: dict[str, Any] | None = None,
    ) -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO incident_log (
                    created_at, stage, category, error_type, message, remediation,
                    source_key, auto_recovered, traceback_text, context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    stage,
                    category,
                    error_type,
                    message[:1000],
                    remediation[:1000],
                    source_key,
                    1 if auto_recovered else 0,
                    traceback_text[-4000:],
                    json.dumps(context) if context else None,
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def list_incidents(self, limit: int = 10) -> list[IncidentRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, stage, category, error_type, message,
                       remediation, source_key, auto_recovered, traceback_text
                FROM incident_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [
            IncidentRecord(
                incident_id=int(r[0]),
                created_at=str(r[1]),
                stage=str(r[2]),
                category=str(r[3]),
                error_type=str(r[4]),
                message=str(r[5]),
                remediation=str(r[6]),
                source_key=str(r[7]) if r[7] else None,
                auto_recovered=bool(r[8]),
                traceback_text=str(r[9]),
            )
            for r in rows
        ]

    def count_youtube_uploads_today_pt(self) -> int:
        """Count YouTube uploads since midnight Pacific Time (when YouTube's daily quota resets)."""
        try:
            pt = ZoneInfo("America/Los_Angeles")
        except ZoneInfoNotFoundError:
            pt = timezone(timedelta(hours=-8))
        now_pt = datetime.now(pt)
        midnight_pt_utc = (
            now_pt.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        )
        cutoff = midnight_pt_utc.isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM processed_moments "
                "WHERE youtube_video_id IS NOT NULL AND created_at >= ?",
                (cutoff,),
            ).fetchone()
            return int(row[0]) if row else 0

    def list_recent(self, limit: int = 10) -> list[ProcessedRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_key, source_type, broadcaster, title, source_url,
                       hype_score, peak_mps, local_short_path, youtube_video_id,
                       tiktok_publish_id, instagram_media_id, created_at
                FROM processed_moments
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [
            ProcessedRecord(
                source_key=str(r[0]),
                source_type=str(r[1]),
                broadcaster=str(r[2]),
                title=str(r[3]),
                source_url=str(r[4]),
                hype_score=float(r[5]),
                peak_mps=float(r[6]),
                local_short_path=str(r[7]) if r[7] else None,
                youtube_video_id=str(r[8]) if r[8] else None,
                tiktok_publish_id=str(r[9]) if r[9] else None,
                instagram_media_id=str(r[10]) if r[10] else None,
                created_at=str(r[11]),
            )
            for r in rows
        ]

    def record_processed(
        self,
        *,
        source_key: str,
        source_type: str,
        broadcaster: str,
        title: str,
        source_url: str,
        hype_score: float,
        peak_mps: float,
        local_short_path: Path | None,
        youtube_video_id: str | None,
        tiktok_publish_id: str | None = None,
        instagram_media_id: str | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT local_short_path, youtube_video_id, tiktok_publish_id, instagram_media_id "
                "FROM processed_moments WHERE source_key = ?",
                (source_key,),
            ).fetchone()
            merged_path = str(local_short_path) if local_short_path else (existing[0] if existing else None)
            merged_yt = youtube_video_id or (existing[1] if existing else None)
            merged_tt = tiktok_publish_id or (existing[2] if existing else None)
            merged_ig = instagram_media_id or (existing[3] if existing else None)
            conn.execute(
                """
                INSERT OR REPLACE INTO processed_moments (
                    source_key, source_type, broadcaster, title, source_url,
                    hype_score, peak_mps, local_short_path, youtube_video_id,
                    tiktok_publish_id, instagram_media_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    source_type,
                    broadcaster,
                    title,
                    source_url,
                    float(hype_score),
                    float(peak_mps),
                    merged_path,
                    merged_yt,
                    merged_tt,
                    merged_ig,
                    now_iso,
                ),
            )
            conn.commit()

    def get_processed(self, source_key: str) -> ProcessedRecord | None:
        with self._connect() as conn:
            r = conn.execute(
                """
                SELECT source_key, source_type, broadcaster, title, source_url,
                       hype_score, peak_mps, local_short_path, youtube_video_id,
                       tiktok_publish_id, instagram_media_id, created_at
                FROM processed_moments
                WHERE source_key = ?
                """,
                (source_key,),
            ).fetchone()
        if not r:
            return None
        return ProcessedRecord(
            source_key=str(r[0]),
            source_type=str(r[1]),
            broadcaster=str(r[2]),
            title=str(r[3]),
            source_url=str(r[4]),
            hype_score=float(r[5]),
            peak_mps=float(r[6]),
            local_short_path=str(r[7]) if r[7] else None,
            youtube_video_id=str(r[8]) if r[8] else None,
            tiktok_publish_id=str(r[9]) if r[9] else None,
            instagram_media_id=str(r[10]) if r[10] else None,
            created_at=str(r[11]),
        )
