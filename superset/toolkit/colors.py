"""Meaning-based colors for pack pages (template P5): every label a chart can draw gets one
role (good, bad, caution, ...), and each role one color, so a color always means the same
thing across a pack's pages. Superset colors a series by an exact, case-sensitive match in a
dashboard's json_metadata.label_colors, so a pack lists every label its charts emit.

A pack defines its own Palette (dashboards/palette.py): its roles' colors (the standard ROLES
here, plus any of its own), its labels by role, and label prefixes for live text. The defaults
below are neutral.
"""

import re
import sys

# The standard roles and their neutral default colors.
ROLES = {
    "good": "#1A7F37", "bad": "#CF222E", "caution": "#BF8700", "guard": "#6E7781",
    "context": "#AFB8C1", "unknown": "#8C959F", "thin": "#D0D7DE",
    "critical": "#8250DF", "high": "#CF222E", "medium": "#E16F24", "low": "#D4A72C",
    "none": "#AFB8C1",
}
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_HEX = re.compile(r"#[0-9A-Fa-f]{6}")
# A live count after the label: 'Came due: 74', 'Bug bounty (n = 42)',
# 'Disclosure: insufficient data (n = 9)'.
_SUFFIX = re.compile(r"(?::\s*[\d,]+|:? (?:insufficient data )?\(n = [^)]*\))$")


def base_label(label):
    """The label without a live count."""
    return _SUFFIX.sub("", label.strip())


class Palette:
    """roles: {role: '#RRGGBB'} (added to or overriding ROLES); labels: {label: role};
    prefixes: ((label prefix, role), ...) for live labels whose text varies."""

    def __init__(self, labels, roles=None, prefixes=()):
        self.roles = {**ROLES, **(roles or {})}
        for role, hex_ in self.roles.items():
            if not _NAME.fullmatch(role) or not _HEX.fullmatch(hex_):
                raise ValueError(f"role {role!r}: {hex_!r} isn't a #RRGGBB color")
        unknown = sorted({r for r in labels.values()} - set(self.roles)
                         | {r for _, r in prefixes} - set(self.roles))
        if unknown:
            raise ValueError(f"labels name unknown roles: {unknown}")
        self.labels = dict(labels)
        self.prefixes = tuple(prefixes)

    def label_colors(self):
        """{label: color} for every listed label."""
        return {label: self.roles[role] for label, role in self.labels.items()}

    def role_for(self, label):
        base = base_label(label)
        if base in self.labels:
            return self.labels[base]
        return next((r for p, r in self.prefixes if base.startswith(p)), None)

    def color_for(self, label):
        role = self.role_for(label)
        return self.roles[role] if role else None

    def colors_for(self, labels):
        """label_colors entries for live labels (counts and all), each by its meaning."""
        return {lb: self.color_for(lb) for lb in labels if lb and self.color_for(lb)}


def unmapped(labels, palette) -> list[str]:
    """The labels the palette gives no color, sorted."""
    return sorted({lb for lb in labels if lb and palette.color_for(lb) is None})


def assert_colored(labels, palette, page="page") -> None:
    """Exit naming the labels without a color (before a build writes anything)."""
    missing = unmapped(labels, palette)
    if missing:
        sys.exit(f"{page}: no semantic color for {missing}")
