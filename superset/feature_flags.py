"""Builds Superset's FEATURE_FLAGS. Kept free of Superset imports so it can be tested on its own."""


def build_feature_flags(existing: dict, enable_template_processing: bool) -> dict:
    """A copy of the existing flags, plus ENABLE_TEMPLATE_PROCESSING (Jinja in SQL) when enabled."""
    flags = dict(existing)
    if enable_template_processing:
        flags["ENABLE_TEMPLATE_PROCESSING"] = True
    return flags
