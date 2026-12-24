"""Phone alerts: the quiet alarm keeps moving while APEX works, and warnings go out once."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from apex.api.app import create_app
from apex.cli import main as cli
from apex.core.config import Settings, get_settings
from apex.db.models import AuditEvent
from apex.domain.instruments import by_symbol
from apex.domain.market import Timeframe
from apex.execution import store
from apex.marketdata.ingest import ingest_bars
from apex.marketdata.providers.synthetic import SyntheticProvider
from apex.watch import after_night, check, dashboard_reader, ntfy_sender, quiet_deadline
from tests.conftest import utc

TZ = ZoneInfo("Europe/London")
TUE = utc(2026, 1, 6, 12)  # a Tuesday, winter: London is on UTC
TOPIC = "apex-0123456789abcdef"


class World:
    """A pretend dashboard and a pretend ntfy."""

    def __init__(self, tmp_path):
        self.file, self.sent, self.down = tmp_path / "state.json", [], False
        self.jobs = [self.job("prices", "update", TUE), self.job("practice", "paper", TUE)]
        self.acc = {"name": "basket", "status": "running", "consecutive_losses": 0,
                    "limits": {"max_consecutive_losses": 6},
                    "kill_switch": {"engaged": False, "reason": ""}}

    @staticmethod
    def job(name, kind, at, status="ok", errors=()):
        return {"job": name, "type": kind, "status": status, "last_run": at.isoformat(),
                "errors": list(errors)}

    def ran(self, at):
        for j in self.jobs:
            j["last_run"] = at.isoformat()

    def send(self, msg):
        if self.down:
            raise httpx.ConnectError("no network")
        self.sent.append(msg)

    def check(self, now):
        self.sent = []
        self.out = check(lambda p: [self.acc] if p == "/paper/accounts" else self.jobs,
                         self.send, self.file, now=now, tz=TZ)
        return [m["title"] for m in self.sent]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _at(msg):
    return int(msg["delay"])


def test_the_quiet_alarm_is_a_day_after_the_last_run_and_moves_with_it(world):
    assert world.check(TUE + timedelta(minutes=5)) == ["APEX has gone quiet"]
    first = world.sent[0]
    assert _at(first) == (TUE + timedelta(hours=24)).timestamp()
    assert world.check(TUE + timedelta(hours=1)) == []  # no new run: nothing to move
    world.ran(TUE + timedelta(hours=4))
    world.check(TUE + timedelta(hours=5))
    assert _at(world.sent[0]) == (TUE + timedelta(hours=28)).timestamp()
    assert world.sent[0]["sequence_id"] == first["sequence_id"]  # replaces the first


@pytest.mark.parametrize("broken", [
    lambda w: w.jobs.__setitem__(1, w.job("practice", "paper", TUE + timedelta(hours=4), "failed", ["x"])),
    lambda w: w.jobs.__setitem__(0, w.job("prices", "update", TUE + timedelta(hours=4), "partial", ["SPY: x"])),
    lambda w: w.jobs.pop(1),
    lambda w: w.jobs[0].update(last_run=(TUE + timedelta(hours=4)).isoformat()),  # one job stuck
])
def test_apex_not_doing_its_work_leaves_the_alarm_where_it_is(world, broken):
    world.check(TUE)
    broken(world)
    assert world.check(TUE + timedelta(hours=5)) == []


def test_a_job_that_was_renamed_does_not_set_the_alarm_off(world):
    world.jobs.append(world.job("old-name", "update", TUE - timedelta(days=8)))
    assert world.check(TUE) == ["APEX has gone quiet"]


def test_after_an_alarm_it_says_apex_is_back_and_uses_a_new_alarm(world):
    world.check(TUE)
    first = world.sent[0]["sequence_id"]
    back = TUE + timedelta(days=2)
    assert world.check(back) == []  # switched on, but no work done yet
    assert "last did its work" in world.out[0]
    world.ran(back)
    assert world.check(back) == ["APEX has gone quiet", "APEX is running again"]
    assert world.sent[0]["sequence_id"] != first and "delay" not in world.sent[1]
    assert world.check(back + timedelta(hours=1)) == []


def test_night_and_weekend(world):
    assert after_night(TUE, TZ) == TUE
    assert after_night(utc(2026, 1, 6, 23), TZ) == utc(2026, 1, 7, 7)
    assert after_night(utc(2026, 1, 7, 2), TZ) == utc(2026, 1, 7, 7)
    assert after_night(utc(2026, 7, 7, 21), TZ) == utc(2026, 7, 8, 6)  # summer time
    fri = utc(2026, 1, 9, 18)
    assert quiet_deadline(fri, fri, TZ) == utc(2026, 1, 12, 7)  # Saturday -> Monday morning
    early = utc(2026, 1, 9, 7)
    assert quiet_deadline(early, early, TZ) == early + timedelta(hours=71)  # ntfy's limit
    assert quiet_deadline(utc(2026, 1, 11, 12), utc(2026, 1, 11, 12), TZ) == utc(2026, 1, 12, 12)


def test_one_loss_from_a_pause_is_told_once_per_streak(world):
    world.check(TUE)
    world.acc["consecutive_losses"] = 4
    assert world.check(TUE) == []
    world.acc["consecutive_losses"] = 5
    assert world.check(TUE) == ["APEX is one loss from a pause"]
    assert "5 losing trades" in world.sent[0]["message"] and "at 6" in world.sent[0]["message"]
    assert world.check(TUE) == []
    world.acc["consecutive_losses"] = 0  # a win ends the streak
    assert world.check(TUE) == []
    world.acc["consecutive_losses"] = 5
    assert world.check(TUE) == ["APEX is one loss from a pause"]
    world.acc["consecutive_losses"] = 6
    world.acc["kill_switch"] = {"engaged": True, "reason": "6 losing trades in a row"}
    assert world.check(TUE) == ["APEX has paused"]
    assert world.check(TUE) == []


def test_a_halted_account_is_reported_and_night_warnings_wait_until_seven(world):
    world.acc["status"] = "halted"
    night = TUE + timedelta(hours=11)
    assert world.check(night)[0] == "APEX has paused"
    assert _at(world.sent[0]) == utc(2026, 1, 7, 7).timestamp()


def test_a_message_that_did_not_go_out_is_tried_again(world):
    world.acc["consecutive_losses"] = 5
    world.down = True
    with pytest.raises(httpx.ConnectError):
        world.check(TUE)
    world.down = False
    assert world.check(TUE) == ["APEX is one loss from a pause", "APEX has gone quiet"]


def test_ntfy_gets_the_topic_in_the_body_never_in_the_address():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ntfy_sender(client, "https://ntfy.sh", TOPIC)({"title": "t", "message": "m"})
    assert str(seen[0].url) == "https://ntfy.sh/"
    assert json.loads(seen[0].content) == {"topic": TOPIC, "title": "t", "message": "m"}
    with pytest.raises(ValueError):
        ntfy_sender(client, "https://ntfy.sh", "apex")  # easy to guess


def test_it_reads_the_real_dashboard(db_url, session, tmp_path):
    """The pages it relies on, as the API really serves them, with the access token on."""
    ingest_bars(session, SyntheticProvider(), by_symbol()["SPY"], Timeframe.D1,
                utc(2022, 1, 1), utc(2022, 6, 1))
    acc = store.create_account(session, "basket", strategy_key="TF-SMA-001", symbol="SPY",
                               timeframe="1d", source="synthetic")
    acc.consecutive_losses = 5
    for name, kind in (("prices", "update"), ("practice", "paper"), ("copy", "backup")):
        session.add(AuditEvent(at=TUE, actor="scheduler", action=f"schedule.{kind}", target=name,
                               detail={"status": "ok", "every_minutes": 240}))
    session.commit()
    app = create_app(Settings(_env_file=None, database_url=db_url, api_token="s3cret",
                              allowed_hosts=["testserver"]))
    sent = []
    with TestClient(app) as client:
        check(dashboard_reader(client, "http://testserver", "s3cret"), sent.append,
              tmp_path / "s.json", now=TUE + timedelta(hours=1), tz=TZ)
    assert [m["title"] for m in sent] == ["APEX is one loss from a pause", "APEX has gone quiet"]


def test_cli_needs_a_topic_and_never_prints_it(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APEX_NTFY_TOPIC", raising=False)
    get_settings.cache_clear()
    try:
        assert cli(["watch"]) == 2
        monkeypatch.setenv("APEX_NTFY_TOPIC", TOPIC)
        get_settings.cache_clear()
        assert cli(["watch", "--url", "http://127.0.0.1:9"]) == 1  # nothing listens there
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr()
    assert "Phone alerts" in out.err and "check failed" in out.err
    assert TOPIC not in out.out + out.err
