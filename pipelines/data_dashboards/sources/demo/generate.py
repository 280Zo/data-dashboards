"""Made-up support-desk data for the demo: teams, tickets, ticket events and satisfaction
surveys, generated from a seed instead of collected from a service.

Each day's tickets come from a random generator seeded by (seed, day), so the same seed always
gives the same data and a new day never changes an earlier one. A ticket holds only what's
fixed when it's opened; its lifecycle (assigned, first response, resolved, reopened) is a list
of events, each kept only once its day has passed, so tomorrow's data is today's plus
tomorrow's. Every name comes from the fixed lists below: none is a real person or company.
"""

from __future__ import annotations

import math
import random
from datetime import date, datetime, time, timedelta, timezone

TEAMS = [
    {"team_id": "billing", "name": "Billing", "target_hours": 24},
    {"team_id": "technical", "name": "Technical support", "target_hours": 48},
    {"team_id": "accounts", "name": "Accounts and access", "target_hours": 24},
    {"team_id": "shipping", "name": "Orders and shipping", "target_hours": 72},
]
# Made-up names, never real people or companies.
AGENTS = {
    "billing": ["Avery Quillfeather", "Rowan Tamberly", "Sasha Pellowind"],
    "technical": ["Jules Ashcombe", "Morgan Fenwhistle", "Kit Brannoway", "Remy Calloway"],
    "accounts": ["Indigo Marlstone", "Harper Vellacott"],
    "shipping": ["Noor Halberwick", "Tobin Crestfall", "Ellis Wrenmoor"],
}
CUSTOMERS = ["Larkspur Bakery", "Quillon Tools", "Mossgate Studio", "Brindlewood Farms",
             "Ostara Cycles", "Pemberfield Books", "Corvane Labs", "Tidewell Outfitters",
             "Hollin & Pike", "Amberline Logistics", "Fernhollow Clinic", "Saltmarsh Coffee"]
CHANNELS = [("email", 0.45), ("chat", 0.30), ("web", 0.17), ("phone", 0.08)]
PRIORITIES = [("low", 0.25), ("normal", 0.50), ("high", 0.19), ("urgent", 0.06)]
# Mean hours from opening to resolution, by priority.
RESOLVE_HOURS = {"low": 150.0, "normal": 60.0, "high": 20.0, "urgent": 5.0}
CATEGORIES = {
    "billing": ["invoice question", "refund", "payment failed", "plan change"],
    "technical": ["login error", "slow page", "integration", "data export", "bug report"],
    "accounts": ["password reset", "new user", "permissions", "account closure"],
    "shipping": ["late delivery", "damaged item", "address change", "return"],
}
TEAM_SHARE = [("technical", 0.40), ("billing", 0.25), ("accounts", 0.20), ("shipping", 0.15)]
DATASETS = ("teams", "tickets", "ticket_events", "csat")
NATURAL_ID = {"teams": "team_id", "tickets": "ticket_id", "ticket_events": "event_id",
              "csat": "survey_id"}


def _pick(rng: random.Random, weighted):
    names, weights = zip(*weighted, strict=True)
    return rng.choices(names, weights=weights)[0]


def _at(day: date, hours: float) -> datetime:
    return datetime.combine(day, time(), tzinfo=timezone.utc) + timedelta(hours=hours)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def window_start(months: int, today: date) -> date:
    return today - timedelta(days=round(months * 30.44))


# The trend counts from a fixed day, never from the window's start (which moves daily).
EPOCH = date(2024, 1, 1)


def daily_volume(seed: int, day: date) -> int:
    """New tickets on `day`: a slow upward trend, quieter weekends, and a somewhat busier
    fortnight every four months (a made-up product launch). The peak stays modest: a sharper
    one is more than the demo's weekly forecast can foresee, and its range would fail its own
    backtest."""
    rng = random.Random(f"{seed}:volume:{day.isoformat()}")
    trend = 12 + 0.008 * max(0, (day - EPOCH).days)
    weekend = 0.35 if day.weekday() >= 5 else 1.0
    launch = 1.15 if day.toordinal() % 120 < 14 else 1.0
    return max(0, round(rng.gauss(trend * weekend * launch, 2.5)))


