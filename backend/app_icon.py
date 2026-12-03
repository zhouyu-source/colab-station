# -*- coding: utf-8 -*-
"""生成与应用内 Brand Logo 一致的蓝紫渐变闪电图标（用于桌面窗口、任务栏、托盘与网页 Favicon）。"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .settings import FRONTEND_DIR

if TYPE_CHECKING:
    from PIL import Image

ICON_ICO_PATH = FRONTEND_DIR / "favicon.ico"
ICON_SVG_PATH = FRONTEND_DIR / "favicon.svg"

_SVG_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#3b82f6"/>
      <stop offset="55%" stop-color="#6366f1"/>
      <stop offset="100%" stop-color="#8b5cf6"/>
    </linearGradient>
  </defs>
  <rect x="2" y="2" width="60" height="60" rx="17" fill="url(#bg)"/>
  <g transform="translate(15, 15) scale(1.4167)">
    <path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z" fill="#ffffff"/>
  </g>
</svg>
"""


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _gradient_stop(t: float) -> tuple[int, int, int]:
    # 对应 styles.css: linear-gradient(135deg, #3b82f6 0%, #6366f1 55%, #8b5cf6 100%)
    c0 = (0x3B, 0x82, 0xF6)
    c1 = (0x63, 0x66, 0xF1)
    c2 = (0x8B, 0x5C, 0xF6)
    t = max(0.0, min(1.0, t))
    if t <= 0.55:
        return _lerp_color(c0, c1, t / 0.55)
    return _lerp_color(c1, c2, (t - 0.55) / 0.45)


def build_lightning_icon_image(size: int = 256) -> "Image.Image":
    """以 4 倍超采样绘制平滑抗锯齿的蓝紫渐变圆角闪电图标。"""
    from PIL import Image, ImageDraw

    hi = max(64, size * 4)
    grad = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    px = grad.load()
    denom = float((hi - 1) * 2)
    for y in range(hi):
        for x in range(hi):
            r, g, b = _gradient_stop((x + y) / denom)
            px[x, y] = (r, g, b, 255)

    mask = Image.new("L", (hi, hi), 0)
    mdraw = ImageDraw.Draw(mask)
    pad = int(hi * 0.03)
    radius = int(hi * 0.27)
    mdraw.rounded_rectangle((pad, pad, hi - pad - 1, hi - pad - 1), radius=radius, fill=255)

    canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    canvas.paste(grad, (0, 0), mask)

    # 将 24x24 viewBox 的闪电路径 M13 2 3 14h9l-1 8 10-12h-9l1-8z 等比居中缩放到目标矩形内
    draw = ImageDraw.Draw(canvas)
    bolt_pts_norm = [(13, 2), (3, 14), (12, 14), (11, 22), (21, 10), (12, 10)]
    scale = hi * 0.54 / 24.0
    offset = (hi - 24.0 * scale) / 2.0
    bolt_pts = [(offset + x * scale, offset + y * scale) for x, y in bolt_pts_norm]
    draw.polygon(bolt_pts, fill=(255, 255, 255, 255))

    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def ensure_app_icons() -> tuple[Path, Path]:
    """确保 frontend/favicon.svg 与多分辨率 frontend/favicon.ico 已生成。"""
    if ICON_ICO_PATH.exists() and ICON_SVG_PATH.exists():
        return ICON_ICO_PATH, ICON_SVG_PATH

    FRONTEND_DIR.mkdir(parents=True, exist_ok=True)
    if not ICON_SVG_PATH.exists() or ICON_SVG_PATH.read_text(encoding="utf-8") != _SVG_LOGO:
        ICON_SVG_PATH.write_text(_SVG_LOGO, encoding="utf-8")

    # 始终生成与当前样式一致的多尺寸 ICO（供桌面窗口左上角、任务栏与网页使用）
    if not ICON_ICO_PATH.exists():
        img = build_lightning_icon_image(256)
        img.save(
            ICON_ICO_PATH,
            format="ICO",
            sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
        )
    return ICON_ICO_PATH, ICON_SVG_PATH
