from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 44100


def _mix_into(timeline: np.ndarray, clip: np.ndarray, start_sec: float, gain: float = 1.0) -> None:
    if clip.size == 0 or gain <= 0.0:
        return
    idx0 = max(0, int(round(start_sec * SAMPLE_RATE)))
    if idx0 >= timeline.size:
        return
    avail = min(clip.size, timeline.size - idx0)
    timeline[idx0 : idx0 + avail] += clip[:avail] * gain


def synthesize_intro_whoosh(sr: int = SAMPLE_RATE) -> np.ndarray:
    """Clean, subtle studio pop-in accent (silky air whoosh + warm sub thump + glass pop)."""
    duration = 1.0
    t = np.linspace(0.0, duration, int(sr * duration), endpoint=False)
    rng = np.random.default_rng(7)

    whoosh_env = np.exp(-((t - 0.14) ** 2) / (2 * 0.055**2)) * (t < 0.28)
    noise = rng.normal(0.0, 1.0, size=t.shape)
    whoosh = np.convolve(noise, np.ones(18) / 18.0, mode="same") * whoosh_env * 0.30

    boom_t = np.maximum(0.0, t - 0.16)
    boom_active = (t >= 0.16) & (t <= 0.80)
    freq = 34.0 + 26.0 * np.exp(-boom_t * 11.0)
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    boom_env = np.exp(-boom_t * 5.8) * np.minimum(1.0, boom_t / 0.010) * boom_active
    boom = np.tanh(np.sin(phase) * 1.35) * boom_env * 0.50

    pop_t = np.maximum(0.0, t - 0.16)
    pop_active = (t >= 0.16) & (t <= 0.30)
    pop_freq = 780.0 + 340.0 * np.exp(-pop_t * 42.0)
    pop_phase = 2.0 * np.pi * np.cumsum(pop_freq) / sr
    pop_env = np.exp(-pop_t * 34.0) * pop_active
    pop = np.sin(pop_phase) * pop_env * 0.22

    return np.clip(whoosh + boom + pop, -0.95, 0.95)


def synthesize_cta_click_chime(sr: int = SAMPLE_RATE) -> np.ndarray:
    """Crisp two-stage mouse microswitch click + bright notification bell chime."""
    duration = 0.65
    t = np.linspace(0.0, duration, int(sr * duration), endpoint=False)
    rng = np.random.default_rng(19)

    # 1. Mechanical mouse press click at t=0.00s + release click at t=0.055s
    click1_env = np.exp(-t * 340.0) * (t < 0.025)
    t_rel = np.maximum(0.0, t - 0.055)
    click2_env = np.exp(-t_rel * 420.0) * ((t >= 0.055) & (t < 0.080))

    burst_noise = rng.normal(0.0, 1.0, size=t.shape)
    click_body = (
        np.sin(2.0 * np.pi * 2900.0 * t) * 0.55
        + np.sin(2.0 * np.pi * 4800.0 * t) * 0.35
        + burst_noise * 0.35
    )
    clicks = click_body * (click1_env * 0.95 + click2_env * 0.50)

    # 2. Pleasant subtle UI subscribe/follow chime starting at t=0.07s (C6 -> G6 sparkle)
    ch1_t = np.maximum(0.0, t - 0.07)
    ch1_act = t >= 0.07
    ch1 = (
        np.sin(2.0 * np.pi * 1046.5 * ch1_t) * 0.65
        + np.sin(2.0 * np.pi * 2093.0 * ch1_t) * 0.25
    ) * np.exp(-ch1_t * 14.0) * ch1_act

    ch2_t = np.maximum(0.0, t - 0.14)
    ch2_act = t >= 0.14
    ch2 = (
        np.sin(2.0 * np.pi * 1568.0 * ch2_t) * 0.70
        + np.sin(2.0 * np.pi * 3136.0 * ch2_t) * 0.25
    ) * np.exp(-ch2_t * 9.5) * ch2_act

    return np.clip(clicks + (ch1 + ch2) * 0.34, -0.95, 0.95)


