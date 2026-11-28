"""Badge status SVG untuk ditempel di README, misalnya:

![status](https://status.contoh.id/targets/1/badge.svg)
"""

from __future__ import annotations

from xml.sax.saxutils import escape

# Warna dari palet (teks di dalam blok status selalu putih).
INK = "#191919"
COLORS = {"up": "#0aac23", "down": "#dc3c3d", "unknown": "#666666"}
LABELS = {"up": "UP", "down": "DOWN", "unknown": "UNKNOWN"}
HEIGHT = 20
# Perkiraan lebar satu karakter untuk font 11 px, dan jarak kiri-kanan tiap blok.
CHAR_WIDTH = 6.2
PADDING = 11
NAME_MAX_LENGTH = 30


def _segment(text: str, fill: str, offset: int) -> tuple[str, int]:
    width = round(PADDING + CHAR_WIDTH * len(text))
    markup = (
        f'<rect width="{width}" height="{HEIGHT}" fill="{fill}"/>'
        f'<text x="{width / 2:.1f}" y="14" text-anchor="middle" '
        f'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11" fill="#ffffff">'
        f"{escape(text)}</text>"
    )
    return f'<g transform="translate({offset},0)">{markup}</g>', width


def render_badge(name: str, state: str, uptime: str) -> str:
    """Badge `[nama | status | uptime]`. `state` adalah "up", "down", atau "unknown"."""
    label = name if len(name) <= NAME_MAX_LENGTH else name[: NAME_MAX_LENGTH - 1] + "…"
    texts = (label, LABELS[state], uptime)
    fills = (INK, COLORS[state], INK)

    blocks = []
    offset = 0
    for text, fill in zip(texts, fills, strict=True):
        markup, width = _segment(text, fill, offset)
        blocks.append(markup)
        offset += width

    title = escape(f"{name}: {LABELS[state]}")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{offset}" height="{HEIGHT}" '
        f'role="img" aria-label="{title}"><title>{title}</title>{"".join(blocks)}</svg>'
    )
