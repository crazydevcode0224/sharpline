"""
Upstream adapters & small services that aren't covered elsewhere:
The Odds API client, nrl.com lineup scraper, Wikipedia NRL H2H + AFL roster
scrapers, standings adapters, standings/lineup services, normalise helpers
and the Redis publisher.

All network access is replaced with fakes; the parsing and fallback logic is
what these tests are pinning down.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.adapters import lineups_nrl, odds_theoddsapi, standings_nrl, standings_squiggle, wiki_h2h_nrl, wiki_rosters_afl
from app.models import ApiQuota, Base, Bookmaker, Event, Odds, OddsHistory, Sport, Team
from app.services import lineups_service, normalise, publisher, standings_service


def _resp(status=200, json_data=None, text="", headers=None, raise_exc=None):
    r = MagicMock()
    r.is_success = status < 400
    r.status_code = status
    r.text = text
    if json_data is not None:
        r.json.return_value = json_data
    else:
        r.json.side_effect = ValueError("no json")
    r.headers = headers or {}
    if raise_exc:
        r.raise_for_status.side_effect = raise_exc
    return r


# ── The Odds API adapter ──────────────────────────────────────────────────────

class TestOddsApiAdapter:
    def test_fetch_odds_returns_payload_and_quota(self, monkeypatch):
        resp = _resp(200, [{"id": "e1"}], headers={
            "x-requests-remaining": "499", "x-requests-used": "1", "x-requests-last": "1",
        })
        calls = {}

        def fake_get(url, params=None, timeout=None):
            calls.update(url=url, params=params)
            return resp

        monkeypatch.setattr(odds_theoddsapi.httpx, "get", fake_get)
        payload, quota = odds_theoddsapi.TheOddsApiAdapter("secret").fetch_odds("aussierules_afl")
        assert payload == [{"id": "e1"}]
        assert quota == {"x-requests-remaining": "499", "x-requests-used": "1", "x-requests-last": "1"}
        assert calls["url"].endswith("/sports/aussierules_afl/odds")
        assert calls["params"]["apiKey"] == "secret"
        assert calls["params"]["markets"] == "h2h,spreads,totals"

    def test_fetch_odds_propagates_http_errors(self, monkeypatch):
        resp = _resp(401, raise_exc=RuntimeError("401"))
        monkeypatch.setattr(odds_theoddsapi.httpx, "get", lambda *a, **k: resp)
        with pytest.raises(RuntimeError):
            odds_theoddsapi.TheOddsApiAdapter("bad").fetch_odds("aussierules_afl")

    def test_fetch_sports(self, monkeypatch):
        resp = _resp(200, [{"key": "aussierules_afl"}])
        monkeypatch.setattr(odds_theoddsapi.httpx, "get", lambda *a, **k: resp)
        assert odds_theoddsapi.TheOddsApiAdapter("k").fetch_sports() == [{"key": "aussierules_afl"}]


# ── nrl.com lineups ───────────────────────────────────────────────────────────

PLAYER_JSON = (
    '[{"firstName":"Isaiah","lastName":"Iongi","position":"Fullback","number":1,"isOnField":true},'
    '{"firstName":"","lastName":"","position":"","number":99},'
    '{"firstName":"Ryan","lastName":"Matterson","position":"Lock","number":13,"isOnField":false}]'
)
HTML_TWO_ARRAYS = (
    "&quot;players&quot;:" + PLAYER_JSON + ", ... &quot;players&quot;:" + PLAYER_JSON
)


class TestNrlLineups:
    def setup_method(self):
        lineups_nrl.invalidate()

    def test_slug_lookup(self):
        assert lineups_nrl._slug_for("Melbourne Storm") == "storm"
        assert lineups_nrl._slug_for("  broncos ") == "broncos"
        assert lineups_nrl._slug_for("Unknown FC") is None
        assert lineups_nrl._slug_for("") is None

    def test_parse_players_extracts_both_arrays(self):
        arrays = lineups_nrl._parse_players(HTML_TWO_ARRAYS)
        assert len(arrays) == 2
        assert arrays[0][0]["firstName"] == "Isaiah"

    def test_parse_players_skips_bad_json(self):
        assert lineups_nrl._parse_players("&quot;players&quot;:[not,json]") == []

    def test_fetch_returns_normalised_squads(self, monkeypatch):
        monkeypatch.setattr(lineups_nrl, "_fetch_html", lambda url: HTML_TWO_ARRAYS)
        out = lineups_nrl.fetch_nrl_lineups("Melbourne Storm", "Brisbane Broncos", 2026, 12)
        assert out["source"] == "nrl.com"
        assert "round-12/storm-v-broncos" in out["url"]
        home = out["home"]
        # The blank-name player is dropped, isOnField drives `starter`
        assert [p["name"] for p in home] == ["Isaiah Iongi", "Ryan Matterson"]
        assert home[0] == {"name": "Isaiah Iongi", "position": "Fullback", "number": 1, "starter": True}
        assert home[1]["starter"] is False

    def test_fetch_is_cached(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lineups_nrl, "_fetch_html", lambda url: calls.append(url) or HTML_TWO_ARRAYS)
        a = lineups_nrl.fetch_nrl_lineups("Melbourne Storm", "Brisbane Broncos", 2026, 12)
        b = lineups_nrl.fetch_nrl_lineups("Melbourne Storm", "Brisbane Broncos", 2026, 12)
        assert a is b
        assert len(calls) == 1

    def test_unknown_team_returns_none(self):
        assert lineups_nrl.fetch_nrl_lineups("Nowhere FC", "Brisbane Broncos", 2026, 12) is None

    def test_fetch_failure_and_short_page(self, monkeypatch):
        monkeypatch.setattr(lineups_nrl, "_fetch_html", lambda url: None)
        assert lineups_nrl.fetch_nrl_lineups("Melbourne Storm", "Brisbane Broncos", 2026, 13) is None
        monkeypatch.setattr(lineups_nrl, "_fetch_html", lambda url: "nothing here")
        assert lineups_nrl.fetch_nrl_lineups("Melbourne Storm", "Brisbane Broncos", 2026, 14) is None

    def test_fetch_html_handles_network_and_http_errors(self, monkeypatch):
        monkeypatch.setattr(lineups_nrl.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dns")))
        assert lineups_nrl._fetch_html("https://example.test") is None
        monkeypatch.setattr(lineups_nrl.httpx, "get", lambda *a, **k: _resp(503))
        assert lineups_nrl._fetch_html("https://example.test") is None
        monkeypatch.setattr(lineups_nrl.httpx, "get", lambda *a, **k: _resp(200, text="<html>ok</html>"))
        assert lineups_nrl._fetch_html("https://example.test") == "<html>ok</html>"

    def test_cache_expiry(self, monkeypatch):
        key = ("storm", "broncos", 2026, 99)
        lineups_nrl._cache[key] = (0.0, {"home": []})
        assert lineups_nrl._cache_get(key) == "MISS"


# ── Wikipedia NRL season results ──────────────────────────────────────────────

ROW = (
    '<tr><td align="left"><b><a title="Melbourne Storm">Melbourne Storm</a></b></td>'
    '<td>20–10</td>'
    '<td align="left"><b><a title="Brisbane Broncos">Brisbane Broncos</a></b></td></tr>'
)
ROW2 = (
    '<tr><td align="left"><b><a title="Dolphins (NRL)">Dolphins</a></b></td>'
    '<td>12–12</td>'
    '<td align="left"><b><a title="Penrith Panthers">Penrith Panthers</a></b></td></tr>'
)


class TestWikiH2H:
    def setup_method(self):
        wiki_h2h_nrl.invalidate()

    def test_clean_strips_nrl_disambiguator(self):
        assert wiki_h2h_nrl._clean("Dolphins (NRL)") == "Dolphins"

    def test_parse_with_round_headings(self):
        html = f'<h2 id="Round_5">R5</h2>{ROW}{ROW2}<h2 id="Round_6_2">R6</h2>{ROW}'
        out = wiki_h2h_nrl._parse(html, 2026)
        assert [(m["round"], m["home"], m["hscore"], m["ascore"], m["away"]) for m in out] == [
            (5, "Melbourne Storm", 20, 10, "Brisbane Broncos"),
            (5, "Dolphins", 12, 12, "Penrith Panthers"),
            (6, "Melbourne Storm", 20, 10, "Brisbane Broncos"),
        ]

    def test_parse_without_round_headings(self):
        out = wiki_h2h_nrl._parse(ROW, 2025)
        assert out == [{"year": 2025, "round": None, "home": "Melbourne Storm", "away": "Brisbane Broncos",
                        "hscore": 20, "ascore": 10}]

    def test_fetch_season_caches_and_marks_failures(self, monkeypatch):
        monkeypatch.setattr(wiki_h2h_nrl, "_fetch_page", lambda year: f'<h2 id="Round_1">x</h2>{ROW}')
        out = wiki_h2h_nrl.fetch_season(2026)
        assert len(out) == 1
        assert wiki_h2h_nrl.fetch_season(2026) is out
        monkeypatch.setattr(wiki_h2h_nrl, "_fetch_page", lambda year: None)
        assert wiki_h2h_nrl.fetch_season(2024) is None
        assert wiki_h2h_nrl._cache[2024][1] is None

    def test_fetch_page_error_paths(self, monkeypatch):
        monkeypatch.setattr(wiki_h2h_nrl.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        assert wiki_h2h_nrl._fetch_page(2026) is None
        monkeypatch.setattr(wiki_h2h_nrl.httpx, "get", lambda *a, **k: _resp(500))
        assert wiki_h2h_nrl._fetch_page(2026) is None
        monkeypatch.setattr(wiki_h2h_nrl.httpx, "get", lambda *a, **k: _resp(200, text="<html/>"))
        assert wiki_h2h_nrl._fetch_page(2026) == "<html/>"


# ── Wikipedia AFL rosters ─────────────────────────────────────────────────────

WIKITEXT = (
    "{{Rls player|no= 4|name=[[Sean Darcy]]}}\n"
    "{{Rls player|no=25|name=[[Alex Pearce (Australian footballer)|Alex Pearce]]}}\n"
    "{{Rls player|no=4|name=[[Sean Darcy]]}}\n"
    "{{Rls player|no=7|name=[[Nat Fyfe]]}}"
)
INFOBOX = (
    '<table><tr><th>Position</th><td><a href="#">Midfielder</a>, forward</td></tr></table>'
)


class TestWikiRostersAfl:
    def setup_method(self):
        wiki_rosters_afl.invalidate()

    def test_unknown_club_returns_none(self):
        assert wiki_rosters_afl.get_squad("Not A Club") is None

    def test_squad_parsed_deduped_and_uses_display_name(self, monkeypatch):
        monkeypatch.setattr(wiki_rosters_afl, "_fetch", lambda url: WIKITEXT)
        squad = wiki_rosters_afl.get_squad("Fremantle Dockers")
        assert squad == [
            {"name": "Sean Darcy", "number": 4},
            {"name": "Alex Pearce", "number": 25},
            {"name": "Nat Fyfe", "number": 7},
        ]

    def test_squad_follows_redirect(self, monkeypatch):
        pages = {
            "Fremantle_Football_Club_current_squad": "#REDIRECT [[Template:Fremantle_Football_Club_AFL_personnel]]",
            "Fremantle_Football_Club_AFL_personnel": WIKITEXT,
        }

        def fake_fetch(url):
            for name, body in pages.items():
                if name in url:
                    return body
            return None

        monkeypatch.setattr(wiki_rosters_afl, "_fetch", fake_fetch)
        squad = wiki_rosters_afl.get_squad("Fremantle Dockers")
        assert len(squad) == 3

    def test_squad_unavailable_caches_none(self, monkeypatch):
        monkeypatch.setattr(wiki_rosters_afl, "_fetch", lambda url: None)
        assert wiki_rosters_afl.get_squad("Fremantle Dockers") is None
        assert wiki_rosters_afl._squad_cache["Fremantle_Football_Club"][1] is None

    def test_player_position_primary_only(self, monkeypatch):
        monkeypatch.setattr(wiki_rosters_afl, "_fetch", lambda url: INFOBOX)
        assert wiki_rosters_afl.get_player_position("Nat Fyfe") == "Midfielder"
        # cached
        assert wiki_rosters_afl.get_player_position("Nat Fyfe") == "Midfielder"

    def test_player_position_missing_and_blank(self, monkeypatch):
        assert wiki_rosters_afl.get_player_position("  ") is None
        monkeypatch.setattr(wiki_rosters_afl, "_fetch", lambda url: "<html>no infobox</html>")
        assert wiki_rosters_afl.get_player_position("Nobody") is None
        monkeypatch.setattr(wiki_rosters_afl, "_fetch", lambda url: None)
        assert wiki_rosters_afl.get_player_position("Someone Else") is None

    def test_fetch_errors(self, monkeypatch):
        monkeypatch.setattr(wiki_rosters_afl.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        assert wiki_rosters_afl._fetch("https://example.test") is None
        monkeypatch.setattr(wiki_rosters_afl.httpx, "get", lambda *a, **k: _resp(404))
        assert wiki_rosters_afl._fetch("https://example.test") is None
        monkeypatch.setattr(wiki_rosters_afl.httpx, "get", lambda *a, **k: _resp(200, text="hello"))
        assert wiki_rosters_afl._fetch("https://example.test") == "hello"


# ── Standings adapters + service ──────────────────────────────────────────────

class TestStandingsAdapters:
    def test_squiggle_ignores_non_afl(self):
        assert standings_squiggle.SquiggleStandingsAdapter().fetch("rugbyleague_nrl") is None

    def test_squiggle_parses_ladder(self, monkeypatch):
        payload = {"standings": [
            {"name": "Melbourne  Storm", "rank": 1, "wins": 10, "losses": 2, "draws": 0, "played": 12, "pts": 40},
            {"name": "", "rank": 99},
        ]}
        monkeypatch.setattr(standings_squiggle.httpx, "get", lambda *a, **k: _resp(200, payload))
        out = standings_squiggle.SquiggleStandingsAdapter().fetch("aussierules_afl")
        assert list(out) == ["melbourne storm"]
        assert out["melbourne storm"]["points"] == 40
        assert out["melbourne storm"]["source"] == "squiggle"

    def test_squiggle_failure_modes(self, monkeypatch):
        adapter = standings_squiggle.SquiggleStandingsAdapter()
        monkeypatch.setattr(standings_squiggle.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        assert adapter.fetch("aussierules_afl") is None
        monkeypatch.setattr(standings_squiggle.httpx, "get", lambda *a, **k: _resp(500))
        assert adapter.fetch("aussierules_afl") is None
        monkeypatch.setattr(standings_squiggle.httpx, "get", lambda *a, **k: _resp(200, text="not json"))
        assert adapter.fetch("aussierules_afl") is None
        monkeypatch.setattr(standings_squiggle.httpx, "get", lambda *a, **k: _resp(200, {"standings": []}))
        assert adapter.fetch("aussierules_afl") is None

    def test_nrl_snapshot_adapter(self):
        adapter = standings_nrl.NRLStandingsAdapter()
        assert adapter.fetch("aussierules_afl") is None
        out = adapter.fetch("rugbyleague_nrl")
        assert out["penrith panthers"]["rank"] == 1
        assert out["penrith panthers"]["source"].startswith("nrl-snapshot")


class TestStandingsService:
    def setup_method(self):
        standings_service.invalidate()

    def test_get_all_uses_first_successful_adapter(self, monkeypatch):
        a1, a2 = MagicMock(), MagicMock()
        a1.fetch.side_effect = RuntimeError("down")
        a2.fetch.return_value = {"melbourne storm": {"rank": 1, "wins": 5, "losses": 1, "draws": 0,
                                                     "played": 6, "points": 20, "source": "test"}}
        monkeypatch.setattr(standings_service, "_ADAPTERS", [a1, a2])
        table = standings_service.get_all("aussierules_afl")
        assert "melbourne storm" in table
        # served from cache on the second call
        assert standings_service.get_all("aussierules_afl") is table
        assert a1.fetch.call_count == 1

    def test_get_all_returns_none_when_all_adapters_fail(self, monkeypatch):
        a1 = MagicMock()
        a1.fetch.return_value = None
        monkeypatch.setattr(standings_service, "_ADAPTERS", [a1])
        assert standings_service.get_all("aussierules_afl") is None

    def test_get_team_alias_and_missing(self, monkeypatch):
        table = {"sydney roosters": {"rank": 2, "wins": 10, "losses": 4, "draws": 0, "played": 14,
                                     "points": 30, "source": "nrl"}}
        monkeypatch.setattr(standings_service, "_ADAPTERS", [MagicMock(fetch=MagicMock(return_value=table))])
        row = standings_service.get_team("Roosters", "rugbyleague_nrl")
        assert row["rank"] == 2 and row["wins"] == 10
        assert standings_service.get_team("Nobody FC", "rugbyleague_nrl") is None
        assert standings_service.get_team("", "rugbyleague_nrl") is None

    def test_get_team_none_when_table_missing(self, monkeypatch):
        monkeypatch.setattr(standings_service, "_ADAPTERS", [MagicMock(fetch=MagicMock(return_value=None))])
        assert standings_service.get_team("Storm", "aussierules_afl") is None

    def test_cache_expiry(self, monkeypatch):
        standings_service._cache["aussierules_afl"] = (0.0, {"x": {}})
        assert standings_service._cache_get("aussierules_afl") is standings_service._MISS


# ── Lineups service ───────────────────────────────────────────────────────────

class TestLineupsService:
    def test_round_estimate_is_bracketed(self):
        # Round 1 opened 2026-03-05; one week later is round 2
        assert lineups_service._estimated_nrl_round(datetime(2026, 3, 5, 8, tzinfo=timezone.utc)) == 1
        assert lineups_service._estimated_nrl_round(datetime(2026, 3, 12, 8, tzinfo=timezone.utc)) == 2
        # naive datetime treated as UTC; before the season clamps to 1
        assert lineups_service._estimated_nrl_round(datetime(2025, 1, 1)) == 1
        # far in the future clamps to 27
        assert lineups_service._estimated_nrl_round(datetime(2027, 1, 1)) == 27

    def test_nrl_lineups_tries_brackets(self, monkeypatch):
        calls = []

        def fake(home, away, year, rnd):
            calls.append(rnd)
            if rnd == 13:
                return {"home": [{"name": "A"}], "away": [{"name": "B"}], "source": "nrl.com", "url": "u"}
            return None

        monkeypatch.setattr(lineups_service, "fetch_nrl_lineups", fake)
        when = datetime(2026, 3, 5, 8, tzinfo=timezone.utc)  # estimate round 1 → tries 1, 0, 2, 3
        out = lineups_service._get_nrl_lineups("Storm", "Broncos", when)
        # round 13 is too far from the estimate, so this returns None
        assert out is None
        assert calls == [1, 2, 3]

    def test_nrl_lineups_found_at_estimate_plus_one(self, monkeypatch):
        def fake(home, away, year, rnd):
            if rnd == 2:
                return {"home": [{"name": "A"}], "away": [], "source": "nrl.com", "url": "u"}
            return None

        monkeypatch.setattr(lineups_service, "fetch_nrl_lineups", fake)
        out = lineups_service._get_nrl_lineups("Storm", "Broncos", datetime(2026, 3, 5, 8, tzinfo=timezone.utc))
        assert out["round"] == 2
        assert out["home"]["players"] == [{"name": "A"}]
        assert out["away"]["players"] == []

    def test_get_lineups_dispatch(self, monkeypatch):
        monkeypatch.setattr(lineups_service, "fetch_nrl_lineups",
                            lambda *a: {"home": [{"name": "A"}], "away": [], "source": "nrl.com", "url": "u"})
        when = datetime(2026, 5, 1, tzinfo=timezone.utc)
        assert lineups_service.get_lineups("a", "b", "rugbyleague_nrl", when)["source"] == "nrl.com"
        assert lineups_service.get_lineups("a", "b", "aussierules_afl", when) is None
        assert lineups_service.get_lineups("a", "b", "", when) is None


# ── Publisher ─────────────────────────────────────────────────────────────────

class TestPublisher:
    def test_publish_sends_json(self):
        redis = MagicMock()
        publisher.publish_model_update(redis, "ev1")
        channel, payload = redis.publish.call_args.args
        assert channel == publisher.CHANNEL
        assert '"event_id": "ev1"' in payload

    def test_publish_swallows_errors(self):
        redis = MagicMock()
        redis.publish.side_effect = RuntimeError("redis down")
        publisher.publish_model_update(redis, "ev1")

    def test_make_sync_redis_handles_rediss(self, monkeypatch):
        from app.services import publisher as mod

        monkeypatch.setattr(mod.redis_lib, "from_url", MagicMock(return_value="c"))
        assert mod._make_sync_redis() == "c"
        monkeypatch.setattr(mod, "settings", MagicMock(REDIS_URL="rediss://h:6379"))
        mod._make_sync_redis()
        assert "ssl_cert_reqs" in mod.redis_lib.from_url.call_args.kwargs


# ── Normalise helpers ─────────────────────────────────────────────────────────

class TestNormaliseHelpers:
    def test_parse_ts_handles_z_suffix_and_missing(self):
        assert normalise._parse_ts("2026-01-02T03:04:05Z").tzinfo is not None
        assert normalise._parse_ts("2026-01-02T03:04:05+00:00").year == 2026
        assert normalise._parse_ts(None).tzinfo is not None  # now()

    def test_resolve_team_id_exact_alias_reverse_and_partial(self):
        team_map = {"Melbourne Storm": 1, "Brisbane Broncos": 2, "Sydney Roosters": 3}
        assert normalise._resolve_team_id("Melbourne Storm", team_map) == 1
        assert normalise._resolve_team_id("melbourne  storm", team_map) == 1
        assert normalise._resolve_team_id("Roosters", team_map) == 3
        assert normalise._resolve_team_id("Parramatta", {"Parramatta Eels": 4}) == 4
        assert normalise._resolve_team_id("Unknown FC", team_map) is None
        assert normalise._resolve_team_id("", team_map) is None

    def test_extract_event_odds_rows(self):
        event = {
            "id": "ev1", "home_team": "Melbourne Storm", "away_team": "Brisbane Broncos",
            "commence_time": "2026-12-27T09:00:00Z",
            "bookmakers": [
                {"key": "sportsbet", "title": "SportsBet", "last_update": "2026-12-26T00:00:00Z",
                 "markets": [{"key": "h2h", "last_update": "2026-12-26T00:00:00Z",
                              "outcomes": [{"name": "Melbourne Storm", "price": 1.9},
                                           {"name": "Brisbane Broncos", "price": 2.0}]},
                             {"key": "spreads", "outcomes": [{"name": "Melbourne Storm", "price": 1.9, "point": -4.5}]}]},
                {"key": "unknown", "title": "Unknown", "markets": [{"key": "h2h", "outcomes": [{"name": "x", "price": 1.1}]}]},
            ],
        }
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        row, odds, history = normalise.extract_event_odds_rows(event, {"sportsbet": 7}, {"Melbourne Storm": 1, "Brisbane Broncos": 2}, 3, now)
        assert row["id"] == "ev1" and row["sport_id"] == 3
        assert row["home_team_id"] == 1 and row["away_team_id"] == 2
        assert len(odds) == 3 and len(history) == 3
        spread = next(o for o in odds if o["market"] == "spreads")
        assert spread["point"] == -4.5  # per-book point preserved verbatim
        assert all(o["bookmaker_id"] == 7 for o in odds)

    def test_extract_event_unknown_teams_yield_none_ids(self):
        event = {"id": "ev2", "home_team": "Nobody", "away_team": "Nobody 2",
                 "commence_time": "2026-12-27T09:00:00Z", "bookmakers": []}
        row, odds, history = normalise.extract_event_odds_rows(event, {}, {}, 1, datetime.now(tz=timezone.utc))
        assert row["home_team_id"] is None and row["away_team_id"] is None
        assert odds == [] and history == []

    def test_chunks(self):
        assert list(normalise._chunks([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]]


class TestNormalisePayload:
    @pytest.fixture()
    def session(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        s = sessionmaker(bind=engine)()
        s.add(Sport(id=1, key="aussierules_afl", title="AFL", in_season=True, is_available=True, poll_priority=1))
        s.add_all([
            Team(id=1, sport_id=1, name="Melbourne Storm", abbreviation="MEL"),
            Team(id=2, sport_id=1, name="Brisbane Broncos", abbreviation="BRI"),
        ])
        s.add(Bookmaker(id=1, key="sportsbet", title="SportsBet", is_enabled=True, is_available=True))
        s.commit()
        yield s
        s.close()

    def _payload(self, commence="2026-12-27T09:00:00Z", price=1.95):
        return [{
            "id": "ev1", "home_team": "Melbourne Storm", "away_team": "Brisbane Broncos",
            "commence_time": commence,
            "bookmakers": [{
                "key": "sportsbet", "title": "SportsBet", "last_update": "2026-12-26T01:00:00Z",
                "markets": [
                    {"key": "h2h", "last_update": "2026-12-26T01:00:00Z",
                     "outcomes": [{"name": "Melbourne Storm", "price": price},
                                  {"name": "Brisbane Broncos", "price": 1.95}]},
                    {"key": "spreads", "outcomes": [{"name": "Melbourne Storm", "price": 1.91, "point": -4.5}]},
                ],
            }],
        }]

    def test_first_payload_inserts_event_odds_and_history(self, session):
        moved = normalise.normalise_payload(session, self._payload(), 1,
                                            fetched_at=datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc))
        assert moved["events"] == 1
        assert moved["odds_upserted"] == 3
        assert moved["history_rows"] == 3
        assert moved["unknown_teams"] == 0
        assert session.query(Event).count() == 1
        assert session.query(Odds).count() == 3
        assert session.query(OddsHistory).count() == 3

    def test_second_identical_payload_adds_no_history_but_updates_odds(self, session):
        fetched = datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc)
        normalise.normalise_payload(session, self._payload(price=1.95), 1, fetched_at=fetched)
        again = normalise.normalise_payload(session, self._payload(price=1.95), 1,
                                            fetched_at=datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc))
        assert again["events"] == 1
        assert again["history_rows"] == 0
        assert again["history_skipped"] == 3
        assert session.query(Odds).count() == 3
        assert session.query(OddsHistory).count() == 3

    def test_price_move_records_history(self, session):
        normalise.normalise_payload(session, self._payload(price=1.95), 1,
                                    fetched_at=datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc))
        moved = normalise.normalise_payload(session, self._payload(price=2.05), 1,
                                            fetched_at=datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc))
        assert moved["history_rows"] == 1
        row = session.query(Odds).filter(Odds.outcome == "Melbourne Storm", Odds.market == "h2h").first()
        assert row.price == 2.05

    def test_event_outside_history_window_still_upserted(self, session):
        moved = normalise.normalise_payload(session, self._payload(commence="2027-06-01T00:00:00Z"), 1,
                                            fetched_at=datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc))
        assert moved["events"] == 1
        assert moved["history_rows"] == 0
        assert session.query(Event).count() == 1

    def test_new_bookmaker_is_auto_inserted_disabled(self, session):
        payload = self._payload()
        payload[0]["bookmakers"][0]["key"] = "betr"
        payload[0]["bookmakers"][0]["title"] = "Betr"
        moved = normalise.normalise_payload(session, payload, 1,
                                            fetched_at=datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc))
        assert moved["events"] == 1
        betr = session.query(Bookmaker).filter_by(key="betr").first()
        assert betr is not None and betr.is_enabled is False

    def test_record_quota_parses_headers(self, session):
        normalise.record_quota(session, "theoddsapi", {
            "x-requests-used": "10", "x-requests-remaining": "990", "x-requests-last": "1",
        })
        row = session.query(ApiQuota).one()
        assert row.provider == "theoddsapi"
        assert row.requests_remaining == 990
        assert row.requests_used == 10
        assert row.last_cost == 1

    def test_record_quota_missing_headers(self, session):
        normalise.record_quota(session, "theoddsapi", {})
        row = session.query(ApiQuota).one()
        assert row.requests_remaining is None
