from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from gta6_shorts.config import VALID_LAYOUTS, VALID_MEME_SFX_MODES, Settings
from gta6_shorts.diagnostics import run_doctor
from gta6_shorts.pipeline import (
    list_candidates_summary,
    parse_cam_crop_spec,
    publish_candidate_clip,
    render_candidate_clip,
)

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL_CHAIN = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-flash-lite",
)

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.4,
        status_forcelist=(500, 502, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Gemini returned an empty response.")
    match = _JSON_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from Gemini, got {type(parsed).__name__}")
    return parsed


class GeminiCuratorClient:
    """Zero-extra-dependency Gemini REST client with structured JSON + Vision QA + model fallback."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-4-hydrogen",
        fallback_models: tuple[str, ...] = DEFAULT_GEMINI_MODEL_CHAIN,
        timeout: int = 35,
    ) -> None:
        self.api_key = api_key.strip()
        if not self.api_key:
            raise ValueError(
                "Missing GEMINI_API_KEY. Create one at https://aistudio.google.com/apikey "
                "and add GEMINI_API_KEY=... to .env or GitHub Actions Secrets."
            )
        ordered = [model.strip(), *[m.strip() for m in fallback_models]]
        self.model_chain = tuple(dict.fromkeys(m for m in ordered if m))
        self.timeout = timeout
        self._session = _build_session()

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> GeminiCuratorClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def generate_json(
        self,
        prompt: str,
        *,
        images: list[Path] | None = None,
        temperature: float = 0.3,
    ) -> tuple[dict[str, Any], str]:
        """Call Gemini generateContent (text or multimodal Vision) and return (parsed_json, model_used)."""
        parts: list[dict[str, Any]] = [{"text": prompt}]
        for img_path in images or []:
            if img_path.exists():
                b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
                mime = "image/png" if img_path.suffix.lower() == ".png" else "image/jpeg"
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})

        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        last_err: Exception | None = None
        for model_name in self.model_chain:
            url = f"{GEMINI_API_BASE}/{model_name}:generateContent"
            try:
                resp = self._session.post(
                    url, headers=headers, json=payload, timeout=self.timeout
                )
                if resp.status_code in (400, 403, 404, 429, 503):
                    logger.warning(
                        "Gemini model %s returned HTTP %d; trying next model in fallback chain...",
                        model_name,
                        resp.status_code,
                    )
                    last_err = RuntimeError(
                        f"Gemini {model_name} HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                    continue
                resp.raise_for_status()
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"Gemini {model_name} returned no candidates: {body}")
                content_parts = (candidates[0].get("content") or {}).get("parts") or []
                text_chunks = [p.get("text", "") for p in content_parts if p.get("text")]
                parsed = _extract_json_object("\n".join(text_chunks))
                return parsed, model_name
            except Exception as exc:
                last_err = exc
                logger.warning("Gemini model %s failed (%s); checking fallback...", model_name, exc)
                continue

        raise RuntimeError(f"All Gemini models in {self.model_chain} failed. Last error: {last_err}")


def _build_curation_prompt(summary: dict[str, Any]) -> str:
    compact_candidates = []
    for c in summary.get("candidates") or []:
        compact_candidates.append(
            {
                "index": c.get("index"),
                "source_key": c.get("source_key"),
                "broadcaster": c.get("broadcaster"),
                "title": c.get("title"),
                "category_name": c.get("category_name"),
                "niche": c.get("niche"),
                "view_count": c.get("view_count"),
                "views_per_hour": c.get("views_per_hour"),
                "peak_mps": c.get("peak_mps"),
                "hype_score": c.get("hype_score"),
                "matched_trends": c.get("matched_trends"),
                "is_breaking_event": c.get("is_breaking_event"),
                "mood": c.get("mood"),
                "is_funny": c.get("is_funny"),
                "recommended_meme_sfx": c.get("recommended_meme_sfx"),
                "sample_messages": (c.get("sample_messages") or [])[:6],
            }
        )

    brief = {
        "scope": summary.get("game"),
        "breaking_drop_mode": summary.get("breaking_drop_mode"),
        "active_events": (summary.get("active_events") or [])[:4],
        "top_themes": [
            {
                "theme": t.get("theme"),
                "sources": t.get("sources"),
                "niche": t.get("niche"),
                "heat_score": t.get("heat_score"),
                "is_breaking_drop": t.get("is_breaking_drop"),
            }
            for t in (summary.get("top_themes") or [])[:6]
        ],
        "candidates": compact_candidates,
    }
    return (
        "You are an elite viral Shorts/TikTok/Reels executive producer.\n"
        "Pick the SINGLE best, highest-upside English clip from `candidates` to publish right now.\n"
        "Selection rules:\n"
        "1. Prioritize genuinely hilarious, jaw-dropping, or breaking IRL / Live Event / Sports / Pop-Culture / Gaming moments from top creators (IShowSpeed, KaiCenat, CaseOh_, Jynxzi, xQc, PlaqueBoyMax, JasonTheWeen, StableRonaldo, NickEh30, SypherPK, Sketch, HasanAbi, etc.).\n"
        "2. Avoid gross, NSFW, TOS-risky, or heavy story-spoiler titles.\n"
        "3. If `is_breaking_event` is true on a great clip, prioritize catching the breaking wave.\n"
        "4. Write a scroll-stopping 3 to 6 word ALL-CAPS `hook` using punchy action/anchor words (e.g. 'BARBER COOKED HIS HAIRCUT IRL!', 'CASEOH WRECKED HIS CAR INSTANTLY!', 'SPEED BACKFLIPPED OVER A CAR IRL!').\n"
        "5. Choose `meme_sfx`: ONLY pick a comedy sound ('fart_reverb', 'cartoon_bonk', 'cartoon_boing', 'slide_whistle', 'sad_wah') if the clip is genuinely funny/slapstick/fail. For hype, clutch, dramatic, or serious clips, pick 'none'.\n"
        "6. Provide a `backup_source_key` in case the primary clip fails download.\n\n"
        "Return ONLY valid JSON with exact keys:\n"
        '{"source_key": "...", "backup_source_key": "...", "hook": "...", "meme_sfx": "none|auto|fart_reverb|cartoon_bonk|cartoon_boing|slide_whistle|sad_wah", "reason": "..."}\n\n'
        f"DATA:\n{json.dumps(brief, ensure_ascii=False)}"
    )


def _build_vision_qa_prompt(hook: str, niche: str, layout_hint: str) -> str:
    return (
        "You are a senior video editor performing Visual Framing QA on a 1080x1920 vertical Short.\n"
        "Image 1 is the rendered 9:16 Short preview (`preview_short.jpg`).\n"
        "Image 2 is the original 16:9 source frame overlaid with a 200px yellow coordinate grid (`preview_raw.jpg`).\n\n"
        f"Context: niche={niche!r}, hook={hook!r}, current_layout={layout_hint!r}.\n"
        "Inspect Image 1 carefully:\n"
        "- Is the creator/subject face cleanly visible and NOT cut off or misaligned?\n"
        "- If split-screen is used, is the top panel actually showing the streamer's facecam (not empty gameplay or a wall)?\n"
        "- If full-frame IRL/blur is used, is the main action centered cleanly without the 3D hook text covering the person's face?\n\n"
        "Return ONLY valid JSON:\n"
        '{\n'
        '  "approved": true or false,\n'
        '  "cam_crop": null or "x,y,w,h" (ONLY if split-screen webcam needs recropping using Image 2 yellow pixel grid),\n'
        '  "layout": null or "split" or "blur" or "crop" (ONLY if changing layout fixes framing),\n'
        '  "notes": "short 1-sentence QA verdict"\n'
        "}"
    )


def run_ai_curated_cycle(
    settings: Settings,
    *,
    limit: int = 15,
    privacy: str | None = None,
    dry_run: bool | None = None,
    model_override: str | None = None,
    skip_youtube: bool = False,
    skip_tiktok: bool = False,
    skip_instagram: bool = False,
) -> dict[str, Any]:
    """Run a fully autonomous 24/7 AI-curated cycle: Doctor -> Trend Scan -> Gemini Pick -> Render -> Gemini Vision QA -> Publish."""
    effective_dry_run = settings.dry_run if dry_run is None else dry_run

    # 1. Tier-1 preflight health check & auto-repair (YuNet weights, stale .part files, SQLite WAL)
    doctor_report = run_doctor(settings, fix=True, probe_network=False)

    # 2. Live Global Trends + Multi-Niche Candidate Discovery
    summary = list_candidates_summary(settings, limit=limit)
    candidates = summary.get("candidates") or []
    if not candidates:
        return {
            "status": "no_candidates",
            "doctor_healthy": doctor_report["healthy"],
            "scope": summary.get("game"),
        }

    valid_keys = {c["source_key"]: c for c in candidates}
    chosen_model = (model_override or settings.gemini_model or "gemini-4-carbon").strip()

    with GeminiCuratorClient(
        api_key=settings.gemini_api_key,
        model=chosen_model,
    ) as gemini:
        # 3. Gemini Pro selects the #1 clip, writes the 3D viral hook, and chooses meme SFX
        pick, curation_model_used = gemini.generate_json(
            _build_curation_prompt(summary),
            temperature=0.35,
        )
        primary_key = str(pick.get("source_key") or "").strip()
        if primary_key not in valid_keys:
            primary_key = candidates[0]["source_key"]
        backup_key = str(pick.get("backup_source_key") or "").strip()
        if backup_key not in valid_keys or backup_key == primary_key:
            backup_key = candidates[1]["source_key"] if len(candidates) > 1 else ""

        chosen_hook = " ".join(str(pick.get("hook") or "").split()).upper()[:72]
        if len(chosen_hook) < 6:
            chosen_hook = " ".join(str(valid_keys[primary_key]["title"]).split()).upper()[:64]

        chosen_sfx = str(pick.get("meme_sfx") or "auto").strip().lower()
        if chosen_sfx not in VALID_MEME_SFX_MODES:
            chosen_sfx = "auto"

        curation_reason = str(pick.get("reason") or "")
        logger.info(
            "Gemini (%s) selected %s | hook=%r | meme_sfx=%s | reason=%s",
            curation_model_used,
            primary_key,
            chosen_hook,
            chosen_sfx,
            curation_reason,
        )

        # 4. Render with automatic fallback to backup candidate if primary download/render fails
        active_key = primary_key
        render_res: dict[str, Any] | None = None
        for attempt_key in [k for k in (primary_key, backup_key) if k]:
            try:
                active_key = attempt_key
                render_res = render_candidate_clip(
                    settings,
                    attempt_key,
                    hook_text=chosen_hook if attempt_key == primary_key else None,
                    meme_sfx=chosen_sfx if attempt_key == primary_key else "auto",
                )
                break
            except Exception as exc:
                logger.warning("Render failed for %s (%s); trying backup candidate...", attempt_key, exc)
        if render_res is None:
            raise RuntimeError("Both primary and backup candidates failed to render.")

        # 5. Gemini Vision Visual Framing QA (inspect preview_short + 200px gridded preview_raw)
        preview_short = Path(render_res["preview_short"])
        preview_raw = Path(render_res["preview_raw"])
        cand_meta = valid_keys[active_key]
        qa_verdict: dict[str, Any] = {"approved": True, "notes": "Skipped"}
        vision_model_used = curation_model_used
        re_rendered = False

        try:
            qa_verdict, vision_model_used = gemini.generate_json(
                _build_vision_qa_prompt(
                    hook=render_res["hook_text"],
                    niche=str(cand_meta.get("niche") or "gaming"),
                    layout_hint=settings.shorts_layout,
                ),
                images=[preview_short, preview_raw],
                temperature=0.1,
            )
            logger.info(
                "Gemini Vision QA (%s): approved=%s | notes=%s",
                vision_model_used,
                qa_verdict.get("approved"),
                qa_verdict.get("notes"),
            )

            if not qa_verdict.get("approved", True):
                fix_crop_raw = qa_verdict.get("cam_crop")
                fix_layout_raw = qa_verdict.get("layout")
                fix_crop: str | None = None
                fix_layout: str | None = None

                if isinstance(fix_crop_raw, str) and fix_crop_raw.strip():
                    try:
                        parse_cam_crop_spec(fix_crop_raw)
                        fix_crop = fix_crop_raw.strip()
                    except ValueError:
                        fix_crop = None
                if isinstance(fix_layout_raw, str) and fix_layout_raw.strip().lower() in VALID_LAYOUTS:
                    fix_layout = fix_layout_raw.strip().lower()

                if fix_crop or fix_layout:
                    logger.info(
                        "Vision QA requested framing adjustment (layout=%s, cam_crop=%s); re-rendering once...",
                        fix_layout,
                        fix_crop,
                    )
                    render_res = render_candidate_clip(
                        settings,
                        active_key,
                        hook_text=render_res["hook_text"],
                        cam_crop=fix_crop,
                        layout=fix_layout,
                        meme_sfx=render_res["meme_sfx_applied"],
                    )
                    re_rendered = True
        except Exception as exc:
            logger.warning("Gemini Vision QA step failed (continuing with auto-framed render): %s", exc)
            qa_verdict = {"approved": True, "notes": f"Vision QA bypassed: {exc}"}

    # 6. Publish to YouTube Shorts, TikTok, and Instagram Reels
    publish_res: dict[str, Any] | None = None
    if not effective_dry_run:
        publish_res = publish_candidate_clip(
            settings,
            active_key,
            hook_text=render_res["hook_text"],
            privacy=privacy or settings.youtube_privacy,
            skip_youtube=skip_youtube,
            skip_tiktok=skip_tiktok,
            skip_instagram=skip_instagram,
        )

    return {
        "status": "dry_run_complete" if effective_dry_run else "published",
        "curation_model": curation_model_used,
        "vision_model": vision_model_used,
        "curation_reason": curation_reason,
        "source_key": active_key,
        "broadcaster": render_res["broadcaster"],
        "niche": cand_meta.get("niche"),
        "category_name": cand_meta.get("category_name"),
        "hook_text": render_res["hook_text"],
        "meme_sfx_applied": render_res["meme_sfx_applied"],
        "vision_qa": qa_verdict,
        "vision_rerendered": re_rendered,
        "render": render_res,
        "publish": publish_res,
    }
