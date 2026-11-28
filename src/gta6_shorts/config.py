from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_TARGET_CREATORS = (
    "kaicenat,ishowspeed,jynxzi,plaqueboymax,jasontheween,caseoh_,xqc,"
    "nickeh30,sypherpk,sketch,stableronaldo,lacy,fanum,agent00,extraemily,"
    "hasanabi,nmplol,emiru,pokimane,summit1g,tarik,shroud"
)

VALID_MODES = frozenset({"vods", "clips", "both"})
VALID_LAYOUTS = frozenset({"split", "crop", "blur"})
VALID_CAM_CORNERS = frozenset({"top-left", "top-right", "bottom-left", "bottom-right"})
VALID_YOUTUBE_PRIVACY = frozenset({"private", "unlisted", "public"})
VALID_TIKTOK_MODES = frozenset({"inbox", "direct"})
VALID_MEME_SFX_MODES = frozenset(
    {"auto", "none", "fart_reverb", "cartoon_bonk", "cartoon_boing", "slide_whistle", "sad_wah"}
)


def _env_str(name: str, default: str = "") -> str:
    val = os.getenv(name)
    if val is None:
        return default
    stripped = val.strip()
    return stripped if stripped != "" else default


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name}={raw!r} must be an integer.") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name}={raw!r} must be a number.") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name, "").lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Environment variable {name}={raw!r} must be a boolean (true/false).")


