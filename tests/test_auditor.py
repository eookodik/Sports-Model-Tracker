import csv
import io
import json
import unittest
from datetime import date
from urllib.error import HTTPError

import auditor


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

        picks = auditor.ingest(fake)
        self.assertEqual(len(picks), 1)
        row = next(iter(picks.values()))
        self.assertEqual((row["result"], row["actual"]), ("WIN", 210))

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
                            "decision": "TOP PRIORITY"}]}
        def fake(url):
            if url.endswith("/NFL-Scoring-Model/main/results/nfl_slate.json"):
                return json.dumps(slate)
            raise HTTPError(url, 404, "missing", {}, None)
        picks = auditor.ingest(fake)
        row = next(iter(picks.values()))
        self.assertEqual((row["decision"], row["side"], row["line"], row["projection"]),
                         ("PLAY", "over", 42.5, 46))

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

        data = auditor.analytics(auditor.ingest(fake))
        self.assertEqual(data["game_totals"], [])
        self.assertEqual([(r["decision"], r["roi_pct"]) for r in data["player_props"]],
                         [("PASS", 150.0), ("PLAY", -100.0)])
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


if __name__ == "__main__":
    unittest.main()
