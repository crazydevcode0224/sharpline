"""
Recompute service — reads odds from the DB, runs the model engine, writes
model_outputs + model_summary and publishes an update.

Runs against an in-memory SQLite database with the full schema.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
    Bookmaker,
    Event,
    Lineup,
    ModelOutput,
    ModelParam,
    ModelSummary,
    Odds,
    Sport,
    Team,
    Weather,
)
from app.services import publisher, recompute as rc


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    now = datetime.now(tz=timezone.utc)

    s.add_all([
        Sport(id=1, key="aussierules_afl", title="AFL", in_season=True, is_available=True, poll_priority=1),
        Sport(id=2, key="baseball_mlb", title="MLB", in_season=True, is_available=True, poll_priority=2),
    ])
    s.flush()
    s.add_all([
        Team(id=1, sport_id=1, name="Melbourne Storm", abbreviation="MEL"),
        Team(id=2, sport_id=1, name="Brisbane Broncos", abbreviation="BRI"),
        Team(id=3, sport_id=2, name="New York Yankees", abbreviation="NYY"),
        Team(id=4, sport_id=2, name="Boston Red Sox", abbreviation="BOS"),
    ])
    s.flush()
    s.add_all([
        Bookmaker(id=1, key="sportsbet", title="SportsBet", is_enabled=True, is_available=True, devig_weight=1.0),
        Bookmaker(id=2, key="tab", title="TAB", is_enabled=True, is_available=True, devig_weight=1.0),
        Bookmaker(id=3, key="betr", title="Betr", is_enabled=False, is_available=True, devig_weight=1.0),
    ])
    s.add(Event(id="e1", sport_id=1, home_team_id=1, away_team_id=2,
                commence_time=now + timedelta(hours=5), status="upcoming"))
    s.add(Event(id="e2", sport_id=1, home_team_id=1, away_team_id=2,
                commence_time=now + timedelta(hours=6), status="upcoming"))
    s.add(Event(id="e3", sport_id=2, home_team_id=3, away_team_id=4,
                commence_time=now + timedelta(hours=6), status="upcoming"))
    s.add(Event(id="e4", sport_id=1, home_team_id=None, away_team_id=None,
                commence_time=now + timedelta(hours=7), status="upcoming"))
    s.flush()

    last = now - timedelta(minutes=2)
    rows = []
    oid = 0
    for bm_id, bm_key in ((1, "sportsbet"), (2, "tab")):
        odds = [
            ("h2h", "Melbourne Storm", 1.95 if bm_id == 1 else 1.90, None),
            ("h2h", "Brisbane Broncos", 1.95 if bm_id == 1 else 2.00, None),
            ("spreads", "Melbourne Storm", 1.91, -4.5),
            ("spreads", "Brisbane Broncos", 1.91, 4.5),
            ("totals", "Over", 1.90, 42.5),
            ("totals", "Under", 1.90, 42.5),
        ]
        for market, outcome, price, point in odds:
            oid += 1
            rows.append(Odds(id=oid, event_id="e1", bookmaker_id=bm_id, market=market,
                             outcome=outcome, price=price, point=point, last_update=last))
    # Disabled bookmaker — must be ignored
    rows.append(Odds(id=100, event_id="e1", bookmaker_id=3, market="h2h",
                     outcome="Melbourne Storm", price=3.10, last_update=last))
    # Fixed-line sport (MLB): spreads/totals get no model price
    oid = 200
    for bm_id in (1, 2):
        for market, outcome, price, point in (
            ("h2h", "New York Yankees", 1.70, None),
            ("h2h", "Boston Red Sox", 2.20, None),
            ("spreads", "New York Yankees", 1.91, -1.5),
            ("spreads", "Boston Red Sox", 1.91, 1.5),
            ("totals", "Over", 1.95, 8.5),
            ("totals", "Under", 1.95, 8.5),
        ):
            oid += 1
            rows.append(Odds(id=oid, event_id="e3", bookmaker_id=bm_id, market=market,
                             outcome=outcome, price=price, point=point, last_update=last))
    s.add_all(rows)
    s.add(ModelParam(key="aussierules_afl.sigma_margin", value=28.0, sport_key="aussierules_afl"))
    s.add(ModelParam(key="sigma_total", value=45.0, sport_key=None))
    s.commit()
    yield s
    s.close()


# ── recompute_event ───────────────────────────────────────────────────────────

class TestRecomputeEvent:
    def test_writes_outputs_and_summary(self, db):
        summary = rc.recompute_event(db, "e1")
        assert summary is not None
        assert summary["event_id"] == "e1"
        assert summary["home_win_prob"] == pytest.approx(0.5, abs=0.02)
        assert summary["away_win_prob"] == pytest.approx(0.5, abs=0.02)
        assert summary["projected_margin"] == pytest.approx(-4.5, abs=0.5)
        assert summary["projected_total"] == pytest.approx(42.5, abs=0.5)
        assert summary["fair_home_price"] == pytest.approx(2.0, abs=0.1)
        assert summary["confidence"] is not None
        assert 0.0 <= summary["confidence"] <= 1.0
        assert summary["factors_json"]["bookmaker_count"] == 2
        assert isinstance(summary["rationale"], str) and summary["rationale"]

        outputs = db.query(ModelOutput).filter(ModelOutput.event_id == "e1").all()
        # 2 bookmakers × 6 outcomes, disabled bookmaker excluded
        assert len(outputs) == 12
        assert all(o.bookmaker_id in (1, 2) for o in outputs)
        h2h = [o for o in outputs if o.market == "h2h"]
        assert all(o.fair_price is not None for o in h2h)
        assert sum(1 for o in h2h if o.is_best) == 2  # one best row per outcome
        over = next(o for o in outputs if o.market == "totals" and o.outcome == "Over")
        assert over.fair_price is not None
        assert over.edge_pct == pytest.approx((1.90 / over.fair_price - 1) * 100, abs=0.5)

        stored = db.query(ModelSummary).filter(ModelSummary.event_id == "e1").first()
        assert stored is not None
        assert stored.home_win_prob == summary["home_win_prob"]
        assert stored.factors_json["coverage"] == pytest.approx(2 / 6, abs=0.01)

    def test_second_run_updates_existing_summary(self, db):
        first = rc.recompute_event(db, "e1")
        # Move a price and recompute — must update in place, not duplicate
        row = db.query(Odds).filter(Odds.event_id == "e1", Odds.bookmaker_id == 1,
                                    Odds.market == "h2h", Odds.outcome == "Melbourne Storm").first()
        row.price = 2.20
        db.commit()
        second = rc.recompute_event(db, "e1")
        assert db.query(ModelSummary).filter(ModelSummary.event_id == "e1").count() == 1
        assert first["home_win_prob"] is not None and second["home_win_prob"] is not None
        assert second["home_win_prob"] != pytest.approx(0.5, abs=0.001)
        outputs = db.query(ModelOutput).filter(ModelOutput.event_id == "e1",
                                               ModelOutput.bookmaker_id == 1,
                                               ModelOutput.market == "h2h",
                                               ModelOutput.outcome == "Melbourne Storm").all()
        assert len(outputs) == 1
        assert outputs[0].book_price == 2.20
        assert db.query(ModelOutput).filter(ModelOutput.event_id == "e1").count() == 12

    def test_unknown_event_returns_none(self, db):
        assert rc.recompute_event(db, "missing") is None

    def test_event_without_odds_returns_none(self, db):
        assert rc.recompute_event(db, "e2") is None

    def test_disabled_bookmaker_only_returns_none(self, db):
        db.query(Odds).filter(Odds.event_id == "e1").delete()
        db.add(Odds(id=1, event_id="e1", bookmaker_id=3, market="h2h",
                    outcome="Melbourne Storm", price=3.1, last_update=datetime.now(tz=timezone.utc)))
        db.commit()
        assert rc.recompute_event(db, "e1") is None

    def test_fixed_line_sport_leaves_spreads_unpriced(self, db):
        summary = rc.recompute_event(db, "e3")
        assert summary is not None
        outputs = db.query(ModelOutput).filter(ModelOutput.event_id == "e3").all()
        spreads = [o for o in outputs if o.market in ("spreads", "totals")]
        assert spreads and all(o.fair_price is None and o.edge_pct is None for o in spreads)
        h2h = [o for o in outputs if o.market == "h2h"]
        assert h2h and all(o.fair_price is not None for o in h2h)
        assert summary["projected_margin"] is None
        assert summary["projected_total"] is None

    def test_tbd_teams_multiclass_uses_defaults(self, db):
        # e4 has no teams and no odds → None; add odds for TBD sides
        db.add_all([
            Odds(id=501, event_id="e4", bookmaker_id=1, market="h2h", outcome="Home", price=2.0,
                 last_update=datetime.now(tz=timezone.utc)),
            Odds(id=502, event_id="e4", bookmaker_id=1, market="h2h", outcome="Away", price=1.9,
                 last_update=datetime.now(tz=timezone.utc)),
            Odds(id=503, event_id="e4", bookmaker_id=2, market="h2h", outcome="Home", price=2.05,
                 last_update=datetime.now(tz=timezone.utc)),
            Odds(id=504, event_id="e4", bookmaker_id=2, market="h2h", outcome="Away", price=1.85,
                 last_update=datetime.now(tz=timezone.utc)),
        ])
        db.commit()
        summary = rc.recompute_event(db, "e4")
        assert summary is not None
        # Teams are unknown, so the summary is written without an h2h probability
        assert summary["home_win_prob"] is None
        assert db.query(ModelOutput).filter(ModelOutput.event_id == "e4").count() == 4

    def test_publishes_update_when_redis_supplied(self, db, monkeypatch):
        published = []
        monkeypatch.setattr(publisher, "publish_model_update", lambda r, eid: published.append(eid))
        redis = MagicMock()
        rc.recompute_event(db, "e1", redis_client=redis)
        assert published == ["e1"]

    def test_survives_model_failures(self, db, monkeypatch):
        monkeypatch.setattr(rc, "compute_model_outputs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        monkeypatch.setattr(rc, "compute_projections", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        summary = rc.recompute_event(db, "e1")
        assert summary is not None
        assert summary["projected_margin"] is None
        assert summary["home_win_prob"] is None
        assert db.query(ModelOutput).filter(ModelOutput.event_id == "e1").count() == 0


# ── Confidence & context helpers ──────────────────────────────────────────────

class TestConfidence:
    def test_bounds_and_factor_breakdown(self):
        outputs = [
            {"market": "h2h", "outcome": "Home", "offered_price": 2.0},
            {"market": "h2h", "outcome": "Home", "offered_price": 2.0},
            {"market": "spreads", "outcome": "Home", "offered_price": 1.9},
            {"market": "totals", "outcome": "Over", "offered_price": 1.9},
        ]
        conf, factors = rc._compute_confidence(6, outputs, "Home", 0.62)
        assert factors["coverage"] == 1.0
        assert factors["market_agreement"] == 1.0
        assert factors["probability_split"] == pytest.approx(0.24)
        assert factors["market_completeness"] == 1.0
        assert conf == pytest.approx(1.0 * 0.30 + 1.0 * 0.30 + 0.24 * 0.25 + 1.0 * 0.15)

    def test_disagreeing_books_reduce_agreement(self):
        outputs = [
            {"market": "h2h", "outcome": "Home", "offered_price": 1.8},
            {"market": "h2h", "outcome": "Home", "offered_price": 2.2},
        ]
        conf, factors = rc._compute_confidence(1, outputs, "Home", None)
        # mean 2.0, std 0.2 -> CV 0.1 -> agreement max(0, 1 - 0.1*10) = 0.0
        assert factors["market_agreement"] == 0.0
        assert factors["probability_split"] == 0.0
        assert factors["market_completeness"] == pytest.approx(1 / 3, abs=1e-3)
        assert 0.0 <= conf <= 1.0

    def test_single_book_uses_neutral_agreement(self):
        outputs = [{"market": "h2h", "outcome": "Home", "offered_price": 2.0}]
        conf, factors = rc._compute_confidence(1, outputs, "Home", 0.9)
        assert factors["market_agreement"] == 0.5
        assert factors["market_completeness"] == pytest.approx(1 / 3, abs=1e-3)
        assert conf == pytest.approx((1 / 6) * 0.30 + 0.5 * 0.30 + 0.8 * 0.25 + (1 / 3) * 0.15, abs=1e-6)

    def test_zero_prices_do_not_blow_up(self):
        outputs = [{"market": "h2h", "outcome": "Home", "offered_price": 0.0},
                   {"market": "h2h", "outcome": "Home", "offered_price": 0.0}]
        conf, factors = rc._compute_confidence(2, outputs, "Home", 0.5)
        assert factors["market_agreement"] == 0.0
        assert 0.0 <= conf <= 1.0


class TestContextCollectors:
    def test_weather_indoor(self, db):
        db.add(Weather(event_id="e1", temp_c=21.0, is_indoor=True))
        db.commit()
        ctx, notes = rc._collect_weather_context(db, "e1")
        assert ctx == {"is_indoor": True}
        assert notes == ["indoor venue"]

    def test_weather_outdoor_notes(self, db):
        db.add(Weather(event_id="e1", temp_c=12.0, wind_kmh=25.0, rain_prob=55.0, humidity=70.0,
                       condition="Rain", is_indoor=False))
        db.commit()
        ctx, notes = rc._collect_weather_context(db, "e1")
        assert ctx["temp_c"] == 12.0 and ctx["is_indoor"] is False
        assert "wind 25 km/h" in notes
        assert "rain 55% prob" in notes

    def test_weather_calm_has_no_notes(self, db):
        db.add(Weather(event_id="e1", temp_c=20.0, wind_kmh=5.0, rain_prob=10.0, is_indoor=False))
        db.commit()
        ctx, notes = rc._collect_weather_context(db, "e1")
        assert ctx["wind_kmh"] == 5.0
        assert notes == []

    def test_weather_missing(self, db):
        assert rc._collect_weather_context(db, "e1") == ({}, [])

    def test_lineup_outs_preview(self, db):
        for i, name in enumerate(["A", "B", "C", "D"], start=1):
            db.add(Lineup(id=i, event_id="e1", team_id=1, player_name=name, status="out", importance=0.5))
        db.add(Lineup(id=9, event_id="e1", team_id=1, player_name="E", status="questionable", importance=0.4))
        db.add(Lineup(id=10, event_id="e1", team_id=1, player_name="F", status="playing", importance=0.4))
        db.commit()
        missing, notes = rc._collect_lineup_context(db, "e1")
        assert len(missing) == 5
        assert notes == ["out: A, B, C +1"]

    def test_lineups_doubtful_only(self, db):
        db.add(Lineup(id=1, event_id="e1", team_id=1, player_name="A", status="doubtful", importance=0.5))
        db.commit()
        missing, notes = rc._collect_lineup_context(db, "e1")
        assert len(missing) == 1
        assert notes == ["1 players doubtful"]

    def test_lineups_none(self, db):
        assert rc._collect_lineup_context(db, "e1") == ([], [])


def test_weather_and_lineup_context_written_into_factors(db):
    db.add(Weather(event_id="e1", temp_c=10.0, wind_kmh=30.0, rain_prob=0.0, is_indoor=False))
    db.add(Lineup(id=1, event_id="e1", team_id=1, player_name="Jahrome Hughes", status="out", importance=0.9))
    db.commit()
    summary = rc.recompute_event(db, "e1")
    factors = summary["factors_json"]
    assert factors["weather"]["temp_c"] == 10.0
    assert factors["lineups_missing"][0]["player"] == "Jahrome Hughes"
    assert any("out: Jahrome Hughes" in f for f in [summary["rationale"]])
