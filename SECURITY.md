# Security policy

## Reporting a vulnerability

Please report it privately, through GitHub's security advisories: open this repository's **Security** tab and choose **Report a vulnerability**. Don't open a public issue, pull request or discussion about it.

Say what's affected, how to reproduce it, and what an attacker could do with it. Leave out any real data, credentials or hostnames from your own install. You'll get an answer within a week. A fix ships in the next release, and the advisory is published once that release is out, crediting you if you'd like.

## Supported versions

Only the latest release gets security fixes. Upgrade to it before reporting, if you can.

## What the project protects, and what it doesn't

- **Sign-in:** every page needs a login, and there's no anonymous access. The `viewer` account reads published dashboards; it can't edit dashboards, charts, datasets or data (it may only save its own filter state). An access check after every deploy confirms this (`superset/check_access.py`).
- **Database access:** Superset reads only the `marts` schema, as a read-only database login, and the query functions that could read past that are revoked.
- **Credentials:** they live in files under `secrets/`, never in `.env` or the code. They're mounted only into the containers that need them.
- **Your own code:** sources and packs in your instance folder run inside the pipelines container, with its secrets and database access. Only put code you trust there. A report that depends on someone planting their own code in that folder isn't a vulnerability in this project.
- **The network:** the stack listens on `127.0.0.1` by default. Putting it on a network is your decision; add TLS in front of it first.
