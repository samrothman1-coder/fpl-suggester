#!/usr/bin/env python3
"""
FPL suggester

- Fetches FPL public API data
- Builds a simple starting XI, captain, bench and transfer suggestions
- Sends the suggestion via Telegram and/or Email

Configure secrets as environment variables (see README).
"""

import os
import sys
import requests
import datetime
from email.mime.text import MIMEText
import smtplib

# Optional Twilio not required for current setup
try:
    from twilio.rest import Client as TwilioClient
except Exception:
    TwilioClient = None

FPL_BASE = "https://fantasy.premierleague.com/api"

TEAM_ID = os.getenv("TEAM_ID")

# Messaging envs
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# Email (SMTP)
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT") or 587)
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
EMAIL_FROM = os.getenv("EMAIL_FROM")
EMAIL_TO = os.getenv("EMAIL_TO")


def fetch_bootstrap():
    r = requests.get(f"{FPL_BASE}/bootstrap-static/")
    r.raise_for_status()
    return r.json()


def fetch_entry_event_picks(entry_id, event):
    r = requests.get(f"{FPL_BASE}/entry/{entry_id}/event/{event}/picks/")
    r.raise_for_status()
    return r.json()


def get_next_event(events):
    for e in events:
        if e.get("is_next"):
            return e
    now = datetime.datetime.utcnow()
    for e in events:
        dt = datetime.datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00"))
        if dt > now:
            return e
    return None


def build_player_maps(bootstrap):
    elements = {el["id"]: el for el in bootstrap["elements"]}
    teams = {t["id"]: t for t in bootstrap["teams"]}
    fixtures = bootstrap["fixtures"]
    fixture_difficulty = {}
    for f in fixtures:
        event = f.get("event")
        if event is None:
            continue
        for side, team_id, diff in (("h", f["team_h"], f.get("team_h_difficulty")),
                                    ("a", f["team_a"], f.get("team_a_difficulty"))):
            if diff is None:
                continue
            fixture_difficulty.setdefault(event, {})[team_id] = diff
    return elements, teams, fixture_difficulty


def difficulty_multiplier(diff):
    return max(0.2, (6 - diff) / 5.0)


def estimate_expected_points(player, event_id, fixture_difficulty_map):
    ppg = float(player.get("points_per_game") or 0.0)
    form = float(player.get("form") or 0.0)
    base = max(ppg, form, 0.5)
    team_id = player["team"]
    diff = fixture_difficulty_map.get(event_id, {}).get(team_id)
    if diff is None:
        mult = 0.9
    else:
        mult = difficulty_multiplier(diff)
    expected = base * mult
    return expected


def recommend_starting_xi(picks, elements_map, fixture_difficulty_map, event_id):
    pos_name = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
    squad = []
    for p in picks:
        el = elements_map[p["element"]]
        exp = estimate_expected_points(el, event_id, fixture_difficulty_map)
        squad.append({
            "id": el["id"],
            "web_name": el["web_name"],
            "position": pos_name[el["element_type"]],
            "expected": round(exp, 2),
            "now_cost": el["now_cost"],
            "points_per_game": el["points_per_game"],
        })
    squad_sorted = sorted(squad, key=lambda x: x["expected"], reverse=True)
    gks = [s for s in squad_sorted if s["position"] == "GK"]
    if not gks:
        raise SystemExit("No GK in squad")
    starting = []
    starting.append(gks[0])
    defs = sorted([s for s in squad_sorted if s["position"] == "DEF"], key=lambda x: x["expected"], reverse=True)
    mids = sorted([s for s in squad_sorted if s["position"] == "MID"], key=lambda x: x["expected"], reverse=True)
    fwds = sorted([s for s in squad_sorted if s["position"] == "FWD"], key=lambda x: x["expected"], reverse=True)
    starting += defs[:3]
    starting += mids[:2]
    starting += fwds[:1]
    chosen_ids = {p["id"] for p in starting}
    for s in squad_sorted:
        if len(starting) >= 11:
            break
        if s["id"] in chosen_ids:
            continue
        starting.append(s)
        chosen_ids.add(s["id"])
    bench = [s for s in squad_sorted if s["id"] not in chosen_ids]
    bench_sorted = sorted(bench, key=lambda x: x["expected"])[:4]
    captain = max(starting, key=lambda x: x["expected"])
    return starting, bench_sorted, captain


def suggest_transfers(starting, bench):
    worst_start = min(starting, key=lambda x: x["expected"])
    suggestions = []
    for b in bench:
        if b["expected"] > worst_start["expected"] + 0.2:
            suggestions.append({"in": b, "out": worst_start})
    return suggestions


def format_message(event_name, event_deadline, starting, bench, captain, transfers):
    lines = []
    lines.append(f"FPL suggestions for {event_name} (deadline {event_deadline} UTC)\n")
    lines.append("Starting XI (expected):")
    for p in sorted(starting, key=lambda x: -x["expected"]):
        cap_mark = " (C)" if p["id"] == captain["id"] else ""
        lines.append(f"- {p['web_name']} {p['position']} — {p['expected']}{cap_mark}")
    lines.append("\nBench (in order):")
    for p in bench:
        lines.append(f"- {p['web_name']} {p['position']} — {p['expected']}")
    lines.append(f"\nCaptain recommendation: {captain['web_name']} — {captain['expected']}")
    if transfers:
        lines.append("\nSuggested transfer(s):")
        for s in transfers:
            lines.append(f"- In: {s['in']['web_name']} ({s['in']['position']} {s['in']['expected']})  Out: {s['out']['web_name']} ({s['out']['position']} {s['out']['expected']})")
    else:
        lines.append("\nNo transfer suggestions based on simple heuristic.")
    return "\n".join(lines)


def send_telegram(msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram not configured; skipping Telegram send")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg})
    if not r.ok:
        print("Telegram send failed:", r.text)


def send_email(msg, subject="FPL suggestions"):
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS and EMAIL_TO and EMAIL_FROM):
        print("SMTP not fully configured; skipping email send")
        return
    message = MIMEText(msg)
    message["Subject"] = subject
    message["From"] = EMAIL_FROM
    message["To"] = EMAIL_TO
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.send_message(message)


def main():
    if not TEAM_ID:
        print("Please set TEAM_ID env var")
        sys.exit(1)
    bs = fetch_bootstrap()
    event = get_next_event(bs["events"])
    if not event:
        print("No upcoming event found")
        sys.exit(1)
    event_id = event["id"]
    event_name = event["name"]
    event_deadline = event["deadline_time"]
    elements_map, teams_map, fixture_difficulty = build_player_maps(bs)
    picks_data = fetch_entry_event_picks(TEAM_ID, event_id)
    picks = picks_data["picks"]
    starting, bench, captain = recommend_starting_xi(picks, elements_map, fixture_difficulty, event_id)
    transfers = suggest_transfers(starting, bench)
    message = format_message(event_name, event_deadline, starting, bench, captain, transfers)
    print(message)
    send_telegram(message)
    send_email(message, subject=f"FPL suggestions for {event_name}")


if __name__ == "__main__":
    main()
