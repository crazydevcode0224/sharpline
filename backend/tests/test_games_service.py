"""
Games service — recent form, head-to-head, attack/defence ratings and power
rankings.

Every upstream call is stubbed out; these tests exercise the pure logic
(team matching, record calculation, rating normalisation, ELO updates,
caching and failure fallbacks).
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from app.services import games_service as gs


# ── Helpers ───────────────────────────────────────────────────────────────────

def _game(home, away, hs, as_, *, complete=100, unixtime=1_700_000_000, date="2026-07-01"):
    winner = home if hs > as_ else (away if as_ > hs else "")
    return {
        "complete": complete,
        "unixtime": unixtime,
        "hteam": home,
        "ateam": away,
        "hscore": hs,
        "ascore": as_,
        "winner": winner,
        "date": date,
    }


@pytest.fixture(autouse=True)
def _clean_cache():
    gs.invalidate()
    yield
    gs.invalidate()


# ── Team matching ─────────────────────────────────────────────────────────────

class TestTeamMatching:
    def test_exact_and_case_insensitive(self):
        assert gs._match_team("Melbourne Storm", "melbourne storm")
        assert gs._match_team("Melbourne Storm", "Melbourne  Storm")

    def test_alias(self):
        # "Roosters" is an alias for Sydney Roosters in the shared alias map
        assert gs._match_team("Roosters", "Sydney Roosters")

    def test_loose_substring(self):
        assert gs._match_team("Parramatta", "Parramatta Eels")
        assert gs._match_team("Parramatta Eels", "Parramatta")

    def test_unrelated_teams_do_not_match(self):
        assert not gs._match_team("Melbourne Storm", "Brisbane Broncos")

    def test_team_played_on_either_side(self):
        g = _game("Sydney Roosters", "Melbourne Storm", 20, 10)
        assert gs._team_played("Sydney Roosters", g)
        assert gs._team_played("Melbourne Storm", g)
        assert not gs._team_played("Brisbane Broncos", g)


# ── Squiggle cache & fetch ────────────────────────────────────────────────────

class TestSquiggleCache:
    def test_cache_miss_when_empty(self):
        assert gs._cache_get("aussierules_afl", 2026) == "MISS"

    def test_cache_hit_within_ttl(self):
        import time

        gs._games_cache[("aussierules_afl", 2026)] = (time.time(), [{"id": 1}])
        assert gs._cache_get("aussierules_afl", 2026) == [{"id": 1}]

    def test_cache_expires(self, monkeypatch):
        import app.services.games_service as mod

        now = 10_000.0 + gs._CACHE_TTL + 1
        monkeypatch.setattr(mod.time, "time", lambda: now)
        gs._games_cache[("aussierules_afl", 2026)] = (10_000.0, [{"id": 1}])
        assert gs._cache_get("aussierules_afl", 2026) == "MISS"

    def test_cache_can_hold_negative_result(self):
        import time

        gs._games_cache[("aussierules_afl", 2025)] = (time.time(), None)
        assert gs._cache_get("aussierules_afl", 2025) is None


class TestFetchSquiggleGames:
    def test_returns_games_list(self, monkeypatch):
        resp = MagicMock()
        resp.is_success = True
        resp.json.return_value = {"games": [{"id": 1}]}
        monkeypatch.setattr(gs.httpx, "get", lambda *a, **k: resp)
        assert gs._fetch_squiggle_games(2026) == [{"id": 1}]

    def test_network_error_returns_none(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("no route")
        monkeypatch.setattr(gs.httpx, "get", boom)
        assert gs._fetch_squiggle_games(2026) is None

    def test_http_error_returns_none(self, monkeypatch):
        resp = MagicMock()
        resp.is_success = False
        resp.status_code = 502
        monkeypatch.setattr(gs.httpx, "get", lambda *a, **k: resp)
        assert gs._fetch_squiggle_games(2026) is None

    def test_bad_json_returns_none(self, monkeypatch):
        resp = MagicMock()
        resp.is_success = True
        resp.json.side_effect = ValueError("not json")
        monkeypatch.setattr(gs.httpx, "get", lambda *a, **k: resp)
        assert gs._fetch_squiggle_games(2026) is None

    def test_missing_games_key_returns_empty(self, monkeypatch):
        resp = MagicMock()
        resp.is_success = True
        resp.json.return_value = {}
        monkeypatch.setattr(gs.httpx, "get", lambda *a, **k: resp)
        assert gs._fetch_squiggle_games(2026) == []

    def test_fetches_once_then_serves_from_cache(self, monkeypatch):
        calls = []

        def fake_fetch(year):
            calls.append(year)
            return [{"id": year}]

        monkeypatch.setattr(gs, "_fetch_squiggle_games", fake_fetch)
        assert gs._squiggle_games_for("aussierules_afl", 2026) == [{"id": 2026}]
        assert gs._squiggle_games_for("aussierules_afl", 2026) == [{"id": 2026}]
        assert calls == [2026]

    def test_negative_result_is_cached_too(self, monkeypatch):
        calls = []

        def fake_fetch(year):
            calls.append(year)
            return None

        monkeypatch.setattr(gs, "_fetch_squiggle_games", fake_fetch)
        assert gs._squiggle_games_for("aussierules_afl", 2026) is None
        assert gs._squiggle_games_for("aussierules_afl", 2026) is None
        assert calls == [2026]


# ── AFL form & H2H ────────────────────────────────────────────────────────────

YEAR = datetime.now(timezone.utc).year


class TestAflForm:
    def test_form_latest_first(self, monkeypatch):
        games = [
            _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=100),
            _game("Brisbane Broncos", "Melbourne Storm", 30, 10, unixtime=300),
            _game("Melbourne Storm", "Brisbane Broncos", 10, 10, unixtime=200),
            _game("Melbourne Storm", "Brisbane Broncos", 5, 10, unixtime=400),
        ]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        # most recent first: 400 L, 300 L (away side), 200 D, 100 W
        assert gs._afl_recent_form("Melbourne Storm", 4) == ["L", "L", "D", "W"]

    def test_ignores_incomplete_games(self, monkeypatch):
        games = [
            _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=100),
            _game("Melbourne Storm", "Brisbane Broncos", 0, 50, complete=40, unixtime=200),
        ]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        assert gs._afl_recent_form("Melbourne Storm", 5) == ["W"]

    def test_falls_back_to_previous_year_when_short(self, monkeypatch):
        this_year = [_game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=500)]
        last_year = [_game("Melbourne Storm", "Brisbane Broncos", 10, 20, unixtime=100)]

        def fake(sport, year):
            return this_year if year == YEAR else last_year

        monkeypatch.setattr(gs, "_squiggle_games_for", fake)
        assert gs._afl_recent_form("Melbourne Storm", 2) == ["W", "L"]

    def test_unknown_team_returns_none(self, monkeypatch):
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: [])
        assert gs._afl_recent_form("Nobody FC", 5) is None

    def test_n_is_respected(self, monkeypatch):
        games = [
            _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=i)
            for i in range(1, 8)
        ]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        assert gs._afl_recent_form("Melbourne Storm", 3) == ["W", "W", "W"]


class TestAflH2H:
    def test_tallies_wins_from_requested_home_perspective(self, monkeypatch):
        games = [
            _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=100),   # home win
            _game("Brisbane Broncos", "Melbourne Storm", 18, 12, unixtime=200),   # away win
            _game("Melbourne Storm", "Brisbane Broncos", 14, 14, unixtime=300),   # draw
        ]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        out = gs._afl_h2h("Melbourne Storm", "Brisbane Broncos", 10)
        assert out["home_wins"] == 1
        assert out["away_wins"] == 1
        assert out["draws"] == 1
        assert out["played"] == 3
        assert out["source"] == "squiggle"
        # latest first: the draw is the most recent
        assert [m["for_home_side"] for m in out["last"]] == ["D", "A", "H"]

    def test_limits_to_n_most_recent(self, monkeypatch):
        games = [
            _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=100 + i)
            for i in range(6)
        ]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        out = gs._afl_h2h("Melbourne Storm", "Brisbane Broncos", 2)
        assert out["played"] == 2
        assert out["home_wins"] == 2

    def test_no_meetings_returns_none(self, monkeypatch):
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: [])
        assert gs._afl_h2h("Melbourne Storm", "Brisbane Broncos", 10) is None

    def test_unmatched_winner_is_skipped(self, monkeypatch):
        g1 = _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=100)
        g2 = _game("Melbourne Storm", "Brisbane Broncos", 20, 10, unixtime=200)
        g2["winner"] = "Gold Coast Titans"  # neither side — skipped
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: [g1, g2] if year == YEAR else [])
        out = gs._afl_h2h("Melbourne Storm", "Brisbane Broncos", 10)
        assert out["played"] == 1


# ── NRL form & H2H ────────────────────────────────────────────────────────────

class TestNrlForm:
    def test_known_team_from_snapshot(self):
        assert gs._nrl_recent_form("Penrith Panthers", 3) == ["W", "L", "W"]

    def test_short_name_resolves_via_alias(self):
        assert gs._nrl_recent_form("Panthers", 2) == ["W", "L"]

    def test_unknown_team_returns_none(self):
        assert gs._nrl_recent_form("Nobody FC", 5) is None

    def test_lookup_nrl_exact_alias_and_partial(self):
        assert gs._lookup_nrl("melbourne storm") == "melbourne storm"
        assert gs._lookup_nrl("Storm") == "melbourne storm"
        assert gs._lookup_nrl("Broncos") == "brisbane broncos"
        assert gs._lookup_nrl("Nobody FC") is None

    def test_matches_nrl_name(self):
        assert gs._matches_nrl_name("Roosters", "Sydney Roosters")
        assert gs._matches_nrl_name("Sydney Roosters", "Roosters")
        assert gs._matches_nrl_name("Melbourne Storm", "Melbourne Storm")
        assert not gs._matches_nrl_name("Melbourne Storm", "Brisbane Broncos")


class TestNrlH2H:
    def _seasons(self, monkeypatch):
        def fake_season(year):
            if year == YEAR:
                return [
                    {"year": YEAR, "round": 5, "home": "Melbourne Storm", "away": "Brisbane Broncos",
                     "hscore": 20, "ascore": 10},
                    {"year": YEAR, "round": 9, "home": "Brisbane Broncos", "away": "Melbourne Storm",
                     "hscore": 22, "ascore": 18},
                    {"year": YEAR, "round": 12, "home": "Melbourne Storm", "away": "Brisbane Broncos",
                     "hscore": 12, "ascore": 12},
                ]
            return None

        import app.adapters.wiki_h2h_nrl as wiki
        monkeypatch.setattr(wiki, "fetch_season", fake_season)

    def test_aggregate_and_perspective(self, monkeypatch):
        self._seasons(monkeypatch)
        out = gs._nrl_h2h("Melbourne Storm", "Brisbane Broncos", 10)
        assert out["home_wins"] == 1
        assert out["away_wins"] == 1
        assert out["draws"] == 1
        assert out["played"] == 3
        assert out["source"] == "wikipedia"
        assert [m["for_home_side"] for m in out["last"]] == ["D", "A", "H"]

    def test_no_matches_returns_none(self, monkeypatch):
        self._seasons(monkeypatch)
        assert gs._nrl_h2h("Penrith Panthers", "Newcastle Knights", 10) is None


class TestPublicDispatch:
    def test_recent_form_dispatch(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_recent_form", lambda team, n: ["W"] * n)
        monkeypatch.setattr(gs, "_nrl_recent_form", lambda team, n: ["L"] * n)
        assert gs.recent_form("X", "aussierules_afl", 2) == ["W", "W"]
        assert gs.recent_form("X", "rugbyleague_nrl", 2) == ["L", "L"]
        assert gs.recent_form("X", "basketball_nba") is None

    def test_h2h_dispatch(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_h2h", lambda h, a, n: {"src": "afl"})
        monkeypatch.setattr(gs, "_nrl_h2h", lambda h, a, n: {"src": "nrl"})
        assert gs.h2h("A", "B", "aussierules_afl") == {"src": "afl"}
        assert gs.h2h("A", "B", "rugby_league_nrl") == {"src": "nrl"}
        assert gs.h2h("A", "B", "soccer_epl") is None

    def test_none_sport_key(self):
        assert gs.recent_form("X", None) is None
        assert gs.h2h("A", "B", "") is None


# ── Ratings ───────────────────────────────────────────────────────────────────

class TestRatings:
    def _games(self):
        # Two teams, two games: Storm score 100 total, Broncos 50 total
        return [
            _game("Melbourne Storm", "Brisbane Broncos", 60, 20, unixtime=1),
            _game("Melbourne Storm", "Brisbane Broncos", 40, 30, unixtime=2),
        ]

    def test_ratings_normalised_around_100(self, monkeypatch):
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: self._games() if year == YEAR else [])
        table = gs._afl_team_ratings()
        assert table is not None
        storm = table["melbourne storm"]
        broncos = table["brisbane broncos"]
        # Four team-innings: Storm 60+40, Broncos 20+30 → league average 37.5
        assert storm["attack_rating"] == pytest.approx(50 / 37.5 * 100, abs=0.1)
        assert broncos["defence_rating"] == pytest.approx((2 * 37.5 - 50) / 37.5 * 100, abs=0.1)
        assert storm["games"] == 2
        assert storm["source"] == "squiggle"

    def test_falls_back_to_previous_season_when_fewer_than_20_games(self, monkeypatch):
        prev = [_game("Melbourne Storm", "Brisbane Broncos", 60, 20, unixtime=i) for i in range(20)]

        def fake(sport, year):
            return [] if year == YEAR else prev

        monkeypatch.setattr(gs, "_squiggle_games_for", fake)
        table = gs._afl_team_ratings()
        assert table is not None
        assert table["melbourne storm"]["games"] == 20

    def test_no_games_returns_none(self, monkeypatch):
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: [])
        assert gs._afl_team_ratings() is None

    def test_team_ratings_afl_lookup_variants(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_team_ratings", lambda: {"melbourne storm": {"attack_rating": 110.0, "defence_rating": 105.0}})
        assert gs.team_ratings("Melbourne Storm", "aussierules_afl")["attack_rating"] == 110.0
        assert gs.team_ratings("Storm", "aussierules_afl")["defence_rating"] == 105.0
        assert gs.team_ratings("Nobody FC", "aussierules_afl") is None

    def test_team_ratings_afl_empty_table(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_team_ratings", lambda: None)
        assert gs.team_ratings("Melbourne Storm", "aussierules_afl") is None

    def test_team_ratings_nrl_snapshot(self):
        r = gs.team_ratings("Storm", "rugbyleague_nrl")
        assert r["attack_rating"] == gs._NRL_RATINGS["melbourne storm"]["attack_rating"]
        assert gs.team_ratings("Nobody FC", "rugbyleague_nrl") is None

    def test_team_ratings_unknown_sport(self):
        assert gs.team_ratings("Melbourne Storm", "basketball_nba") is None

    def test_team_ratings_blank_name(self):
        assert gs.team_ratings("", "aussierules_afl") is None


class TestPowerRankings:
    def test_afl_elo_ordering_and_shape(self, monkeypatch):
        games = []
        ut = 100
        for r in range(12):
            # Storm beat Broncos every time; Broncos beat Titans every time
            games.append(_game("Melbourne Storm", "Brisbane Broncos", 30, 10, unixtime=ut))
            ut += 1
            games.append(_game("Brisbane Broncos", "Gold Coast Titans", 25, 15, unixtime=ut))
            ut += 1
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: games if year == YEAR else [])
        table = gs._afl_power_rankings()
        assert table is not None
        assert table["melbourne storm"]["rank"] == 1
        assert table["gold coast titans"]["rank"] == 3
        assert table["melbourne storm"]["source"] == "elo-squiggle"
        assert table["melbourne storm"]["elo"] > 1500

    def test_afl_power_returns_none_without_games(self, monkeypatch):
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: [])
        assert gs._afl_power_rankings() is None

    def test_afl_power_excludes_stale_teams(self, monkeypatch):
        # Only one completed game, two seasons ago — nobody has played since
        old = [_game("Melbourne Storm", "Brisbane Broncos", 30, 10, date=f"{YEAR - 3}-05-01", unixtime=1)]
        monkeypatch.setattr(gs, "_squiggle_games_for", lambda sport, year: old if year == YEAR else [])
        assert gs._afl_power_rankings() is None

    def test_nrl_power_rankings_sorted(self):
        table = gs._nrl_power_rankings()
        ranks = [v["rank"] for v in table.values()]
        assert sorted(ranks) == list(range(1, len(table) + 1))
        top = max(table.items(), key=lambda kv: -kv[1]["rank"])
        best_score = max(r["attack_rating"] + r["defence_rating"] for r in gs._NRL_RATINGS.values())
        assert gs._NRL_RATINGS[top[0]]["attack_rating"] + gs._NRL_RATINGS[top[0]]["defence_rating"] == best_score

    def test_team_power_afl(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_power_rankings", lambda: {"melbourne storm": {"rank": 1, "elo": 1600.0, "source": "elo-squiggle"}})
        assert gs.team_power("Storm", "aussierules_afl")["rank"] == 1
        assert gs.team_power("Nobody FC", "aussierules_afl") is None

    def test_team_power_afl_no_table(self, monkeypatch):
        monkeypatch.setattr(gs, "_afl_power_rankings", lambda: None)
        assert gs.team_power("Storm", "aussierules_afl") is None

    def test_team_power_nrl(self):
        out = gs.team_power("Melbourne Storm", "rugbyleague_nrl")
        assert out["source"] == "nrl-snapshot"
        assert 1 <= out["rank"] <= len(gs._NRL_RATINGS)
        assert gs.team_power("Nobody FC", "rugbyleague_nrl") is None

    def test_team_power_misc(self):
        assert gs.team_power("", "aussierules_afl") is None
        assert gs.team_power("Storm", "soccer_epl") is None
