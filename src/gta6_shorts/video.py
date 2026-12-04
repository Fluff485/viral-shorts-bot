from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import wave
from pathlib import Path

import cv2
import imageio_ffmpeg
import numpy as np
import yt_dlp
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from gta6_shorts.sfx import build_short_sfx_track_wav, synthesize_intro_whoosh

logger = logging.getLogger(__name__)

_CAM_CROPS = {
    "top-left": "crop=iw*0.30:ih*0.34:0:0",
    "top-right": "crop=iw*0.30:ih*0.34:iw*0.70:0",
    "bottom-left": "crop=iw*0.30:ih*0.34:0:ih*0.66",
    "bottom-right": "crop=iw*0.30:ih*0.34:iw*0.70:ih*0.66",
}

_GOLD_WORDS = frozenset(
    {
        "GTA",
        "GTA6",
        "VI",
        "IRL",
        "VIRAL",
        "LIVE",
        "TOUR",
        "AWARDS",
        "FINALE",
        "PREMIERE",
        "RACE",
        "MILLION",
        "WIN",
        "WON",
        "CLUTCH",
        "SECRET",
        "ENDING",
        "HULK",
        "KING",
        "GOD",
        "GOAT",
        "FIRST",
        "WORLD",
        "RECORD",
        "KAI",
        "KAICENAT",
        "SPEED",
        "ISHOWSPEED",
        "JYNXZI",
        "CASEOH",
        "XQC",
        "NICK",
        "SYPHERPK",
        "HASAN",
        "MAX",
    }
)

_CORAL_WORDS = frozenset(
    {
        "BREAKING",
        "KNOCKOUT",
        "EXPOSED",
        "CONFRONTED",
        "LOST",
        "CRAZY",
        "INSANE",
        "POLICE",
        "COPS",
        "CHASE",
        "WRECKED",
        "CRASH",
        "CRASHED",
        "DEAD",
        "DIED",
        "BANNED",
        "BROKEN",
        "GLITCH",
        "RAGE",
        "RAGED",
        "SCREAMED",
        "SHOCKED",
        "WTF",
        "DESTROYED",
        "COOKED",
        "ARRESTED",
        "CAUGHT",
    }
)

_NUMBER_TOKEN_RE = re.compile(r".*[\d$%#].*")


def resolve_ffmpeg_exe() -> str:
    """Return system ffmpeg if on PATH, otherwise fall back to imageio-ffmpeg's bundled binary."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _resolve_ytdlp_ffmpeg_location() -> str:
    """Return a directory containing an executable named ffmpeg(.exe) for yt-dlp."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return str(Path(system_ffmpeg).parent)

    bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    scripts_dir = Path(sys.executable).parent
    target = scripts_dir / exe_name
    if not target.exists():
        shutil.copy2(bundled, target)
    return str(scripts_dir)


def _subprocess_win_kwargs() -> dict[str, int | object]:
    """Prevent child ffmpeg/ffprobe processes from popping blank console windows under pythonw.exe."""
    if sys.platform == "win32":
        return {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            "stdin": subprocess.DEVNULL,
        }
    return {"stdin": subprocess.DEVNULL}


def has_audio_stream(video_path: Path, ffmpeg_exe: str | None = None) -> bool:
    """Inspect media container headers via ffmpeg to verify an audio stream is present."""
    if not video_path.exists():
        return True
    exe = ffmpeg_exe or resolve_ffmpeg_exe()
    proc = subprocess.run(
        [exe, "-hide_banner", "-i", str(video_path)],
        capture_output=True,
        text=True,
        **_subprocess_win_kwargs(),
    )
    return "Audio:" in proc.stderr


def download_clip(clip_url: str, output_path: Path) -> Path:
    """Download a Twitch clip via yt-dlp with automatic fallback format recovery."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_loc = _resolve_ytdlp_ffmpeg_location()

    for idx, fmt in enumerate(
        ("bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best", "best[ext=mp4]/best")
    ):
        ydl_opts = {
            "outtmpl": str(output_path),
            "format": fmt,
            "merge_output_format": "mp4",
            "ffmpeg_location": ffmpeg_loc,
            "quiet": True,
            "no_warnings": True,
            "overwrites": True,
            "retries": 3,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([clip_url])
            if output_path.exists() and output_path.stat().st_size > 0:
                return output_path
        except Exception as exc:
            # Clean up any leftover partial files before fallback retry
            for part in output_path.parent.glob(f"{output_path.name}*"):
                if part.suffix in {".part", ".ytdl"} or (part.exists() and part.stat().st_size == 0):
                    part.unlink(missing_ok=True)
            if idx == 0:
                logger.warning("Primary clip download failed (%s); retrying single-stream fallback...", exc)
                continue
            raise
    raise FileNotFoundError(f"yt-dlp did not create expected clip file at {output_path}")


def download_vod_segment(
    vod_url: str,
    start_sec: float,
    end_sec: float,
    output_path: Path,
) -> Path:
    """Download only the specified [start_sec, end_sec] slice from a Twitch VOD."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _download_ranges(_info_dict: dict, _ydl: yt_dlp.YoutubeDL) -> list[dict[str, float]]:
        return [{"start_time": max(0.0, start_sec), "end_time": max(start_sec + 5.0, end_sec)}]

    ydl_opts = {
        "outtmpl": str(output_path),
        "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "merge_output_format": "mp4",
        "download_ranges": _download_ranges,
        "force_keyframes_at_cuts": True,
        "ffmpeg_location": _resolve_ytdlp_ffmpeg_location(),
        "quiet": True,
        "no_warnings": True,
        "overwrites": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([vod_url])
    if not output_path.exists():
        raise FileNotFoundError(f"yt-dlp did not create expected VOD segment at {output_path}")
    return output_path


def _skin_mask_ycrcb(ycrcb: np.ndarray) -> np.ndarray:
    return (
        (ycrcb[:, :, 1] >= 133)
        & (ycrcb[:, :, 1] <= 178)
        & (ycrcb[:, :, 2] >= 77)
        & (ycrcb[:, :, 2] <= 127)
    )


_YUNET_MODEL_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/"
    "face_detection_yunet/face_detection_yunet_2023mar.onnx"
)


def _resolve_yunet_model() -> Path | None:
    model_path = Path(__file__).resolve().parent / "assets" / "face_detection_yunet_2023mar.onnx"
    if model_path.exists() and model_path.stat().st_size > 100_000:
        return model_path
    try:
        import urllib.request

        model_path.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(_YUNET_MODEL_URL, str(model_path))
        if model_path.exists() and model_path.stat().st_size > 100_000:
            return model_path
    except Exception as exc:
        logger.debug("Could not download YuNet face model: %s", exc)
    return None


