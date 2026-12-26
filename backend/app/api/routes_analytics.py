"""
Analytics endpoints — staking calculator, backtest and calibration.

POST /api/v1/analytics/stake        → Kelly-fraction stake for one candidate bet
POST /api/v1/analytics/backtest     → replay a list of historical bets
POST /api/v1/analytics/calibration  → probability calibration + proper scores

These endpoints are pure calculations over the request body: they never touch
the database or an upstream provider, so they can be called from the dashboard
or a notebook without credentials.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import backtest as bt
from app.services import bankroll as bk

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


# ── Schemas ───────────────────────────────────────────────────────────────────

class StakeRequest(BaseModel):
    bankroll: float = Field(..., gt=0, description="Current bankroll in your currency")
    probability: float = Field(..., gt=0, le=1, description="Model probability of the outcome (0..1)")
    price: float = Field(..., ge=1.01, description="Decimal odds offered by the bookmaker")
    fraction: float = Field(bk.DEFAULT_KELLY_FRACTION, gt=0, le=1, description="Kelly fraction to apply")
    min_edge_pct: float = Field(0.0, description="Reject bets whose edge is below this")
    max_stake_pct: float = Field(bk.DEFAULT_MAX_STAKE_PCT, gt=0, le=1, description="Cap on stake / bankroll")


class StakeResponse(BaseModel):
    approved: bool
    stake: float
    fraction_of_bankroll: float
    kelly_full: float
    kelly_applied: float
    edge_pct: float
    reason: str


class BacktestBetIn(BaseModel):
    event_id: str
    market: str
    outcome: str
    price: float = Field(..., ge=1.01)
    fair_prob: float = Field(..., gt=0, le=1)
    won: bool | None = None
    closing_price: float | None = Field(default=None, ge=1.01)


class BacktestRequest(BaseModel):
    bets: list[BacktestBetIn] = Field(..., min_length=1)
    starting_bankroll: float = Field(1000.0, gt=0)
    kelly_fraction: float = Field(0.25, gt=0, le=1)
    min_edge_pct: float = 1.0
    max_edge_pct: float = 20.0
    max_stake_pct: float = Field(0.05, gt=0, le=1)


class PredictionIn(BaseModel):
    probability: float = Field(..., gt=0, le=1)
    outcome: bool


class CalibrationRequest(BaseModel):
    predictions: list[PredictionIn] = Field(..., min_length=1)
    buckets: int = Field(bt.DEFAULT_CALIBRATION_BUCKETS, ge=1, le=20)


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post("/stake", response_model=StakeResponse)
def stake_calculator(body: StakeRequest) -> StakeResponse:
    """Size a single bet with fractional Kelly, capped by max_stake_pct."""
    try:
        rec = bk.recommended_stake(
            body.bankroll, body.probability, body.price,
            fraction=body.fraction, min_edge_pct=body.min_edge_pct,
            max_stake_pct=body.max_stake_pct,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return StakeResponse(**rec.__dict__)


@router.post("/backtest")
def backtest(body: BacktestRequest) -> dict:
    """Replay historical bets through the staking rules and return the report."""
    bets = [
        bt.BacktestBet(
            event_id=b.event_id, market=b.market, outcome=b.outcome, price=b.price,
            fair_prob=b.fair_prob, won=b.won, closing_price=b.closing_price,
        )
        for b in body.bets
    ]
    cfg = bt.BacktestConfig(
        starting_bankroll=body.starting_bankroll, kelly_fraction=body.kelly_fraction,
        min_edge_pct=body.min_edge_pct, max_edge_pct=body.max_edge_pct,
        max_stake_pct=body.max_stake_pct,
    )
    try:
        result = bt.run_backtest(bets, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.to_dict()


@router.post("/calibration")
def calibration(body: CalibrationRequest) -> dict:
    """Brier score, log loss and a calibration table for binary forecasts."""
    pairs = [(p.probability, p.outcome) for p in body.predictions]
    try:
        table = bt.calibration_table(pairs, buckets=body.buckets)
        return {
            "count": len(pairs),
            "brier_score": bt.brier_score(pairs),
            "log_loss": bt.log_loss(pairs),
            "calibration": table,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
