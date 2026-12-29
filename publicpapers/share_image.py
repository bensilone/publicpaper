"""1200x630 share cards for confirmed inconsistent findings.

The PNG is generated on first request and stored under ``share/{item_id}.png``.
Only public, confirmed, inconsistent findings are rendered. Text is drawn
with a local font; nothing is fetched from another origin.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1200
HEIGHT = 630
CACHE_PREFIX = "share/v2"

_BG = (18, 22, 28)
_INK = (244, 246, 248)
_MUTED = (168, 176, 186)
_STRIKE = (232, 168, 74)
_RECOMPUTED = (126, 196, 154)
_ACCENT = (110, 168, 254)
_CARD = (28, 34, 44)
_LINE = (58, 68, 82)


def cache_key(item_id: str) -> str:
    cleaned = "".join(ch for ch in item_id if ch.isalnum() or ch in {"-", "_"})
    if not cleaned or cleaned != item_id:
        raise ValueError("invalid finding id")
    return f"{CACHE_PREFIX}/{cleaned}.png"


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    names = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    )
    for name in names:
        path = Path(name)
        if path.is_file():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
            if len(lines) == max_lines:
                break
    if len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and words:
        consumed = " ".join(lines)
        if len(consumed) < len(" ".join(words)):
            last = lines[-1]
            while last and draw.textlength(last + "…", font=font) > max_width:
                last = last[:-1]
            lines[-1] = (last.rstrip() + "…") if last else "…"
    return lines


def render_share_png(card: dict) -> bytes:
    """Draw the before/after card. ``card`` is a decorate_card row."""
    image = Image.new("RGB", (WIDTH, HEIGHT), _BG)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((36, 36, WIDTH - 36, HEIGHT - 36), radius=18, fill=_CARD, outline=_LINE, width=2)

    brand = _font(28, bold=True)
    title_font = _font(32, bold=True)
    body = _font(26)
    small = _font(20)
    huge = _font(30, bold=True)

    draw.text((68, 58), "Public Paper", font=brand, fill=_ACCENT)
    draw.text((68, 96), "Confirmed inconsistent item", font=small, fill=_MUTED)

    title = str(card.get("title") or "Untitled study")
    y = 140
    for line in _wrap(draw, title, title_font, WIDTH - 140, 2):
        draw.text((68, y), line, font=title_font, fill=_INK)
        y += 40

    venue_bits = [str(bit) for bit in (card.get("journal"), card.get("year")) if bit]
    if venue_bits:
        draw.text((68, y + 4), " · ".join(venue_bits), font=small, fill=_MUTED)
        y += 36
    else:
        y += 12

    before = str(card.get("before_after") or "")
    reported, _, recomputed = before.partition("→")
    reported = reported.strip() or "Reported value"
    if reported.lower().startswith("reported "):
        reported = reported[9:].strip()
    recomputed = recomputed.strip() or str(card.get("recomputed") or "the paper's own numbers")
    lowered = recomputed.lower()
    for prefix in ("recomputed from the paper's own numbers:", "recomputed from", "recomputed:", "recomputed"):
        if lowered.startswith(prefix):
            recomputed = recomputed[len(prefix):].strip(" :")
            break

    box_top = y + 16
    draw.rounded_rectangle((68, box_top, WIDTH - 68, box_top + 210), radius=12, fill=_BG, outline=_LINE, width=1)
    draw.text((92, box_top + 22), "Reported", font=small, fill=_STRIKE)
    ry = box_top + 52
    for line in _wrap(draw, reported, huge, WIDTH - 200, 2):
        draw.text((92, ry), line, font=huge, fill=_STRIKE)
        # Strike through the reported value.
        width = draw.textlength(line, font=huge)
        mid = ry + 18
        draw.line((92, mid, 92 + width, mid), fill=_STRIKE, width=2)
        ry += 36

    draw.text((92, box_top + 128), "Recomputed from the paper's own numbers", font=small, fill=_RECOMPUTED)
    cy = box_top + 156
    for line in _wrap(draw, recomputed, body, WIDTH - 200, 2):
        draw.text((92, cy), line, font=body, fill=_RECOMPUTED)
        cy += 32

    explanation = str(card.get("explanation") or "")
    ey = box_top + 230
    for line in _wrap(draw, explanation, small, WIDTH - 140, 2):
        draw.text((68, ey), line, font=small, fill=_MUTED)
        ey += 26

    footer = []
    cites = card.get("cited_by_count")
    if cites:
        footer.append(f"Cited {int(cites):,} times")
    supporters = card.get("supporters")
    if supporters:
        footer.append(f"{int(supporters)} confirmations")
    if footer:
        draw.text((68, HEIGHT - 78), " · ".join(footer), font=small, fill=_MUTED)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def load_or_render(storage, item_id: str, card: dict) -> bytes:
    key = cache_key(item_id)
    try:
        cached = storage.get_bytes(key)
        if cached.startswith(b"\x89PNG"):
            return cached
    except Exception:
        cached = b""
    png = render_share_png(card)
    try:
        storage.put_bytes(key, png, "image/png")
    except Exception:
        pass
    return png
