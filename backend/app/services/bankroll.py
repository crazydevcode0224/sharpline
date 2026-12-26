"""
Bankroll management, Kelly staking and settlement.

The maths here is deliberately pure: every function takes numbers and returns
numbers, so the same code can be used by the API, the backtester and ad-hoc
scripts without a database or a network connection.

Units
-----
* Prices are decimal odds (e.g. 1.95). ``price - 1`` is the net profit per
  unit staked.
* Probabilities are 0..1 (not percentages).
* Edges are percentages, e.g. ``+4.2`` means the offered price is 4.2% better
  than fair.
* Stakes are in the same currency as the bankroll, rounded to cents.

Public surface
--------------
  implied_probability(price)                  -> float
  edge_pct(probability, price)               -> float
  kelly_fraction(probability, price)         -> float   (full Kelly, 0..1)
  fractional_kelly(probability, price, frac) -> float
  recommended_stake(bankroll, prob, price, ...) -> StakeRecommendation
  settle_bet(stake, price, result)           -> float   (net profit)
  BankrollLedger                             -> order ledger + P&L summary
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

# ── Tunables ──────────────────────────────────────────────────────────────────

MIN_PRICE = 1.01
MAX_PRICE = 1000.0
DEFAULT_KELLY_FRACTION = 0.25   # quarter Kelly is the usual compromise
DEFAULT_MAX_STAKE_PCT = 0.05    # never more than 5% of the bankroll on one bet
DEFAULT_MIN_EDGE_PCT = 0.0
MAX_EDGE_PCT = 20.0             # above this the feed is usually wrong

BetResult = Literal["won", "lost", "void", "half_won", "half_lost"]
SETTLED_RESULTS: tuple[str, ...] = ("won", "lost", "void", "half_won", "half_lost")


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _validate_price(price: float) -> None:
    if price is None or not isinstance(price, (int, float)) or price != price:
        raise ValueError("price must be a number")
    if price < MIN_PRICE:
        raise ValueError(f"price must be >= {MIN_PRICE} (got {price})")
    if price > MAX_PRICE:
        raise ValueError(f"price must be <= {MAX_PRICE} (got {price})")


def _validate_probability(probability: float) -> None:
    if probability is None or not isinstance(probability, (int, float)) or probability != probability:
        raise ValueError("probability must be a number")
    if not 0.0 < probability <= 1.0:
        raise ValueError(f"probability must be in (0, 1] (got {probability})")


# ── Core maths ────────────────────────────────────────────────────────────────

def implied_probability(price: float) -> float:
    """Convert decimal odds into the implied (break-even) probability."""
    _validate_price(price)
    return 1.0 / price


def edge_pct(probability: float, price: float) -> float:
    """Expected value of one unit staked, as a percentage of the stake.

    ``+5.0`` means a $100 stake returns $105 on average given the model's
    probability is right.
    """
    _validate_probability(probability)
    _validate_price(price)
    return (probability * price - 1.0) * 100.0


def kelly_fraction(probability: float, price: float) -> float:
    """Full Kelly stake as a fraction of bankroll, clamped to [0, 1].

    f* = (b·p − q) / b, where b = price − 1, p = probability, q = 1 − p.
    Returns 0 when there is no edge (negative Kelly).
    """
    _validate_probability(probability)
    _validate_price(price)
    b = price - 1.0
    f = (probability * b - (1.0 - probability)) / b
    return max(0.0, min(1.0, f))


def fractional_kelly(probability: float, price: float, fraction: float = DEFAULT_KELLY_FRACTION) -> float:
    """Kelly scaled by ``fraction`` (e.g. 0.25 = quarter Kelly)."""
    if not 0.0 < fraction <= 1.0:
        raise ValueError(f"fraction must be in (0, 1] (got {fraction})")
    return kelly_fraction(probability, price) * fraction


@dataclass(frozen=True)
class StakeRecommendation:
    """The staking engine's verdict for one candidate bet."""

    approved: bool
    stake: float
    fraction_of_bankroll: float
    kelly_full: float
    kelly_applied: float
    edge_pct: float
    reason: str


