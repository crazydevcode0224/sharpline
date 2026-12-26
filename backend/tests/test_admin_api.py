"""
Admin API — lineup CRUD, bookmaker management, model parameters, teams,
system status, demo seeder and the events dropdown.

The in-memory SQLite fixture seeds two sports, four teams, two bookmakers,
a parameter row, an upcoming AFL fixture, a live AFL fixture and an
NRL fixture. Background recompute threads are stubbed.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin
from app.config import settings
from app.db import get_db
from app.models import ApiQuota, Base, Bookmaker, Event, Lineup, ModelOutput, ModelParam, Sport, Team


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    now = datetime.now(tz=timezone.utc)
    db = Session()
    db.add_all([
        Sport(id=1, key="aussierules_afl", title="AFL", in_season=True, is_available=True, poll_priority=1),
        Sport(id=2, key="rugbyleague_nrl", title="NRL", in_season=True, is_available=True, poll_priority=2),
    ])
    db.flush()
    db.add_all([
        Team(id=1, sport_id=1, name="Collingwood Magpies", abbreviation="COL"),
        Team(id=2, sport_id=1, name="Geelong Cats", abbreviation="GEE"),
        Team(id=3, sport_id=1, name="Fremantle Dockers", abbreviation="FRE"),
        Team(id=4, sport_id=1, name="Western Bulldogs", abbreviation="WBD"),
        Team(id=5, sport_id=2, name="Melbourne Storm", abbreviation="MEL"),
    ])
    db.add_all([
        Bookmaker(id=1, key="sportsbet", title="SportsBet", is_enabled=True, is_available=True, display_order=1),
        Bookmaker(id=2, key="tab", title="TAB", is_enabled=True, is_available=True, display_order=2),
    ])
    db.add_all([
        Event(id="ev-afl", sport_id=1, home_team_id=1, away_team_id=2,
              commence_time=now + timedelta(hours=6), status="upcoming"),
        Event(id="ev-afl2", sport_id=1, home_team_id=3, away_team_id=4,
              commence_time=now + timedelta(hours=30), status="upcoming"),
        Event(id="ev-live", sport_id=2, home_team_id=5, away_team_id=5,
              commence_time=now - timedelta(hours=1), status="live"),
        Event(id="ev-far", sport_id=1, home_team_id=1, away_team_id=2,
              commence_time=now + timedelta(days=20), status="upcoming"),
    ])
    db.add(ModelParam(key="aussierules_afl.sigma_margin", value=28.0, sport_key="aussierules_afl"))
    db.add(ApiQuota(provider="theoddsapi", requests_used=42, requests_remaining=900))
    db.add(ModelOutput(id=1, event_id="ev-afl", market="h2h", outcome="Collingwood Magpies",
                       bookmaker_id=1, edge_pct=4.0, is_best=True))
    db.add(Lineup(id=1, event_id="ev-afl", team_id=1, player_name="Auto Player", status="out",
                  source="auto", importance=0.5, confirmed=False))
    db.add(Lineup(id=2, event_id="ev-afl", team_id=2, player_name="Manual Player", status="doubtful",
                  source="manual", importance=0.5, confirmed=False))
    db.commit()
    db.close()

    app = FastAPI()
    app.include_router(admin.router)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    c = TestClient(app)
    c.auth = ("admin", settings.ADMIN_PASSWORD)
    c.Session = Session
    return c


def _bg_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(admin, "_bg_recompute_all", lambda event_ids: calls.append(list(event_ids)))
    return calls


def wait_until(predicate, timeout=2.0):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.01)


# ── Auth ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/admin/lineups", "/admin/bookmakers", "/admin/params", "/admin/teams",
                                  "/admin/system", "/admin/events"])
def test_admin_endpoints_require_password(env, path):
    anon = TestClient(env.app)
    assert anon.get(path).status_code == 401
    assert anon.get(path, auth=("admin", "wrong")).status_code == 401


# ── Lineups CRUD ──────────────────────────────────────────────────────────────

def test_list_lineups_filters(env):
    rows = env.get("/admin/lineups").json()
    assert {r["player_name"] for r in rows} == {"Auto Player", "Manual Player"}
    assert [r["player_name"] for r in env.get("/admin/lineups?event_id=ev-afl&source=manual").json()] == ["Manual Player"]
    assert env.get("/admin/lineups?source=auto").json()[0]["player_name"] == "Auto Player"


def test_create_lineup(env):
    r = env.post("/admin/lineups", json={
        "event_id": "ev-afl", "team_id": 1, "player_name": "Nick Daicos",
        "status": "out", "reason": "Hamstring", "importance": 0.9, "confirmed": True,
    })
    assert r.status_code == 201
    body = r.json()
    assert body["source"] == "manual" and body["player_name"] == "Nick Daicos"
    assert body["confirmed"] is True and body["importance"] == 0.9


def test_create_lineup_validation(env):
    base = {"event_id": "ev-afl", "team_id": 1, "player_name": "X", "status": "out"}
    assert env.post("/admin/lineups", json={**base, "event_id": "nope"}).status_code == 404
    assert env.post("/admin/lineups", json={**base, "team_id": 999}).status_code == 404
    assert env.post("/admin/lineups", json={**base, "status": "injured"}).status_code == 422
    assert env.post("/admin/lineups", json={**base, "importance": 1.5}).status_code == 422


def test_patch_lineup(env):
    r = env.patch("/admin/lineups/2", json={"status": "out", "reason": "Ankle", "importance": 0.8, "confirmed": True})
    assert r.status_code == 200
    assert r.json()["status"] == "out" and r.json()["confirmed"] is True


def test_patch_lineup_errors(env):
    assert env.patch("/admin/lineups/999", json={"status": "out"}).status_code == 404
    # auto entries are read-only through the admin API
    assert env.patch("/admin/lineups/1", json={"status": "out"}).status_code == 403


def test_delete_lineup(env):
    assert env.delete("/admin/lineups/2").status_code == 204
    assert env.delete("/admin/lineups/2").status_code == 404
    assert env.delete("/admin/lineups/1").status_code == 403


def test_clear_event_manual_lineups(env):
    env.post("/admin/lineups", json={"event_id": "ev-afl", "team_id": 1, "player_name": "Second Manual",
                                     "status": "out"})
    assert env.delete("/admin/lineups/event/ev-afl").status_code == 204
    rows = env.get("/admin/lineups?event_id=ev-afl").json()
    assert [r["player_name"] for r in rows] == ["Auto Player"]


# ── Sports ────────────────────────────────────────────────────────────────────

def test_sports_listing_counts_upcoming(env):
    rows = {r["key"]: r for r in env.get("/admin/sports").json()}
    assert rows["aussierules_afl"]["upcoming_games"] == 2  # ev-afl + ev-afl2 (not the 20-day one)
    assert rows["aussierules_afl"]["is_on"] is True


def test_switch_sport_on_off_and_unknown(env):
    off = env.patch("/admin/sports/1", json={"is_on": False})
    assert off.status_code == 200 and off.json()["is_on"] is False
    s = env.Session()
    try:
        sport = s.get(Sport, 1)
        assert sport.is_available is False and sport.in_season is True
    finally:
        s.close()
    on = env.patch("/admin/sports/1", json={"is_on": True})
    assert on.json()["is_on"] is True
    assert env.patch("/admin/sports/99", json={"is_on": True}).status_code == 404


# ── Bookmakers ────────────────────────────────────────────────────────────────

def test_list_bookmakers_ordered(env):
    rows = env.get("/admin/bookmakers").json()
    assert [r["key"] for r in rows] == ["sportsbet", "tab"]


def test_create_bookmaker_and_conflict(env):
    r = env.post("/admin/bookmakers", json={"key": "betr", "title": "Betr", "display_order": 3, "is_sharp": True})
    assert r.status_code == 201
    assert r.json()["key"] == "betr" and r.json()["is_sharp"] is True
    assert env.post("/admin/bookmakers", json={"key": "betr", "title": "Betr"}).status_code == 409


def test_patch_bookmaker(env):
    r = env.patch("/admin/bookmakers/1", json={"is_enabled": False, "devig_weight": 0.5,
                                               "display_order": 9, "color": "#ff0000", "title": "SB"})
    assert r.status_code == 200
    body = r.json()
    assert body["is_enabled"] is False and body["devig_weight"] == 0.5
    assert body["color"] == "#ff0000" and body["title"] == "SB"
    assert env.patch("/admin/bookmakers/999", json={"title": "X"}).status_code == 404


# ── Model params ──────────────────────────────────────────────────────────────

def test_list_and_update_param_triggers_recompute(env, monkeypatch):
    calls = _bg_calls(monkeypatch)
    assert env.get("/admin/params").json()[0]["key"] == "aussierules_afl.sigma_margin"
    r = env.patch("/admin/params/aussierules_afl.sigma_margin", json={"value": 30.5})
    assert r.status_code == 200
    assert "Recomputing" in r.json()["detail"]
    # only events in the next 7 days: ev-afl and ev-afl2 (the live one is in the past)
    wait_until(lambda: len(calls) > 0)
    assert sorted(calls[0]) == ["ev-afl", "ev-afl2"]
    s = env.Session()
    try:
        assert s.get(ModelParam, "aussierules_afl.sigma_margin").value == 30.5
    finally:
        s.close()


def test_update_param_unknown(env):
    assert env.patch("/admin/params/missing", json={"value": 1.0}).status_code == 404


def test_update_param_no_upcoming_events(env, monkeypatch):
    calls = _bg_calls(monkeypatch)
    s = env.Session()
    try:
        s.query(Event).filter(Event.id.in_(["ev-afl", "ev-afl2"])).update({"commence_time": datetime.now(tz=timezone.utc) + timedelta(days=40)})
        s.commit()
    finally:
        s.close()
    r = env.patch("/admin/params/aussierules_afl.sigma_margin", json={"value": 29.0})
    assert r.status_code == 200
    assert "Recomputing 0 events" in r.json()["detail"]


# ── Teams ─────────────────────────────────────────────────────────────────────

def test_list_teams_and_filter(env):
    assert len(env.get("/admin/teams").json()) == 5
    rows = env.get("/admin/teams?sport_key=rugbyleague_nrl").json()
    assert [r["name"] for r in rows] == ["Melbourne Storm"]
    assert env.get("/admin/teams?sport_key=unknown").json() == []


def test_patch_team(env):
    r = env.patch("/admin/teams/1", json={"name": "Collingwood", "abbreviation": "PIE",
                                          "primary_color": "#000000", "secondary_color": "#ffffff",
                                          "logo_url": "https://example.test/logo.png",
                                          "venue_name": "MCG", "venue_lat": -37.82, "venue_lon": 144.98,
                                          "is_indoor": False})
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Collingwood" and body["venue_name"] == "MCG"
    assert body["venue_lat"] == -37.82
    assert env.patch("/admin/teams/999", json={"name": "X"}).status_code == 404


# ── System status & refresh ───────────────────────────────────────────────────

def test_system_status(env):
    body = env.get("/admin/system").json()
    assert body["api_quota"] == {"requests_used": 42, "requests_remaining": 900}
    assert body["upcoming_events"] == 2
    assert body["model_outputs_computed"] == 1
    assert body["governor_mode"] == settings.ODDS_POLL_MODE
    assert body["admin_password_set"] is (settings.ADMIN_PASSWORD != "changeme")


def test_system_status_with_empty_tables(env):
    s = env.Session()
    try:
        s.query(ApiQuota).delete()
        s.commit()
    finally:
        s.close()
    body = env.get("/admin/system").json()
    assert body["api_quota"] == {"requests_used": None, "requests_remaining": None}


def test_force_refresh_dispatches_upcoming(env, monkeypatch):
    calls = _bg_calls(monkeypatch)
    r = env.post("/admin/system/force-refresh")
    assert r.status_code == 200
    wait_until(lambda: len(calls) > 0)
    assert sorted(calls[0]) == ["ev-afl", "ev-afl2"]


def test_seed_demo_lineups_is_idempotent(env):
    # ev-afl is Collingwood vs Geelong — one seeded player (Bailey Smith) is added;
    # ev-afl2 is Fremantle vs Western Bulldogs — two seeded players are added.
    first = env.post("/admin/system/seed-demo-lineups").json()
    # Both seeded fixtures are in the DB window: Collingwood v Geelong (2 players)
    # and Fremantle v Western Bulldogs (2 players); the remaining 4 entries have
    # no matching event in this fixture.
    assert first["added"] == 4
    assert first["skipped_existing"] == 0
    assert first["missing_event_or_team"] == 4
    second = env.post("/admin/system/seed-demo-lineups").json()
    assert second["added"] == 0
    assert second["skipped_existing"] == 4
    rows = env.get("/admin/lineups?event_id=ev-afl").json()
    assert any(r["player_name"] == "Bailey Smith" and r["source"] == "manual" for r in rows)


# ── Events dropdown ───────────────────────────────────────────────────────────

def test_events_dropdown_includes_live_and_excludes_far(env):
    rows = env.get("/admin/events").json()
    ids = [r["id"] for r in rows]
    assert "ev-afl" in ids and "ev-live" in ids
    assert "ev-far" not in ids
    afl = next(r for r in rows if r["id"] == "ev-afl")
    assert afl["sport"] == "aussierules_afl"
    assert afl["home_name"] == "Collingwood Magpies" and afl["home_abbr"] == "COL"
    assert afl["home_team_id"] == 1 and afl["away_team_id"] == 2
    assert afl["commence_time"]


# ── Background helper ─────────────────────────────────────────────────────────

def test_bg_recompute_all_survives_failures(monkeypatch):
    from unittest.mock import MagicMock

    db = MagicMock()
    monkeypatch.setattr("app.db.SessionLocal", lambda: db)
    monkeypatch.setattr("app.services.recompute.recompute_event",
                        lambda d, eid: (_ for _ in ()).throw(RuntimeError("boom")) if eid == "bad" else None)
    admin._bg_recompute_all(["bad", "ok"])  # must not raise
    db.close.assert_called_once()
