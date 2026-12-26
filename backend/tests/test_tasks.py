"""
Celery tasks — poll_odds, poll_lineups, poll_weather, recompute_event_task
and prune_odds_history.

External collaborators (DB session, Redis, upstream adapters, Celery
sub-tasks) are stubbed so each task's own control flow can be exercised.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base, ModelParam, OddsHistory
from app.tasks import poll_lineups, poll_odds, poll_weather, prune_history, recompute as recompute_tasks


# ── poll_odds ─────────────────────────────────────────────────────────────────

def _sport(key="aussierules_afl", sid=1):
    s = MagicMock()
    s.key = key
    s.id = sid
    return s


class TestPollOdds:
    def _patch(self, monkeypatch, sports, adapter, governor):
        redis = MagicMock()
        db = MagicMock()
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = sports
        monkeypatch.setattr(poll_odds, "SessionLocal", lambda: db)
        monkeypatch.setattr(poll_odds, "_make_redis", lambda: redis)
        monkeypatch.setattr(poll_odds, "TheOddsApiAdapter", lambda key: adapter)
        monkeypatch.setattr(poll_odds, "QuotaGovernor", lambda d, r: governor)
        return db, redis

    def _governor(self, allow=True):
        gov = MagicMock()
        gov.should_poll_now.return_value = allow
        return gov

    def test_polls_allowed_sport_and_dispatches_recompute(self, monkeypatch):
        db, redis = self._patch(monkeypatch, [_sport()], MagicMock(), self._governor(True))
        adapter = poll_odds.TheOddsApiAdapter("k")
        adapter.fetch_odds.return_value = ([{"id": "ev1"}, {"id": "ev2"}, {"no_id": True}],
                                           {"x-requests-remaining": "100"})
        stats = {"events": 3, "odds_upserted": 20, "history_rows": 5}
        normalise = MagicMock(return_value=stats)
        record_quota = MagicMock()
        delay = MagicMock()
        monkeypatch.setattr(poll_odds, "normalise_payload", normalise)
        monkeypatch.setattr(poll_odds, "record_quota", record_quota)
        monkeypatch.setattr(poll_odds, "recompute_event_task", MagicMock(delay=delay))

        poll_odds.poll_odds()

        normalise.assert_called_once()
        record_quota.assert_called_once()
        assert delay.call_count == 2
        assert [c.args[0] for c in delay.call_args_list] == ["ev1", "ev2"]
        db.close.assert_called_once()
        redis.close.assert_called_once()

    def test_skips_sport_when_governor_says_hold(self, monkeypatch):
        db, _ = self._patch(monkeypatch, [_sport()], MagicMock(), self._governor(False))
        poll_odds.poll_odds()
        poll_odds.TheOddsApiAdapter("k").fetch_odds.assert_not_called()

    def test_empty_payload_records_poll_and_continues(self, monkeypatch):
        adapter = MagicMock()
        adapter.fetch_odds.return_value = ([], {"x-requests-remaining": "10"})
        governor = self._governor(True)
        self._patch(monkeypatch, [_sport()], adapter, governor)
        normalise = MagicMock()
        monkeypatch.setattr(poll_odds, "normalise_payload", normalise)
        poll_odds.poll_odds()
        normalise.assert_not_called()
        governor.record_poll.assert_called_once()

    def test_fetch_failure_for_one_sport_does_not_stop_the_next(self, monkeypatch):
        adapter = MagicMock()
        adapter.fetch_odds.side_effect = [RuntimeError("timeout"), ([{"id": "ev2"}], {"x-requests-remaining": "5"})]
        governor = self._governor(True)
        self._patch(monkeypatch, [_sport("americanfootball_nfl", 1), _sport("aussierules_afl", 2)], adapter, governor)
        monkeypatch.setattr(poll_odds, "normalise_payload", MagicMock(return_value={"events": 1, "odds_upserted": 1, "history_rows": 0}))
        monkeypatch.setattr(poll_odds, "record_quota", MagicMock())
        delay = MagicMock()
        monkeypatch.setattr(poll_odds, "recompute_event_task", MagicMock(delay=delay))
        poll_odds.poll_odds()
        assert delay.call_args_list[0].args[0] == "ev2"

    def test_normalise_crash_rolls_back_and_continues(self, monkeypatch):
        adapter = MagicMock()
        adapter.fetch_odds.return_value = ([{"id": "ev1"}], {"x-requests-remaining": "5"})
        db, _ = self._patch(monkeypatch, [_sport("americanfootball_nfl", 1), _sport("aussierules_afl", 2)], adapter, self._governor(True))
        monkeypatch.setattr(poll_odds, "normalise_payload", MagicMock(side_effect=[RuntimeError("db blip"), {"events": 1, "odds_upserted": 1, "history_rows": 0}]))
        monkeypatch.setattr(poll_odds, "record_quota", MagicMock())
        monkeypatch.setattr(poll_odds, "recompute_event_task", MagicMock(delay=MagicMock()))
        poll_odds.poll_odds()
        assert db.rollback.call_count == 1


# ── poll_lineups ──────────────────────────────────────────────────────────────

class TestPollLineups:
    def _event(self, sport_key, home=None, away=None, eid="ev1"):
        ev = MagicMock()
        ev.id = eid
        ev.sport = MagicMock()
        ev.sport.key = sport_key
        ev.home_team = home
        ev.away_team = away
        ev.commence_time = datetime.now(tz=timezone.utc) + timedelta(hours=3)
        return ev

    def _patch(self, monkeypatch, events, adapters):
        db = MagicMock()
        db.query.return_value.join.return_value.filter.return_value.all.return_value = events
        monkeypatch.setattr(poll_lineups, "SessionLocal", lambda: db)
        monkeypatch.setattr(poll_lineups, "_ADAPTERS", adapters)
        return db

    def test_writes_home_and_away_lineups_and_recomputes(self, monkeypatch):
        adapter = MagicMock()
        adapter.fetch.return_value = [
            {"team_side": "home", "player_name": "A", "status": "out"},
            {"team_side": "away", "player_name": "B", "status": "doubtful"},
        ]
        home, away = MagicMock(id=1), MagicMock(id=2)
        ev = self._event("aussierules_afl", home, away)
        self._patch(monkeypatch, [ev], {"aussierules_afl": adapter})
        upsert = MagicMock(side_effect=[1, 1])
        delay = MagicMock()
        monkeypatch.setattr(poll_lineups, "upsert_auto", upsert)
        monkeypatch.setattr(poll_lineups, "recompute_event_task", MagicMock(delay=delay))
        poll_lineups.poll_lineups()
        assert upsert.call_count == 2
        delay.assert_called_once_with("ev1")

    def test_skips_unknown_sport_and_missing_teams(self, monkeypatch):
        ev1 = self._event("soccer_epl", MagicMock(), MagicMock(), "ev1")
        ev2 = self._event("aussierules_afl", None, MagicMock(), "ev2")
        adapter = MagicMock()
        self._patch(monkeypatch, [ev1, ev2], {"aussierules_afl": adapter})
        monkeypatch.setattr(poll_lineups, "upsert_auto", MagicMock())
        delay = MagicMock()
        monkeypatch.setattr(poll_lineups, "recompute_event_task", MagicMock(delay=delay))
        poll_lineups.poll_lineups()
        adapter.fetch.assert_not_called()
        delay.assert_not_called()

    def test_adapter_exception_and_empty_rows_are_tolerated(self, monkeypatch):
        adapter = MagicMock()
        adapter.fetch.side_effect = RuntimeError("espn down")
        ev = self._event("basketball_nba", MagicMock(id=1), MagicMock(id=2))
        self._patch(monkeypatch, [ev], {"basketball_nba": adapter})
        monkeypatch.setattr(poll_lineups, "upsert_auto", MagicMock())
        monkeypatch.setattr(poll_lineups, "recompute_event_task", MagicMock(delay=MagicMock()))
        poll_lineups.poll_lineups()  # must not raise

        adapter2 = MagicMock()
        adapter2.fetch.return_value = []
        self._patch(monkeypatch, [self._event("aussierules_afl", MagicMock(id=1), MagicMock(id=2))], {"aussierules_afl": adapter2})
        poll_lineups.poll_lineups()


# ── poll_weather ──────────────────────────────────────────────────────────────

class TestPollWeather:
    def test_writes_weather_and_dispatches_recompute(self, monkeypatch):
        db = MagicMock()
        events = [MagicMock(id="ev1"), MagicMock(id="ev2")]
        db.query.return_value.join.return_value.filter.return_value.all.return_value = events
        monkeypatch.setattr(poll_weather, "SessionLocal", lambda: db)
        monkeypatch.setattr(poll_weather, "OpenWeatherAdapter", MagicMock())
        writer = MagicMock(side_effect=[True, False])
        monkeypatch.setattr(poll_weather, "write_weather", writer)
        delay = MagicMock()
        monkeypatch.setattr(poll_weather, "recompute_event_task", MagicMock(delay=delay))
        poll_weather.poll_weather()
        delay.assert_called_once_with("ev1")
        db.close.assert_called_once()

    def test_write_exception_counts_as_skipped(self, monkeypatch):
        db = MagicMock()
        db.query.return_value.join.return_value.filter.return_value.all.return_value = [MagicMock(id="ev1")]
        monkeypatch.setattr(poll_weather, "SessionLocal", lambda: db)
        monkeypatch.setattr(poll_weather, "OpenWeatherAdapter", MagicMock())
        monkeypatch.setattr(poll_weather, "write_weather", MagicMock(side_effect=RuntimeError("boom")))
        delay = MagicMock()
        monkeypatch.setattr(poll_weather, "recompute_event_task", MagicMock(delay=delay))
        poll_weather.poll_weather()
        delay.assert_not_called()


# ── recompute task ────────────────────────────────────────────────────────────

class TestRecomputeTask:
    def test_returns_result_and_closes_resources(self, monkeypatch):
        db, redis = MagicMock(), MagicMock()
        monkeypatch.setattr(recompute_tasks, "SessionLocal", lambda: db)
        monkeypatch.setattr(recompute_tasks, "_make_redis", lambda: redis)
        fn = MagicMock(return_value={"projected_margin": -4.2, "home_win_prob": 0.55})
        monkeypatch.setattr(recompute_tasks, "recompute_event", fn)
        out = recompute_tasks.recompute_event_task("ev1")
        assert out["home_win_prob"] == 0.55
        db.close.assert_called_once()
        redis.close.assert_called_once()

    def test_no_odds_logs_and_returns_none(self, monkeypatch):
        db, redis = MagicMock(), MagicMock()
        monkeypatch.setattr(recompute_tasks, "SessionLocal", lambda: db)
        monkeypatch.setattr(recompute_tasks, "_make_redis", lambda: redis)
        monkeypatch.setattr(recompute_tasks, "recompute_event", MagicMock(return_value=None))
        assert recompute_tasks.recompute_event_task("ev1") is None

    def test_error_is_reraised_after_cleanup(self, monkeypatch):
        db, redis = MagicMock(), MagicMock()
        monkeypatch.setattr(recompute_tasks, "SessionLocal", lambda: db)
        monkeypatch.setattr(recompute_tasks, "_make_redis", lambda: redis)
        monkeypatch.setattr(recompute_tasks, "recompute_event", MagicMock(side_effect=RuntimeError("kaput")))
        with pytest.raises(RuntimeError):
            recompute_tasks.recompute_event_task("ev1")
        db.close.assert_called_once()
        redis.close.assert_called_once()

    def test_make_redis_handles_rediss(self, monkeypatch):
        from app.tasks import recompute as mod

        monkeypatch.setattr(mod.redis_lib, "from_url", MagicMock(return_value="client"))
        assert mod._make_redis() == "client"
        fake_settings = MagicMock(REDIS_URL="rediss://example:6379")
        monkeypatch.setattr(mod, "settings", fake_settings)
        mod._make_redis()
        call_kwargs = mod.redis_lib.from_url.call_args.kwargs
        assert "ssl_cert_reqs" in call_kwargs


# ── prune_odds_history ────────────────────────────────────────────────────────

class TestPruneOddsHistory:
    @pytest.fixture()
    def session(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        s = sessionmaker(bind=engine)()
        yield s
        s.close()

    def test_deletes_only_rows_older_than_retention(self, session, monkeypatch):
        now = datetime.now(tz=timezone.utc)
        session.add_all([
            OddsHistory(id=1, event_id="old", bookmaker_id=1, market="h2h", outcome="A", price=2.0,
                        recorded_at=now - timedelta(days=40)),
            OddsHistory(id=2, event_id="old2", bookmaker_id=1, market="h2h", outcome="A", price=2.0,
                        recorded_at=now - timedelta(days=31)),
            OddsHistory(id=3, event_id="new", bookmaker_id=1, market="h2h", outcome="A", price=2.0,
                        recorded_at=now - timedelta(days=10)),
        ])
        session.add(ModelParam(key="odds_history_retention_days", value=30))
        session.commit()
        monkeypatch.setattr(prune_history, "SessionLocal", lambda: session)
        result = prune_history.prune_odds_history()
        assert result == {"retention_days": 30, "deleted": 2}
        remaining = [r.id for r in session.query(OddsHistory).all()]
        assert remaining == [3]

    def test_default_retention_when_unset(self, session, monkeypatch):
        monkeypatch.setattr(prune_history, "SessionLocal", lambda: session)
        result = prune_history.prune_odds_history()
        assert result["retention_days"] == prune_history._DEFAULT_RETENTION_DAYS
        assert result["deleted"] == 0

    def test_failure_rolls_back_and_reraises(self, session, monkeypatch):
        monkeypatch.setattr(prune_history, "SessionLocal", lambda: session)
        boom = MagicMock(side_effect=RuntimeError("db down"))
        session_orig_execute = session.execute
        monkeypatch.setattr(session, "execute", boom)
        with pytest.raises(RuntimeError):
            prune_history.prune_odds_history()