def synthesize_meme_sfx(kind: str, sr: int = SAMPLE_RATE) -> np.ndarray:
    """Synthesize funny cartoon or viral meme sound effects acoustically."""
    if kind == "none" or not kind:
        return np.zeros(0, dtype=np.float64)

    rng = np.random.default_rng(42)

    if kind == "fart_reverb":
        # Viral abrupt brassy flutter (0.34s) + dramatic lush canyon reverb tail (1.45s)
        dur = 1.8
        n = int(sr * dur)
        t = np.linspace(0.0, dur, n, endpoint=False)
        dry_mask = t < 0.36

        # Chaotic lip-reed fundamental (74Hz -> 44Hz with 26Hz sputter flutter)
        flutter = 1.0 + 0.28 * np.sin(2.0 * np.pi * 27.0 * t) + 0.15 * np.sin(2.0 * np.pi * 63.0 * t)
        f0 = (72.0 - 28.0 * np.minimum(1.0, t / 0.36)) * flutter
        phase = 2.0 * np.pi * np.cumsum(f0) / sr

        # Rich brassy pulse/saw harmonics + turbulent air rasps
        raw_reed = (
            np.sin(phase) * 0.50
            + np.sin(2.0 * phase + 0.3) * 0.38
            + np.sin(3.0 * phase + 0.7) * 0.28
            + np.sin(4.0 * phase) * 0.20
            + np.sin(5.0 * phase) * 0.14
        )
        rasp = np.convolve(rng.normal(0.0, 1.0, size=n), np.ones(9) / 9.0, mode="same")
        sputter_gate = 0.68 + 0.32 * np.sign(np.sin(2.0 * np.pi * 31.0 * t + 0.4))
        env = np.minimum(1.0, t / 0.012) * np.exp(-np.maximum(0.0, t - 0.22) * 18.0) * dry_mask
        dry = np.tanh((raw_reed + rasp * 0.28) * 1.9) * sputter_gate * env

        # Velvet-noise / multi-tap canyon reverb impulse response
        ir_len = int(sr * 1.35)
        ir_t = np.linspace(0.0, 1.35, ir_len, endpoint=False)
        ir = rng.normal(0.0, 1.0, size=ir_len) * np.exp(-ir_t * 3.4)
        ir = np.convolve(ir, np.ones(12) / 12.0, mode="same")
        ir[0] = 0.0
        wet = np.convolve(dry, ir, mode="full")[:n]
        wet /= max(1e-6, float(np.max(np.abs(wet))))
        return np.clip(dry * 0.85 + wet * 0.48, -0.95, 0.95)

    if kind == "cartoon_boing":
        # Classic rubbery cartoon spring jump (upward bend + 18Hz spring wobble)
        dur = 0.85
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False)
        bend = 155.0 + 340.0 * (1.0 - np.exp(-t * 14.0))
        wobble = 1.0 + 0.18 * np.sin(2.0 * np.pi * 19.0 * t) * np.exp(-t * 2.5)
        freq = bend * wobble
        phase = 2.0 * np.pi * np.cumsum(freq) / sr
        sig = (
            np.sin(phase) * 0.70
            + np.sin(2.0 * phase) * 0.24
            + np.sin(3.0 * phase) * 0.12
        )
        env = np.minimum(1.0, t / 0.006) * np.exp(-t * 3.8)
        return np.clip(sig * env * 0.88, -0.95, 0.95)

    if kind == "cartoon_bonk":
        # Classic hollow coconut / wooden head bonk
        dur = 0.35
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False)
        f1 = 445.0 + 180.0 * np.exp(-t * 90.0)
        f2 = 715.0 + 220.0 * np.exp(-t * 110.0)
        p1 = 2.0 * np.pi * np.cumsum(f1) / sr
        p2 = 2.0 * np.pi * np.cumsum(f2) / sr
        knock = rng.normal(0.0, 1.0, size=t.shape) * np.exp(-t * 260.0) * 0.45
        wood = (
            np.sin(p1) * np.exp(-t * 26.0) * 0.75
            + np.sin(p2) * np.exp(-t * 38.0) * 0.42
        )
        return np.clip(np.tanh((wood + knock) * 1.5) * 0.92, -0.95, 0.95)

    if kind == "slide_whistle":
        # Classic cartoon slip-and-fall downward slide whistle + comic thud
        dur = 0.72
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False)
        whistle_act = t < 0.46
        freq = 1520.0 * ((310.0 / 1520.0) ** np.minimum(1.0, t / 0.46))
        phase = 2.0 * np.pi * np.cumsum(freq) / sr
        breath = np.convolve(rng.normal(0.0, 1.0, size=t.shape), np.ones(8) / 8.0, mode="same") * 0.06
        w_env = np.minimum(1.0, t / 0.015) * np.minimum(1.0, np.maximum(0.0, 0.46 - t) / 0.03) * whistle_act
        whistle = (np.sin(phase) * 0.78 + np.sin(2.0 * phase) * 0.12 + breath) * w_env

        # Comic bass thud at t=0.47s
        th_t = np.maximum(0.0, t - 0.47)
        th_act = t >= 0.47
        th_f = 48.0 + 95.0 * np.exp(-th_t * 32.0)
        th_p = 2.0 * np.pi * np.cumsum(th_f) / sr
        thud = np.tanh(np.sin(th_p) * 1.8) * np.exp(-th_t * 14.0) * th_act * 0.80
        return np.clip(whistle + thud, -0.95, 0.95)

    if kind == "sad_wah":
        # Comedic two-note descending fail 'wah-wah' brass
        dur = 1.15
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False)
        out = np.zeros_like(t)
        for note_start, note_dur, f_start, f_end in (
            (0.00, 0.44, 246.9, 238.0),
            (0.46, 0.66, 233.1, 196.0),
        ):
            nt = np.maximum(0.0, t - note_start)
            mask = (t >= note_start) & (t < note_start + note_dur)
            vib = 1.0 + 0.015 * np.sin(2.0 * np.pi * 6.0 * nt)
            f = (f_start + (f_end - f_start) * np.minimum(1.0, nt / note_dur)) * vib
            ph = 2.0 * np.pi * np.cumsum(f) / sr
            # Muted brass wah envelope (swell open harmonics then close)
            wah_swell = np.sin(np.pi * np.minimum(1.0, nt / note_dur)) ** 0.8
            brass = (
                np.sin(ph) * 0.50
                + np.sin(2.0 * ph) * (0.35 * wah_swell)
                + np.sin(3.0 * ph) * (0.28 * wah_swell)
                + np.sin(4.0 * ph) * (0.18 * wah_swell)
            )
            env = np.minimum(1.0, nt / 0.025) * np.exp(-nt * 2.2) * mask
            out += brass * env
        return np.clip(out * 0.85, -0.95, 0.95)

    raise ValueError(f"Unknown meme SFX kind: {kind!r}")


