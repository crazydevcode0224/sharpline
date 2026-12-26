"""
Backtest engine and forecast metrics — pure-function tests.
"""

import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import routes_analytics
from app.services import backtest as bt
from app.services import bankroll as bk


def _bet(event="ev1", price=2.0, prob=0.55, won=True, closing=None, market="h2h", outcome="Home"):
    return bt.BacktestBet(event_id=event, market=market, outcome=outcome, price=price,
                          fair_prob=prob, won=won, closing_price=closing)


# ── Standalone metrics ────────────────────────────────────────────────────────

class TestMetrics:
    def test_max_drawdown(self):
        assert bt.max_drawdown([]) == 0.0
        assert bt.max_drawdown([100, 100, 100]) == 0.0
        assert bt.max_drawdown([100, 120, 90, 110]) == pytest.approx(0.25)
        assert bt.max_drawdown([100, 50, 200, 100]) == pytest.approx(0.5)

    def test_longest_losing_streak(self):
        assert bt.longest_losing_streak([]) == 0
        assert bt.longest_losing_streak([True, True]) == 0
        assert bt.longest_losing_streak([False, False, True, False]) == 2
        assert bt.longest_losing_streak([False, True, False, False, False, True]) == 3

    def test_closing_line_value(self):
        assert bt.closing_line_value(2.0, 1.9) == pytest.approx(5.26, abs=0.01)
        assert bt.closing_line_value(1.9, 2.0) == pytest.approx(-5.0, abs=0.01)
        assert bt.closing_line_value(2.0, 2.0) == 0.0
        with pytest.raises(ValueError):
            bt.closing_line_value(1.0, 2.0)

    def test_brier_score(self):
        assert bt.brier_score([(1.0, True), (0.5, False)]) == pytest.approx(0.125)
        assert bt.brier_score([(0.5, True), (0.5, False)]) == 0.25
        assert bt.brier_score([(0.8, True)]) == pytest.approx(0.04)

    def test_brier_score_validation(self):
        with pytest.raises(ValueError):
            bt.brier_score([])
        with pytest.raises(ValueError):
            bt.brier_score([(0.0, True)])

    def test_log_loss(self):
        assert bt.log_loss([(0.5, True), (0.5, False)]) == pytest.approx(math.log(2), abs=1e-6)
        assert bt.log_loss([(0.9, True), (0.8, False)]) == pytest.approx(-(math.log(0.9) + math.log(0.2)) / 2)
        # certain forecasts are clamped so the loss stays finite
        assert math.isfinite(bt.log_loss([(1.0, False)]))
        with pytest.raises(ValueError):
            bt.log_loss([])

    def test_calibration_table(self):
        preds = [(0.1, False), (0.15, False), (0.9, True), (0.95, True), (0.6, True)]
        table = bt.calibration_table(preds, buckets=5)
        assert [row["count"] for row in table] == [2, 1, 2]
        assert table[0]["avg_predicted"] == pytest.approx(0.125)
        assert table[0]["actual_rate"] == 0.0
        assert table[1]["actual_rate"] == 1.0
        assert table[2]["actual_rate"] == 1.0
        assert bt.calibration_table([], buckets=5) == []

    def test_calibration_table_validation(self):
        with pytest.raises(ValueError):
            bt.calibration_table([(0.5, True)], buckets=0)
        with pytest.raises(ValueError):
            bt.calibration_table([(1.5, True)])


# ── Backtest engine ───────────────────────────────────────────────────────────