@dataclass(slots=True)
class Settings:
    twitch_client_id: str = ""
    twitch_client_secret: str = ""
    game_name: str = "trending"  # "trending" (Omni-Trend IRL + Events + Games) or specific category
    trend_geo: str = "US"
    youtube_source_enabled: bool = True
    mode: str = "clips"  # "vods" | "clips" | "both"
    lookback_hours: int = 168
    max_uploads_per_run: int = 2
    clip_duration_sec: int = 20
    lead_in_sec: int = 4
    hook_duration_sec: float = 6.5
    sfx_enabled: bool = True
    cta_enabled: bool = True
    meme_sfx_mode: str = "auto"  # "auto" | "none" | specific meme sfx name
    min_chat_zscore: float = 3.0
    min_peak_mps: float = 2.5
    min_unique_chatters: int = 5
    min_broadcaster_followers: int = 100_000
    min_clip_views: int = 1000
    clip_language: str = "en"
    target_creators: tuple[str, ...] = tuple(DEFAULT_TARGET_CREATORS.split(","))
    max_vods_to_scan: int = 5
    max_clips_to_scan: int = 60
    shorts_layout: str = "split"  # "split" | "crop" | "blur"
    cam_corner: str = "top-left"  # "top-left" | "top-right" | "bottom-left" | "bottom-right"
    youtube_client_secrets_file: Path = Path("client_secrets.json")
    youtube_token_file: Path = Path("youtube_token.json")
    youtube_privacy: str = "public"  # "private" | "unlisted" | "public"
    tiktok_enabled: bool = False
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""
    tiktok_redirect_uri: str = ""
    tiktok_token_file: Path = Path("tiktok_token.json")
    tiktok_mode: str = "direct"  # "direct" | "inbox"
    tiktok_privacy: str = "SELF_ONLY"  # "SELF_ONLY" | "PUBLIC_TO_EVERYONE"
    instagram_enabled: bool = False
    instagram_account_id: str = ""
    instagram_access_token: str = ""
    instagram_app_id: str = ""
    instagram_app_secret: str = ""
    instagram_token_file: Path = Path("instagram_token.json")
    instagram_share_to_feed: bool = True
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-carbon"
    db_path: Path = Path("data/state.db")
    output_dir: Path = Path("output")
    dry_run: bool = False

    def validate_for_run(self) -> None:
        if not self.twitch_client_id or not self.twitch_client_secret:
            raise ValueError(
                "Missing TWITCH_CLIENT_ID or TWITCH_CLIENT_SECRET. "
                "Copy .env.example to .env and add your Twitch Developer credentials."
            )
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid mode: {self.mode!r}. Expected one of {sorted(VALID_MODES)}.")
        if self.shorts_layout not in VALID_LAYOUTS:
            raise ValueError(
                f"Invalid shorts_layout: {self.shorts_layout!r}. Expected one of {sorted(VALID_LAYOUTS)}."
            )
        if self.cam_corner not in VALID_CAM_CORNERS:
            raise ValueError(
                f"Invalid cam_corner: {self.cam_corner!r}. Expected one of {sorted(VALID_CAM_CORNERS)}."
            )
        if self.youtube_privacy not in VALID_YOUTUBE_PRIVACY:
            raise ValueError(
                f"Invalid youtube_privacy: {self.youtube_privacy!r}. "
                f"Expected one of {sorted(VALID_YOUTUBE_PRIVACY)}."
            )
        if self.tiktok_mode not in VALID_TIKTOK_MODES:
            raise ValueError(
                f"Invalid tiktok_mode: {self.tiktok_mode!r}. Expected one of {sorted(VALID_TIKTOK_MODES)}."
            )
        if not (10 <= self.clip_duration_sec <= 59):
            raise ValueError("clip_duration_sec must be between 10 and 59 seconds for YouTube Shorts.")
        if not (1.5 <= self.hook_duration_sec <= 59.0):
            raise ValueError("hook_duration_sec must be between 1.5 and 59.0 seconds.")
        if self.meme_sfx_mode not in VALID_MEME_SFX_MODES:
            raise ValueError(
                f"Invalid meme_sfx_mode: {self.meme_sfx_mode!r}. "
                f"Expected one of {sorted(VALID_MEME_SFX_MODES)}."
            )

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> Settings:
        project_root = Path(__file__).resolve().parents[2]
        if env_file:
            env_path = Path(env_file).resolve()
            base_dir = env_path.parent
            load_dotenv(env_path, override=False)
        else:
            default_env = project_root / ".env"
            base_dir = project_root if default_env.exists() else Path.cwd()
            if default_env.exists():
                load_dotenv(default_env, override=False)

        def _resolve_path(raw: str) -> Path:
            p = Path(raw)
            return p if p.is_absolute() else (base_dir / p)

        raw_creators = _env_str("TARGET_CREATORS", DEFAULT_TARGET_CREATORS)
        creators = tuple(dict.fromkeys(c.strip().lower() for c in raw_creators.split(",") if c.strip()))

        return cls(
            twitch_client_id=_env_str("TWITCH_CLIENT_ID"),
            twitch_client_secret=_env_str("TWITCH_CLIENT_SECRET"),
            game_name=_env_str("GAME_NAME", "trending"),
            trend_geo=_env_str("TREND_GEO", "US").upper(),
            youtube_source_enabled=_env_bool("YOUTUBE_SOURCE_ENABLED", True),
            mode=_env_str("PIPELINE_MODE", "clips").lower(),
            lookback_hours=_env_int("LOOKBACK_HOURS", 168),
            max_uploads_per_run=_env_int("MAX_UPLOADS_PER_RUN", 2),
            clip_duration_sec=_env_int("CLIP_DURATION_SEC", 20),
            lead_in_sec=_env_int("LEAD_IN_SEC", 4),
            hook_duration_sec=_env_float("HOOK_DURATION_SEC", 6.5),
            sfx_enabled=_env_bool("SFX_ENABLED", True),
            cta_enabled=_env_bool("CTA_ENABLED", True),
            meme_sfx_mode=_env_str("MEME_SFX_MODE", "auto").lower(),
            min_chat_zscore=_env_float("MIN_CHAT_ZSCORE", 3.0),
            min_peak_mps=_env_float("MIN_PEAK_MPS", 2.5),
            min_unique_chatters=_env_int("MIN_UNIQUE_CHATTERS", 5),
            min_broadcaster_followers=_env_int("MIN_BROADCASTER_FOLLOWERS", 100_000),
            min_clip_views=_env_int("MIN_CLIP_VIEWS", 1000),
            clip_language=os.getenv("CLIP_LANGUAGE", "en").strip().lower(),
            target_creators=creators,
            max_vods_to_scan=_env_int("MAX_VODS_TO_SCAN", 5),
            max_clips_to_scan=_env_int("MAX_CLIPS_TO_SCAN", 60),
            shorts_layout=_env_str("SHORTS_LAYOUT", "split").lower(),
            cam_corner=_env_str("CAM_CORNER", "top-left").lower(),
            youtube_client_secrets_file=_resolve_path(
                _env_str("YOUTUBE_CLIENT_SECRETS_FILE", "client_secrets.json")
            ),
            youtube_token_file=_resolve_path(_env_str("YOUTUBE_TOKEN_FILE", "youtube_token.json")),
            youtube_privacy=_env_str("YOUTUBE_PRIVACY", "public").lower(),
            tiktok_enabled=_env_bool("TIKTOK_ENABLED", False),
            tiktok_client_key=_env_str("TIKTOK_CLIENT_KEY"),
            tiktok_client_secret=_env_str("TIKTOK_CLIENT_SECRET"),
            tiktok_redirect_uri=_env_str("TIKTOK_REDIRECT_URI"),
            tiktok_token_file=_resolve_path(_env_str("TIKTOK_TOKEN_FILE", "tiktok_token.json")),
            tiktok_mode=_env_str("TIKTOK_MODE", "direct").lower(),
            tiktok_privacy=_env_str("TIKTOK_PRIVACY", "SELF_ONLY").upper(),
            instagram_enabled=_env_bool("INSTAGRAM_ENABLED", False),
            instagram_account_id=_env_str("INSTAGRAM_ACCOUNT_ID"),
            instagram_access_token=_env_str("INSTAGRAM_ACCESS_TOKEN"),
            instagram_app_id=_env_str("INSTAGRAM_APP_ID"),
            instagram_app_secret=_env_str("INSTAGRAM_APP_SECRET"),
            instagram_token_file=_resolve_path(
                _env_str("INSTAGRAM_TOKEN_FILE", "instagram_token.json")
            ),
            instagram_share_to_feed=_env_bool("INSTAGRAM_SHARE_TO_FEED", True),
            gemini_api_key=_env_str("GEMINI_API_KEY"),
            gemini_model=_env_str("GEMINI_MODEL", "gemini-4-carbon"),
            db_path=_resolve_path(_env_str("DB_PATH", "data/state.db")),
            output_dir=_resolve_path(_env_str("OUTPUT_DIR", "output")),
        )
