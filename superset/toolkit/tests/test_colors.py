"""toolkit.colors and the color pre-flight (template P5)."""

import json
from pathlib import Path

import pytest

from toolkit import color_preflight, colors


def _palette():
    return colors.Palette({"Fixed": "good", "Overdue": "bad", "Ours": "focus"},
                          roles={"focus": "#101010"}, prefixes=(("Detected in", "context"),))


def test_roles_are_the_standard_set_with_neutral_defaults():
    assert set(colors.ROLES) == {"good", "bad", "caution", "guard", "context", "unknown", "thin",
                                 "critical", "high", "medium", "low", "none"}
    assert all(len(h) == 7 and h.startswith("#") for h in colors.ROLES.values())


def test_a_palette_colors_by_meaning():
    p = _palette()
    assert p.color_for("Fixed") == colors.ROLES["good"]
    assert p.color_for("Overdue: 12") == colors.ROLES["bad"]  # a live count
    assert p.color_for("Fixed (n = 4)") == colors.ROLES["good"]
    assert p.color_for("Ours") == "#101010"  # the pack's own role
    assert p.color_for("Detected in March") == colors.ROLES["context"]
    assert p.color_for("Other") is None
    assert p.label_colors() == {"Fixed": colors.ROLES["good"], "Overdue": colors.ROLES["bad"],
                                "Ours": "#101010"}
    assert p.colors_for(["Fixed: 3", "Other", ""]) == {"Fixed: 3": colors.ROLES["good"]}


def test_unmapped_and_assert_colored():
    p = _palette()
    assert colors.unmapped(["Fixed", "Other", "", "Another"], p) == ["Another", "Other"]
    colors.assert_colored(["Fixed", "Ours"], p)
    with pytest.raises(SystemExit, match="no semantic color for \\['Other'\\]"):
        colors.assert_colored(["Other"], p, "page x")


@pytest.mark.parametrize("labels, roles, problem", [
    ({"A": "missing_role"}, None, "unknown roles"),
    ({"A": "good"}, {"good": "blue"}, "isn't a #RRGGBB"),
    ({"A": "good"}, {"Bad Name": "#000000"}, "isn't a #RRGGBB"),
])
def test_a_bad_palette_is_refused(labels, roles, problem):
    with pytest.raises(ValueError, match=problem):
        colors.Palette(labels, roles)


def test_neutral_themes_are_valid_and_name_no_install():
    folder = Path(colors.__file__).parent / "themes"
    for name, algorithm in (("light.json", "default"), ("dark.json", "dark")):
        theme = json.loads((folder / name).read_text())
        assert theme["algorithm"] == algorithm and isinstance(theme["token"], dict)
        text = (folder / name).read_text().lower()
        assert "#005dab" not in text  # not the install's brand blue


def test_preflight_report():
    p = _palette()
    ok, lines = color_preflight.check({"main/first": {"Fixed", "Other"}}, {"main/first": p})
    assert not ok and lines == ["main/first: 2 labels, 1 without a color: ['Other']"]
    ok, lines = color_preflight.check({"main/x": {"A"}}, {"main/x": None})
    assert not ok and lines[0].endswith("(no palette)")
    assert color_preflight.check({"main/y": {"Fixed"}}, {"main/y": p})[0] is True


def test_preflight_finds_pages_that_list_labels(pack_env):
    (pack_env / "first_page.py").write_text((pack_env / "first_page.py").read_text()
                                            + "SERIES_LABELS = ('Fixed',)\n")
    found = color_preflight.pages()
    assert [(page, palette) for page, _, palette in found] == [("main/first", None)]
