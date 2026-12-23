"""Builds Superset's Talisman (security headers) config from its default. Kept free of Superset
imports so it can be tested on its own."""

import copy

SETTING = "SUPERSET_ALLOW_UNSAFE_EVAL"
_TRUE = {"true", "1", "yes"}
_FALSE = {"", "false", "0", "no"}


def parse_bool(setting: str, raw: str | None) -> bool:
    """Strict on/off setting: empty is off, anything unrecognized raises."""
    value = (raw or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{setting} must be one of true, false, 1, 0, yes, no (got {raw!r})")


def allow_unsafe_eval(raw: str | None) -> bool:
    return parse_bool(SETTING, raw)


def build_talisman_config(default: dict, raw: str | None) -> dict:
    """Superset's default policy, plus 'unsafe-eval' in script-src when the setting is true
    (Handlebars charts compile their templates in the browser)."""
    config = copy.deepcopy(default)
    if allow_unsafe_eval(raw):
        script_src = config["content_security_policy"]["script-src"]
        if "'unsafe-eval'" not in script_src:
            script_src.append("'unsafe-eval'")
    return config
