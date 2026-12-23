"""The demo pack's colors: one per team (no meaning, just told apart) and the age bands by how
bad they are, the same on every page."""

from toolkit.colors import Palette

TEAMS = ("Billing", "Technical support", "Accounts and access", "Orders and shipping")
AGE_BANDS = ("Under a day", "One to three days", "Three to seven days", "Over a week")

PALETTE = Palette(
    {"Billing": "team_billing", "Technical support": "team_technical",
     "Accounts and access": "team_accounts", "Orders and shipping": "team_shipping",
     "Under a day": "good", "One to three days": "context", "Three to seven days": "caution",
     "Over a week": "bad",
     "Within target": "good", "Satisfied": "good", "New tickets": "guard"},
    roles={"team_billing": "#0969DA", "team_technical": "#8250DF", "team_accounts": "#1B7C83",
           "team_shipping": "#BC4C00"})

# Series names that come from data (python -m toolkit.color_preflight reads each page's).
TEAM_QUERY = "SELECT DISTINCT team_name FROM marts.demo_ticket_backlog_daily"
AGE_QUERY = "SELECT DISTINCT age_band FROM marts.demo_ticket_age"
