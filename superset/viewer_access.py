"""The read-only viewer login (template P5.R): one Superset account, viewer, that opens every
platform dashboard and nothing else. No anonymous access exists; this replaces it.

Its role, Viewer, is a short list taken from Gamma's read permissions (VIEWER_PERMISSIONS):
dashboards and their charts, filters, the home page. No writes, no SQL Lab, no Explore, no
CSV or export, no drill to detail or samples, no "View query", no dataset or database lists, no
profile or password change. This is Superset's own view-only pattern, a copy of Gamma without
the write and Explore permissions (Superset documentation, Security Configurations, "A view-only
dashboard role": https://github.com/apache/superset/blob/master/docs/admin_docs/security/
security.mdx#a-view-only-dashboard-role). It holds no dataset access: with DASHBOARD_RBAC a published
dashboard that lists the Viewer role opens to it with its own charts' data, and sync lists the
role on every platform dashboard (as the warm-up bot's). All of it is Superset's own permission
model; there is no request filter of our own. Superset's behavior, accepted: through the API the
viewer can ask a dashboard's own datasets for other columns or metrics than its charts show, and
/api/v1/dashboard/<id>/datasets shows those datasets' SQL.

Kept free of Superset imports at module level so the rules can be tested on their own. Runs
inside the Superset container:

  python /app/platform/viewer_access.py sync          (bootstrap.sh, on every start)
  python /app/platform/viewer_access.py check-public  (exit 1 if anything is open anonymously)

sync keeps the role and the account (superset init resyncs Gamma, never a custom role); with no
superset_viewer_password secret an existing account is deactivated. It never prints the
password.
"""

import re
import sys
from pathlib import Path

VIEWER_USER = "viewer"
VIEWER_ROLE = "Viewer"
VIEWER_SECRET_FILE = Path("/run/secrets/superset_viewer_password")

# Every permission the Viewer role holds: a subset of Gamma's, named one by one, so a Superset
# upgrade that adds to Gamma adds nothing here. The two kept writes are needed for pages to work
# and change no data: a dashboard's filter state (a per-user key the URL points to) and the
# client's event log.
VIEWER_PERMISSIONS = frozenset({
    ("can_read", "Dashboard"),
    ("can_read", "Chart"),
    ("can_dashboard", "Superset"),
    ("can_read", "DashboardFilterStateRestApi"),
    ("can_write", "DashboardFilterStateRestApi"),
    ("can_read", "DashboardPermalinkRestApi"),
    ("can_dashboard_permalink", "Superset"),
    ("can_time_range", "Api"),
    ("can_view_chart_as_table", "Dashboard"),
    ("can_read", "CurrentUserRestApi"),
    ("can_get", "MenuApi"),
    ("can_read", "Theme"),
    ("can_read", "AvailableDomains"),
    ("can_language_pack", "Superset"),
    ("can_list", "AsyncEventsRestApi"),
    ("can_recent_activity", "Log"),
    ("can_log", "Superset"),
    ("menu_access", "Home"),
    ("menu_access", "Dashboards"),
})
# Never in the role, whatever the list above says (a second line of defense, checked in sync).
_FORBIDDEN_NAMES = re.compile(
    r"can_(add|edit|delete|bulk_create|tag|export\w*|csv|samples|drill|get_drill_info|"
    r"view_query|explore\w*|sqllab\w*|execute_sql_query|sql_json|query|query_form_data|"
    r"invalidate|import_|cache_dashboard_screenshot|put_chart_customizations|share_\w+|slice|"
    r"this_form_post|external_metadata\w*|fetch_datasource_metadata|file_handler)$"
    r"|^(all_datasource_access|all_database_access|datasource_access|database_access|"
    r"schema_access|catalog_access|resetmypassword|userinfoedit)$")
_FORBIDDEN_VIEWS = {"SQLLab", "SQL Lab", "SavedQuery", "Query", "Dataset", "Database",
                    "Datasource", "Explore", "ExploreFormDataRestApi", "ExplorePermalinkRestApi",
                    "RowLevelSecurity", "UserRegistrationsRestAPI", "UserDBModelView",
                    "ResetMyPasswordView", "SecurityRestApi", "CssTemplate", "Tag"}
_WRITE_KEPT = {("can_write", "DashboardFilterStateRestApi")}


def check_viewer_permissions(perms) -> None:
    """Refuse a role list that holds anything outside VIEWER_PERMISSIONS or anything that
    writes, queries, exports or reaches data directly."""
    for name, view in perms:
        if (name, view) not in VIEWER_PERMISSIONS:
            raise ValueError(f"the Viewer role must not hold {name} on {view}")
        if (name, view) in _WRITE_KEPT:
            continue
        if _FORBIDDEN_NAMES.search(name) or view in _FORBIDDEN_VIEWS or name == "can_write":
            raise ValueError(f"the Viewer role must not hold {name} on {view}")


