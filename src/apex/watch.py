"""`apex watch`: phone alerts when APEX goes quiet or gets close to a safety pause.

Run it from a timer (hourly is plenty), apart from the dashboard and the scheduler. It only
reads the dashboard's web pages (``GET /scheduler/jobs`` and ``GET /paper/accounts``): it
never opens the database, so it cannot get in the way of a practice run.

Alerts go through ntfy (https://ntfy.sh, free, no account). Two kinds:

- **APEX went quiet.** Each check leaves a message with ntfy that is due 24 hours after
  APEX's last good run, and every later run moves it further away. If APEX stops, or the
  whole computer is off, nothing moves it and ntfy delivers it. The alarm therefore comes from
  outside and needs nothing on this computer to be working.
- **Close to a pause.** An account is one losing trade from its losing-streak limit, or has
  been paused. Sent once per streak or pause.

Nothing is delivered between 22:00 and 07:00, and a "quiet" alarm that would land on a weekend
waits for Monday 07:00 (markets are shut and a computer that is off then is not a fault).

An ntfy topic works like a password: anyone who knows it can read the messages. So it is a
setting (``APEX_NTFY_TOPIC``), it is sent in the request body rather than the address (web
addresses end up in logs), and messages carry no money amounts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

QUIET_AFTER = timedelta(hours=24)
MAX_DELAY = timedelta(hours=71)  # ntfy keeps a scheduled message for at most 3 days
NIGHT_FROM, NIGHT_TO = 22, 7  # local hours
WATCHED = ("update", "paper")  # the jobs that make up a working APEX
REMOVED_AFTER = timedelta(days=7)
TOPIC = re.compile(r"[A-Za-z0-9_-]{20,64}")

Send = Callable[[dict], None]


def after_night(t: datetime, tz: ZoneInfo) -> datetime:
    """``t``, or 07:00 local time if it falls in the night."""
    loc = t.astimezone(tz)
    if NIGHT_TO <= loc.hour < NIGHT_FROM:
        return t
    day = loc.date() + timedelta(days=1 if loc.hour >= NIGHT_FROM else 0)
    return datetime(day.year, day.month, day.day, NIGHT_TO, tzinfo=tz).astimezone(UTC)


def quiet_deadline(last_good: datetime, now: datetime, tz: ZoneInfo) -> datetime:
    """When to raise the alarm if nothing is heard after ``last_good``."""
    due = after_night(last_good + QUIET_AFTER, tz)
    loc = due.astimezone(tz)
    if loc.weekday() >= 5:
        day = loc.date() + timedelta(days=7 - loc.weekday())
        due = datetime(day.year, day.month, day.day, NIGHT_TO, tzinfo=tz).astimezone(UTC)
    return min(due, now + MAX_DELAY)


def last_good_run(jobs: list[dict]) -> tuple[datetime | None, str]:
    """When APEX last did all of its work, or None and the reason it is not doing it."""
    watched = [j for j in jobs if j["type"] in WATCHED]
    if watched:
        # the dashboard lists every job that ever ran; one far behind the others was renamed or
        # taken out of the job file (a job that really stopped set the alarm off days before)
        newest = max(datetime.fromisoformat(j["last_run"]) for j in watched)
        watched = [j for j in watched
                   if newest - datetime.fromisoformat(j["last_run"]) < REMOVED_AFTER]
    if not any(j["type"] == "paper" for j in watched):
        return None, "no practice job has run yet"
    for j in watched:
        # a halted account makes a paper job "partial"; that has its own alert
        if j["status"] == "failed" or (j["type"] == "update" and j["status"] != "ok"):
            why = "; ".join(j.get("errors") or []) or j["status"]
            return None, f"job {j['job']} had a problem: {why}"
    return min(datetime.fromisoformat(j["last_run"]) for j in watched), ""


def account_alert(acc: dict) -> tuple[str, str, str] | None:
    """(kind, title, message) if the account is paused or one losing trade from a pause."""
    name, kill = acc["name"], acc["kill_switch"]
    if kill["engaged"] or acc["status"] != "running":
        why = kill["reason"] if kill["engaged"] else "its records did not match"
        return ("paused", "APEX has paused",
                f"Practice account {name} has stopped trading: {why}. It stays paused until "
                "you decide to restart it.")
    limit, losses = acc["limits"].get("max_consecutive_losses"), acc["consecutive_losses"]
    if limit and losses and losses >= limit - 1:
        return ("near", "APEX is one loss from a pause",
                f"Practice account {name} has had {losses} losing trades in a row. "
                f"It pauses itself at {limit}.")
    return None


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(path)


def check(get: Callable[[str], list[dict]], send: Send, state_file: Path, *,
          now: datetime, tz: ZoneInfo) -> list[str]:
    """One check. Returns what it found, in plain English. State is saved after each message
    that went out, so a failed send is tried again next time and a sent one is not repeated."""
    state, out = load_state(state_file), []

    def deliver(msg: dict) -> None:
        at = after_night(now, tz)
        send(msg if at == now else {**msg, "delay": str(int(at.timestamp()))})

    # Accounts first: a problem with the quiet alarm must not hold up a pause warning.
    told = state.setdefault("told", {})
    for acc in get("/paper/accounts"):
        name, alert = acc["name"], account_alert(acc)
        kind = alert[0] if alert else None
        if alert and told.get(name) != kind:
            deliver({"title": alert[1], "message": alert[2], "priority": 4, "tags": ["warning"]})
            out.append(f"sent: {alert[1]} ({name})")
        if told.get(name) != kind:
            told[name] = kind
            save_state(state_file, state)

    last, why = last_good_run(get("/scheduler/jobs"))
    if last is None or last + QUIET_AFTER <= now:
        out.append("quiet alarm left as it is: "
                   + (why or f"APEX last did its work at {last:%Y-%m-%d %H:%M} UTC"))
        return out
    old = datetime.fromisoformat(state["alarm_at"]) if state.get("alarm_at") else None
    fired = old is not None and old <= now
    if fired:
        # a delivered message can only be updated, which may not make the phone buzz, so the
        # next alarm gets a new id
        state["alarm_no"] = state.get("alarm_no", 0) + 1
    if state.get("last_good") != last.isoformat() or fired:
        due = quiet_deadline(last, now, tz)
        send({"title": "APEX has gone quiet", "priority": 4, "tags": ["rotating_light"],
              "message": f"APEX last ran at {last.astimezone(tz):%H:%M on %a %d %b}. "
                         "Check that the home PC is switched on and connected.",
              "sequence_id": f"apex-quiet-{state.get('alarm_no', 0)}",
              "delay": str(int(due.timestamp()))})
        state.update(alarm_at=due.isoformat(), last_good=last.isoformat())
        save_state(state_file, state)
        if fired:
            deliver({"title": "APEX is running again", "priority": 3,
                     "tags": ["white_check_mark"],
                     "message": "It is back and catching up on anything it missed."})
            out.append("sent: APEX is running again")
    out.append(f"APEX is running; quiet alarm set for {state['alarm_at'][:16]} UTC")
    return out


def ntfy_sender(client: httpx.Client, server: str, topic: str) -> Send:
    if not TOPIC.fullmatch(topic):
        raise ValueError("APEX_NTFY_TOPIC must be 20 to 64 letters, digits, - or _ (it works "
                         "like a password, so make it long and random)")

    def send(msg: dict) -> None:
        r = client.post(server.rstrip("/") + "/", json={"topic": topic, **msg})
        r.raise_for_status()

    return send


def dashboard_reader(client: httpx.Client, url: str, token: str | None = None
                     ) -> Callable[[str], list[dict]]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def get(path: str) -> list[dict]:
        r = client.get(url.rstrip("/") + path, headers=headers)
        r.raise_for_status()
        return r.json()

    return get