def build_short_sfx_track_wav(
    output_path: Path,
    *,
    duration_sec: int = 20,
    include_intro: bool = True,
    include_cta_click: bool = True,
    cta_time_sec: float | None = None,
    meme_sfx: str = "none",
    meme_time_sec: float = 3.8,
) -> Path:
    """Render a single sample-accurate 44.1 kHz WAV combining intro pop, optional meme SFX, & 3/4 CTA click."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    total_samples = max(SAMPLE_RATE, int(SAMPLE_RATE * max(1, duration_sec)))
    timeline = np.zeros(total_samples, dtype=np.float64)

    if include_intro:
        _mix_into(timeline, synthesize_intro_whoosh(), start_sec=0.0, gain=0.28)

    if meme_sfx and meme_sfx != "none":
        meme_clip = synthesize_meme_sfx(meme_sfx)
        _mix_into(timeline, meme_clip, start_sec=max(0.5, meme_time_sec), gain=0.62)

    if include_cta_click:
        resolved_cta = cta_time_sec if cta_time_sec is not None else round(duration_sec * 0.72, 2)
        # Click fires 0.22s after the CTA badge fades in so the visual cursor & click align!
        _mix_into(timeline, synthesize_cta_click_chime(), start_sec=resolved_cta + 0.22, gain=0.52)

    clipped = np.clip(timeline, -0.95, 0.95)
    pcm = (clipped * 32767.0).astype(np.int16)

    with wave.open(str(output_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return output_path