def viewer_role_permissions(gamma: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Gamma's permissions that are in VIEWER_PERMISSIONS (Gamma minus everything else)."""
    return {p for p in gamma if p in VIEWER_PERMISSIONS}


PUBLIC_ROLE = "Public"


GUEST_TOKEN_PERMISSION = ("can_grant_guest_token", "SecurityRestApi")


def public_role_problems(public_perms, dashboards_listing_public, public_role_like,
                         auth_role_public, embedded=False, guest_token_roles=(),
                         guest_role_name=None) -> list[str]:
    """No anonymous access: the Public role holds nothing, no dashboard lists it, and the
    config copies no role into it or names another role for anonymous visitors. No embedded
    dashboards either (guest tokens are another way in without a login): EMBEDDED_SUPERSET off,
    no role but Admin may issue guest tokens, and guests get the empty Public role."""
    problems = [f"the Public role holds {n} on {v}" for n, v in sorted(public_perms)]
    problems += [f"dashboard {i} lists the Public role" for i in sorted(dashboards_listing_public)]
    if public_role_like:
        problems.append(f"PUBLIC_ROLE_LIKE is set ({public_role_like})")
    if auth_role_public not in (None, PUBLIC_ROLE):
        problems.append(f"AUTH_ROLE_PUBLIC names another role ({auth_role_public})")
    if embedded:
        problems.append("EMBEDDED_SUPERSET is on")
    problems += [f"role {r} may issue guest tokens" for r in sorted(guest_token_roles)]
    if guest_role_name not in (None, PUBLIC_ROLE):
        problems.append(f"GUEST_ROLE_NAME names another role ({guest_role_name})")
    return problems


def check_public() -> int:
    from superset.app import create_app

    app = create_app()
    with app.app_context():
        from superset import db, is_feature_enabled, security_manager as sm
        from superset.models.dashboard import Dashboard

        role = sm.find_role(PUBLIC_ROLE)
        perms = {(p.permission.name, p.view_menu.name) for p in role.permissions} if role else set()
        listing = [d.id for d in db.session.query(Dashboard).all()
                   if any(r.name == PUBLIC_ROLE for r in d.roles)]
        issuers = [r.name for r in sm.get_all_roles() if r.name != "Admin" and any(
            (p.permission.name, p.view_menu.name) == GUEST_TOKEN_PERMISSION for p in r.permissions)]
        problems = public_role_problems(
            perms, listing, app.config.get("PUBLIC_ROLE_LIKE"), app.config.get("AUTH_ROLE_PUBLIC"),
            embedded=is_feature_enabled("EMBEDDED_SUPERSET"), guest_token_roles=issuers,
            guest_role_name=app.config.get("GUEST_ROLE_NAME"))
    for p in problems:
        print(f"PUBLIC ACCESS: {p}")
    print("no anonymous access" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


def dashboards_missing_role(dashboards, platform: set[str], role: str) -> list[int]:
    """(id, owners, role names) -> the platform dashboards that don't list `role` yet."""
    return sorted(i for i, owners, roles in dashboards
                  if owners and set(owners) <= platform and role not in roles)


# In the Superset container


def read_secret(path: Path) -> str | None:
    """The secret, or None when it's missing, empty or can't be read (a permission error, a
    folder, not UTF-8): sync then deactivates the account rather than failing open."""
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def account_action(secret_readable: bool, user_exists: bool, user_active: bool) -> str:
    """create / update with a readable secret; otherwise deactivate an active account."""
    if secret_readable:
        return "update" if user_exists else "create"
    return "deactivate" if user_exists and user_active else "none"


def sync() -> int:
    sys.path.insert(0, str(Path(__file__).parent))
    from analyst_access import platform_users

    from superset.app import create_app

    password = read_secret(VIEWER_SECRET_FILE)
    app = create_app()
    with app.app_context():
        from superset import db, security_manager as sm
        from superset.models.dashboard import Dashboard
        from werkzeug.security import check_password_hash

        user = sm.find_user(username=VIEWER_USER)
        action = account_action(password is not None, user is not None, bool(user and user.active))
        if action == "deactivate":
            user.active = False
            db.session.commit()
            print(f"viewer: no readable superset_viewer_password secret; {VIEWER_USER} deactivated")
            return 0
        if action == "none":
            print("viewer: no readable superset_viewer_password secret; not set up")
            return 0
        gamma = sm.find_role("Gamma")
        if gamma is None:
            print("viewer: Gamma role missing; run superset init", file=sys.stderr)
            return 1
        wanted = viewer_role_permissions(
            {(p.permission.name, p.view_menu.name) for p in gamma.permissions})
        check_viewer_permissions(wanted)
        role = sm.find_role(VIEWER_ROLE) or sm.add_role(VIEWER_ROLE)
        role.permissions = [sm.find_permission_view_menu(n, v) for n, v in sorted(wanted)]
        if user is None:
            user = sm.add_user(VIEWER_USER, "Read-only", "Viewer", f"{VIEWER_USER}@localhost",
                               [role], password=password)
            if not user:
                print("viewer: couldn't create the user", file=sys.stderr)
                return 1
            state = "created"
        else:
            state = "kept"
            if not check_password_hash(user.password or "", password):
                sm.reset_password(user.id, password)
                state = "reset from the secret"
        user.roles = [role]
        user.active = True
        dashboards = db.session.query(Dashboard).all()
        missing = set(dashboards_missing_role(
            [(d.id, {o.username for o in d.owners}, {r.name for r in d.roles}) for d in dashboards],
            platform_users(), VIEWER_ROLE))
        for d in dashboards:
            if d.id in missing:
                d.roles = [*d.roles, role]
        db.session.commit()
        print(f"viewer: {VIEWER_USER} ({state}); role {VIEWER_ROLE}: {len(wanted)} permissions, "
              f"no dataset access; listed on {len(missing)} more platform dashboards")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["sync"]:
        return sync()
    if argv == ["check-public"]:
        return check_public()
    print("usage: viewer_access.py sync | check-public", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
