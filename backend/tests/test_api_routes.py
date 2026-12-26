"""
REST + WebSocket API tests.

Every route is exercised against a real in-memory SQLite database holding a
small seeded fixture (one upcoming AFL event, one live event, bookmakers,
odds, model outputs, weather, lineups and history). Services that reach
outside the process (upstream scrapers, Redis, Celery) are stubbed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import (
    routes_dashboard,
    routes_events,
    routes_games,
    routes_lineups,
    routes_sports,
    routes_standings,
    routes_status,
    ws,
)
from app.config import settings
from app.db import get_db
from app.models import (
    ApiQuota,
    Bookmaker,
    Event,
    Lineup,
    ModelOutput,
    ModelParam,
    ModelSummary,
    Odds,
    OddsHistory,
    Sport,
    Team,
    Weather,
)


# ── Fixture: seeded in-memory database ───────────────────────────────────────

@pytest.fixture()
def env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base = Sport.__table__.metadata
    Base.create_all(engine)
    Session = sessionmaker(bind=engine)

    now = datetime.now(tz=timezone.utc)
    db = Session()

    sport_afl = Sport(id=1, key="aussierules_afl", title="AFL", in_season=True, is_available=True, poll_priority=1)
    sport_nrl = Sport(id=2, key="rugbyleague_nrl", title="NRL", in_season=True, is_available=True, poll_priority=2)
    sport_nba = Sport(id=3, key="basketball_nba", title="NBA", in_season=False, is_available=False, poll_priority=3)
    db.add_all([sport_afl, sport_nrl, sport_nba])
    db.flush()

    home = Team(id=1, sport_id=1, name="Melbourne Storm", abbreviation="MEL", primary_color="#111111")
    away = Team(id=2, sport_id=1, name="Brisbane Broncos", abbreviation="BRI")
    other_home = Team(id=3, sport_id=1, name="Penrith Panthers", abbreviation="PEN")
    other_away = Team(id=4, sport_id=1, name="Sydney Roosters", abbreviation="SYD")
    db.add_all([home, away, other_home, other_away])
    db.flush()

    bm1 = Bookmaker(id=1, key="sportsbet", title="SportsBet", is_enabled=True, is_available=True, devig_weight=1.0)
    bm2 = Bookmaker(id=2, key="tab", title="TAB", is_enabled=True, is_available=True, devig_weight=0.8)
    bm3 = Bookmaker(id=3, key="betr", title="Betr", is_enabled=False, is_available=True)
    db.add_all([bm1, bm2, bm3])

    # Upcoming event with full data
    e1 = Event(id="ev-upcoming", sport_id=1, home_team_id=1, away_team_id=2,
               commence_time=now + timedelta(hours=20), status="upcoming")
    # Live event (started an hour ago) — same sport
    e2 = Event(id="ev-live", sport_id=1, home_team_id=3, away_team_id=4,
               commence_time=now - timedelta(hours=1), status="live")
    # NRL event without teams (TBD) — should never be deduped away
    e3 = Event(id="ev-tbd", sport_id=2, home_team_id=None, away_team_id=None,
               commence_time=now + timedelta(hours=5), status="upcoming")
    # Duplicate fixture: same matchup as e1, 12 hours later, fewer model rows
    e4 = Event(id="ev-dup", sport_id=1, home_team_id=1, away_team_id=2,
               commence_time=now + timedelta(hours=30), status="upcoming")
    # Event beyond the 7-day window (should not appear on dashboard)
    e5 = Event(id="ev-far", sport_id=1, home_team_id=3, away_team_id=4,
               commence_time=now + timedelta(days=12), status="upcoming")
    db.add_all([e1, e2, e3, e4, e5])
    db.flush()

    last_update = now - timedelta(minutes=3)
    db.add_all([
        Odds(id=1, event_id="ev-upcoming", bookmaker_id=1, market="h2h", outcome="Melbourne Storm", price=2.05, last_update=last_update),
        Odds(id=2, event_id="ev-upcoming", bookmaker_id=1, market="h2h", outcome="Brisbane Broncos", price=1.80, last_update=last_update),
        Odds(id=3, event_id="ev-upcoming", bookmaker_id=1, market="spreads", outcome="Melbourne Storm", price=1.91, point=-3.5, last_update=last_update),
        Odds(id=4, event_id="ev-upcoming", bookmaker_id=1, market="totals", outcome="Over", price=1.90, point=40.5, last_update=last_update),
        Odds(id=5, event_id="ev-upcoming", bookmaker_id=2, market="h2h", outcome="Melbourne Storm", price=2.10, last_update=last_update),
        Odds(id=6, event_id="ev-live", bookmaker_id=1, market="h2h", outcome="Penrith Panthers", price=1.70, last_update=last_update),
        Odds(id=7, event_id="ev-live", bookmaker_id=1, market="h2h", outcome="Sydney Roosters", price=2.20, last_update=last_update),
    ])
    db.add_all([
        OddsHistory(id=1, event_id="ev-upcoming", bookmaker_id=1, market="h2h", outcome="Melbourne Storm",
                    price=2.00, recorded_at=now - timedelta(hours=2)),
        OddsHistory(id=2, event_id="ev-upcoming", bookmaker_id=1, market="h2h", outcome="Melbourne Storm",
                    price=2.05, recorded_at=now - timedelta(hours=1)),
        OddsHistory(id=3, event_id="ev-upcoming", bookmaker_id=2, market="h2h", outcome="Brisbane Broncos",
                    price=1.85, recorded_at=now - timedelta(hours=1)),
    ])

    db.add(ModelSummary(event_id="ev-upcoming", home_win_prob=0.55, away_win_prob=0.45, confidence=0.71,
                        projected_margin=-4.2, projected_total=41.0, fair_home_price=1.82,
                        fair_away_price=2.22, rationale="Storm hold a small edge at home.",
                        factors_json={"coverage": 0.5}))
    db.add(ModelParam(key="aussierules_afl.sigma_margin", value=28.0, sport_key="aussierules_afl"))
    db.add(ModelParam(key="budget_monthly", value=20000.0))
    db.add(ApiQuota(provider="theoddsapi", requests_used=100, requests_remaining=14900, last_cost=1))

    db.add_all([
        ModelOutput(id=1, event_id="ev-upcoming", market="h2h", outcome="Melbourne Storm", bookmaker_id=1,
                    fair_price=1.82, book_price=2.05, fair_prob=0.55, edge_pct=12.6, is_best=True),
        ModelOutput(id=2, event_id="ev-upcoming", market="h2h", outcome="Melbourne Storm", bookmaker_id=2,
                    fair_price=1.82, book_price=2.10, fair_prob=0.55, edge_pct=15.4, is_best=False),
        ModelOutput(id=3, event_id="ev-upcoming", market="h2h", outcome="Brisbane Broncos", bookmaker_id=1,
                    fair_price=2.22, book_price=1.80, fair_prob=0.45, edge_pct=-12.0, is_best=False),
        ModelOutput(id=4, event_id="ev-upcoming", market="spreads", outcome="Melbourne Storm", bookmaker_id=1,
                    point=-3.5, fair_price=1.80, book_price=1.91, fair_prob=0.55, edge_pct=6.1, is_best=True),
        ModelOutput(id=5, event_id="ev-upcoming", market="totals", outcome="Over", bookmaker_id=1,
                    point=40.5, fair_price=1.95, book_price=1.90, fair_prob=0.51, edge_pct=-2.6, is_best=False),
        ModelOutput(id=6, event_id="ev-dup", market="h2h", outcome="Melbourne Storm", bookmaker_id=1,
                    fair_price=1.82, book_price=2.05, fair_prob=0.55, edge_pct=12.6, is_best=True),
    ])
    db.add(Weather(event_id="ev-upcoming", temp_c=14.0, wind_kmh=25.0, rain_prob=45.0, humidity=60.0,
                   condition="Cloudy", is_indoor=False))
    db.add(Lineup(id=1, event_id="ev-upcoming", team_id=1, player_name="Jahrome Hughes", status="out",
                  reason="Hamstring", importance=0.8, source="auto", confirmed=True))
    db.commit()
    db.close()

    app = FastAPI()
    for r in (routes_sports.router, routes_games.router, routes_standings.router, routes_status.router,
              routes_events.router, routes_dashboard.router, routes_lineups.router, ws.router):
        app.include_router(r)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    client = TestClient(app)
    client.Session = Session
    return client


# ── Sports & params ───────────────────────────────────────────────────────────

def test_sports_sorted_by_priority(env):
    r = env.get("/api/v1/sports")
    assert r.status_code == 200
    rows = r.json()
    assert [s["key"] for s in rows] == ["aussierules_afl", "rugbyleague_nrl", "basketball_nba"]
    assert rows[2]["is_available"] is False


def test_public_params_flat_map(env):
    r = env.get("/api/v1/params")
    assert r.status_code == 200
    assert r.json()["aussierules_afl.sigma_margin"] == 28.0
    assert r.json()["budget_monthly"] == 20000.0


# ── Dashboard ─────────────────────────────────────────────────────────────────

def test_dashboard_returns_in_window_events_only(env):
    r = env.get("/api/v1/dashboard")
    assert r.status_code == 200
    ids = [e["id"] for e in r.json()["events"]]
    assert "ev-far" not in ids
    assert "ev-upcoming" in ids and "ev-live" in ids and "ev-tbd" in ids
    # Duplicate matchup within 48h collapses to the richer copy
    assert "ev-dup" not in ids


def test_dashboard_event_fields(env):
    r = env.get("/api/v1/dashboard")
    ev = next(e for e in r.json()["events"] if e["id"] == "ev-upcoming")
    assert ev["sport"] == "AFL"
    assert ev["home"]["abbr"] == "MEL"
    assert ev["best_edge_pct"] == 15.4
    assert ev["projected_margin"] == -4.2
    assert ev["home_win_prob"] == 0.55
    assert ev["confidence"] == 0.71
    assert ev["has_weather"] is True and ev["has_lineups"] is True
    assert ev["book_home_spread"] == -3.5
    assert ev["book_total_line"] == 40.5
    assert ev["home_h2h_price"] == 2.10
    assert ev["away_h2h_price"] == 1.80
    assert ev["last_odds_update"] is not None


def test_dashboard_live_event_has_no_best_edge(env):
    ev = next(e for e in env.get("/api/v1/dashboard").json()["events"] if e["id"] == "ev-live")
    assert ev["best_edge_pct"] is None
    assert ev["has_weather"] is False


def test_dashboard_filters_by_sport_and_status(env):
    rows = env.get("/api/v1/dashboard?sport=nrl").json()["events"]
    assert [e["id"] for e in rows] == ["ev-tbd"]
    assert rows[0]["home"]["name"] == "TBD"
    rows = env.get("/api/v1/dashboard?status=live").json()["events"]
    assert [e["id"] for e in rows] == ["ev-live"]


def test_dashboard_filter_matches_title(env):
    rows = env.get("/api/v1/dashboard?sport=AFL").json()["events"]
    assert {e["id"] for e in rows} == {"ev-upcoming", "ev-live"}


def test_dashboard_empty_when_sport_unavailable(env):
    rows = env.get("/api/v1/dashboard?sport=basketball_nba").json()["events"]
    assert rows == []


def test_dedup_keeps_richer_event_from_same_cluster(env):
    from app.api.routes_dashboard import _dedup_events

    s = env.Session()
    try:
        events = s.query(Event).filter(Event.id.in_(["ev-upcoming", "ev-dup"])).all()
        keep = _dedup_events(s, events)
        assert [e.id for e in keep] == ["ev-upcoming"]
        assert _dedup_events(s, []) == []
    finally:
        s.close()


def test_dedup_keeps_events_apart_by_more_than_48h(env):
    from app.api.routes_dashboard import _dedup_events

    s = env.Session()
    try:
        events = s.query(Event).filter(Event.id == "ev-upcoming").all()
        far = Event(id="ev-far-dup", sport_id=1, home_team_id=1, away_team_id=2,
                    commence_time=events[0].commence_time + timedelta(days=5), status="upcoming")
        s.add(far)
        s.commit()
        keep = _dedup_events(s, [events[0], far])
        assert len(keep) == 2
    finally:
        s.close()


# ── Opportunities ─────────────────────────────────────────────────────────────

def test_opportunities_best_row_per_bet(env):
    r = env.get("/api/v1/opportunities")
    assert r.status_code == 200
    body = r.json()
    rows = body["rows"]
    assert body["total_scanned"] > 0
    # Only positive-edge rows, deduped to the best bookmaker per (event, market, outcome)
    top = next(x for x in rows if x["outcome"] == "Melbourne Storm" and x["market"] == "h2h")
    assert top["bookmaker"] == "TAB"
    assert top["edge_pct"] == 15.4
    assert top["event_label"].startswith("Melbourne Storm vs Brisbane Broncos")


def test_opportunities_edge_and_longshot_filters(env):
    r_min = env.get("/api/v1/opportunities?min_edge=14.0")
    assert all(x["edge_pct"] > 14.0 for x in r_min.json()["rows"])
    r_max = env.get("/api/v1/opportunities?max_edge=12.0")
    assert all(x["edge_pct"] <= 12.0 for x in r_max.json()["rows"])
    r_limit = env.get("/api/v1/opportunities?limit=1")
    assert len(r_limit.json()["rows"]) == 1


def test_opportunities_rejects_bad_limit(env):
    assert env.get("/api/v1/opportunities?limit=0").status_code == 422
    assert env.get("/api/v1/opportunities?limit=500").status_code == 422


# ── Event detail & history ────────────────────────────────────────────────────

def test_event_detail_full_payload(env):
    r = env.get("/api/v1/events/ev-upcoming")
    assert r.status_code == 200
    body = r.json()
    assert body["event"]["id"] == "ev-upcoming"
    assert body["event"]["sport"] == "AFL"
    assert body["event"]["home"]["abbr"] == "MEL"
    assert body["model"]["confidence"] == 0.71
    assert body["model"]["factors"] == {"coverage": 0.5}
    # markets sorted by edge desc
    h2h = body["markets"]["h2h"]
    assert [row["edge_pct"] for row in h2h] == [15.4, 12.6, -12.0]
    assert h2h[0]["bookmaker"] == "TAB"
    assert h2h[0]["last_update"] is not None
    assert body["weather"]["temp_c"] == 14.0
    assert body["lineups"][0]["player"] == "Jahrome Hughes"
    assert body["lineups"][0]["team"] == "MEL"


def test_event_detail_404(env):
    assert env.get("/api/v1/events/nope").status_code == 404


def test_event_detail_triggers_recompute_when_no_outputs(env, monkeypatch):
    calls = []

    def fake_recompute(db, event_id):
        calls.append(event_id)
        return None

    monkeypatch.setattr(routes_events, "recompute_event", fake_recompute)
    r = env.get("/api/v1/events/ev-live")
    assert r.status_code == 200
    assert calls == ["ev-live"]
    assert r.json()["model"] is None


def test_event_detail_tbd_teams(env):
    r = env.get("/api/v1/events/ev-tbd")
    assert r.status_code == 200
    assert r.json()["event"]["home"]["name"] == "TBD"
    assert r.json()["markets"] == {}


def test_event_history_filtered(env):
    r = env.get("/api/v1/events/ev-upcoming/history?market=h2h")
    assert r.status_code == 200
    body = r.json()
    assert len(body["history"]) == 3
    assert body["history"][0]["price"] == 2.00
    r = env.get("/api/v1/events/ev-upcoming/history?market=h2h&bookmaker_id=2")
    assert len(r.json()["history"]) == 1
    assert r.json()["bookmaker"] == "TAB"
    r = env.get("/api/v1/events/ev-upcoming/history?market=h2h&outcome=Melbourne%20Storm&bookmaker_id=1")
    assert [x["price"] for x in r.json()["history"]] == [2.00, 2.05]
    r = env.get("/api/v1/events/ev-upcoming/history?market=h2h&bookmaker_id=99")
    assert r.json()["bookmaker"] == "99"
    assert r.json()["history"] == []


def test_event_history_404_for_unknown_event(env):
    assert env.get("/api/v1/events/nope/history?market=h2h").status_code == 404


# ── Games endpoints (services stubbed) ────────────────────────────────────────

def test_form_endpoint(env, monkeypatch):
    monkeypatch.setattr(routes_games, "recent_form", lambda name, sport, n: ["W", "L", "W"])
    r = env.get("/api/v1/form/team/Melbourne%20Storm?sport=aussierules_afl")
    assert r.status_code == 200
    assert r.json() == {"form": ["W", "L", "W"], "source": "squiggle"}
    monkeypatch.setattr(routes_games, "recent_form", lambda name, sport, n: None)
    assert env.get("/api/v1/form/team/Nobody?sport=rugbyleague_nrl").status_code == 404


def test_form_endpoint_nrl_source_and_bounds(env, monkeypatch):
    monkeypatch.setattr(routes_games, "recent_form", lambda name, sport, n: ["W"])
    r = env.get("/api/v1/form/team/Storm?sport=rugbyleague_nrl")
    assert r.json()["source"] == "nrl-snapshot"
    assert env.get("/api/v1/form/team/Storm?sport=rugbyleague_nrl&n=0").status_code == 422
    assert env.get("/api/v1/form/team/Storm?sport=rugbyleague_nrl&n=11").status_code == 422


def test_h2h_endpoint(env, monkeypatch):
    payload = {"home_wins": 2, "away_wins": 1, "draws": 0, "played": 3, "last": [], "source": "squiggle"}
    monkeypatch.setattr(routes_games, "h2h", lambda home, away, sport, n: payload)
    r = env.get("/api/v1/h2h?home=A&away=B&sport=aussierules_afl")
    assert r.status_code == 200 and r.json()["home_wins"] == 2
    monkeypatch.setattr(routes_games, "h2h", lambda home, away, sport, n: None)
    assert env.get("/api/v1/h2h?home=A&away=B&sport=aussierules_afl").status_code == 404
    assert env.get("/api/v1/h2h?home=A&away=B&sport=aussierules_afl&n=21").status_code == 422


def test_ratings_endpoint(env, monkeypatch):
    monkeypatch.setattr(routes_games, "team_ratings", lambda name, sport: {"attack_rating": 101.0, "defence_rating": 99.0})
    r = env.get("/api/v1/ratings/team/Storm?sport=aussierules_afl")
    assert r.status_code == 200 and r.json()["attack_rating"] == 101.0
    monkeypatch.setattr(routes_games, "team_ratings", lambda name, sport: None)
    assert env.get("/api/v1/ratings/team/Nobody?sport=aussierules_afl").status_code == 404


def test_power_endpoint(env, monkeypatch):
    monkeypatch.setattr(routes_games, "team_power", lambda name, sport: {"rank": 3, "elo": 1520.0})
    r = env.get("/api/v1/power/team/Storm?sport=aussierules_afl")
    assert r.status_code == 200 and r.json()["rank"] == 3
    monkeypatch.setattr(routes_games, "team_power", lambda name, sport: None)
    assert env.get("/api/v1/power/team/Nobody?sport=aussierules_afl").status_code == 404


# ── Lineups & standings (services stubbed) ────────────────────────────────────

def test_lineups_endpoint(env, monkeypatch):
    payload = {"home": {"team": "Melbourne Storm", "players": [{"name": "A", "number": 1}]},
               "away": {"team": "Brisbane Broncos", "players": []},
               "source": "nrl.com", "url": "https://example.test"}
    monkeypatch.setattr(routes_lineups, "get_lineups", lambda home, away, sport, when: payload)
    r = env.get("/api/v1/lineups/ev-upcoming")
    assert r.status_code == 200 and r.json()["source"] == "nrl.com"
    monkeypatch.setattr(routes_lineups, "get_lineups", lambda home, away, sport, when: None)
    assert env.get("/api/v1/lineups/ev-upcoming").status_code == 404
    assert env.get("/api/v1/lineups/nope").status_code == 404


def test_standings_endpoints(env, monkeypatch):
    table = {"melbourne storm": {"rank": 1, "wins": 10, "losses": 2, "draws": 0, "played": 12, "points": 40, "source": "squiggle"}}
    monkeypatch.setattr(routes_standings, "get_all", lambda sport: table)
    monkeypatch.setattr(routes_standings, "get_team", lambda name, sport: table["melbourne storm"])
    assert env.get("/api/v1/standings/aussierules_afl").json()["melbourne storm"]["rank"] == 1
    assert env.get("/api/v1/standings/team/Melbourne%20Storm?sport=aussierules_afl").json()["wins"] == 10
    monkeypatch.setattr(routes_standings, "get_all", lambda sport: None)
    assert env.get("/api/v1/standings/aussierules_afl").json() == {}
    monkeypatch.setattr(routes_standings, "get_team", lambda name, sport: None)
    assert env.get("/api/v1/standings/team/Nobody?sport=aussierules_afl").status_code == 404


# ── Status ────────────────────────────────────────────────────────────────────

def test_status_endpoint(env, monkeypatch):
    fake_redis = MagicMock()
    fake_redis.get.return_value = b"2026-12-01T10:00:00+00:00"

    class FakeGovernor:
        def __init__(self, db, redis):
            pass

        def credits_remaining(self):
            return 14900

        def mode(self):
            return "rich"

        def days_until_reset(self):
            return 5.0

        def credits_per_day(self):
            return 2980.0

    monkeypatch.setattr(routes_status, "_make_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(routes_status, "QuotaGovernor", FakeGovernor)
    r = env.get("/api/v1/status")
    assert r.status_code == 200
    body = r.json()
    assert body["credits_remaining"] == 14900
    assert body["mode"] == "rich"
    assert body["last_poll"].startswith("2026-12-01T10:00:00")
    assert body["adapters"]["odds_api"]["healthy"] is True
    fake_redis.close.assert_called_once()


def test_status_survives_bad_redis_value(env, monkeypatch):
    fake_redis = MagicMock()
    fake_redis.get.return_value = b"not-a-date"

    class FakeGovernor:
        def __init__(self, db, redis):
            pass

        def credits_remaining(self):
            return 0

        def mode(self):
            return "lean"

        def days_until_reset(self):
            return 1.0

        def credits_per_day(self):
            return 0.0

    monkeypatch.setattr(routes_status, "_make_sync_redis", lambda: fake_redis)
    monkeypatch.setattr(routes_status, "QuotaGovernor", FakeGovernor)
    r = env.get("/api/v1/status")
    assert r.status_code == 200
    assert r.json()["last_poll"] is None


# ── WebSocket ─────────────────────────────────────────────────────────────────

def test_websocket_ping_pong_and_disconnect(env):
    ws.manager._connections.clear()
    with env.websocket_connect("/ws") as sock:
        sock.send_text("ping")
        assert sock.receive_text() == "pong"
        sock.send_text("hello")  # ignored, loop keeps waiting
        sock.send_text("ping")
        assert sock.receive_text() == "pong"
    assert ws.manager._connections == []


def test_connection_manager_broadcast_and_dead_socket_cleanup():
    async def run():
        manager = ws.ConnectionManager()
        good = MagicMock()
        good.accept = AsyncMock()
        good.send_text = AsyncMock()
        dead = MagicMock()
        dead.accept = AsyncMock()
        dead.send_text = AsyncMock(side_effect=RuntimeError("gone"))
        await manager.connect(good)
        await manager.connect(dead)
        await manager.broadcast('{"type": "model_update"}')
        good.send_text.assert_awaited_once_with('{"type": "model_update"}')
        assert manager._connections == [good]
        manager.disconnect(dead)  # unknown socket is ignored
        manager.disconnect(good)
        assert manager._connections == []

    asyncio.run(run())


def test_redis_listener_broadcasts_and_exits_on_cancel(monkeypatch):
    messages = [
        {"type": "message", "data": b'{"type": "model_update"}'},
        {"type": "message", "data": '{"type": "model_update"}', },
        {"type": "subscribe", "data": 1},
    ]

    class FakePubSub:
        async def subscribe(self, channel):
            self.channel = channel

        async def listen(self):
            for m in messages:
                yield m
            raise asyncio.CancelledError

    class FakeClient:
        def pubsub(self):
            return FakePubSub()

        async def aclose(self):
            pass

    async def fake_from_url(url):
        return FakeClient()

    received = []

    async def fake_broadcast(payload):
        received.append(payload)

    monkeypatch.setattr(ws.aioredis, "from_url", fake_from_url)
    monkeypatch.setattr(ws.manager, "broadcast", fake_broadcast)
    asyncio.run(ws.redis_listener(MagicMock()))
    assert received == ['{"type": "model_update"}', '{"type": "model_update"}']


def test_redis_listener_retries_after_error(monkeypatch):
    state = {"calls": 0, "sleeps": 0}

    class CancelPubSub:
        async def subscribe(self, channel):
            pass

        async def listen(self):
            if False:  # pragma: no cover - makes this an async generator
                yield {}
            raise asyncio.CancelledError

    class FlakyClient:
        def pubsub(self):
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("redis down")
            return CancelPubSub()

        async def aclose(self):
            pass

    async def fake_from_url(url):
        return FlakyClient()

    async def fake_sleep(_):
        state["sleeps"] += 1

    monkeypatch.setattr(ws.aioredis, "from_url", fake_from_url)
    monkeypatch.setattr(ws.asyncio, "sleep", fake_sleep)
    asyncio.run(ws.redis_listener(MagicMock()))
    assert state["sleeps"] == 1
    assert state["calls"] == 2
