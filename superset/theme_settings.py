"""Themes are chosen in Superset (Settings > Themes); the old .env theme settings stop Superset at
startup instead of being ignored. Kept free of Superset imports so it can be tested on its own."""

REMOVED = ("SUPERSET_THEME_FILE", "SUPERSET_DARK_THEME_FILE")


def reject_removed_settings(env) -> None:
    for name in REMOVED:
        if (env.get(name) or "").strip():
            raise ValueError(
                f"{name} was removed: themes are now chosen in Superset, under Settings > Themes "
                "(an admin sets a theme as the default light or dark theme there). "
                f"Add your theme there, then remove the {name} line from .env.")
