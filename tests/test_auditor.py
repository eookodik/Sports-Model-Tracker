import csv
import io
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

import auditor


def no_history(repo):
    return []


def snapshot(when, *rows, heading="Active plays"):
    table = ("# Slate 2026-12-30\n\n## " + heading + "\n\n"
             "| Matchup | Time (ET) | Pick / Odds | Decision |\n|---|---|---|---|\n")
    return datetime.fromisoformat(when), table + "".join(f"| {row} |\n" for row in rows)


def nba_history(*snapshots):
    return lambda repo: list(snapshots) if repo == "NBA-Scoring-Model" else []


def missing(url):
    raise HTTPError(url, 404, "missing", {}, None)


def event(game_id="1", completed=True):
    return {
        "id": game_id,
        "competitions": [{
            "status": {"type": {"completed": completed}},
            "competitors": [
                {"team": {"abbreviation": "AAA", "displayName": "Away"}, "score": "110"},
                {"team": {"abbreviation": "BBB", "displayName": "Home"}, "score": "100"},
            ],
        }],
    }


class AuditorTests(unittest.TestCase):
    def test_scheduled_et_date_and_composite_decisions(self):
        for value in ("TOP PRIORITY (84.3)", "STRONG LEAN (72.5)", "LEAN (61.5)", "PLAY · STRONG LEAN"):
            self.assertEqual(auditor.decision({"decision": value}), "PLAY")
        for value in ("PASS (84.3)", "PASS — STRONG LEAN", "NO PLAY"):
            self.assertEqual(auditor.decision({"decision": value}), "PASS")
        row = auditor.normalize({"date": "2026-12-31", "start": "2026-12-30T01:00Z",
                                 "decision": "LEAN"}, "CBB-Scoring-Model")
        self.assertEqual(row["date"], "2026-12-29")
        self.assertEqual(auditor.day_of({"kickoff": "2026-07-01T03:30:00Z"}), date(2026, 6, 30))
        self.assertEqual(auditor.day_of({"date": "2026-12-30T01:00Z"}), date(2026, 12, 29))
        self.assertEqual(auditor.decision({"decision": "PASS", "tier": "LEAN (61.5)"}), "PASS")

    def test_snapshot_selection_regrades_changed_line_and_ignores_postgame(self):
        base = {"start": "2026-12-30T23:00Z", "team_a": "Away", "team_b": "Home",
                "side": "OVER", "decision": "LEAN", "final_total": 152}
        picks = {}
        for issued, line, result in (("2026-12-30T21:00Z", 151.5, "WIN"),
                                     ("2026-12-30T22:00Z", 152.5, ""),
                                     ("2026-12-30T23:01Z", 150.5, "WIN"),
                                     ("2026-12-30T20:00Z", 149.5, "WIN")):
            auditor.merge_snapshot(picks, auditor.normalize({**base, "issued": issued, "line": line,
                                                              "result": result}, "CBB-Scoring-Model"))
        row = next(iter(picks.values()))
        self.assertEqual(len(picks), 1)
        self.assertEqual((row["line"], row["result"]), (152.5, "LOSS"))

    def test_nfl_probability_labels(self):
        for label, value, bucket in (("Hit Estimate", "64.9%", "<65%"),
                                     ("Win %", "65.0%", "65.0%-69.9%"),
                                     ("hit_estimate", "72%", "70.0%-74.9%"),
                                     ("hit_probability", ".75", "75.0%+")):
            row = auditor.normalize({"kickoff": "2026-12-30T01:00Z", "player": "Jane",
                                     "market": "rushing_yards", "tier": "LEAN", label: value},
                                    "NFL-Player-Props")
            self.assertEqual(auditor.bucket(row["probability"]), bucket)
        row = auditor.normalize({"tier": "LEAN", "probability": "unavailable",
                                 "Hit Estimate": "68%"}, "NFL-Player-Props")
        self.assertEqual(row["probability"], .68)

    def test_yesterday_plays_and_balanced_recent_audit(self):
        rows = []
        for repo in auditor.REPOS:
            for i in range(12 if repo == "CBB-Scoring-Model" else 1):
                rows.append(auditor.normalize({"date": "2026-12-30", "matchup": f"A{i} @ B{i}",
                                               "market": "Over", "line": 10, "actual": 11,
                                               "decision": "PASS" if i else "LEAN",
                                               "result": "WIN"}, repo))
        data = auditor.analytics(dict(enumerate(rows)), date(2026, 12, 31))
        self.assertEqual(len(data["yesterday_plays"]), len(auditor.REPOS))
        self.assertTrue(all(r["decision"] == "PLAY" for r in data["yesterday_plays"]))
        self.assertEqual({r["repo"] for r in data["recent_audit"]}, set(auditor.REPOS))
        report = auditor.render(data)
        recap = report.split("## Yesterday's Graded PLAY Picks")[1].split("## Recent Box-Score Audit")[0]
        self.assertNotIn("PASS", recap)
        self.assertIn("NBA-Player-Props", recap)

    def test_main_migrates_cached_game_dates(self):
        base = {"game": "123", "team_a": "Duke", "team_b": "Georgia Tech",
                "start": "2026-12-30T01:00Z", "issued": "2026-12-29T23:00Z",
                "side": "OVER", "line": 152.5, "decision": "PASS"}
        fresh = auditor.normalize(base, "CBB-Scoring-Model")
        old = {**fresh, "date": "2026-12-31", "scheduled_at": "", "snapshot_at": "",
               "line": 151.5, "actual": 152, "result": "WIN"}
        def fake_ingest(fetcher=auditor.fetch, schedules=None, failed=None):
            schedules[("CBB-Scoring-Model", "123")] = fresh
            return {auditor.identity(fresh): fresh}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "audit_log.json").write_text(json.dumps([old]))
            with patch.object(auditor, "RESULTS", path), patch.object(auditor, "ingest", fake_ingest), \
                 patch.object(auditor, "grade"), patch.object(auditor, "add_drivers"):
                auditor.main()
            rows = json.loads((path / "audit_log.json").read_text())
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["date"], rows[0]["line"], rows[0]["result"]),
                         ("2026-12-29", 152.5, "LOSS"))

    def test_ingestion_handles_missing_files_and_merges_graded_history(self):
        slate = [{"game_id": "1", "date": "2026-12-30", "matchup": "Away @ Home",
                  "market": "Over", "buy_down_line": 205.5, "decision": "PLAY", "odds": -110}]
        history = io.StringIO()
        writer = csv.DictWriter(history, fieldnames=[*slate[0], "result", "away_score", "home_score"])
        writer.writeheader()
        writer.writerow({**slate[0], "result": "WIN", "away_score": 110, "home_score": 100})

        def fake(url):
            if "NBA-Scoring-Model" in url:
                return json.dumps(slate) if url.endswith(".json") else history.getvalue()
            raise HTTPError(url, 404, "missing", {}, None)

        shown = snapshot("2026-12-30T12:00:00-05:00", "Away @ Home | 7:00 PM | Over 205.5 (-110) | LEAN")
        picks = auditor.ingest(fake, history=nba_history(shown))
        self.assertEqual(len(picks), 1)
        row = next(iter(picks.values()))
        self.assertEqual((row["result"], row["actual"], row["game_id"]), ("WIN", 210, "1"))

    def test_only_final_pregame_readme_rows_are_plays(self):
        history = nba_history(
            snapshot("2026-12-30T10:00:00-05:00", "A @ B | 7:00 PM | Over 200.5 (-110) | STRONG LEAN",
                     "C @ D | 7:00 PM | Over 210.5 (-110) | LEAN"),
            snapshot("2026-12-30T18:00:00-05:00", "A @ B | 7:00 PM | Over 200.5 (-110) | TOP PRIORITY (80.1)",
                     "C @ D | 7:00 PM | Over 210.5 (-110) | PASS"),
            snapshot("2026-12-30T23:00:00-05:00", "E @ F | 7:00 PM | Over 220.5 (-110) | LEAN"))
        picks = auditor.ingest(missing, history=history)
        self.assertEqual([(r["matchup"], r["decision"]) for r in picks.values()], [("A @ B", "PLAY")])

    def test_ledger_under_is_not_a_play_and_paper_tables_are_ignored(self):
        def fake(url):
            if url.endswith("/NBA-Scoring-Model/main/results/history_log.csv"):
                return ("date,matchup,market,line,decision\n"
                        "2026-12-30,A @ B,Under,230.5,PLAY\n")
            missing(url)

        paper = snapshot("2026-12-30T12:00:00-05:00", "A @ B | 7:00 PM | Under 230.5 (-110) | LEAN",
                         heading="Paper-track only")
        self.assertEqual(auditor.ingest(fake, history=nba_history(paper)), {})

    def test_main_purges_cached_plays_missing_from_readmes(self):
        cached = auditor.normalize({"date": "2026-12-30", "matchup": "A @ B", "market": "Under",
                                    "line": 230.5, "decision": "PLAY"}, "NBA-Scoring-Model")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "audit_log.json").write_text(json.dumps([cached, {**cached, "source": "readme"}]))
            with patch.object(auditor, "RESULTS", path), patch.object(auditor, "ingest", return_value={}), \
                 patch.object(auditor, "grade"), patch.object(auditor, "add_drivers"):
                auditor.main()
            self.assertEqual(json.loads((path / "audit_log.json").read_text()), [])

    def test_upstream_aliases_and_side_probability(self):
        cbb = auditor.normalize({"game": "123", "start": "2026-12-30T17:00Z",
                                 "team_a": "Away", "team_b": "Home", "side": "OVER",
                                 "line": 150.5, "total": 153, "win_pct": 70, "price": -110,
                                 "decision": "PASS"}, "CBB-Scoring-Model")
        self.assertEqual((cbb["game_id"], cbb["date"], cbb["projection"], cbb["probability"]),
                         ("123", "2026-12-30", 153, .7))
        soccer = auditor.normalize({"event_id": "abc", "sport": "soccer_epl", "commence_time": "2026-12-30",
                                    "matchup": "Away @ Home", "target_line": "Over 2.5", "decision": "PLAY"},
                                   "Soccer-Scoring-Model")
        self.assertEqual((soccer["game_id"], soccer["league"], soccer["line"], soccer["side"]), ("", "eng.1", 2.5, "over"))
        prop = auditor.normalize({"date": "2026-12-30", "player": "Jane", "market": "player_assists",
                                  "side": "Under", "probability_under": .72, "probability_over": .28,
                                  "is_alternate": True, "decision": "PLAY"}, "NBA-Player-Props")
        self.assertEqual(prop["probability"], .72)
        self.assertEqual(prop["market_type"], "Alt")
        self.assertEqual(len(auditor.rows_from_json({"props": [1], "watchlist": [2]})), 2)

    def test_nfl_slate_fallback(self):
        slate = {"games": [{"game_id": "123", "kickoff": "2026-12-30T12:00Z",
                            "buy_down_over": 42.5, "adjusted_projection": 46,
                            "decision": "PASS"}]}
        def fake(url):
            if url.endswith("/NFL-Scoring-Model/main/results/nfl_slate.json"):
                return json.dumps(slate)
            raise HTTPError(url, 404, "missing", {}, None)
        picks = auditor.ingest(fake, history=no_history)
        row = next(iter(picks.values()))
        self.assertEqual((row["decision"], row["side"], row["line"], row["projection"]),
                         ("PASS", "over", 42.5, 46))

    def test_historical_totals_ledgers_populate_pass_only(self):
        nfl = ("date,matchup,tier,side,line,score,total,result\n"
               "2026-12-06,CIN @ CLE,STRONG LEAN,OVER,36.5,10-27,37,WIN\n"
               "2026-12-06,MIA @ DEN,LEAN,OVER,33.5,10-41,51,WIN\n"
               "2026-12-13,ATL @ CLE,TOP PRIORITY,OVER,34.5,13-27,40,WIN\n"
               "2026-12-13,HOU @ WAS,PASS,OVER,41.5,19-22,41,LOSS\n")
        nhl = ("game_id,date,away,home,forecast_at_utc,side,line,american_odds,tier,quote_source,final_total,result\n"
               "2026020510,2026-12-11,NYR,DET,2026-12-11T21:00Z,over,5.5,-135,PLAY,The Odds API / FanDuel,9,WIN\n"
               "2026020510,2026-12-11,NYR,DET,2026-12-11T20:00Z,over,5.5,-140,PASS,The Odds API / FanDuel,9,WIN\n"
               "2026020510,2026-12-11,NYR,DET,2026-12-11T20:30Z,under,6.0,+120,PASS,The Odds API / FanDuel,9,LOSS\n"
               "2026020511,2026-12-11,CGY,PHI,2026-12-11T21:00Z,over,6.0,-110,TOP PLAY,The Odds API / FanDuel,7,WIN\n"
               "2026020511,2026-12-11,CGY,PHI,2026-12-11T20:30Z,under,6.5,+100,PASS \u2014 NON_TARGET_TOTAL,The Odds API / FanDuel,7,LOSS\n")
        def fake(url):
            if url.endswith("/NFL-Scoring-Model/main/data/nfl_settled_log.csv"):
                return nfl
            if url.endswith("/NHL-Scoring-Model/main/tracking/paper_tracking.csv"):
                return nhl
            if url.endswith("/NHL-Scoring-Model/main/results/history_log.csv"):
                return ("game_id,start_et,matchup,market,main_line,odds,bookmaker,decision\n"
                        "2026020510,2026-12-11,NYR @ DET,Over,5.5,-135,fanduel,PLAY\n")
            if url.endswith("/NFL-Scoring-Model/main/results/nfl_slate.json"):
                return json.dumps({"games": [{"game_id": "401873001", "date": "2026-12-06",
                                             "matchup": "CIN @ CLE", "buy_down_over": 36.5,
                                             "decision": "STRONG LEAN"}]})
            raise HTTPError(url, 404, "missing", {}, None)

        picks = auditor.ingest(fake, history=no_history)
        self.assertEqual({(r["repo"], r["decision"]) for r in picks.values()},
                         {("NFL-Scoring-Model", "PASS")})
        row = next(iter(picks.values()))
        self.assertEqual(row["actual"], 41)
        self.assertIsNone(row["projection"])
        self.assertIn("| NFL | PASS | 0-1-0 |", auditor.render(auditor.analytics(picks)))

    def test_embedded_totals_odds_include_winners_in_roi(self):
        cases = [
            ("NFL-Scoring-Model", "pick", "OVER 41.5 / -146", "WIN", 41.5, "over", -146),
            ("NHL-Scoring-Model", "pick", "Over 5.5 (-135)", "WIN", 5.5, "over", -135),
            ("NHL-Scoring-Model", "market", "Under 6.0 (+120)", "LOSS", 6, "under", 120),
            ("NBA-Scoring-Model", "line", "Over 205.5 / -110", "PUSH", 205.5, "over", -110),
            ("CFB-Scoring-Model", "selection", "OVER 41.5 / \u2212146", "WIN", 41.5, "over", -146),
            ("CBB-Scoring-Model", "bet", "O150.5 (-110 FD)", "WIN", 150.5, "over", -110),
        ]
        rows = []
        for repo, key, pick, result, line, side, odds in cases:
            with self.subTest(repo=repo, pick=pick):
                row = auditor.normalize({"date": "2026-12-29", key: pick, "odds": "unavailable",
                                         "decision": "PLAY", "result": result}, repo)
                self.assertEqual((row["line"], row["side"], row["odds"]), (line, side, odds))
                rows.append(row)
        metrics = auditor.metrics(rows[:3])
        self.assertEqual(metrics["priced_bets"], 3)
        self.assertEqual(metrics["roi_pct"], round(100 * (100 / 146 + 100 / 135 - 1) / 3, 2))
        for value in ("Over 150.5", "Under 205.5", "Over 5.5 (unavailable)", "Over 6.0 / -99"):
            with self.subTest(unpriced=value):
                self.assertIsNone(auditor.american_odds(value))
        self.assertEqual(auditor.american_odds("Over 5.5 (EVEN)"), 100)
        row = auditor.normalize({"decision": "PLAY", "market": "Over", "line": 41.5,
                                 "odds": "OVER 41.5 / -146"}, "NFL-Scoring-Model")
        self.assertEqual(row["odds"], -146)

    def test_nhl_feed_ids_match_espn_by_teams(self):
        row = auditor.normalize({"date": "2026-12-29", "game_id": "2026020510",
                                 "matchup": "AAA @ BBB", "market": "Under", "line": 6,
                                 "decision": "PASS"}, "NHL-Scoring-Model")
        nhl_event = event("401802001")
        for competitor, score in zip(nhl_event["competitions"][0]["competitors"], ("2", "3")):
            competitor["score"] = score
        auditor.grade({1: row}, lambda _: json.dumps({"events": [nhl_event]}))
        self.assertEqual((row["actual"], row["result"]), (5, "WIN"))

    def test_espn_start_corrects_date_when_grading(self):
        row = auditor.normalize({"date": "2026-12-30", "game_id": "1", "market": "Over",
                                 "line": 205.5, "decision": "PLAY"}, "NBA-Scoring-Model")
        game = {**event(), "date": "2026-12-30T01:00:00Z"}
        auditor.grade({1: row}, lambda _: json.dumps({"events": [game]}))
        self.assertEqual((row["date"], row["result"]), ("2026-12-29", "WIN"))

    def test_final_totals_pass_and_pending_games(self):
        def row(side, line, decision):
            return auditor.normalize({"game_id": "1", "date": "2026-12-30", "market": side,
                                      "line": line, "decision": decision}, "NBA-Scoring-Model")
        picks = {1: row("Over", 205.5, "PLAY"), 2: row("Under", 210, "PASS"), 3: row("Under", 205, "PASS")}
        auditor.grade(picks, lambda _: json.dumps({"events": [event()]}))
        self.assertEqual([r["result"] for r in picks.values()], ["WIN", "PUSH", "LOSS"])
        pending = {1: row("Over", 205, "PLAY")}
        auditor.grade(pending, lambda _: json.dumps({"events": [event(completed=False)]}))
        self.assertEqual(pending[1]["result"], "")

    def test_player_boxscore_and_missing_player(self):
        summary = {"boxscore": {"players": [{"team": {"abbreviation": "AAA"}, "statistics": [{
            "labels": ["PTS", "REB", "AST", "3PT"],
            "athletes": [{"athlete": {"displayName": "Jane Doe"}, "stats": ["25", "8", "7", "4-9"]}],
        }]}]}}
        base = {"date": "2026-12-30", "matchup": "AAA @ BBB", "team": "AAA", "player": "Jane Doe",
                "market": "player_points_rebounds_assists", "line": 39.5, "decision": "PASS", "projection": 38}
        row = auditor.normalize(base, "NBA-Player-Props")
        def fake(url):
            return json.dumps(summary if "summary?" in url else {"events": [event()]})
        auditor.grade({1: row}, fake)
        self.assertEqual((row["actual"], row["result"]), (40, "WIN"))
        row["category"] = "3PM"
        self.assertEqual(auditor.player_stat(summary, row), 4)
        row["player"] = "Missing"
        self.assertIsNone(auditor.player_stat(summary, row))

    def test_analytics_roi_buckets_and_drift(self):
        rows = []
        for i, (result, odds, prob) in enumerate([("WIN", -200, .649), ("LOSS", 150, .65),
                                                   ("PUSH", -110, .7), ("WIN", 200, .75)]):
            rows.append(auditor.normalize({"date": "2026-12-30", "player": str(i), "market": "player_points",
                                          "line": 10, "odds": odds, "probability": prob, "result": result,
                                          "decision": "PLAY"}, "NBA-Player-Props"))
        m = auditor.metrics(rows)
        self.assertEqual((m["wins"], m["losses"], m["pushes"], m["win_pct"], m["roi_pct"]), (2, 1, 1, 66.67, 50.0))
        self.assertEqual([auditor.bucket(r["probability"]) for r in rows], ["<65%", "65.0%-69.9%", "70.0%-74.9%", "75.0%+"])
        total = auditor.normalize({"date": "2026-12-30", "market": "Over", "decision": "PLAY",
                                   "line": 200, "projection": 220, "actual": 210, "result": "WIN"}, "NBA-Scoring-Model")
        data = auditor.analytics({i: row for i, row in enumerate(rows + [total])}, date(2026, 12, 30))
        self.assertEqual(data["alerts"][0]["type"], "projection_drift")
        self.assertIn("Recent Box-Score Audit", auditor.render(data))

    def test_ambiguous_match_and_missing_odds_are_not_guessed(self):
        row = auditor.normalize({"date": "2026-12-30", "matchup": "AAA @ BBB", "market": "Over",
                                 "line": 200, "decision": "PASS", "result": "WIN"}, "NBA-Scoring-Model")
        self.assertIsNone(auditor.match_event(row, [event("1"), event("2")]))
        self.assertIsNone(auditor.metrics([row])["roi_pct"])
        self.assertEqual(auditor.safe(0), "0")

    def test_prop_logs_are_ingested_and_tables_split_in_bucket_order(self):
        nhl = ("date,player,market,point,side,american_odds,model_probability,recommendation,grade\n"
               "2026-12-29,Jane,player_points,0.5,Over,+150,0.80,gated,win\n"
               "2026-12-29,June,player_points,0.5,Over,-120,0.60,TOP PRIORITY,loss\n")

        def fake(url):
            if url.endswith("/NHL-Player-Props/main/data/daily_props_log.csv"):
                return nhl
            raise HTTPError(url, 404, "missing", {}, None)

        data = auditor.analytics(auditor.ingest(fake, history=no_history))
        self.assertEqual(data["game_totals"], [])
        self.assertEqual([(r["decision"], r["roi_pct"]) for r in data["player_props"]],
                         [("PASS", 150.0)])
        report = auditor.render(data)
        self.assertIn("| CFB | PLAY | 0-0-0 |", report)
        positions = [report.index(f"| NHL | {bucket} |") for bucket in auditor.BUCKETS]
        self.assertEqual(positions, sorted(positions))

    def test_driver_note_uses_box_score_then_pregame_reason(self):
        def team(made):
            return {"statistics": [{"name": "fieldGoalsMade-fieldGoalsAttempted", "displayValue": made},
                                   {"name": "turnovers", "displayValue": "10"}]}
        row = auditor.normalize({"game_id": "1", "date": "2026-12-30", "market": "Over", "line": 200,
                                 "decision": "PLAY", "reason": "OUT: Jane Doe; +2 pp edge"}, "NBA-Scoring-Model")
        self.assertEqual(auditor.driver_note(row), "Pregame: OUT: Jane Doe")
        summary = {"boxscore": {"teams": [team("30-60"), team("20-60")]}}
        auditor.add_drivers([row], lambda _: json.dumps(summary))
        self.assertEqual(auditor.driver_note(row), "FG 42% (50-120), 20 turnovers")

    def test_unknown_prop_category_does_not_break_grouping(self):
        rows = [auditor.normalize({"date": "2026-12-30", "player": "Jane", "market": market,
                                   "line": 1.5, "decision": "PLAY", "result": "WIN"}, "NBA-Player-Props")
                for market in ("player_points", "player_steals")]
        data = auditor.analytics(dict(enumerate(rows)))
        self.assertEqual({row["category"] for row in data["prop_tiers"]}, {"Points", "Unknown"})

    def test_nfl_prices_markets_and_buckets(self):
        source = {"event_id": "abc", "kickoff": "2026-12-28T01:00Z", "player": "Jane Doe",
                  "team": "AAA", "opponent": "BBB", "stat": "receiving_yards",
                  "market": "player_reception_yds", "line": "49.5", "odds": "-110",
                  "tier": "TOP PRIORITY", "hit_probability": ".70", "result": "WIN", "actual": "50"}
        first = auditor.normalize(source, "NFL-Player-Props")
        second = auditor.normalize({**source, "odds": "+100"}, "NFL-Player-Props")
        self.assertEqual(auditor.identity(first), auditor.identity(second))
        self.assertEqual((first["matchup"], first["category"]), ("AAA vs BBB", "Receiving Yards"))
        data = auditor.analytics({auditor.identity(r): r for r in (first, second)}, date(2026, 12, 30))
        self.assertEqual(data["nfl_prop_markets"][0]["wins"], 1)
        self.assertEqual(data["prop_buckets"][0]["bucket"], "70.0%-74.9%")
        self.assertIn("| NFL | 70.0%-74.9% | 1-0-0 |", auditor.render(data))
        self.assertIn("Source ledger; ESPN not verified", auditor.render(data))

    def test_nfl_boxscore_groups_and_conservative_grading(self):
        def group(name, labels, values):
            return {"name": name, "labels": labels, "athletes": [
                {"athlete": {"displayName": "Jane Doe"}, "stats": values}]}
        summary = {"boxscore": {"players": [{"team": {"abbreviation": "AAA"}, "statistics": [
            group("passing", ["C/ATT", "YDS", "TD"], ["20/32", "245", "3"]),
            group("rushing", ["CAR", "YDS", "TD"], ["5", "25", "1"]),
            group("receiving", ["REC", "YDS", "TD", "TGTS"], ["4", "54", "0", "7"])]}]}}
        source = {"event_id": "opaque", "kickoff": "2026-12-28T01:00Z", "player": "Jane Doe",
                  "team": "AAA", "opponent": "BBB", "tier": "PLAY", "odds": "-110", "line": "0.5"}
        expected = {"passing_yards": 245, "passing_attempts": 32, "rushing_yards": 25,
                    "receiving_yards": 54, "receptions": 4, "anytime_td": 1}
        for market, actual in expected.items():
            row = auditor.normalize({**source, "stat": market, "market": market}, "NFL-Player-Props")
            self.assertEqual(auditor.player_stat(summary, row), actual)
        row = auditor.normalize({**source, "stat": "anytime_td", "market": "player_anytime_td",
                                 "result": "LOSS", "actual": "0"}, "NFL-Player-Props")
        def fake(url):
            return json.dumps(summary if "summary?" in url else {"events": [event()]})
        auditor.grade({1: row}, fake)
        self.assertEqual((row["actual"], row["result"], row["source_result"], row["espn_verified"]),
                         (1, "WIN", "LOSS", True))
        self.assertIn("7 targets", row["driver"])
        self.assertIn("source result LOSS", auditor.render(auditor.analytics({1: row}, date(2026, 12, 30))))
        row["player"] = "Missing"
        self.assertIsNone(auditor.player_stat(summary, row))
        summary["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["didNotPlay"] = True
        row["player"] = "Jane Doe"
        self.assertIsNone(auditor.player_stat(summary, row))

    def test_nfl_espn_team_aliases(self):
        game = event()
        game["competitions"][0]["competitors"][0]["team"]["abbreviation"] = "LAR"
        game["competitions"][0]["competitors"][1]["team"]["abbreviation"] = "WSH"
        row = auditor.normalize({"kickoff": "2026-12-28T01:00Z", "player": "Jane",
                                 "team": "LA", "opponent": "WAS", "stat": "rushing_yards",
                                 "tier": "PLAY"}, "NFL-Player-Props")
        self.assertEqual(auditor.match_event(row, [game]), game)


if __name__ == "__main__":
    unittest.main()