def recommended_stake(
    bankroll: float,
    probability: float,
    price: float,
    *,
    fraction: float = DEFAULT_KELLY_FRACTION,
    min_edge_pct: float = DEFAULT_MIN_EDGE_PCT,
    max_edge_pct: float = MAX_EDGE_PCT,
    max_stake_pct: float = DEFAULT_MAX_STAKE_PCT,
    round_to_cents: bool = True,
) -> StakeRecommendation:
    """Size a bet for ``probability`` at ``price`` out of ``bankroll``.

    The bet is rejected (stake 0, approved False) when:
      * the edge is below ``min_edge_pct`` (not enough value), or
      * the edge is above ``max_edge_pct`` (usually a stale/corrupt price), or
      * the resulting stake rounds to zero.

    Otherwise the fractional Kelly stake is capped at ``max_stake_pct`` of the
    bankroll, so a single bad model call can never wipe out the account.
    """
    if bankroll is None or bankroll <= 0:
        raise ValueError("bankroll must be > 0")
    edge = edge_pct(probability, price)
    kelly = kelly_fraction(probability, price)
    applied = kelly * fraction if 0.0 < fraction <= 1.0 else None
    if applied is None:
        raise ValueError(f"fraction must be in (0, 1] (got {fraction})")
    if max_stake_pct <= 0 or max_stake_pct > 1.0:
        raise ValueError(f"max_stake_pct must be in (0, 1] (got {max_stake_pct})")

    capped = min(applied, max_stake_pct)

    if edge < min_edge_pct:
        return StakeRecommendation(False, 0.0, 0.0, kelly, capped, edge,
                                   f"edge {edge:.2f}% below minimum {min_edge_pct:.2f}%")
    if edge > max_edge_pct:
        return StakeRecommendation(False, 0.0, 0.0, kelly, capped, edge,
                                   f"edge {edge:.2f}% above plausible maximum {max_edge_pct:.0f}%")

    raw_stake = bankroll * capped
    stake = round(raw_stake, 2) if round_to_cents else raw_stake
    if stake <= 0:
        return StakeRecommendation(False, 0.0, 0.0, kelly, capped, edge,
                                   "calculated stake rounds to zero")
    # Express the actual fraction after capping/rounding, not the request.
    return StakeRecommendation(True, stake, stake / bankroll, kelly, capped, edge, "ok")


# ── Settlement ────────────────────────────────────────────────────────────────

def settle_bet(stake: float, price: float, result: BetResult) -> float:
    """Return the net profit (negative for a loss) of a settled bet.

    ``half_won`` / ``half_lost`` cover Asian-handicap style half pushes:
    half the stake wins at ``price`` and half is returned.
    """
    if stake <= 0:
        raise ValueError("stake must be > 0")
    _validate_price(price)
    if result not in SETTLED_RESULTS:
        raise ValueError(f"unknown result {result!r}")
    if result == "won":
        return round(stake * (price - 1.0), 2)
    if result == "lost":
        return round(-stake, 2)
    if result == "void":
        return 0.0
    if result == "half_won":
        return round(stake * (price - 1.0) / 2.0, 2)
    return round(-stake / 2.0, 2)  # half_lost


# ── Ledger ────────────────────────────────────────────────────────────────────

@dataclass
class BetRecord:
    """One tracked bet in a :class:`BankrollLedger`."""

    bet_id: str
    event_id: str
    market: str
    outcome: str
    price: float
    stake: float
    probability: float
    placed_at: datetime = field(default_factory=_now)
    result: str = "pending"
    closing_price: float | None = None
    settled_at: datetime | None = None
    pnl: float = 0.0

    @property
    def is_open(self) -> bool:
        return self.result == "pending"

    @property
    def clv_pct(self) -> float | None:
        """Closing line value: how much better the taken price was than the close."""
        if self.closing_price is None or self.closing_price <= 0:
            return None
        return (self.price / self.closing_price - 1.0) * 100.0