def detect_streamer_cam_crop(
    input_path: Path,
    *,
    start_sec: float = 0.0,
    fallback_corner: str = "top-left",
) -> str:
    """Detect the streamer's webcam across frames using YuNet neural face detection + box snapping.

    Handles both bordered rectangular webcams (snapping cleanly to the overlay border) and
    borderless green-screen cutouts (framing head-and-shoulders around the streamer's face).
    """
    fallback = _CAM_CROPS.get(fallback_corner, _CAM_CROPS["top-left"])
    if not input_path.exists():
        return fallback

    cap = cv2.VideoCapture(str(input_path))
    if not cap.isOpened():
        return fallback

    yunet_path = _resolve_yunet_model()
    detector = None
    det_w, det_h = 960, 540
    if yunet_path is not None and hasattr(cv2, "FaceDetectorYN"):
        try:
            detector = cv2.FaceDetectorYN.create(
                str(yunet_path), "", (det_w, det_h), 0.62, 0.3, 50
            )
        except Exception as exc:
            logger.debug("YuNet initialization failed: %s", exc)

    face_hits: list[tuple[float, float, float, float, float]] = []  # (cx, cy, fw, fh, score)
    rect_boxes: list[tuple[int, int, int, int, float]] = []

    try:
        frame_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        frame_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if frame_w <= 0 or frame_h <= 0:
            return fallback

        sx = frame_w / float(det_w)
        sy = frame_h / float(det_h)

        for offset in (1.0, 4.0, 8.0, 12.0, 16.0):
            cap.set(cv2.CAP_PROP_POS_MSEC, (max(0.0, start_sec) + offset) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            if detector is not None:
                small = cv2.resize(frame, (det_w, det_h), interpolation=cv2.INTER_AREA)
                _, faces = detector.detect(small)
                if faces is not None:
                    for row in faces:
                        fx = float(row[0]) * sx
                        fy = float(row[1]) * sy
                        fw = float(row[2]) * sx
                        fh = float(row[3]) * sy
                        conf = float(row[-1])
                        fcx = fx + fw / 2.0
                        fcy = fy + fh / 2.0
                        # Streamer faces sit near edges/corners and span ~2.5%..24% of frame width
                        near_periphery = fcx <= 0.34 * frame_w or fcx >= 0.66 * frame_w or fcy <= 0.32 * frame_h
                        if near_periphery and (0.022 * frame_w <= fw <= 0.25 * frame_w):
                            face_hits.append((fcx, fcy, fw, fh, conf))

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            ycrcb = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb)
            skin_full = _skin_mask_ycrcb(ycrcb)
            edges = cv2.Canny(gray, 40, 120)
            contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            for cnt in contours:
                bx, by, bw, bh = cv2.boundingRect(cnt)
                aspect = bw / max(bh, 1)
                if (
                    0.15 * frame_w <= bw <= 0.42 * frame_w
                    and 0.13 * frame_h <= bh <= 0.42 * frame_h
                    and 1.2 <= aspect <= 2.2
                ):
                    roi_skin = skin_full[by : by + bh, bx : bx + bw]
                    skin_ratio = float(np.mean(roi_skin)) if roi_skin.size else 0.0
                    if skin_ratio >= 0.04:
                        rect_boxes.append((bx, by, bw, bh, skin_ratio))
    finally:
        cap.release()

    target_aspect = 1080.0 / 680.0

    # Primary path: YuNet neural face cluster (handles both bordered webcams & green-screen cams!)
    if face_hits:
        best_cluster: list[tuple[float, float, float, float, float]] = []
        best_cluster_score = -1.0
        for fcx, fcy, fw, fh, _ in face_hits:
            cluster = [
                h
                for h in face_hits
                if abs(h[0] - fcx) <= 0.08 * frame_w and abs(h[1] - fcy) <= 0.08 * frame_h
            ]
            med_fw = float(np.median([h[2] for h in cluster]))
            mean_conf = float(np.mean([h[4] for h in cluster]))
            c_score = len(cluster) * 12.0 + (med_fw / frame_w) * 80.0 + mean_conf * 5.0
            if c_score > best_cluster_score:
                best_cluster_score = c_score
                best_cluster = cluster

        if best_cluster:
            fcx = float(np.median([h[0] for h in best_cluster]))
            fcy = float(np.median([h[1] for h in best_cluster]))
            fw = float(np.median([h[2] for h in best_cluster]))
            fh = float(np.median([h[3] for h in best_cluster]))

            # Check if a static bordered webcam box encloses this face
            enclosing = [
                (bx, by, bw, bh)
                for bx, by, bw, bh, _ in rect_boxes
                if (bx <= fcx <= bx + bw) and (by <= fcy <= by + bh)
            ]
            if enclosing:
                # Pick most common enclosing box
                enclosing.sort(key=lambda b: b[2] * b[3], reverse=True)
                bx, by, bw, bh = enclosing[len(enclosing) // 2]
                inset_x = max(2, int(bw * 0.02))
                inset_y = max(2, int(bh * 0.02))
                bx += inset_x
                by += inset_y
                bw = max(120, bw - 2 * inset_x)
                bh = max(80, bh - 2 * inset_y)
                if bw / max(bh, 1) > target_aspect:
                    crop_h = bh
                    crop_w = min(frame_w, int(round(crop_h * target_aspect)))
                else:
                    crop_w = bw
                    crop_h = min(frame_h, int(round(crop_w / target_aspect)))
                x = int(max(0, min(frame_w - crop_w, fcx - crop_w / 2.0)))
                x = int(max(bx, min(bx + bw - crop_w, x))) if bw >= crop_w else x
                y = int(max(0, min(frame_h - crop_h, by + (bh - crop_h) / 2.0)))
                logger.info(
                    "Detected face+webcam box (%d,%d,%dx%d) -> cam crop %dx%d+%d+%d",
                    bx,
                    by,
                    bw,
                    bh,
                    crop_w,
                    crop_h,
                    x,
                    y,
                )
                return f"crop={crop_w}:{crop_h}:{x}:{y}"

            # Borderless / green-screen streamer cutout: frame head & shoulders around face
            crop_h = int(np.clip(fh * 2.35, 190, frame_h * 0.36))
            crop_w = min(frame_w, int(round(crop_h * target_aspect)))
            x = int(max(0, min(frame_w - crop_w, fcx - crop_w * 0.45)))
            y = int(max(0, min(frame_h - crop_h, fcy - crop_h * 0.46)))
            logger.info(
                "Detected streamer face at (%.0f,%.0f,%.0fx%.0f) -> cam crop %dx%d+%d+%d",
                fcx,
                fcy,
                fw,
                fh,
                crop_w,
                crop_h,
                x,
                y,
            )
            return f"crop={crop_w}:{crop_h}:{x}:{y}"

    # Fallback Stage 2: Static bordered webcam rectangle if face was occluded/turned away
    if rect_boxes:
        best_box: tuple[int, int, int, int] | None = None
        best_score = -1.0
        for bx, by, bw, bh, skin_ratio in rect_boxes:
            repeats = sum(
                1
                for ox, oy, ow, oh, _ in rect_boxes
                if abs(bx - ox) <= 20 and abs(by - oy) <= 20 and abs(bw - ow) <= 25 and abs(bh - oh) <= 25
            )
            near_edge = (
                bx <= 0.08 * frame_w
                or (bx + bw) >= 0.92 * frame_w
                or by <= 0.12 * frame_h
                or (by + bh) >= 0.88 * frame_h
            )
            score = (
                repeats * 10.0
                + skin_ratio * 60.0
                + (4.0 if near_edge else 0.0)
                + (bw * bh) / (frame_w * frame_h)
            )
            if score > best_score:
                best_score = score
                best_box = (bx, by, bw, bh)

        if best_box is not None and best_score >= 16.0:
            bx, by, bw, bh = best_box
            inset_x = max(2, int(bw * 0.02))
            inset_y = max(2, int(bh * 0.02))
            bx += inset_x
            by += inset_y
            bw = max(120, bw - 2 * inset_x)
            bh = max(80, bh - 2 * inset_y)

            if bw / max(bh, 1) > target_aspect:
                crop_h = bh
                crop_w = min(frame_w, int(round(crop_h * target_aspect)))
            else:
                crop_w = bw
                crop_h = min(frame_h, int(round(crop_w / target_aspect)))

            x = int(max(0, min(frame_w - crop_w, bx + (bw - crop_w) / 2.0)))
            y = int(max(0, min(frame_h - crop_h, by + (bh - crop_h) / 2.0)))
            logger.info(
                "Detected bordered webcam (%d,%d,%dx%d) -> cam crop %dx%d+%d+%d",
                bx,
                by,
                bw,
                bh,
                crop_w,
                crop_h,
                x,
                y,
            )
            return f"crop={crop_w}:{crop_h}:{x}:{y}"

    logger.info("No webcam detected in %s; using fallback %s crop.", input_path.name, fallback_corner)
    return fallback


def _load_display_font(size: int, *, italic: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    assets_fonts = Path(__file__).resolve().parent / "assets" / "fonts"
    candidates = (
        (
            assets_fonts / "Montserrat-BlackItalic.ttf",
            Path("C:/Windows/Fonts/seguibli.ttf"),
            Path("C:/Windows/Fonts/seguibl.ttf"),
            Path("C:/Windows/Fonts/impact.ttf"),
            Path("C:/Windows/Fonts/ariblk.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf"),
            Path("/usr/share/fonts/truetype/freefont/FreeSansBoldOblique.ttf"),
        )
        if italic
        else (
            assets_fonts / "Montserrat-ExtraBold.ttf",
            Path("C:/Windows/Fonts/seguibl.ttf"),
            Path("C:/Windows/Fonts/bahnschrift.ttf"),
            Path("C:/Windows/Fonts/arialbd.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        )
    )
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _load_ui_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    assets_fonts = Path(__file__).resolve().parent / "assets" / "fonts"
    for path in (
        assets_fonts / "Montserrat-ExtraBold.ttf",
        Path("C:/Windows/Fonts/bahnschrift.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    ):
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _classify_word_colors(words: list[str]) -> list[tuple[int, int, int, int]]:
    """Assign high-impact viral Shorts palette colors (White + Gold/Coral accents, max 3 accents)."""
    WHITE = (255, 255, 255, 255)
    GOLD = (255, 230, 0, 255)
    CORAL = (255, 56, 100, 255)

    colors: list[tuple[int, int, int, int]] = []
    accents_used = 0
    for idx, word in enumerate(words):
        clean = re.sub(r"[^A-Z0-9]", "", word.upper())
        chosen = WHITE
        if accents_used < 3 and clean:
            if clean in _CORAL_WORDS:
                chosen = CORAL
                accents_used += 1
            elif clean in _GOLD_WORDS or _NUMBER_TOKEN_RE.match(word):
                chosen = GOLD
                accents_used += 1
            elif idx == len(words) - 1 and (word.endswith("!") or word.endswith("?")) and accents_used == 0:
                chosen = GOLD
                accents_used += 1
        colors.append(chosen)

    # Guarantee at least one focal highlight word if there are 2+ words
    if accents_used == 0 and len(words) >= 2:
        colors[-1] = GOLD
    return colors


def _draw_horizontal_gradient_rect(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    color_left: tuple[int, int, int],
    color_right: tuple[int, int, int],
    alpha: int = 255,
) -> None:
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    t = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :, None]
    c0 = np.array(color_left, dtype=np.float32)[None, None, :]
    c1 = np.array(color_right, dtype=np.float32)[None, None, :]
    rgb = np.clip(c0 * (1.0 - t) + c1 * t, 0, 255).astype(np.uint8)
    rgb_full = np.broadcast_to(rgb, (h, w, 3)).copy()
    grad_img = Image.fromarray(rgb_full, mode="RGB").convert("RGBA")

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=alpha)
    grad_img.putalpha(mask)
    canvas.alpha_composite(grad_img, dest=(x0, y0))


def render_frame_chrome_png(
    output_path: Path,
    *,
    layout: str = "split",
    broadcaster: str | None = None,
    seam_y: int = 680,
) -> Path:
    """Render persistent 1080x1920 subtle UI chrome: neon split-seam glow + top-left creator pill."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))

    if layout == "split":
        # Feathered dark shadow across the y=seam_y cut so cam & gameplay blend seamlessly
        band_half = 44
        by0 = max(0, seam_y - band_half)
        by1 = min(1920, seam_y + band_half)
        bh = by1 - by0
        ys = np.arange(by0, by1, dtype=np.float32)
        dist = np.abs(ys - float(seam_y)) / float(band_half)
        alphas = (np.clip((1.0 - dist) ** 2.2, 0.0, 1.0) * 145.0).astype(np.uint8)
        band_rgba = np.zeros((bh, 1080, 4), dtype=np.uint8)
        band_rgba[:, :, 3] = alphas[:, None]
        canvas.alpha_composite(Image.fromarray(band_rgba, mode="RGBA"), dest=(0, by0))

        # Vice-City neon gradient seam bar (#FF2A85 -> #FFD000 -> #00F0FF) + soft bloom
        glow_layer = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        xs = np.linspace(0.0, 1.0, 1080, dtype=np.float32)
        r = np.interp(xs, [0.0, 0.5, 1.0], [255, 255, 0]).astype(np.uint8)
        g = np.interp(xs, [0.0, 0.5, 1.0], [42, 208, 240]).astype(np.uint8)
        b = np.interp(xs, [0.0, 0.5, 1.0], [133, 0, 255]).astype(np.uint8)

        line_arr = np.zeros((4, 1080, 4), dtype=np.uint8)
        line_arr[:, :, 0] = r[None, :]
        line_arr[:, :, 1] = g[None, :]
        line_arr[:, :, 2] = b[None, :]
        line_arr[:, :, 3] = 245
        line_img = Image.fromarray(line_arr, mode="RGBA")

        glow_layer.alpha_composite(line_img, dest=(0, max(0, seam_y - 2)))
        glow_blurred = glow_layer.filter(ImageFilter.GaussianBlur(radius=8))
        canvas = Image.alpha_composite(canvas, glow_blurred)
        canvas.alpha_composite(line_img, dest=(0, max(0, seam_y - 2)))

    if broadcaster:
        # Clean, minimal top-left glassmorphic creator tag (2x supersampled for crispness)
        tag = f"@{broadcaster.lstrip('@')}"
        pill_scale = 2
        ui_font = _load_ui_font(26 * pill_scale)
        tmp_draw = ImageDraw.Draw(canvas)
        tb = tmp_draw.textbbox((0, 0), tag, font=ui_font)
        tw = tb[2] - tb[0]
        th = tb[3] - tb[1]

        pw = tw + 74 * pill_scale
        ph = 44 * pill_scale
        pill_hi = Image.new("RGBA", (pw + 20, ph + 20), (0, 0, 0, 0))
        pdraw = ImageDraw.Draw(pill_hi)
        pdraw.rounded_rectangle(
            (6, 6, 6 + pw, 6 + ph),
            radius=ph // 2,
            fill=(10, 12, 20, 182),
            outline=(255, 255, 255, 68),
            width=3,
        )
        # Glowing Twitch-purple live indicator dot
        dot_r = 6 * pill_scale
        dot_cx = 6 + 24 * pill_scale
        dot_cy = 6 + ph // 2
        pdraw.ellipse(
            (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
            fill=(169, 112, 255, 255),
        )
        pdraw.text(
            (6 + 40 * pill_scale, dot_cy - 1 * pill_scale),
            tag,
            font=ui_font,
            fill=(248, 250, 252, 245),
            anchor="lm",
        )
        pill_1x = pill_hi.resize(((pw + 20) // pill_scale, (ph + 20) // pill_scale), Image.Resampling.LANCZOS)
        canvas.alpha_composite(pill_1x, dest=(32, 38))

    canvas.save(output_path, format="PNG")
    return output_path


def render_hook_overlay_png(
    output_path: Path,
    *,
    hook_text: str,
    sub_text: str | None = None,
    badge_text: str | None = None,
    y_center: int = 795,
) -> Path:
    """Render a 2x-supersampled 3D multi-color viral gaming hook overlay (1080x1920 RGBA PNG).

    Avoids heavy opaque rectangles—uses a feathered ambient glow + 3D extruded stroke typography
    with automatic electric-gold & coral keyword accents so gameplay stays unobstructed.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    S = 2  # 2x supersampling factor (2160x3840 -> 1080x1920)
    W, H = 1080 * S, 1920 * S
    cx = W // 2
    cy = y_center * S

    clean_hook = " ".join(hook_text.split()).upper() or "CHAT LOST IT!"
    wrapped_lines = textwrap.wrap(clean_hook, width=21)[:3]
    all_words = [w for line in wrapped_lines for w in line.split()]
    word_colors = _classify_word_colors(all_words)

    # Dynamic font sizing so 1-line, 2-line, and 3-line hooks always fit with breathing room
    max_chars = max(len(line) for line in wrapped_lines)
    if max_chars <= 15 and len(wrapped_lines) <= 2:
        font_px = 68 * S
    elif max_chars <= 20:
        font_px = 60 * S
    else:
        font_px = 52 * S

    title_font = _load_display_font(font_px, italic=True)
    badge_font = _load_ui_font(25 * S)
    sub_font = _load_ui_font(27 * S)

    probe = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(probe)

    space_w = int(pdraw.textlength(" ", font=title_font))
    line_layouts: list[tuple[int, int, list[tuple[str, int, tuple[int, int, int, int]]]]] = []
    word_idx = 0
    max_line_w = 0
    for line in wrapped_lines:
        tokens = line.split()
        measured: list[tuple[str, int, tuple[int, int, int, int]]] = []
        total_w = 0
        max_h = 0
        for t_i, tok in enumerate(tokens):
            w_px = int(round(pdraw.textlength(tok, font=title_font)))
            bbox = pdraw.textbbox((0, 0), tok, font=title_font)
            max_h = max(max_h, bbox[3] - bbox[1])
            color = word_colors[word_idx]
            word_idx += 1
            measured.append((tok, w_px, color))
            total_w += w_px + (space_w if t_i < len(tokens) - 1 else 0)
        max_line_w = max(max_line_w, total_w)
        line_layouts.append((total_w, max_h, measured))

    line_gap = 18 * S
    total_text_h = sum(h for _, h, _ in line_layouts) + max(0, len(line_layouts) - 1) * line_gap

    # Derive badge label (e.g. from sub_text's msgs/sec if badge_text not explicitly overridden)
    resolved_badge = badge_text
    if resolved_badge is None:
        mps_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:chat\s*)?msgs?/sec", sub_text or "", re.IGNORECASE)
        if mps_match:
            resolved_badge = f"CHAT EXPLODED  •  {mps_match.group(1)} MSGS/S"
        else:
            resolved_badge = "CHAT WENT CRAZY"

    badge_h = 44 * S
    badge_gap = 22 * S
    block_h = badge_h + badge_gap + total_text_h
    top_y = max(90 * S, cy - block_h // 2)

    # 1. Soft feathered ambient shadow behind the text block (keeps gameplay visible!)
    ambient = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(ambient)
    pad_x = 80 * S
    pad_y = 48 * S
    adraw.rounded_rectangle(
        (
            max(20 * S, cx - max_line_w // 2 - pad_x),
            max(20 * S, top_y - pad_y // 2),
            min(W - 20 * S, cx + max_line_w // 2 + pad_x),
            min(H - 20 * S, top_y + block_h + pad_y),
        ),
        radius=90 * S,
        fill=(6, 8, 16, 175),
    )
    canvas = ambient.filter(ImageFilter.GaussianBlur(radius=42 * S))

    # 2. Floating gradient hype pill badge
    bb = pdraw.textbbox((0, 0), resolved_badge, font=badge_font)
    badge_w = (bb[2] - bb[0]) + 56 * S
    bx0 = cx - badge_w // 2
    by0 = top_y
    bx1 = bx0 + badge_w
    by1 = by0 + badge_h

    badge_shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(badge_shadow).rounded_rectangle(
        (bx0, by0 + 6 * S, bx1, by1 + 6 * S),
        radius=badge_h // 2,
        fill=(0, 0, 0, 180),
    )
    canvas = Image.alpha_composite(canvas, badge_shadow.filter(ImageFilter.GaussianBlur(radius=8 * S)))

    _draw_horizontal_gradient_rect(
        canvas,
        (bx0, by0, bx1, by1),
        radius=badge_h // 2,
        color_left=(255, 38, 98),
        color_right=(255, 115, 0),
        alpha=250,
    )
    cdraw = ImageDraw.Draw(canvas)
    cdraw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=badge_h // 2,
        outline=(255, 255, 255, 220),
        width=3,
    )
    cdraw.text(
        (cx, by0 + badge_h // 2 - 1 * S),
        resolved_badge,
        font=badge_font,
        fill=(255, 255, 255, 255),
        anchor="mm",
    )

    # 3. 3D Extruded + Stroked Multi-Color Display Headline
    text_shadow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ts_draw = ImageDraw.Draw(text_shadow_layer)

    text_fg_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    tf_draw = ImageDraw.Draw(text_fg_layer)

    stroke_w = max(8, font_px // 9)
    extrude_dx = 5 * S
    extrude_dy = 7 * S

    cur_y = by1 + badge_gap
    for line_w, line_h, tokens in line_layouts:
        cur_x = cx - line_w // 2
        for tok, tok_w, tok_color in tokens:
            # Soft drop shadow pass
            ts_draw.text(
                (cur_x + extrude_dx, cur_y + extrude_dy + 4 * S),
                tok,
                font=title_font,
                fill=(0, 0, 0, 220),
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 220),
            )
            # Crisp 3D extruded black block shadow pass
            tf_draw.text(
                (cur_x + extrude_dx, cur_y + extrude_dy),
                tok,
                font=title_font,
                fill=(8, 8, 12, 255),
                stroke_width=stroke_w,
                stroke_fill=(8, 8, 12, 255),
            )
            # Main stroked & colored face pass
            tf_draw.text(
                (cur_x, cur_y),
                tok,
                font=title_font,
                fill=tok_color,
                stroke_width=stroke_w,
                stroke_fill=(10, 10, 14, 255),
            )
            cur_x += tok_w + space_w
        cur_y += line_h + line_gap

    # Optional custom sub_text pill if caller explicitly passed a non-default sub_text without '@'
    if sub_text and not sub_text.strip().startswith("@"):
        clean_sub = " ".join(sub_text.split())[:52]
        tf_draw.text(
            (cx, cur_y + 10 * S),
            clean_sub,
            font=sub_font,
            fill=(240, 244, 255, 245),
            anchor="ma",
            stroke_width=4 * S,
            stroke_fill=(8, 8, 12, 255),
        )

    canvas = Image.alpha_composite(canvas, text_shadow_layer.filter(ImageFilter.GaussianBlur(radius=10 * S)))
    canvas = Image.alpha_composite(canvas, text_fg_layer)

    final_1x = canvas.resize((1080, 1920), Image.Resampling.LANCZOS)
    final_1x.save(output_path, format="PNG")
    return output_path


def _draw_heart_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, color: tuple[int, int, int, int]) -> None:
    """Draw a crisp geometric vector heart centered at (cx, cy)."""
    r = size // 2
    lobe_r = int(r * 0.56)
    offset_x = int(r * 0.46)
    lobe_y = cy - int(r * 0.22)
    draw.ellipse((cx - offset_x - lobe_r, lobe_y - lobe_r, cx - offset_x + lobe_r, lobe_y + lobe_r), fill=color)
    draw.ellipse((cx + offset_x - lobe_r, lobe_y - lobe_r, cx + offset_x + lobe_r, lobe_y + lobe_r), fill=color)
    draw.polygon(
        [
            (cx - int(r * 0.98), lobe_y + int(lobe_r * 0.25)),
            (cx + int(r * 0.98), lobe_y + int(lobe_r * 0.25)),
            (cx, cy + int(r * 0.95)),
        ],
        fill=color,
    )


def _draw_thumbs_up_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, color: tuple[int, int, int, int]) -> None:
    """Draw a crisp geometric thumbs-up vector icon centered at (cx, cy)."""
    s = size / 40.0
    # Cuff on left
    draw.rounded_rectangle(
        (int(cx - 18 * s), int(cy - 4 * s), int(cx - 10 * s), int(cy + 16 * s)),
        radius=max(2, int(3 * s)),
        fill=color,
    )
    # Fist + raised thumb polygon
    pts = [
        (int(cx - 7 * s), int(cy - 3 * s)),
        (int(cx - 1 * s), int(cy - 17 * s)),
        (int(cx + 5 * s), int(cy - 17 * s)),
        (int(cx + 4 * s), int(cy - 5 * s)),
        (int(cx + 17 * s), int(cy - 5 * s)),
        (int(cx + 15 * s), int(cy + 15 * s)),
        (int(cx - 7 * s), int(cy + 15 * s)),
    ]
    draw.polygon(pts, fill=color)


def _draw_pointer_cursor(draw: ImageDraw.ImageDraw, tip_x: int, tip_y: int, scale: int = 2) -> None:
    """Draw a sharp, high-contrast pointer arrow + click ripple halo at (tip_x, tip_y)."""
    # Concentric click-ripple rings around cursor tip
    for rad, alpha, width in ((22 * scale, 215, 4 * scale), (38 * scale, 120, 3 * scale)):
        draw.ellipse(
            (tip_x - rad, tip_y - rad, tip_x + rad, tip_y + rad),
            outline=(255, 230, 0, alpha),
            width=width,
        )

    pts = [
        (tip_x, tip_y),
        (tip_x + 4 * scale, tip_y + 44 * scale),
        (tip_x + 15 * scale, tip_y + 33 * scale),
        (tip_x + 25 * scale, tip_y + 52 * scale),
        (tip_x + 33 * scale, tip_y + 48 * scale),
        (tip_x + 23 * scale, tip_y + 29 * scale),
        (tip_x + 38 * scale, tip_y + 27 * scale),
    ]
    # Drop shadow
    shadow_pts = [(px + 3 * scale, py + 4 * scale) for px, py in pts]
    draw.polygon(shadow_pts, fill=(0, 0, 0, 175))
    # Crisp white pointer with dark outline
    draw.polygon(pts, fill=(255, 255, 255, 255), outline=(12, 12, 18, 255), width=3 * scale)


def render_cta_overlay_png(
    output_path: Path,
    *,
    platform: str = "youtube",
    y_center: int = 1485,
) -> Path:
    """Render a 2x-supersampled platform-native CTA pop-up ('LIKE + SUBSCRIBE' or 'LIKE + FOLLOW')."""
    if platform not in {"youtube", "tiktok"}:
        raise ValueError(f"Unsupported CTA platform: {platform!r}. Expected 'youtube' or 'tiktok'.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    S = 2
    W, H = 1080 * S, 1920 * S
    cx = W // 2
    cy = y_center * S

    label_font = _load_display_font(34 * S, italic=False)
    btn_font = _load_display_font(34 * S, italic=False)

    card_w = 650 * S
    card_h = 104 * S
    x0 = cx - card_w // 2
    y0 = cy - card_h // 2
    x1 = x0 + card_w
    y1 = y0 + card_h

    # Soft drop shadow layer
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (x0, y0 + 10 * S, x1, y1 + 10 * S),
        radius=card_h // 2,
        fill=(0, 0, 0, 195),
    )
    canvas = shadow.filter(ImageFilter.GaussianBlur(radius=14 * S))
    draw = ImageDraw.Draw(canvas)

    # Outer frosted dark capsule
    rim_color = (255, 255, 255, 95) if platform == "youtube" else (0, 242, 234, 175)
    draw.rounded_rectangle(
        (x0, y0, x1, y1),
        radius=card_h // 2,
        fill=(14, 16, 24, 238),
        outline=rim_color,
        width=3 * S,
    )

    # Left section: icon + LIKE
    left_icon_cx = x0 + 68 * S
    if platform == "youtube":
        _draw_thumbs_up_icon(draw, left_icon_cx, cy - 2 * S, 38 * S, (56, 189, 248, 255))
    else:
        _draw_heart_icon(draw, left_icon_cx, cy, 40 * S, (254, 44, 85, 255))

    draw.text(
        (x0 + 104 * S, cy - 1 * S),
        "LIKE",
        font=label_font,
        fill=(255, 255, 255, 255),
        anchor="lm",
    )

    # Right action button: SUBSCRIBE (YouTube Red) or + FOLLOW (TikTok Pink)
    btn_pad = 14 * S
    bx0 = x0 + 250 * S
    by0 = y0 + btn_pad
    bx1 = x1 - btn_pad
    by1 = y1 - btn_pad
    btn_r = (by1 - by0) // 2

    if platform == "youtube":
        _draw_horizontal_gradient_rect(
            canvas,
            (bx0, by0, bx1, by1),
            radius=btn_r,
            color_left=(255, 0, 51),
            color_right=(215, 0, 38),
            alpha=255,
        )
        btn_label = "SUBSCRIBE"
    else:
        _draw_horizontal_gradient_rect(
            canvas,
            (bx0, by0, bx1, by1),
            radius=btn_r,
            color_left=(254, 44, 85),
            color_right=(255, 0, 102),
            alpha=255,
        )
        btn_label = "+ FOLLOW"

    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=btn_r,
        outline=(255, 255, 255, 190),
        width=2 * S,
    )
    draw.text(
        ((bx0 + bx1) // 2, (by0 + by1) // 2 - 1 * S),
        btn_label,
        font=btn_font,
        fill=(255, 255, 255, 255),
        anchor="mm",
    )

    # Pointer cursor clicking the action button
    _draw_pointer_cursor(draw, tip_x=bx1 - 68 * S, tip_y=by1 - 14 * S, scale=S)

    final_1x = canvas.resize((1080, 1920), Image.Resampling.LANCZOS)
    final_1x.save(output_path, format="PNG")
    return output_path


def compute_cta_window(max_duration_sec: int, cta_duration_sec: float = 2.8) -> tuple[float, float]:
    """Place the CTA pop-up near 3/4 (~72%-75%) through the Short, clamped inside the clip."""
    dur = float(max(6, max_duration_sec))
    start = round(min(dur - cta_duration_sec - 0.3, max(2.5, dur * 0.72)), 2)
    end = round(min(dur - 0.1, start + cta_duration_sec), 2)
    return start, end


def _mp4_output_flags(video_map: str, audio_map: str, duration_sec: int, dest: Path) -> list[str]:
    return [
        "-t",
        str(duration_sec),
        "-map",
        video_map,
        "-map",
        audio_map,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "19",
        "-flags",
        "+cgop",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(dest),
    ]


def build_shorts_ffmpeg_cmd(
    input_path: Path,
    output_path: Path,
    *,
    social_output_path: Path | None = None,
    ffmpeg_exe: str | None = None,
    layout: str = "split",
    cam_crop: str | None = None,
    cam_corner: str = "top-left",
    start_sec: float | None = None,
    max_duration_sec: int = 20,
    chrome_png: Path | None = None,
    overlay_png: Path | None = None,
    overlay_duration_sec: float = 6.5,
    cta_youtube_png: Path | None = None,
    cta_social_png: Path | None = None,
    cta_start_sec: float | None = None,
    cta_duration_sec: float = 2.8,
    sfx_wav: Path | None = None,
    input_has_audio: bool = True,
) -> list[str]:
    """Build a single-pass ffmpeg command producing YouTube (& optional TikTok/IG) 1080x1920 Shorts."""
    exe = ffmpeg_exe or resolve_ffmpeg_exe()

    grade = "unsharp=3:3:0.30:3:3:0.0,eq=contrast=1.03:saturation=1.07"
    if layout == "split":
        chosen_cam = cam_crop or _CAM_CROPS.get(cam_corner, _CAM_CROPS["top-left"])
        base_filter = (
            "[0:v]split=2[cam_src][game_src];"
            f"[cam_src]{chosen_cam},scale=1080:680:force_original_aspect_ratio=increase:flags=lanczos,"
            "crop=1080:680[cam];"
            "[game_src]scale=1080:1240:force_original_aspect_ratio=increase:flags=lanczos,"
            "crop=1080:1240[game];"
            f"[cam][game]vstack=inputs=2,{grade},setsar=1[v_base]"
        )
    elif layout == "crop":
        base_filter = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop=1080:1920,{grade},setsar=1[v_base]"
        )
    elif layout == "blur":
        base_filter = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
            "crop=1080:1920,boxblur=24:6,eq=brightness=-0.08[bg_blur];"
            "[fg]scale=1080:-2:force_original_aspect_ratio=decrease:flags=lanczos[fg_scaled];"
            f"[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2,{grade},setsar=1[v_base]"
        )
    else:
        raise ValueError(f"Unsupported layout: {layout!r}. Expected 'split', 'crop', or 'blur'.")

    cmd = [exe, "-y"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.2f}"])
    cmd.extend(["-i", str(input_path)])

    next_idx = 1
    chrome_idx: int | None = None
    overlay_idx: int | None = None
    cta_yt_idx: int | None = None
    cta_soc_idx: int | None = None
    sfx_idx: int | None = None

    if chrome_png is not None:
        cmd.extend(["-loop", "1", "-t", str(max_duration_sec), "-i", str(chrome_png)])
        chrome_idx = next_idx
        next_idx += 1

    if overlay_png is not None:
        cmd.extend(["-loop", "1", "-t", str(max_duration_sec), "-i", str(overlay_png)])
        overlay_idx = next_idx
        next_idx += 1

    if cta_youtube_png is not None:
        cmd.extend(["-loop", "1", "-t", str(max_duration_sec), "-i", str(cta_youtube_png)])
        cta_yt_idx = next_idx
        next_idx += 1

    dual_social = social_output_path is not None and cta_social_png is not None
    if dual_social:
        cmd.extend(["-loop", "1", "-t", str(max_duration_sec), "-i", str(cta_social_png)])
        cta_soc_idx = next_idx
        next_idx += 1

    if sfx_wav is not None and input_has_audio:
        cmd.extend(["-i", str(sfx_wav)])
        sfx_idx = next_idx
        next_idx += 1

    filter_parts = [base_filter]
    video_label = "[v_base]"

    if chrome_idx is not None:
        filter_parts.append(f"{video_label}[{chrome_idx}:v]overlay=0:0[v_chrome]")
        video_label = "[v_chrome]"

    if overlay_idx is not None:
        fade_out_start = max(0.3, overlay_duration_sec - 0.50)
        filter_parts.append(
            f"[{overlay_idx}:v]format=rgba,"
            "fade=t=in:st=0:d=0.18:alpha=1,"
            f"fade=t=out:st={fade_out_start:.2f}:d=0.50:alpha=1[hook_anim];"
            f"{video_label}[hook_anim]overlay=0:0:enable='between(t\\,0\\,{overlay_duration_sec:.2f})'[v_hooked]"
        )
        video_label = "[v_hooked]"

    c_start, c_end = compute_cta_window(max_duration_sec, cta_duration_sec)
    if cta_start_sec is not None:
        c_start = round(cta_start_sec, 2)
        c_end = round(min(float(max_duration_sec) - 0.1, c_start + cta_duration_sec), 2)
    c_fade_out = max(c_start + 0.2, c_end - 0.28)

    yt_video_label = video_label
    soc_video_label: str | None = None

    if dual_social and cta_yt_idx is not None and cta_soc_idx is not None:
        filter_parts.append(f"{video_label}split=2[v_pre_yt][v_pre_soc]")
        filter_parts.append(
            f"[{cta_yt_idx}:v]format=rgba,"
            f"fade=t=in:st={c_start:.2f}:d=0.16:alpha=1,"
            f"fade=t=out:st={c_fade_out:.2f}:d=0.28:alpha=1[cta_yt_anim];"
            f"[v_pre_yt][cta_yt_anim]overlay=0:0:enable='between(t\\,{c_start:.2f}\\,{c_end:.2f})'[v_yt_out]"
        )
        filter_parts.append(
            f"[{cta_soc_idx}:v]format=rgba,"
            f"fade=t=in:st={c_start:.2f}:d=0.16:alpha=1,"
            f"fade=t=out:st={c_fade_out:.2f}:d=0.28:alpha=1[cta_soc_anim];"
            f"[v_pre_soc][cta_soc_anim]overlay=0:0:enable='between(t\\,{c_start:.2f}\\,{c_end:.2f})'[v_soc_out]"
        )
        yt_video_label = "[v_yt_out]"
        soc_video_label = "[v_soc_out]"
    elif cta_yt_idx is not None:
        filter_parts.append(
            f"[{cta_yt_idx}:v]format=rgba,"
            f"fade=t=in:st={c_start:.2f}:d=0.16:alpha=1,"
            f"fade=t=out:st={c_fade_out:.2f}:d=0.28:alpha=1[cta_yt_anim];"
            f"{video_label}[cta_yt_anim]overlay=0:0:enable='between(t\\,{c_start:.2f}\\,{c_end:.2f})'[v_yt_out]"
        )
        yt_video_label = "[v_yt_out]"

    yt_audio_map = "0:a?"
    soc_audio_map = "0:a?"
    if input_has_audio:
        filter_parts.append("[0:a]loudnorm=I=-14:TP=-1.5:LRA=11[a_norm]")
        if sfx_idx is not None:
            filter_parts.append(
                f"[{sfx_idx}:a]volume=1.0[a_sfx];"
                "[a_norm][a_sfx]amix=inputs=2:duration=first:dropout_transition=1:normalize=0[a_mixed]"
            )
            shared_audio = "[a_mixed]"
        else:
            shared_audio = "[a_norm]"

        if dual_social:
            filter_parts.append(f"{shared_audio}asplit=2[a_yt][a_soc]")
            yt_audio_map = "[a_yt]"
            soc_audio_map = "[a_soc]"
        else:
            yt_audio_map = shared_audio

    cmd.extend(["-filter_complex", ";".join(filter_parts)])
    cmd.extend(_mp4_output_flags(yt_video_label, yt_audio_map, max_duration_sec, output_path))
    if dual_social and social_output_path is not None and soc_video_label is not None:
        cmd.extend(_mp4_output_flags(soc_video_label, soc_audio_map, max_duration_sec, social_output_path))
    return cmd


def _extract_broadcaster_from_sub(sub_text: str | None) -> str | None:
    if not sub_text:
        return None
    m = re.match(r"\s*@([A-Za-z0-9_]+)", sub_text)
    return m.group(1) if m else None


def choose_optimal_layout(
    input_path: Path,
    requested_layout: str = "split",
    *,
    niche: str = "gaming",
    start_sec: float = 0.0,
) -> str:
    """Auto-adapt layout for vertical sources and full-frame IRL/Event/Sports cameras without corner cams."""
    if not input_path.exists():
        return requested_layout

    cap = cv2.VideoCapture(str(input_path))
    if not cap.isOpened():
        return requested_layout

    try:
        frame_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        frame_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if frame_w <= 0 or frame_h <= 0:
            return requested_layout

        # Already vertical/square (e.g. mobile IRL stream or YouTube Short) -> full 9:16 crop
        if frame_h >= frame_w * 0.95:
            return "crop"

        # For non-gaming real-life/event/sports clips, check whether a corner webcam actually exists.
        # Reaction streams in Just Chatting have a small periphery facecam -> keep 'split'.
        # Outdoor IRL / Special Events / Sports cameras have central/large subjects -> use 'blur' cinema!
        if requested_layout == "split" and niche in {"irl", "event", "sports", "music"}:
            yunet_path = _resolve_yunet_model()
            if yunet_path is not None and hasattr(cv2, "FaceDetectorYN"):
                det_w, det_h = 960, 540
                detector = cv2.FaceDetectorYN.create(
                    str(yunet_path), "", (det_w, det_h), 0.62, 0.3, 50
                )
                sx, sy = frame_w / float(det_w), frame_h / float(det_h)
                periphery_small = 0
                for offset in (1.5, 5.0, 9.0):
                    cap.set(cv2.CAP_PROP_POS_MSEC, (max(0.0, start_sec) + offset) * 1000.0)
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        continue
                    small = cv2.resize(frame, (det_w, det_h), interpolation=cv2.INTER_AREA)
                    _, faces = detector.detect(small)
                    if faces is not None:
                        for row in faces:
                            fw = float(row[2]) * sx
                            fcx = float(row[0]) * sx + fw / 2.0
                            fcy = float(row[1]) * sy + (float(row[3]) * sy) / 2.0
                            near_edge = (
                                fcx <= 0.34 * frame_w
                                or fcx >= 0.66 * frame_w
                                or fcy <= 0.32 * frame_h
                            )
                            if near_edge and (0.022 * frame_w <= fw <= 0.23 * frame_w):
                                periphery_small += 1
                if periphery_small == 0:
                    logger.info(
                        "Full-frame %s video detected (no corner webcam); switching layout split -> blur",
                        niche,
                    )
                    return "blur"
    except Exception as exc:
        logger.debug("choose_optimal_layout probe skipped: %s", exc)
    finally:
        cap.release()

    return requested_layout


def format_as_short(
    input_path: Path,
    output_path: Path,
    *,
    social_output_path: Path | None = None,
    layout: str = "split",
    cam_crop: str | None = None,
    cam_corner: str = "top-left",
    start_sec: float | None = None,
    max_duration_sec: int = 20,
    hook_text: str | None = None,
    sub_text: str | None = None,
    broadcaster: str | None = None,
    overlay_duration_sec: float = 6.5,
    add_sfx: bool = True,
    add_cta: bool = True,
    meme_sfx: str = "none",
    meme_sfx_time_sec: float = 3.8,
    niche: str = "gaming",
) -> Path:
    """Render 1080x1920 YouTube Short (& optional TikTok/IG variant) with 3D text, CTA, & mood SFX."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if social_output_path is not None:
        social_output_path.parent.mkdir(parents=True, exist_ok=True)

    resolved_cam_crop = cam_crop
    if not resolved_cam_crop:
        layout = choose_optimal_layout(
            input_path, layout, niche=niche, start_sec=start_sec or 0.0
        )
    if layout == "split" and not resolved_cam_crop:
        resolved_cam_crop = detect_streamer_cam_crop(
            input_path,
            start_sec=start_sec or 0.0,
            fallback_corner=cam_corner,
        )

    creator_label = broadcaster or _extract_broadcaster_from_sub(sub_text)
    audio_present = has_audio_stream(input_path)
    cta_start, _ = compute_cta_window(max_duration_sec)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        chrome_png: Path | None = None
        if layout == "split" or creator_label:
            chrome_png = render_frame_chrome_png(
                tmp / "frame_chrome.png",
                layout=layout,
                broadcaster=creator_label,
            )

        overlay_png: Path | None = None
        if hook_text:
            y_center = 795 if layout == "split" else 310
            overlay_png = render_hook_overlay_png(
                tmp / "hook_overlay.png",
                hook_text=hook_text,
                sub_text=sub_text,
                y_center=y_center,
            )

        cta_yt_png: Path | None = None
        cta_soc_png: Path | None = None
        if add_cta:
            cta_yt_png = render_cta_overlay_png(tmp / "cta_youtube.png", platform="youtube")
            if social_output_path is not None:
                cta_soc_png = render_cta_overlay_png(tmp / "cta_tiktok.png", platform="tiktok")

        sfx_wav: Path | None = None
        want_any_audio_fx = (add_sfx or add_cta or (meme_sfx and meme_sfx != "none")) and audio_present
        if want_any_audio_fx:
            sfx_wav = build_short_sfx_track_wav(
                tmp / "sfx_track.wav",
                duration_sec=max_duration_sec,
                include_intro=add_sfx,
                include_cta_click=add_cta,
                cta_time_sec=cta_start,
                meme_sfx=meme_sfx if add_sfx else "none",
                meme_time_sec=meme_sfx_time_sec,
            )

        cmd = build_shorts_ffmpeg_cmd(
            input_path,
            output_path,
            social_output_path=social_output_path,
            layout=layout,
            cam_crop=resolved_cam_crop,
            cam_corner=cam_corner,
            start_sec=start_sec,
            max_duration_sec=max_duration_sec,
            chrome_png=chrome_png,
            overlay_png=overlay_png,
            overlay_duration_sec=overlay_duration_sec,
            cta_youtube_png=cta_yt_png,
            cta_social_png=cta_soc_png,
            cta_start_sec=cta_start,
            sfx_wav=sfx_wav,
            input_has_audio=audio_present,
        )
        logger.info(
            "Rendering Short (%s layout, %ds, cta=%s, meme_sfx=%s, dual=%s): %s",
            layout,
            max_duration_sec,
            add_cta,
            meme_sfx,
            social_output_path is not None,
            output_path.name,
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_win_kwargs())
        if proc.returncode != 0 and layout == "split":
            logger.warning(
                "Split layout ffmpeg failed (%d); self-healing with full 9:16 crop fallback...",
                proc.returncode,
            )
            fallback_cmd = build_shorts_ffmpeg_cmd(
                input_path,
                output_path,
                social_output_path=social_output_path,
                layout="crop",
                start_sec=start_sec,
                max_duration_sec=max_duration_sec,
                chrome_png=None,
                overlay_png=overlay_png,
                overlay_duration_sec=overlay_duration_sec,
                cta_youtube_png=cta_yt_png,
                cta_social_png=cta_soc_png,
                cta_start_sec=cta_start,
                sfx_wav=sfx_wav,
                input_has_audio=audio_present,
            )
            proc = subprocess.run(fallback_cmd, capture_output=True, text=True, **_subprocess_win_kwargs())
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed ({proc.returncode}):\n{proc.stderr[-1500:]}")
    return output_path


def extract_preview_frames(
    raw_path: Path,
    short_path: Path,
    *,
    start_sec: float = 0.0,
) -> tuple[Path, Path]:
    """Extract a rendered Short frame (at t=1.5s) and a gridded raw frame for visual verification."""
    ff = resolve_ffmpeg_exe()
    preview_short = short_path.with_name(f"{short_path.stem}_preview.jpg")
    preview_raw = short_path.with_name(f"{short_path.stem}_raw_grid.jpg")

    subprocess.run(
        [ff, "-y", "-ss", "1.5", "-i", str(short_path), "-vframes", "1", "-q:v", "2", str(preview_short)],
        check=True,
        capture_output=True,
        **_subprocess_win_kwargs(),
    )
    subprocess.run(
        [
            ff,
            "-y",
            "-ss",
            f"{max(0.0, start_sec) + 2.0:.2f}",
            "-i",
            str(raw_path),
            "-vframes",
            "1",
            "-q:v",
            "2",
            str(preview_raw),
        ],
        check=True,
        capture_output=True,
        **_subprocess_win_kwargs(),
    )

    if preview_raw.exists():
        img = Image.open(preview_raw).convert("RGB")
        draw = ImageDraw.Draw(img)
        w, h = img.size
        font = _load_ui_font(22)
        for gx in range(200, w, 200):
            draw.line([(gx, 0), (gx, h)], fill=(255, 214, 0), width=1)
            draw.text((gx + 4, 8), str(gx), fill=(255, 214, 0), font=font)
        for gy in range(200, h, 200):
            draw.line([(0, gy), (w, gy)], fill=(255, 214, 0), width=1)
            draw.text((8, gy + 4), str(gy), fill=(255, 214, 0), font=font)
        img.save(preview_raw, quality=90)

    return preview_short, preview_raw