class TestRunBacktest:
    def test_empty_bet_list(self):
        res = bt.run_backtest([])
        assert res.total_bets == 0 and res.settled_bets == 0
        assert res.final_bankroll == 1000.0
        assert res.profit == 0.0 and res.roi_pct == 0.0
        assert res.win_rate is None and res.yield_pct is None
        assert res.brier_score is None and res.calibration == []
        assert res.equity_curve == []

    def test_single_winning_bet(self):
        res = bt.run_backtest([_bet(price=2.0, prob=0.55, won=True, closing=1.9)])
        # edge 10% → quarter Kelly 2.5% of 1000 = 25 stake, win at 2.0 → +25
        assert res.settled_bets == 1 and res.skipped == 0
        assert res.total_staked == 25.0
        assert res.profit == 25.0
        assert res.final_bankroll == 1025.0
        assert res.roi_pct == 2.5
        assert res.yield_pct == 100.0
        assert res.win_rate == 1.0
        assert res.avg_edge_pct == pytest.approx(10.0)
        assert res.avg_clv_pct == pytest.approx(5.26, abs=0.01)
        assert res.beat_close_pct == 1.0
        assert res.longest_losing_streak == 0
        assert res.max_drawdown_pct == 0.0
        assert res.equity_curve[0]["stake"] == 25.0
        assert res.equity_curve[0]["balance"] == 1025.0
        assert res.brier_score == pytest.approx((0.55 - 1) ** 2, abs=1e-6)
        assert res.log_loss == pytest.approx(-math.log(0.55), abs=1e-6)
        assert res.calibration and res.calibration[0]["count"] == 1

    def test_mixed_bets_skip_rules_and_pnl(self):
        bets = [
            _bet("a", price=2.0, prob=0.55, won=True, closing=1.9),    # settled, +25 on 25
            _bet("b", price=1.95, prob=0.50, won=True),                # edge -2.5% → below min
            _bet("c", price=7.0, prob=0.99, won=False),                # edge 593% → above max
            _bet("d", price=2.0, prob=0.55, won=None),                 # unsettled
            _bet("e", price=2.0, prob=0.55, won=False, closing=1.9),   # settled loss
            _bet("f", price=0.5, prob=0.55, won=True),                 # invalid price → skipped
        ]
        res = bt.run_backtest(bets)
        assert res.total_bets == 6
        assert res.settled_bets == 2
        assert res.skipped == 4
        assert res.skipped_reasons == {
            "edge_below_min": 1, "edge_above_max": 1, "unsettled": 1, "invalid_input": 1,
        }
        # after the win the bankroll is 1025; 2.5% of 1025 = 25.625 → rounded stake
        second_stake = round(1025.0 * 0.025, 2)
        assert res.total_staked == pytest.approx(25.0 + second_stake, abs=0.02)
        assert res.profit == pytest.approx(25.0 - second_stake, abs=0.02)
        assert res.final_bankroll == pytest.approx(1000.0 + res.profit)
        assert res.win_rate == 0.5
        assert res.longest_losing_streak == 1
        # both settled bets were taken at 2.0 against a 1.9 close → both beat the close
        assert res.beat_close_pct == 1.0
        assert res.avg_clv_pct == pytest.approx(5.26, abs=0.01)
        assert len(res.equity_curve) == 2
        assert [e["event_id"] for e in res.equity_curve] == ["a", "e"]

    def test_drawdown_and_losing_streak(self):
        bets = [
            _bet("a", price=2.0, prob=0.55, won=False),
            _bet("b", price=2.0, prob=0.55, won=False),
            _bet("c", price=2.0, prob=0.55, won=False),
            _bet("d", price=2.0, prob=0.55, won=True),
        ]
        res = bt.run_backtest(bets)
        assert res.longest_losing_streak == 3
        assert res.max_drawdown_pct > 0
        assert res.final_bankroll < 1000.0
        assert res.profit < 0 and res.roi_pct < 0

    def test_stake_cap_applies(self):
        res = bt.run_backtest(
            [_bet(price=2.0, prob=0.55, won=True)],
            bt.BacktestConfig(max_stake_pct=0.02),
        )
        assert res.total_staked == 20.0  # 2% of 1000

    def test_custom_config_changes_result(self):
        bet = _bet(price=2.0, prob=0.55, won=True)
        aggressive = bt.run_backtest([bet], bt.BacktestConfig(kelly_fraction=1.0, max_stake_pct=1.0))
        conservative = bt.run_backtest([bet], bt.BacktestConfig(kelly_fraction=0.1))
        assert aggressive.total_staked == 100.0  # full Kelly 10% of 1000
        assert conservative.total_staked == 10.0
        assert aggressive.final_bankroll > conservative.final_bankroll

    def test_zero_stake_is_skipped(self, monkeypatch):
        # Simulate a staking rule that sizes the bet at zero
        calls = iter([
            bk.StakeRecommendation(False, 0.0, 0.0, 0.0, 0.0, 10.0, "rounds to zero"),
            bk.StakeRecommendation(False, 0.0, 0.0, 0.0, 0.0, 10.0, "rounds to zero"),
        ])
        monkeypatch.setattr(bk, "recommended_stake", lambda *a, **k: next(calls))
        res = bt.run_backtest([_bet()])
        assert res.settled_bets == 0
        assert res.skipped_reasons == {"no_stake": 1}

    def test_to_dict_roundtrip(self):
        res = bt.run_backtest([_bet()])
        d = res.to_dict()
        assert d["final_bankroll"] == res.final_bankroll
        assert d["skipped_reasons"] == {}
        assert isinstance(d["equity_curve"], list)


