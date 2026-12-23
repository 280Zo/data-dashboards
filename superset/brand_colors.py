"""Builds Superset's extra categorical color schemes from a list of brand colors. Kept free of
Superset imports so it can be tested on its own."""

import re

SETTING = "SUPERSET_BRAND_COLORS"
MAX_COLORS = 12
_HEX = re.compile(r"#[0-9A-Fa-f]{6}")


def parse_brand_colors(raw: str | None) -> list[str]:
    value = (raw or "").strip()
    if not value:
        return []
    colors = [part.strip() for part in value.split(",")]
    if len(colors) > MAX_COLORS:
        raise ValueError(f"{SETTING} takes at most {MAX_COLORS} colors (got {len(colors)})")
    for color in colors:
        if not _HEX.fullmatch(color):
            raise ValueError(
                f"{SETTING} must be comma-separated #RRGGBB colors (got {color!r} in {raw!r})")
    return [color.upper() for color in colors]


def build_color_schemes(raw: str | None) -> list[dict]:
    """Nothing when the setting is empty; otherwise "brand" (the colors in order) and
    "brand_single" (the first color only, so every category gets it)."""
    colors = parse_brand_colors(raw)
    if not colors:
        return []
    return [
        {"id": "brand", "label": "Brand", "description": "Brand colors, in order",
         "isDefault": False, "colors": colors},
        {"id": "brand_single", "label": "Brand (single color)",
         "description": "The first brand color for every category",
         "isDefault": False, "colors": colors[:1]},
    ]
