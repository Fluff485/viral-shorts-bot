# GTA 6 Viral Shorts Bot (`gta6-shorts-bot` v0.2)

Curates **Grand Theft Auto VI** Twitch moments from top creators where **chat explodes**, renders cinema-grade **1080×1920 YouTube Shorts & TikToks**, and publishes to both platforms with deduplication and quota tracking.

## Key Capabilities

- **Top-Creator & Viral Chat Scoring** (`twitch.py`, `chat_hype.py`, `pipeline.py`):
  - Concurrently fetches clips from prioritized top creators (`KaiCenat`, `Jynxzi`, `IShowSpeed`, `NickEh30`, `SypherPK`, `caseoh_`, `xQc`, `HasanAbi`, etc.) plus category leaders.
  - Scores real VOD chat replay velocity (`msgs/sec`), unique chatters, and hype-reaction ratio with per-author anti-spam capping so bots/spammers cannot fake spikes.
  - Automatically trims long clips around the exact 5-second chat-explosion peak (`20s` default, `4s` lead-in).
- **2× Supersampled 3D Typography & Neon Seam Chrome** (`video.py`):
  - **Two-stage webcam detector**: Automatically frames bordered webcams *and* borderless green-screen cutouts (with manual `--cam-crop x,y,w,h` override support).
  - **Split-seam Vice-City neon divider**: Feathered seam shadow + glowing `#FF2A85 -> #FFD000 -> #00F0FF` gradient bar + frosted `@Creator` top-left glass pill.
  - **3D multi-color display hook**: Rendered at `2160×3840` and Lanczos-downsampled to `1080×1920`, automatically highlighting numbers and power words in **Electric Gold (`#FFE600`)** and **Vice Coral (`#FF3864`)** over a soft ambient glow (no boxy rectangle blocking gameplay), with smooth alpha fade-in/out.
  - **Pure `-14 LUFS` Broadcast Audio**: Zero TTS voiceover or audio ducking—preserves the streamer's full reaction normalized to `-14 LUFS`, accented by a subtle studio pop-in SFX.
- **Dual Publishing & WAL SQLite State** (`youtube.py`, `tiktok.py`, `storage.py`):
  - Resumable YouTube Data API v3 uploads (`#GTA6 #Gaming #Shorts`) with automatic Pacific-Time daily 6-upload quota tracking.
  - Chunk-capable TikTok Content Posting API v2 uploads (`inbox` drafts or `direct` post).
  - Rotating background audit logs at `data/bot.log`.

---

## CLI Commands

```powershell
cd C:\Users\Kamer\.gemini\antigravity\scratch\gta6-shorts-bot

# Check quota, auth readiness, and recent uploads
.\.venv\Scripts\gta6-shorts.exe status

# Agent-curated workflow (used by the 'GTA 6 Viral Shorts Curator' scheduled automation)
.\.venv\Scripts\gta6-shorts.exe list-candidates --limit 12
.\.venv\Scripts\gta6-shorts.exe render-clip 1 --hook 'CASEOH FOUND THE HULK IN GTA 6?!'
.\.venv\Scripts\gta6-shorts.exe publish 1 --hook 'CaseOh Found The Hulk in GTA 6?!' --privacy public

# Fully standalone dry-run or live batch run
.\.venv\Scripts\gta6-shorts.exe run --dry-run --max-clips 1
.\.venv\Scripts\gta6-shorts.exe run --max-clips 2 --privacy public

# One-time OAuth setup
.\.venv\Scripts\gta6-shorts.exe auth-youtube
.\.venv\Scripts\gta6-shorts.exe auth-tiktok
```