# ── API routes ────────────────────────────────────────────────────────────────

@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(routes_analytics.router)
    return TestClient(app)


class TestAnalyticsApi:
    def test_stake_endpoint_approved(self, client):
        r = client.post("/api/v1/analytics/stake", json={
            "bankroll": 1000, "probability": 0.55, "price": 2.0,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["approved"] is True
        assert body["stake"] == 25.0
        assert body["fraction_of_bankroll"] == pytest.approx(0.025)
        assert body["reason"] == "ok"

    def test_stake_endpoint_rejects_low_edge(self, client):
        r = client.post("/api/v1/analytics/stake", json={
            "bankroll": 1000, "probability": 0.5, "price": 1.95, "min_edge_pct": 1.0,
        })
        assert r.status_code == 200
        assert r.json()["approved"] is False
        assert r.json()["stake"] == 0.0

    def test_stake_endpoint_validation(self, client):
        assert client.post("/api/v1/analytics/stake", json={
            "bankroll": 0, "probability": 0.55, "price": 2.0}).status_code == 422
        assert client.post("/api/v1/analytics/stake", json={
            "bankroll": 1000, "probability": 0.55, "price": 1.0}).status_code == 422
        assert client.post("/api/v1/analytics/stake", json={
            "bankroll": 1000, "probability": 0.55, "price": 2.0, "max_stake_pct": 2}).status_code == 422

    def test_backtest_endpoint(self, client):
        r = client.post("/api/v1/analytics/backtest", json={
            "bets": [
                {"event_id": "e1", "market": "h2h", "outcome": "Home", "price": 2.0,
                 "fair_prob": 0.55, "won": True, "closing_price": 1.9},
                {"event_id": "e2", "market": "h2h", "outcome": "Away", "price": 1.5,
                 "fair_prob": 0.5, "won": False},
            ],
        })
        assert r.status_code == 200
        body = r.json()
        assert body["settled_bets"] == 1
        assert body["skipped"] == 1
        assert body["profit"] == 25.0
        assert body["final_bankroll"] == 1025.0
        assert body["avg_clv_pct"] == pytest.approx(5.26, abs=0.01)
        assert len(body["equity_curve"]) == 1

    def test_backtest_endpoint_validation(self, client):
        assert client.post("/api/v1/analytics/backtest", json={"bets": []}).status_code == 422
        assert client.post("/api/v1/analytics/backtest", json={
            "bets": [{"event_id": "e1", "market": "h2h", "outcome": "Home", "price": 1.0,
                      "fair_prob": 0.55, "won": True}],
        }).status_code == 422

    def test_calibration_endpoint(self, client):
        r = client.post("/api/v1/analytics/calibration", json={
            "predictions": [
                {"probability": 0.9, "outcome": True},
                {"probability": 0.8, "outcome": False},
                {"probability": 0.6, "outcome": True},
            ],
            "buckets": 5,
        })
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 3
        assert body["brier_score"] == pytest.approx((0.01 + 0.64 + 0.16) / 3, abs=1e-6)
        assert body["log_loss"] > 0
        assert len(body["calibration"]) == 2

    def test_calibration_endpoint_validation(self, client):
        assert client.post("/api/v1/analytics/calibration", json={"predictions": []}).status_code == 422
        assert client.post("/api/v1/analytics/calibration", json={
            "predictions": [{"probability": 0.5, "outcome": True}], "buckets": 50,
        }).status_code == 422
