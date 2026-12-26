"""
Bankroll, Kelly staking and settlement — pure maths and the ledger.

Every case here is deterministic; no DB, clock or network is involved.
"""

import pytest

from app.services import bankroll as bk


# ── Core maths ────────────────────────────────────────────────────────────────

class TestCoreMaths:
    def test_implied_probability(self):
        assert bk.implied_probability(2.0) == pytest.approx(0.5)
        assert bk.implied_probability(1.25) == pytest.approx(0.8)

    def test_implied_probability_rejects_bad_prices(self):
        with pytest.raises(ValueError):
            bk.implied_probability(1.0)
        with pytest.raises(ValueError):
            bk.implied_probability(float("nan"))

    def test_edge_pct(self):
        assert bk.edge_pct(0.55, 2.0) == pytest.approx(10.0)
        assert bk.edge_pct(0.5, 1.95) == pytest.approx(-2.5)

    def test_edge_pct_validates_inputs(self):
        with pytest.raises(ValueError):
            bk.edge_pct(0.0, 2.0)
        with pytest.raises(ValueError):
            bk.edge_pct(1.1, 2.0)
        with pytest.raises(ValueError):
            bk.edge_pct(0.5, 1.0)

    def test_kelly_fraction(self):
        # 55% at even money: b = 1, f* = (0.55*1 - 0.45)/1 = 0.10
        assert bk.kelly_fraction(0.55, 2.0) == pytest.approx(0.10)
        # no edge → zero, never negative
        assert bk.kelly_fraction(0.45, 2.0) == 0.0
        # certainty clamps at 1.0
        assert bk.kelly_fraction(1.0, 2.0) == 1.0

    def test_fractional_kelly(self):
        assert bk.fractional_kelly(0.55, 2.0, 0.25) == pytest.approx(0.025)
        assert bk.fractional_kelly(0.55, 2.0) == pytest.approx(0.025)  # default quarter Kelly
        with pytest.raises(ValueError):
            bk.fractional_kelly(0.55, 2.0, 0.0)
        with pytest.raises(ValueError):
            bk.fractional_kelly(0.55, 2.0, 1.5)


class TestRecommendedStake:
    def test_quarter_kelly_stake(self):
        rec = bk.recommended_stake(1000.0, 0.55, 2.0)
        assert rec.approved is True
        assert rec.kelly_full == pytest.approx(0.10)
        assert rec.kelly_applied == pytest.approx(0.025)
        assert rec.stake == pytest.approx(25.0)
        assert rec.fraction_of_bankroll == pytest.approx(0.025)
        assert rec.edge_pct == pytest.approx(10.0)
        assert rec.reason == "ok"

    def test_stake_is_capped_at_max_stake_pct(self):
        # 55% at 2.0 → full Kelly 0.10; quarter Kelly 0.025 → capped at 2%
        rec = bk.recommended_stake(1000.0, 0.55, 2.0, max_stake_pct=0.02)
        assert rec.approved is True
        assert rec.kelly_full == pytest.approx(0.10)
        assert rec.kelly_applied == pytest.approx(0.02)
        assert rec.stake == pytest.approx(20.0)

    def test_edge_below_minimum_is_rejected(self):
        rec = bk.recommended_stake(1000.0, 0.50, 1.95, min_edge_pct=1.0)
        assert rec.approved is False
        assert rec.stake == 0.0
        assert "below minimum" in rec.reason

    def test_implausible_edge_is_rejected(self):
        rec = bk.recommended_stake(1000.0, 0.99, 5.0, max_edge_pct=20.0)
        assert rec.approved is False
        assert "above plausible maximum" in rec.reason

    def test_zero_edge_with_no_minimum_is_rejected_by_zero_kelly(self):
        rec = bk.recommended_stake(1000.0, 0.5, 2.0, min_edge_pct=0.0)
        assert rec.approved is False
        assert "rounds to zero" in rec.reason

    def test_tiny_bankroll_rounds_to_zero_and_is_rejected(self):
        rec = bk.recommended_stake(0.05, 0.55, 2.0)
        assert rec.approved is False
        assert rec.stake == 0.0
        assert "rounds to zero" in rec.reason

    def test_validation(self):
        with pytest.raises(ValueError):
            bk.recommended_stake(0.0, 0.55, 2.0)
        with pytest.raises(ValueError):
            bk.recommended_stake(1000.0, 0.55, 2.0, fraction=0.0)
        with pytest.raises(ValueError):
            bk.recommended_stake(1000.0, 0.55, 2.0, max_stake_pct=0.0)
        with pytest.raises(ValueError):
            bk.recommended_stake(1000.0, 0.55, 2.0, max_stake_pct=1.5)


class TestSettlement:
    def test_won(self):
        assert bk.settle_bet(10.0, 2.5, "won") == 15.0

    def test_lost(self):
        assert bk.settle_bet(10.0, 2.5, "lost") == -10.0

    def test_void(self):
        assert bk.settle_bet(10.0, 2.5, "void") == 0.0

    def test_half_won_and_half_lost(self):
        assert bk.settle_bet(10.0, 2.5, "half_won") == 7.5
        assert bk.settle_bet(10.0, 2.5, "half_lost") == -5.0

    def test_validation(self):
        with pytest.raises(ValueError):
            bk.settle_bet(0.0, 2.5, "won")
        with pytest.raises(ValueError):
            bk.settle_bet(10.0, 1.0, "won")
        with pytest.raises(ValueError):
            bk.settle_bet(10.0, 2.0, "draw")  # type: ignore[arg-type]


