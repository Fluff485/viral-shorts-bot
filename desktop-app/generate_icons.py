from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw


def draw_icon(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Diagonal neon Twitch-purple -> TikTok-pink rounded square background
    pad = max(1, int(size * 0.04))
    radius = int(size * 0.24)
    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = grad.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / max(1.0, 2.0 * (size - 1))
            r = int(145 + (254 - 145) * t)
            g = int(70 + (44 - 70) * t)
            b = int(255 + (85 - 255) * t)
            px[x, y] = (r, g, b, 255)

    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((pad, pad, size - pad - 1, size - pad - 1), radius=radius, fill=255)
    img.paste(grad, (0, 0), mask)

    # Dark inner glass bezel
    inner_pad = int(size * 0.14)
    inner_r = int(size * 0.18)
    draw.rounded_rectangle(
        (inner_pad, inner_pad, size - inner_pad - 1, size - inner_pad - 1),
        radius=inner_r,
        fill=(11, 14, 20, 225),
        outline=(255, 255, 255, 55),
        width=max(1, size // 64),
    )

    # Play + lightning hybrid emblem in crisp white/cyan
    cx, cy = size * 0.50, size * 0.50
    s = size * 0.25
    bolt = [
        (cx + s * 0.12, cy - s * 1.05),
        (cx - s * 0.72, cy + s * 0.08),
        (cx - s * 0.04, cy + s * 0.08),
        (cx - s * 0.20, cy + s * 1.05),
        (cx + s * 0.72, cy - s * 0.12),
        (cx + s * 0.06, cy - s * 0.12),
    ]
    draw.polygon([(x + size * 0.015, y + size * 0.015) for x, y in bolt], fill=(37, 244, 238, 170))
    draw.polygon(bolt, fill=(255, 255, 255, 255))
    return img


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    desk_dir = root / "desktop-app"
    desk_dir.mkdir(parents=True, exist_ok=True)

    base = draw_icon(512)
    base.save(desk_dir / "app_icon.png", format="PNG")
    base.save(
        desk_dir / "app_icon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )

    # Android mipmap launcher icons
    res_dir = root / "android-app" / "app" / "src" / "main" / "res"
    for folder, px_size in (
        ("mipmap-mdpi", 48),
        ("mipmap-hdpi", 72),
        ("mipmap-xhdpi", 96),
        ("mipmap-xxhdpi", 144),
        ("mipmap-xxxhdpi", 192),
    ):
        d = res_dir / folder
        d.mkdir(parents=True, exist_ok=True)
        ico = draw_icon(px_size)
        ico.save(d / "ic_launcher.png", format="PNG")
        ico.save(d / "ic_launcher_round.png", format="PNG")


if __name__ == "__main__":
    main()