class BankrollLedger:
    """Tracks open bets, settles them and reports P&L.

    The balance only changes when a bet is settled. While a bet is open its
    stake is part of ``open_exposure`` and reduces ``available`` so the same
    money can't be staked twice.
    """

    def __init__(self, starting_bankroll: float) -> None:
        if starting_bankroll is None or starting_bankroll <= 0:
            raise ValueError("starting_bankroll must be > 0")
        self.starting_bankroll = float(starting_bankroll)
        self._bets: dict[str, BetRecord] = {}
        self._order: list[str] = []

    # — state ———————————————————————————————————————————————————————————————
    @property
    def bets(self) -> list[BetRecord]:
        return [self._bets[bid] for bid in self._order]

    @property
    def open_bets(self) -> list[BetRecord]:
        return [b for b in self.bets if b.is_open]

    @property
    def settled_bets(self) -> list[BetRecord]:
        return [b for b in self.bets if not b.is_open]

    @property
    def net_profit(self) -> float:
        return round(sum(b.pnl for b in self._bets.values()), 2)

    @property
    def balance(self) -> float:
        return round(self.starting_bankroll + self.net_profit, 2)

    @property
    def open_exposure(self) -> float:
        return round(sum(b.stake for b in self._bets.values() if b.is_open), 2)

    @property
    def available(self) -> float:
        return round(self.balance - self.open_exposure, 2)

    # — mutations ———————————————————————————————————————————————————————————
    def open_bet(
        self,
        event_id: str,
        market: str,
        outcome: str,
        price: float,
        stake: float,
        probability: float,
        *,
        bet_id: str | None = None,
    ) -> BetRecord:
        """Record a new open bet. Raises ValueError if it can't be funded."""
        _validate_price(price)
        _validate_probability(probability)
        if stake is None or stake <= 0:
            raise ValueError("stake must be > 0")
        stake = round(float(stake), 2)
        if stake > self.available + 1e-9:
            raise ValueError(
                f"stake {stake:.2f} exceeds available balance {self.available:.2f}"
            )
        bid = bet_id or uuid.uuid4().hex[:12]
        if bid in self._bets:
            raise ValueError(f"duplicate bet id {bid!r}")
        rec = BetRecord(
            bet_id=bid, event_id=event_id, market=market, outcome=outcome,
            price=float(price), stake=stake, probability=float(probability),
        )
        self._bets[bid] = rec
        self._order.append(bid)
        return rec

    def settle_bet(self, bet_id: str, result: BetResult, closing_price: float | None = None) -> float:
        """Settle an open bet and return its net profit."""
        rec = self._bets.get(bet_id)
        if rec is None:
            raise KeyError(f"unknown bet id {bet_id!r}")
        if not rec.is_open:
            raise ValueError(f"bet {bet_id!r} is already settled ({rec.result})")
        pnl = settle_bet(rec.stake, rec.price, result)
        if closing_price is not None:
            _validate_price(closing_price)
        rec.result = result
        rec.pnl = pnl
        rec.closing_price = closing_price
        rec.settled_at = _now()
        return pnl

    def cancel_bet(self, bet_id: str) -> float:
        """Void an open bet (e.g. the fixture was postponed and the book voided it)."""
        return self.settle_bet(bet_id, "void")

    # — reporting ————————————————————————————————————————————————————————————
    def summary(self) -> dict:
        settled = self.settled_bets
        decided = [b for b in settled if b.result in ("won", "lost", "half_won", "half_lost")]
        staked = round(sum(b.stake for b in settled), 2)
        wins = sum(1 for b in settled if b.result in ("won", "half_won"))
        clv = [b.clv_pct for b in settled if b.clv_pct is not None]
        return {
            "starting_bankroll": self.starting_bankroll,
            "balance": self.balance,
            "open_exposure": self.open_exposure,
            "available": self.available,
            "open_bets": len(self.open_bets),
            "settled_bets": len(settled),
            "total_staked": staked,
            "net_profit": self.net_profit,
            "roi_pct": round(self.net_profit / self.starting_bankroll * 100.0, 2),
            "yield_pct": round(self.net_profit / staked * 100.0, 2) if staked else None,
            "win_rate": round(wins / len(decided), 4) if decided else None,
            "avg_clv_pct": round(sum(clv) / len(clv), 2) if clv else None,
        }