def _ticket(seed: int, day: date, n: int) -> tuple[dict, list[tuple[datetime, dict]]]:
    """One ticket opened on `day`, and its events with their times (all, future ones too)."""
    rng = random.Random(f"{seed}:ticket:{day.isoformat()}:{n}")
    team = _pick(rng, TEAM_SHARE)
    priority = _pick(rng, PRIORITIES)
    opened = _at(day, rng.uniform(7, 19) if day.weekday() < 5 else rng.uniform(9, 16))
    ticket_id = f"T-{day:%Y%m%d}-{n:03d}"
    ticket = {"ticket_id": ticket_id, "opened_at": _iso(opened), "team_id": team,
              "priority": priority, "channel": _pick(rng, CHANNELS),
              "category": rng.choice(CATEGORIES[team]), "customer": rng.choice(CUSTOMERS)}
    agent = rng.choice(AGENTS[team])
    events = [(opened, {"kind": "opened", "agent": None})]
    assigned = opened + timedelta(minutes=rng.uniform(2, 90))
    events.append((assigned, {"kind": "assigned", "agent": agent}))
    events.append((assigned + timedelta(hours=rng.expovariate(1 / 3.0)),
                   {"kind": "first_response", "agent": agent}))
    # Some tickets wait a long time: the backlog's long tail.
    hours = rng.expovariate(1 / RESOLVE_HOURS[priority]) * (6 if rng.random() < 0.04 else 1)
    resolved = assigned + timedelta(hours=max(0.5, hours))
    events.append((resolved, {"kind": "resolved", "agent": agent}))
    if rng.random() < 0.07:
        reopened = resolved + timedelta(hours=rng.uniform(4, 72))
        events.append((reopened, {"kind": "reopened", "agent": None}))
        events.append((reopened + timedelta(hours=rng.expovariate(1 / 30.0)),
                       {"kind": "resolved", "agent": agent}))
    out = []
    for i, (moment, event) in enumerate(events):
        out.append((moment, {"event_id": f"{ticket_id}:{i}", "ticket_id": ticket_id,
                             "at": _iso(moment), **event}))
    # A survey goes out on the last resolution; about a third answer within two days.
    last = events[-1][0]
    if rng.random() < 0.33:
        speed = RESOLVE_HOURS[priority] / max(0.5, (last - opened).total_seconds() / 3600)
        score = min(5, max(1, round(rng.gauss(3.6 + 0.4 * math.tanh(speed - 1), 1.0))))
        answered = last + timedelta(hours=rng.uniform(1, 48))
        out.append((answered, {"survey_id": f"{ticket_id}:csat", "ticket_id": ticket_id,
                               "answered_at": _iso(answered), "score": score}))
    return ticket, out


def generate(seed: int, months: int, today: date) -> dict[str, list[dict]]:
    """The demo's records as of the start of `today` (UTC): tickets opened in the last `months`
    months before today, and every event and survey answer before today."""
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("DEMO_SEED must be a whole number, 0 or more")
    if not isinstance(months, int) or isinstance(months, bool) or not 1 <= months <= 36:
        raise ValueError("DEMO_MONTHS must be a whole number from 1 to 36")
    cutoff = datetime.combine(today, time(), tzinfo=timezone.utc)
    start = window_start(months, today)
    out: dict[str, list[dict]] = {"teams": [dict(t) for t in TEAMS], "tickets": [],
                                  "ticket_events": [], "csat": []}
    day = start
    while day < today:
        for n in range(daily_volume(seed, day)):
            ticket, later = _ticket(seed, day, n)
            out["tickets"].append(ticket)
            for moment, record in later:
                if moment < cutoff:
                    out["csat" if "survey_id" in record else "ticket_events"].append(record)
        day += timedelta(days=1)
    return out
