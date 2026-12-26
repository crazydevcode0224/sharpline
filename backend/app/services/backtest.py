"""
Backtesting engine and forecast evaluation.

``run_backtest`` replays a list of historical candidate bets through the same
staking rules the live product uses (:mod:`app.services.bankroll`), producing
an equity curve plus the metrics that actually matter for a betting model:

  * ROI / yield, hit rate
  * maximum drawdown and longest losing streak
  * average edge and average closing-line value (CLV)
  * share of bets that beat the closing price
  * Brier score, log loss and a calibration table for the model's probabilities

Everything is pure and deterministic: no DB, no network, no clock reads.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from app.services import bankroll as bk

# Bins used for the calibration table when the caller doesn't pick a count.
DEFAULT_CALIBRATION_BUCKETS = 5


@dataclass(frozen=True)
class BacktestBet:
    """One historical bet candidate.

    ``won`` is ``True``/``False`` once the event settled, or ``None`` if it
    hasn't (unsettled candidates are counted but skipped from P&L).
    """

    event_id: str
    market: str
    outcome: str
    price: float
    fair_prob: float
    won: bool | None = None
    closing_price: float | None = None


@dataclass(frozen=True)
class BacktestConfig:
    starting_bankroll: float = 1000.0
    kelly_fraction: float = 0.25
    min_edge_pct: float = 1.0
    max_edge_pct: float = 20.0
    max_stake_pct: float = 0.05


@dataclass
class BacktestResult:
    starting_bankroll: float
    final_bankroll: float
    total_bets: int
    settled_bets: int
    skipped: int
    skipped_reasons: dict[str, int]
    total_staked: float
    profit: float
    roi_pct: float
    yield_pct: float | None
    win_rate: float | None
    avg_edge_pct: float | None
    avg_clv_pct: float | None
    beat_close_pct: float | None
    max_drawdown_pct: float
    longest_losing_streak: int
    brier_score: float | None
    log_loss: float | None
    calibration: list[dict] = field(default_factory=list)
    equity_curve: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = dict(self.__dict__)
        out["equity_curve"] = list(self.equity_curve)
        out["calibration"] = list(self.calibration)
        out["skipped_reasons"] = dict(self.skipped_reasons)
        return out


# ── Standalone metrics ────────────────────────────────────────────────────────

def max_drawdown(equity_curve: list[float]) -> float:
    """Largest peak-to-trough decline as a fraction (0..1) of the peak.

    ``[100, 120, 90, 110]`` → 0.25 (120 → 90). An empty or single-point
    curve has no drawdown.
    """
    if not equity_curve:
        return 0.0
    peak = equity_curve[0]
    worst = 0.0
    for value in equity_curve:
        if value > peak:
            peak = value
        if peak > 0:
            dd = (peak - value) / peak
            if dd > worst:
                worst = dd
    return round(worst, 6)


def longest_losing_streak(results: list[bool]) -> int:
    """Longest run of consecutive losses in a settled-results sequence."""
    best = cur = 0
    for won in results:
        if won:
            cur = 0
        else:
            cur += 1
            best = max(best, cur)
    return best


def closing_line_value(price: float, closing_price: float) -> float:
    """CLV in percent: how much better the taken price was than the close."""
    bk._validate_price(price)
    bk._validate_price(closing_price)
    return round((price / closing_price - 1.0) * 100.0, 2)


def _validate_predictions(predictions: list[tuple[float, bool]]) -> None:
    for prob, _outcome in predictions:
        bk._validate_probability(prob)


def brier_score(predictions: list[tuple[float, bool]]) -> float:
    """Mean squared error of probabilities vs binary outcomes (lower is better).

    A coin flip scores 0.25; a perfect forecaster scores 0.
    """
    if not predictions:
        raise ValueError("predictions must not be empty")
    _validate_predictions(predictions)
    return round(
        sum((prob - (1.0 if outcome else 0.0)) ** 2 for prob, outcome in predictions) / len(predictions),
        6,
    )


def log_loss(predictions: list[tuple[float, bool]]) -> float:
    """Mean negative log-likelihood of the forecasted probabilities."""
    if not predictions:
        raise ValueError("predictions must not be empty")
    _validate_predictions(predictions)
    eps = 1e-15
    total = 0.0
    for prob, outcome in predictions:
        p = min(max(prob, eps), 1.0 - eps)
        total += -math.log(p if outcome else 1.0 - p)
    return round(total / len(predictions), 6)


def calibration_table(predictions: list[tuple[float, bool]], buckets: int = DEFAULT_CALIBRATION_BUCKETS) -> list[dict]:
    """Group forecasts into probability bins and compare to actual win rates.

    Returns one row per non-empty bin: ``low``/``high`` bounds, ``count``,
    ``avg_predicted`` and ``actual_rate``. A well-calibrated model has
    ``actual_rate`` close to ``avg_predicted`` in every bin.
    """
    if buckets < 1:
        raise ValueError("buckets must be >= 1")
    _validate_predictions(predictions)
    width = 1.0 / buckets
    rows: list[dict] = []
    for i in range(buckets):
        low = i * width
        high = 1.0 if i == buckets - 1 else (i + 1) * width
        if i == buckets - 1:
            members = [(p, o) for p, o in predictions if low <= p <= high]
        else:
            members = [(p, o) for p, o in predictions if low <= p < high]
        if not members:
            continue
        rows.append({
            "low": round(low, 4),
            "high": round(high, 4),
            "count": len(members),
            "avg_predicted": round(sum(p for p, _ in members) / len(members), 4),
            "actual_rate": round(sum(1 for _, o in members if o) / len(members), 4),
        })
    return rows


# ── Engine ────────────────────────────────────────────────────────────────────

def run_backtest(bets: list[BacktestBet], config: BacktestConfig | None = None) -> BacktestResult:
    """Replay ``bets`` in order and return the full performance report.

    Bets are processed in the order given. A bet is skipped (and why is
    recorded in ``skipped_reasons``) when its edge is outside the configured
    band, it hasn't settled, its price/probability is unusable, or the staking
    rule sizes it at zero.
    """
    cfg = config or BacktestConfig()
    ledger = bk.BankrollLedger(cfg.starting_bankroll)

    skipped: dict[str, int] = {}
    edges: list[float] = []
    clvs: list[float] = []
    results: list[bool] = []
    predictions: list[tuple[float, bool]] = []
    equity_curve: list[dict] = []
    settled = 0

    def _skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for index, bet in enumerate(bets):
        try:
            edge = bk.edge_pct(bet.fair_prob, bet.price)
        except ValueError:
            _skip("invalid_input")
            continue

        if edge < cfg.min_edge_pct:
            _skip("edge_below_min")
            continue
        if edge > cfg.max_edge_pct:
            _skip("edge_above_max")
            continue
        if bet.won is None:
            _skip("unsettled")
            continue

        rec = bk.recommended_stake(
            ledger.available, bet.fair_prob, bet.price,
            fraction=cfg.kelly_fraction, min_edge_pct=cfg.min_edge_pct,
            max_edge_pct=cfg.max_edge_pct, max_stake_pct=cfg.max_stake_pct,
        )
        if not rec.approved or rec.stake <= 0:
            _skip("no_stake")
            continue

        try:
            opened = ledger.open_bet(bet.event_id, bet.market, bet.outcome, bet.price,
                                     rec.stake, bet.fair_prob)
        except ValueError:
            _skip("no_stake")
            continue
        pnl = ledger.settle_bet(opened.bet_id, "won" if bet.won else "lost", closing_price=bet.closing_price)
        settled += 1

        edges.append(round(edge, 4))
        results.append(bool(bet.won))
        predictions.append((bet.fair_prob, bool(bet.won)))
        if bet.closing_price is not None:
            clvs.append(closing_line_value(bet.price, bet.closing_price))

        equity_curve.append({
            "index": index,
            "event_id": bet.event_id,
            "market": bet.market,
            "outcome": bet.outcome,
            "stake": opened.stake,
            "pnl": pnl,
            "balance": ledger.balance,
        })

    total_staked = round(sum(e["stake"] for e in equity_curve), 2)
    profit = ledger.net_profit
    summary = ledger.summary()
    curve = [cfg.starting_bankroll] + [e["balance"] for e in equity_curve]

    return BacktestResult(
        starting_bankroll=cfg.starting_bankroll,
        final_bankroll=ledger.balance,
        total_bets=len(bets),
        settled_bets=settled,
        skipped=sum(skipped.values()),
        skipped_reasons=skipped,
        total_staked=total_staked,
        profit=profit,
        roi_pct=round(profit / cfg.starting_bankroll * 100.0, 2),
        yield_pct=summary["yield_pct"],
        win_rate=summary["win_rate"],
        avg_edge_pct=round(sum(edges) / len(edges), 2) if edges else None,
        avg_clv_pct=round(sum(clvs) / len(clvs), 2) if clvs else None,
        beat_close_pct=round(sum(1 for c in clvs if c > 0) / len(clvs), 4) if clvs else None,
        max_drawdown_pct=round(max_drawdown(curve) * 100.0, 2),
        longest_losing_streak=longest_losing_streak(results),
        brier_score=brier_score(predictions) if predictions else None,
        log_loss=log_loss(predictions) if predictions else None,
        calibration=calibration_table(predictions) if predictions else [],
        equity_curve=equity_curve,
    )
