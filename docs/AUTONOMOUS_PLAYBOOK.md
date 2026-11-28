# Autonomous Bug-Fixing & Instagram Reels Playbook

## 1. Autonomous Two-Tier Bug-Fixing Scheme

Unattended scheduled runs use a two-tier self-healing architecture so broken clips, transient network hiccups, platform quotas, or upstream API changes never stall publishing.

### Tier 1 — Built-In Runtime Self-Healing (`diagnostics.py`, `storage.py`, `video.py`, `pipeline.py`)
- **Preflight & Auto-Repair (`gta6-shorts doctor --fix`)**:
  - Verifies WAL SQLite integrity (`PRAGMA integrity_check`), `ffmpeg` + `.venv\Scripts\ffmpeg.exe` shim, and YuNet ONNX neural face weights (auto-redownloading weights if missing).
  - Purges `0-byte` files, interrupted `.part`/`.ytdl` downloads, and raw clips older than 7 days.
  - Probes Twitch Helix auth and Twitch GQL `VideoCommentsByOffsetOrCursor` schema health.
- **Media Fallbacks**:
  - `download_clip`: Automatically cleans partial files and falls back from split-stream muxing to single-stream MP4 on `yt-dlp` errors.
  - `format_as_short`: Automatically falls back from `split` layout to full-frame `crop` layout if an unusual source geometry causes an `ffmpeg` filter error.
- **Quarantine Circuit-Breaker (`quarantined_sources` table)**:
  - Any clip failing download/render twice (`QUARANTINE_FAILURE_THRESHOLD = 2`) is automatically quarantined so `discover_candidates` skips it permanently instead of crash-looping every 4 hours.
- **Platform Isolation & Quota Guards**:
  - YouTube, TikTok, and Instagram uploads are isolated in independent `try/except` blocks—a quota error or expired token on one platform never prevents the Short from publishing to the remaining platforms.

### Tier 2 — Scheduled Agent Triage & Code-Repair Protocol (`GTA 6 Viral Shorts Curator`)
When any CLI step exits non-zero or logs an error during a scheduled run, the Antigravity agent follows this strict bounded loop (**max 1 code-repair cycle per run**):

1. **Diagnose**: Run `gta6-shorts doctor --fix` and `gta6-shorts incidents --limit 5` to read the structured `category`, `traceback_text`, and `remediation`.
2. **Route by Category**:
   - `media_corrupt`: Run `gta6-shorts quarantine <source_key> --reason "..."` and immediately render the next candidate clip.
   - `quota_exceeded` / `auth_expired`: Re-run `publish` with `--skip-youtube`, `--skip-tiktok`, or `--skip-instagram` for the affected platform so healthy platforms still receive the post, and report the credential/quota notice in the run summary.
   - `gql_schema` / `code_bug`:
     1. Read the offending module in `src/gta6_shorts/` referenced in `traceback_text`.
     2. Apply a minimal, surgical fix addressing the root cause.
     3. Run `.venv\Scripts\pytest.exe -v` as a mandatory safety gate.
     4. If all unit tests pass, retry the failed CLI command once. If tests fail, revert the edit immediately so broken code is never left in the workspace, quarantine the clip if clip-specific, and report the traceback clearly.

---

## 2. Activating the Instagram Reels Pipeline (`instagram.py`)

The Instagram Reels pipeline uses Meta's **Resumable Reels Upload API** (`upload_type=resumable` via `rupload.facebook.com`), meaning local `1080×1920` MP4s (encoded with `-flags +cgop` + `+faststart`) upload **directly from your PC**—no external S3/Cloudflare bucket required!

### Setup Steps (5 minutes)
1. **Switch Instagram to a Professional Account**:
   - In the Instagram app: **Settings -> Account type and tools -> Switch to professional account** (**Creator** or **Business**), and link it to a **Facebook Page**.
2. **Create a Meta Developer App**:
   - Go to [developers.facebook.com/apps](https://developers.facebook.com/apps/) -> **Create App** -> **Other** -> **Business**.
   - Add the **Instagram Graph API** product.
3. **Generate a User Access Token**:
   - Open [Graph API Explorer](https://developers.facebook.com/tools/explorer/), select your app, and add permissions:
     - `instagram_basic`
     - `instagram_content_publish`
     - `pages_show_list`
     - `pages_read_engagement`
   - Click **Generate Access Token** and approve your Facebook Page + Instagram account.
4. **Save & Auto-Exchange for a 60-Day Auto-Refreshing Token**:
   - In `.env`, set:
     ```env
     INSTAGRAM_ENABLED=true
     INSTAGRAM_APP_ID=your_meta_app_id
     INSTAGRAM_APP_SECRET=your_meta_app_secret
     ```
   - Run:
     ```powershell
     .\.venv\Scripts\gta6-shorts.exe auth-instagram --token "PASTE_YOUR_GRAPH_EXPLORER_TOKEN"
     ```
   - This exchanges your short-lived token for a **60-day long-lived token** (saved to `instagram_token.json`, automatically refreshed within 7 days of expiry!) and auto-discovers your `INSTAGRAM_ACCOUNT_ID`!
   - Copy the printed `id` into `INSTAGRAM_ACCOUNT_ID=...` in `.env` (optional—it's also cached in `instagram_token.json`).

Once `INSTAGRAM_ENABLED=true`, every `publish` and scheduled curator run will automatically post to **YouTube Shorts, TikTok, and Instagram Reels**!