# ── Ledger ────────────────────────────────────────────────────────────────────

class TestBankrollLedger:
    def test_starting_balance_validation(self):
        with pytest.raises(ValueError):
            bk.BankrollLedger(0)
        assert bk.BankrollLedger(500).balance == 500.0

    def test_open_bet_moves_stake_into_exposure(self):
        ledger = bk.BankrollLedger(1000.0)
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 50.0, 0.55)
        assert ledger.balance == 1000.0
        assert ledger.open_exposure == 50.0
        assert ledger.available == 950.0
        assert rec.is_open
        assert ledger.open_bets == [rec] and ledger.settled_bets == []

    def test_open_bet_cannot_exceed_available(self):
        ledger = bk.BankrollLedger(1000.0)
        ledger.open_bet("ev1", "h2h", "Home", 2.0, 700.0, 0.55)
        with pytest.raises(ValueError, match="exceeds available"):
            ledger.open_bet("ev2", "h2h", "Home", 2.0, 400.0, 0.55)

    def test_open_bet_validation(self):
        ledger = bk.BankrollLedger(1000.0)
        with pytest.raises(ValueError):
            ledger.open_bet("ev1", "h2h", "Home", 2.0, 0.0, 0.55)
        with pytest.raises(ValueError):
            ledger.open_bet("ev1", "h2h", "Home", 1.0, 10.0, 0.55)
        with pytest.raises(ValueError):
            ledger.open_bet("ev1", "h2h", "Home", 2.0, 10.0, 1.5)
        ledger.open_bet("ev1", "h2h", "Home", 2.0, 10.0, 0.55, bet_id="fixed")
        with pytest.raises(ValueError, match="duplicate"):
            ledger.open_bet("ev1", "h2h", "Home", 2.0, 10.0, 0.55, bet_id="fixed")

    def test_settle_win_updates_balance_and_frees_exposure(self):
        ledger = bk.BankrollLedger(1000.0)
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 50.0, 0.55)
        pnl = ledger.settle_bet(rec.bet_id, "won", closing_price=1.90)
        assert pnl == 50.0
        assert ledger.balance == 1050.0
        assert ledger.open_exposure == 0.0
        assert ledger.available == 1050.0
        assert rec.is_open is False
        assert rec.clv_pct == pytest.approx((2.0 / 1.9 - 1) * 100, abs=1e-6)

    def test_settle_loss(self):
        ledger = bk.BankrollLedger(1000.0)
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 50.0, 0.55)
        assert ledger.settle_bet(rec.bet_id, "lost") == -50.0
        assert ledger.balance == 950.0

    def test_cancel_bet_is_a_void(self):
        ledger = bk.BankrollLedger(1000.0)
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 50.0, 0.55)
        assert ledger.cancel_bet(rec.bet_id) == 0.0
        assert rec.result == "void" and ledger.balance == 1000.0

    def test_settle_errors(self):
        ledger = bk.BankrollLedger(1000.0)
        with pytest.raises(KeyError):
            ledger.settle_bet("missing", "won")
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 50.0, 0.55)
        ledger.settle_bet(rec.bet_id, "lost")
        with pytest.raises(ValueError, match="already settled"):
            ledger.settle_bet(rec.bet_id, "won")
        rec2 = ledger.open_bet("ev2", "h2h", "Away", 2.0, 10.0, 0.55)
        with pytest.raises(ValueError):
            ledger.settle_bet(rec2.bet_id, "won", closing_price=1.0)

    def test_summary_shape_and_values(self):
        ledger = bk.BankrollLedger(1000.0)
        a = ledger.open_bet("ev1", "h2h", "Home", 2.0, 100.0, 0.55)
        b = ledger.open_bet("ev2", "h2h", "Home", 2.5, 100.0, 0.50)
        ledger.settle_bet(a.bet_id, "won", closing_price=1.90)   # +100, CLV +5.26%
        ledger.settle_bet(b.bet_id, "lost", closing_price=2.60)  # -100, CLV -3.85%
        ledger.open_bet("ev3", "totals", "Over", 1.9, 50.0, 0.55)  # still open
        s = ledger.summary()
        assert s["starting_bankroll"] == 1000.0
        assert s["settled_bets"] == 2 and s["open_bets"] == 1
        assert s["total_staked"] == 200.0
        assert s["net_profit"] == 0.0
        assert s["balance"] == 1000.0
        assert s["open_exposure"] == 50.0
        assert s["available"] == 950.0
        assert s["roi_pct"] == 0.0
        assert s["yield_pct"] == 0.0
        assert s["win_rate"] == 0.5
        expected_clv = ((2.0 / 1.9 - 1) + (2.5 / 2.6 - 1)) * 100 / 2
        assert s["avg_clv_pct"] == pytest.approx(expected_clv, abs=0.01)

    def test_summary_without_settled_bets(self):
        ledger = bk.BankrollLedger(500.0)
        ledger.open_bet("ev1", "h2h", "Home", 2.0, 20.0, 0.55)
        s = ledger.summary()
        assert s["yield_pct"] is None
        assert s["win_rate"] is None
        assert s["avg_clv_pct"] is None
        assert s["roi_pct"] == 0.0
        assert s["available"] == 480.0

    def test_clv_none_without_closing_price(self):
        ledger = bk.BankrollLedger(500.0)
        rec = ledger.open_bet("ev1", "h2h", "Home", 2.0, 20.0, 0.55)
        assert rec.clv_pct is None
        rec.closing_price = 0.0  # degenerate value → no CLV rather than a division error
        assert rec.clv_pct is None
