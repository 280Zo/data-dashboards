"""Add a named light or dark theme to Superset's theme list (Settings > Themes) from a JSON file of
Ant Design tokens, so an admin can set it as the default light or dark theme there (template P5:
the toolkit's version; neutral themes ship in toolkit/themes, an install keeps its own).

Idempotent: adds the theme, or updates its JSON when the file changed. It sets no default unless
asked: --set-default-light makes a light theme the system default light theme (the same as
"Set as default light theme" under Settings > Themes; "Clear default light theme" there reverts
it). The default dark theme is always left to the admin.

Runs inside the Superset container, in-process, so it needs no login or password:
  docker compose exec -T superset python -m toolkit.add_theme --light --name "Neutral light" \
    /app/pythonpath/toolkit/themes/light.json
  docker compose exec -T superset python -m toolkit.add_theme --dark --name "My dark" \
    /app/instance/dark_theme.json
"""

import argparse
import json
import sys
from pathlib import Path

MAX_BYTES = 256 * 1024
MAX_NAME = 250  # Superset's themes.theme_name column


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="python -m toolkit.add_theme", description=__doc__.split("\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--light", action="store_true", help="the file is a light theme")
    mode.add_argument("--dark", action="store_true", help="the file is a dark theme")
    parser.add_argument("--name", required=True, help="the theme's name in Settings > Themes")
    parser.add_argument("--set-default-light", action="store_true",
                        help="also make it the system default light theme (light themes only)")
    parser.add_argument("path", help="the theme JSON inside the container")
    args = parser.parse_args(argv)
    args.name = args.name.strip()
    if not args.name or len(args.name) > MAX_NAME:
        parser.error(f"--name must be 1 to {MAX_NAME} characters")
    if args.set_default_light and not args.light:
        parser.error("--set-default-light needs --light")
    return args


def load_theme(path: Path, dark: bool) -> dict:
    if not path.is_file():
        raise ValueError(f"{path}: no such file in the container")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError(f"{path}: too large (over {MAX_BYTES // 1024} KiB)")
    try:
        theme = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError(f"{path}: isn't valid JSON: {err}") from None
    if not isinstance(theme, dict) or not isinstance(theme.get("token"), dict):
        raise ValueError(f"{path}: must be a JSON object with a token object")
    algorithm = theme.get("algorithm")
    algorithms = algorithm if isinstance(algorithm, list) else [algorithm]
    if dark and "dark" not in algorithms:
        raise ValueError(f"{path}: --dark needs algorithm \"dark\" (or a list with \"dark\")")
    if not dark and ("dark" in algorithms or "system" in algorithms):
        raise ValueError(f"{path}: --light needs algorithm \"default\" (or none), not {algorithm!r}")
    return theme


def main(argv) -> int:
    args = parse_args(argv)
    try:
        theme = load_theme(Path(args.path), args.dark)
    except ValueError as err:
        print(f"refused: {err}", file=sys.stderr)
        return 2

    from superset.app import create_app

    app = create_app()
    with app.app_context():
        from marshmallow import ValidationError
        from superset import db
        from superset.models.core import Theme

        try:  # private Superset helpers; refuse rather than skip validation if an upgrade drops them
            from superset.commands.theme.set_system_theme import SetSystemDefaultThemeCommand
            from superset.themes.schemas import _sanitize_and_validate_theme_config
        except ImportError:
            print("refused: this Superset version no longer has the theme validator or command "
                  "this script uses; add the theme under Settings > Themes instead",
                  file=sys.stderr)
            return 2

        try:  # the same sanitizing and checks as Superset's theme API
            theme = _sanitize_and_validate_theme_config(theme)
        except ValidationError as err:
            print(f"refused: Superset rejects the theme: {err.messages}", file=sys.stderr)
            return 2
        json_data = json.dumps(theme, indent=2)

        rows = db.session.query(Theme).filter(Theme.theme_name == args.name).all()
        if len(rows) > 1:
            print(f"refused: {len(rows)} themes are named {args.name!r}; delete the extras under "
                  "Settings > Themes first", file=sys.stderr)
            return 2
        if rows and rows[0].is_system:
            print(f"refused: {args.name!r} is a system theme", file=sys.stderr)
            return 2
        try:
            if not rows:
                row = Theme(theme_name=args.name, json_data=json_data, is_system=False)
                db.session.add(row)
                db.session.flush()
                print(f"added theme {row.id} {args.name!r}")
            else:
                row = rows[0]
                if json.loads(row.json_data or "null") != theme:
                    row.json_data = json_data
                    print(f"updated theme {row.id} {args.name!r}")
                else:
                    print(f"theme {row.id} {args.name!r} is already up to date")
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

        if args.set_default_light and not row.is_system_default:
            SetSystemDefaultThemeCommand(row.id).run()
            print(f"{args.name}: set as the system default light theme")
        kind, flag = ("dark", row.is_system_dark) if args.dark else ("light", row.is_system_default)
        state = (f"it is the default {kind} theme" if flag else
                 f"set it as the default {kind} theme under Settings > Themes")
        print(f"{args.name}: {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
