"""Ingest published picks, audit final scores, and render calibration reports."""

import csv
import io
import json
import math
import re
import subprocess
import sys
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import forensics
from readme_picks import final_plays, git_history


ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
REPOS = {
    "NBA-Scoring-Model": ("NBA", "basketball/nba"),
    "NBA-Player-Props": ("NBA", "basketball/nba"),
    "NHL-Scoring-Model": ("NHL", "hockey/nhl"),
    "NHL-Player-Props": ("NHL", "hockey/nhl"),
    "CBB-Scoring-Model": ("CBB", "basketball/mens-college-basketball"),
    "CFB-Scoring-Model": ("CFB", "football/college-football"),
    "NFL-Scoring-Model": ("NFL", "football/nfl"),
    "NFL-Player-Props": ("NFL", "football/nfl"),
    "Soccer-Scoring-Model": ("Soccer", None),
}
RAW = "https://raw.githubusercontent.com/eookodik/{}/main/{}"
# These repos publish graded history outside results/.
PROP_LOGS = {"NHL-Player-Props": "data/daily_props_log.csv", "NFL-Player-Props": "data/daily_props_log.csv"}
TOTAL_LOGS = {
    "NHL-Scoring-Model": "tracking/paper_tracking.csv",
    "NFL-Scoring-Model": "data/nfl_settled_log.csv",
}
TOTAL_PICK = re.compile(
    r"\s*(over|under|o|u)\s*(\d+(?:\.\d+)?)"
    r"(?:\s*(?:/\s*|\(\s*)([+\-\u2212]?\d+(?:\.\d+)?|EVEN|EV)"
    r"(?:\s+[a-z][a-z ]*)?\)?)?\s*", re.I
)
SPORTS = ("CBB", "CFB", "NBA", "NFL", "NHL", "Soccer")
PROP_SPORTS = ("NBA", "NHL", "NFL")
BUCKETS = ("<65%", "65.0%-69.9%", "70.0%-74.9%", "75.0%+")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/{}/{}"
SOCCER_LEAGUES = {
    "soccer_epl": "eng.1", "epl": "eng.1", "premier league": "eng.1",
    "soccer_spain_la_liga": "esp.1", "la liga": "esp.1",
    "soccer_germany_bundesliga": "ger.1", "bundesliga": "ger.1",
    "soccer_italy_serie_a": "ita.1", "serie a": "ita.1",
    "soccer_france_ligue_one": "fra.1", "ligue 1": "fra.1",
    "soccer_uefa_champs_league": "uefa.champions", "champions league": "uefa.champions",
    "soccer_usa_mls": "usa.1", "mls": "usa.1",
    "soccer_portugal_primeira_liga": "por.1", "primeira liga": "por.1",
    "efl championship": "eng.2",
}
ET = ZoneInfo("America/New_York")


def fetch(url):
    request = Request(url, headers={"User-Agent": "Sports-Model-Tracker/1.0"})
    with urlopen(request, timeout=45) as response:
        return response.read().decode("utf-8-sig")


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).strip().rstrip("%"))
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def american_odds(value):
    value = str(value if value is not None else "").strip().replace("\u2212", "-")
    pick = TOTAL_PICK.fullmatch(value)
    if pick:
        value = pick.group(3) or ""
    parsed = 100.0 if value.upper() in ("EVEN", "EV") else number(value)
    return parsed if parsed is not None and abs(parsed) >= 100 else None


def first(row, *keys):
    lowered = {str(k).lower(): v for k, v in row.items()}
    return next((lowered[k.lower()] for k in keys if k.lower() in lowered and lowered[k.lower()] not in ("", None)), None)


def text(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def timestamp(value, eastern=False):
    value = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ET if eastern else timezone.utc)
    return parsed.astimezone(timezone.utc)


def scheduled_at(row):
    for key in ("scheduled_at", "start_et", "game_time", "start_time", "commence_time",
                "start", "kickoff", "puck_drop", "time_et", "best_offer", "game_date", "date"):
        value = row.get(key)
        if key == "best_offer":
            value = value.get("commence_time") if isinstance(value, dict) else None
        if value and re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", str(value)):
            parsed = timestamp(value, eastern=key in ("start_et", "time_et", "game_date", "date"))
            if parsed:
                return parsed
    return None


def day_of(row):
    start = scheduled_at(row)
    if start:
        return start.astimezone(ET).date()
    for key in ("game_date", "date", "start_et", "start_time", "commence_time", "start", "kickoff", "puck_drop"):
        match = re.search(r"\d{4}-\d{2}-\d{2}", str(row.get(key) or ""))
        if match:
            try:
                return date.fromisoformat(match.group())
            except ValueError:
                continue
    return None


def decision(row):
    value = str(first(row, "decision", "recommendation", "tier", "rating") or "").strip().upper().replace("_", " ")
    if re.match(r"^(?:PASS|NO PLAY|GATED|PARLAY ONLY)(?:\b|$)", value):
        return "PASS"
    value = re.sub(r"\s*\(\s*\d+(?:\.\d+)?\s*\)\s*$", "", value)
    if re.fullmatch(r"(?:PLAY(?:\s*[·:\-\u2013\u2014]\s*(?:TOP PLAY|TOP PRIORITY|STRONG LEAN|LEAN))?|TOP PLAY|TOP PRIORITY|STRONG LEAN|LEAN)", value):
        return "PLAY"
    return None


def category(row):
    market = str(first(row, "stat", "stat_category", "market", "prop_type") or "").lower()
    compact = text(market)
    if "anytimetd" in compact or "touchdown" in compact:
        return "Anytime TD"
    if "pass" in compact and ("attempt" in compact or "att" in compact):
        return "Passing Attempts"
    if "pass" in compact and ("yard" in compact or "yds" in compact):
        return "Passing Yards"
    if "rush" in compact and ("yard" in compact or "yds" in compact):
        return "Rushing Yards"
    if ("receiv" in compact or "reception" in compact) and ("yard" in compact or "yds" in compact):
        return "Receiving Yards"
    if "reception" in compact:
        return "Receptions"
    if any(s in compact for s in ("pointsreboundsassists", "ptsrebast", "pra")):
        return "PRA"
    if any(s in compact for s in ("3pm", "threes", "threepoint", "3point")):
        return "3PM"
    if "rebound" in compact:
        return "Rebounds"
    if "assist" in compact:
        return "Assists"
    if "shot" in compact or "sog" in compact:
        return "SOG"
    if "goal" in compact:
        return "Goals"
    if "point" in compact or compact in ("pts",):
        return "Points"
    return None


def pick_line(row):
    value = first(row, "line", "bet_line", "buy_down_line", "buydown_total", "buy_down_over", "main_line", "fd_main", "total_line", "target_line", "current_total", "closing_line", "point")
    parsed = number(value)
    if parsed is None and value is not None:
        match = TOTAL_PICK.fullmatch(str(value))
        parsed = number(match.group(2)) if match else None
    if parsed is None:
        for key in ("selection", "pick", "bet", "market", "side"):
            match = TOTAL_PICK.fullmatch(str(row.get(key) or ""))
            if match:
                return number(match.group(2))
    return parsed


def matchup_teams(value):
    return [text(part) for part in re.split(r"\s*@\s*|\s+(?:at|vs?\.?)\s+", str(value or ""), flags=re.I)]


def play_key(row, repo):
    """Identify a displayed pick; soccer can show two lines for the same match."""
    player = row.get("player")
    return (row.get("date", ""), text(player) if player else " @ ".join(matchup_teams(row.get("matchup"))),
            (category(row) or text(row.get("market"))) if player else "total", row.get("side", ""),
            number(row.get("line")) if repo == "Soccer-Scoring-Model" else None)


def same_bet(play, other):
    """Match a README pick to a ledger row, tolerating short and full team names."""
    repo = play["repo"]
    mine, theirs = play_key(play, repo), play_key(other, repo)
    if other["repo"] != repo or mine[0] != theirs[0] or mine[2:] != theirs[2:]:
        return False
    if play["player"]:
        return mine[1] == theirs[1]
    a, b = matchup_teams(play["matchup"]), matchup_teams(other["matchup"])
    return len(a) == len(b) == 2 and all(x and y and (x in y or y in x) for x, y in zip(a, b))


def index_by_day(rows):
    index = defaultdict(list)
    for row in rows:
        index[row["repo"], row["date"]].append(row)
    return index


def enrich(play, candidates):
    """Borrow game facts from ledgers without letting them decide what was a PLAY."""
    for other in candidates:
        if not same_bet(play, other):
            continue
        same_line = play["line"] == other["line"]
        for field in ("game_id", "league", "team", "matchup", "source_event_id",
                      *(("odds", "projection", "probability") if same_line else ())):
            if play.get(field) in (None, "") and other.get(field) not in (None, ""):
                play[field] = other[field]
        if play["actual"] is None and other["actual"] is not None:
            play["actual"] = other["actual"]
        if same_line and not play["result"] and other["result"]:
            play["result"] = other["result"]
            if play["repo"] == "NFL-Player-Props":
                play["source_result"], play["source_actual"] = other["result"], other["actual"]
    if play["actual"] is not None and play["line"] is not None and not play["result"]:
        diff = play["actual"] - play["line"]
        play["result"] = "PUSH" if diff == 0 else ("WIN" if (diff > 0) == (play["side"] == "over") else "LOSS")


def identity(row):
    if row.get("source") == "readme":
        return ("readme", row["repo"], *play_key(row, row["repo"]))
    subject = row.get("player") or row.get("matchup") or row.get("game_id") or row.get("source_event_id")
    if not row.get("player"):
        subject = re.sub(r"\s+(?:@|at|vs?\.?)\s+", " @ ", str(subject or ""), flags=re.I)
    market = row.get("market") if row.get("player") else "total"
    return (row.get("date", ""), row.get("sport", ""), text(subject), text(market))


def merge_snapshot(picks, row):
    key = identity(row)
    old = picks.get(key)
    start = timestamp(row.get("scheduled_at"))
    observed = timestamp(row.get("snapshot_at"))
    eligible = not (start and observed and observed >= start)
    if not old:
        if eligible:
            picks[key] = row
        return
    old_time = timestamp(old.get("snapshot_at"))
    newer = eligible and (not old_time or (observed and observed >= old_time))
    chosen, other = (row, old) if newer else (old, row)
    # Actuals are game facts; grades and prices belong to a particular snapshot.
    if other.get("espn_verified") and other.get("actual") is not None:
        for field in ("actual", "espn_verified", "espn_event_id", "driver"):
            if field in other:
                chosen[field] = other[field]
    elif chosen.get("actual") is None and other.get("actual") is not None:
        chosen["actual"] = other["actual"]
    if other.get("forensics") and not chosen.get("forensics"):
        chosen["forensics"] = other["forensics"]
    if chosen.get("actual") is not None and chosen.get("line") is not None and chosen.get("side"):
        diff = chosen["actual"] - chosen["line"]
        chosen["result"] = "PUSH" if diff == 0 else ("WIN" if (diff > 0) == (chosen["side"] == "over") else "LOSS")
    elif chosen.get("line") == other.get("line") and chosen.get("side") == other.get("side"):
        if not chosen.get("result"):
            chosen["result"] = other.get("result", "")
    picks[key] = chosen


def normalize(row, repo):
    if not isinstance(row, dict) or not decision(row):
        return None
    d = day_of(row)
    start = scheduled_at(row)
    snapshot = next((parsed for key in ("issued", "forecast_at_utc", "snapshot_at", "generated_at",
                                         "odds_retrieved_at", "updated_at")
                     if (parsed := timestamp(row.get(key)))), None)
    sport, _ = REPOS[repo]
    player = first(row, "player", "player_name", "athlete")
    market = str(first(row, "market", "prop_type", "stat_category", "stat") or "")
    side = str(first(row, "side", "selection", "pick", "bet", "target_line") or "").lower()
    selection = next((match for key in ("selection", "pick", "bet", "target_line", "line", "market", "side")
                      if (match := TOTAL_PICK.fullmatch(str(row.get(key) or "")))), None)
    if not side and selection:
        side = selection.group(1).lower()
    side_pick = TOTAL_PICK.fullmatch(side)
    if side_pick:
        side = side_pick.group(1).lower()
    if not side and market.lower() in ("over", "under"):
        side = market.lower()
    if not side and repo == "NFL-Scoring-Model" and row.get("buy_down_over") not in (None, ""):
        side = "over"
    if not side and player and (category(row) or repo == "NFL-Player-Props"):
        side = "over"
    if side.startswith("over") or side == "o":
        side = "over"
    elif side.startswith("under") or side == "u":
        side = "under"
    else:
        side = ""
    probability = next((value for key in ("win_probability", "model_probability", "model_prob", "probability",
                                           "probability_under" if side == "under" else "probability_over",
                                           "win_pct", "win %", "win_percentage", "prob", "hit_probability",
                                           "hit_estimate", "hit estimate", "hit_estimate_pct", "hit estimate / win %")
                        if (value := number(first(row, key))) is not None), None)
    if probability is not None:
        if probability > 1:
            probability /= 100
        if not 0 <= probability <= 1:
            probability = None
    result = str(first(row, "buydown_result", "result", "outcome", "grade") or "").upper()
    result = {"W": "WIN", "L": "LOSS", "P": "PUSH"}.get(result, result)
    if result not in ("WIN", "LOSS", "PUSH"):
        result = ""
    actual = number(first(row, "actual", "actual_value", "actual_stat", "actual_total", "final_total"))
    away, home = number(row.get("away_score")), number(row.get("home_score"))
    if actual is None and not player and away is not None and home is not None:
        actual = away + home
    score = re.fullmatch(r"\s*(\d+)\s*[-\u2013]\s*(\d+)\s*", str(row.get("score") or ""))
    if actual is None and not player and score:
        actual = sum(int(value) for value in score.groups())
    projection = number(first(row, "projection", "projected", "projected_value", "model_projection", "total_proj", "projected_total", "adjusted_projection", "ensemble_projection",
                              *(() if score else ("total",)), "proj_xg"))
    game_id = str(first(row, "game_id", "event_id", "game") or "")
    if not game_id.isdigit():
        game_id = ""
    matchup = str(first(row, "matchup") or "")
    if not matchup:
        away = first(row, "away_team", "team_a", "away")
        home = first(row, "home_team", "team_b", "home")
        if away and home:
            matchup = f"{away} @ {home}"
        elif player and row.get("team") and row.get("opponent"):
            matchup = f"{row['team']} vs {row['opponent']}"
    if not player and (not market or TOTAL_PICK.fullmatch(market)):
        market = side.capitalize()
    projection = forensics.sane_projection({"projection": projection, "sport": sport, "player": player})
    book = str(first(row, "book", "sportsbook", "bookmaker", "retail_book", "market_provider") or "")
    if not book and row.get("quote_source"):
        source = text(row["quote_source"])
        book = next((name for name in ("fanduel", "draftkings") if name in source), str(row["quote_source"]))
    odds = next((parsed for key in ("odds", "american_odds", "price", "selected_odds")
                 if (parsed := american_odds(row.get(key))) is not None), None)
    if odds is None and not player:
        odds = next((parsed for key in ("selection", "pick", "bet", "target_line", "line", "market", "side")
                     if TOTAL_PICK.fullmatch(str(row.get(key) or "")) and
                     (parsed := american_odds(row[key])) is not None), None)
    league = str(first(row, "league", "sport") or "").lower()
    source_sport = str(row.get("sport") or "").lower()
    return {
        "repo": repo, "sport": sport, "date": d.isoformat() if d else "",
        "scheduled_at": start.isoformat() if start else "",
        "snapshot_at": snapshot.isoformat() if snapshot else "",
        "game_id": game_id, "league": SOCCER_LEAGUES.get(source_sport) or SOCCER_LEAGUES.get(league, ""),
        "matchup": matchup,
        "player": str(player or ""), "team": str(first(row, "team", "team_abbr") or ""),
        "market": market, "category": (category(row) or "Unknown") if player else "Total",
        "market_type": "Alt" if (str(row.get("is_alternate", "")).lower() in ("true", "1", "yes") or
                                 any(x in market.lower() for x in ("alt", "alternate"))) else "Main",
        "line": pick_line(row), "side": side, "book": book,
        "decision": decision(row), "probability": probability,
        "projection": projection, "odds": odds,
        "result": result, "actual": actual,
        "reason": str(first(row, "reason", "gate_reason", "block_code", "veto") or ""),
        "tier": str(row.get("play_tier") or ""),
        **({"source_event_id": str(row.get("event_id") or ""),
            "source_result": result, "source_actual": actual} if repo == "NFL-Player-Props" else {}),
    }


def rows_from_json(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        rows = []
        for key in ("picks", "plays", "records", "slate", "games", "results", "props", "watchlist"):
            if isinstance(data.get(key), list):
                rows.extend({**({"generated_at": data["generated_at"]} if data.get("generated_at") else {}), **row}
                            if isinstance(row, dict) else row for row in data[key])
        return rows
    return []


def ingest(fetcher=fetch, schedules=None, history=git_history, failed=None):
    """PLAY picks come only from upstream READMEs; CSV/JSON ledgers supply PASS picks and game facts."""
    picks = {}
    for repo in REPOS:
        filenames = [PROP_LOGS[repo]] if repo in PROP_LOGS else ["results/daily_slate.json", "results/history_log.csv"]
        if repo in TOTAL_LOGS:
            filenames.append(TOTAL_LOGS[repo])
        for filename in filenames:
            try:
                body = fetcher(RAW.format(repo, filename))
                rows = rows_from_json(json.loads(body)) if filename.endswith(".json") else csv.DictReader(io.StringIO(body))
                rows = sorted(rows, key=lambda row: str(first(row, "issued", "forecast_at_utc", "generated_at",
                                                              "odds_retrieved_at", "updated_at") or ""))
                for raw in rows:
                    row = normalize(raw, repo)
                    if row:
                        event_id = row.get("source_event_id") or row["game_id"]
                        if schedules is not None and row["scheduled_at"] and event_id:
                            schedules[(repo, event_id)] = row
                        merge_snapshot(picks, row)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError, csv.Error) as exc:
                print(f"Skipping {repo}/{filename}: {exc}", file=sys.stderr)
                if repo == "NFL-Scoring-Model" and filename == "results/daily_slate.json" and isinstance(exc, HTTPError) and exc.code == 404:
                    filenames.append("results/nfl_slate.json")

    plays = []
    for repo in REPOS:
        try:
            shown = final_plays(history(repo), repo, lambda row: play_key(row, repo))
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f"Skipping {repo} README history: {exc}", file=sys.stderr)
            if failed is not None:
                failed.add(repo)
            continue
        plays.extend({**normalize(raw, repo), "source": "readme"} for raw in shown)
    ledger = index_by_day(picks.values())
    for play in plays:
        enrich(play, ledger[play["repo"], play["date"]])
    picks = pass_only(picks, plays)
    for play in plays:
        merge_snapshot(picks, play)
    return picks


def pass_only(picks, plays):
    shown = index_by_day(plays)
    return {key: row for key, row in picks.items() if row["decision"] == "PASS" and
            not any(same_bet(play, row) for play in shown[row["repo"], row["date"]])}


def teams(event):
    competitions = event.get("competitions") or []
    return competitions[0].get("competitors", []) if competitions else []


def team_names(competitor):
    team = competitor.get("team") or {}
    names = {text(team.get(k)) for k in ("abbreviation", "displayName", "shortDisplayName", "name", "location")} - {""}
    aliases = {"LAR": "la", "WSH": "was", "TB": "tbl", "NJ": "njd", "LA": "lak", "SJ": "sjs", "UTAH": "uta",
               "GS": "gsw", "SA": "sas", "NY": "nyk", "NO": "nop"}
    if team.get("abbreviation") in aliases:
        names.add(aliases[team["abbreviation"]])
    return names


def match_event(row, events):
    if row["game_id"]:
        matches = [e for e in events if str(e.get("id")) == row["game_id"]]
        if len(matches) == 1:
            return matches[0]
        return None
    parts = re.split(r"\s+(?:@|at|vs?\.?)\s+", row["matchup"], flags=re.I)
    if len(parts) != 2:
        if not (row["player"] and row["team"]):
            return None
        matches = [e for e in events if (start := timestamp(e.get("date")))
                   and start.astimezone(ET).date().isoformat() == row["date"]
                   and any(text(row["team"]) in team_names(c) for c in teams(e))]
        return matches[0] if len(matches) == 1 else None
    matches = []
    for event in events:
        competitors = teams(event)
        if len(competitors) != 2:
            continue
        names = [team_names(c) for c in competitors]
        if any(text(parts[0]) in names[i] and text(parts[1]) in names[1-i] for i in (0, 1)):
            matches.append(event)
    return matches[0] if len(matches) == 1 else None


def final(event):
    competitions = event.get("competitions") or []
    status = (competitions[0].get("status") if competitions else None) or event.get("status") or {}
    return bool((status.get("type") or {}).get("completed"))


def player_stat(summary, row):
    if row["sport"] == "NFL":
        return nfl_player_stat(summary, row)
    matches = []
    for team in summary.get("boxscore", {}).get("players", []):
        team_info = team.get("team") or {}
        if row["team"] and text(row["team"]) not in team_names({"team": team_info}):
            continue
        for group in team.get("statistics", []):
            labels = group.get("labels") or group.get("names") or []
            for athlete in group.get("athletes", []):
                person = athlete.get("athlete") or {}
                if text(person.get("displayName")) != text(row["player"]):
                    continue
                stats = dict(zip((str(x).upper() for x in labels), athlete.get("stats") or []))
                matches.append(stats)
    if len(matches) != 1:
        return None
    stats = matches[0]
    aliases = {
        "Points": ("PTS", "POINTS"), "Rebounds": ("REB", "REBOUNDS", "TOT"),
        "Assists": ("AST", "ASSISTS"), "3PM": ("3PT", "3PM", "3PTM"),
        # ESPN labels NHL shots on goal "S"; its "SOG" column is shootout goals.
        "Goals": ("G", "GOALS"), "SOG": ("S", "SOG", "SHOTS"),
    }
    def get(cat):
        for label in aliases[cat]:
            if label in stats:
                return number(str(stats[label]).split("-")[0])
        return None
    if row["category"] == "PRA":
        values = [get(cat) for cat in ("Points", "Rebounds", "Assists")]
        return sum(values) if all(v is not None for v in values) else None
    if row["category"] == "Points" and row["sport"] == "NHL":
        goals, assists = get("Goals"), get("Assists")
        return goals + assists if goals is not None and assists is not None else get("Points")
    return get(row["category"]) if row["category"] in aliases else None


def nfl_player_stat(summary, row):
    matches = []
    for team in summary.get("boxscore", {}).get("players", []):
        if row["team"] and text(row["team"]) not in team_names({"team": team.get("team") or {}}):
            continue
        for group in team.get("statistics", []):
            labels = group.get("labels") or group.get("names") or []
            for athlete in group.get("athletes", []):
                if text((athlete.get("athlete") or {}).get("displayName")) == text(row["player"]):
                    if athlete.get("didNotPlay"):
                        return None
                    matches.append((text(group.get("name")), dict(zip(
                        (str(label).upper() for label in labels), athlete.get("stats") or []))))
    if not matches:
        return None
    category_name = row["category"]
    groups = {"Passing Yards": "passing", "Passing Attempts": "passing",
              "Rushing Yards": "rushing", "Receiving Yards": "receiving", "Receptions": "receiving"}
    if category_name == "Anytime TD":
        # Passing touchdowns belong to the receiver, not the passer.
        eligible = [stats for name, stats in matches if name in
                    ("rushing", "receiving", "kickreturns", "puntreturns", "fumbles", "defensive", "interceptions")]
        if not eligible or any("TD" not in stats or number(stats["TD"]) is None for stats in eligible):
            return None
        return sum(number(stats["TD"]) for stats in eligible)
    name = groups.get(category_name)
    selected = [stats for group, stats in matches if group == name]
    if len(selected) != 1:
        return None
    stats = selected[0]
    if category_name == "Passing Attempts":
        if "C/ATT" in stats:
            parts = str(stats["C/ATT"]).split("/")
            return number(parts[1]) if len(parts) == 2 else None
        return number(stats.get("ATT"))
    return number(stats.get("REC" if category_name == "Receptions" else "YDS"))


def sport_path(row):
    return REPOS[row["repo"]][1] or ("soccer/" + row["league"] if row.get("league") else None)


def find_event(row, fetcher, scoreboards):
    path, d = sport_path(row), day_of(row)
    if not path or not d:
        return None
    # Eastern evening games can be listed under the next UTC date.
    events = []
    for day in (d - timedelta(days=1), d, d + timedelta(days=1)):
        key = path, day
        if key not in scoreboards:
            try:
                scoreboards[key] = json.loads(fetcher(ESPN.format(path, f"scoreboard?dates={day:%Y%m%d}&limit=1000"))).get("events", [])
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                print(f"Scoreboard unavailable {path} {day}: {exc}", file=sys.stderr)
                scoreboards[key] = []
        events.extend(scoreboards[key])
    events = list({str(event.get("id")): event for event in events}.values())
    # NHL's published game IDs belong to the NHL feed, not ESPN.
    return match_event({**row, "game_id": ""} if row["sport"] == "NHL" else row, events)


def box_note(summary, row):
    box = summary.get("boxscore") or {}
    if row["sport"] == "NFL" and row["player"]:
        parts = []
        for team in box.get("players", []):
            if row["team"] and text(row["team"]) not in team_names({"team": team.get("team") or {}}):
                continue
            for group in team.get("statistics", []):
                for athlete in group.get("athletes", []):
                    if text((athlete.get("athlete") or {}).get("displayName")) != text(row["player"]):
                        continue
                    stats = dict(zip((str(x).upper() for x in group.get("labels") or group.get("names") or []),
                                     athlete.get("stats") or []))
                    name = text(group.get("name"))
                    for label, description in (("C/ATT", "passing C/ATT"), ("CAR", "carries"),
                                               ("REC", "receptions"), ("TGTS", "targets"), ("TD", "TD")):
                        if stats.get(label) not in (None, "") and (label != "TD" or name in ("rushing", "receiving")):
                            parts.append(f"{stats[label]} {name + ' ' if label == 'TD' else ''}{description}")
        return ", ".join(parts)
    if row["player"]:
        for team in box.get("players", []):
            for group in team.get("statistics", []):
                labels = [str(x).upper() for x in group.get("labels") or group.get("names") or []]
                for athlete in group.get("athletes", []):
                    if text((athlete.get("athlete") or {}).get("displayName")) != text(row["player"]):
                        continue
                    if athlete.get("didNotPlay"):
                        return "Did not play"
                    stats = dict(zip(labels, athlete.get("stats") or []))
                    shots = "S" if row["sport"] == "NHL" and "S" in stats else "SOG"
                    parts = [f"{stats[k]} {'SOG' if k == shots else k}"
                             for k in ("MIN", "TOI", "FG", shots) if stats.get(k)]
                    if athlete.get("starter") is False and row["sport"] == "NBA":
                        parts.insert(0, "Bench")
                    return ", ".join(parts)
        return ""
    totals = defaultdict(list)
    for team in box.get("teams", []):
        for stat in team.get("statistics", []):
            totals[stat.get("name")].append(str(stat.get("displayValue", "")))

    def combined(name):
        values = [[number(x) for x in re.split(r"[-/]", v)] for v in totals.get(name, [])]
        if len(values) != 2 or any(None in v for v in values) or len(values[0]) != len(values[1]):
            return None
        return [sum(pair) for pair in zip(*values)]

    parts = []
    for name, label in (("fieldGoalsMade-fieldGoalsAttempted", "FG"),
                        ("threePointFieldGoalsMade-threePointFieldGoalsAttempted", "3PT")):
        shots = combined(name)
        if shots and len(shots) == 2 and shots[1]:
            parts.append(f"{label} {100 * shots[0] / shots[1]:.0f}% ({shots[0]:.0f}-{shots[1]:.0f})")
    for name, label in (("totalOffensivePlays", "plays"), ("totalYards", "yards"), ("turnovers", "turnovers"),
                        ("totalTurnovers", "turnovers"), ("totalShots", "shots"), ("shotsTotal", "shots")):
        value = combined(name)
        if value and len(value) == 1 and not any(p.endswith(f" {label}") for p in parts):
            parts.append(f"{value[0]:.0f} {label}")
    return ", ".join(parts[:3])


def add_drivers(rows, fetcher=fetch):
    scoreboards = {}
    for row in rows:
        if row.get("driver") or not sport_path(row):
            continue
        # NHL upstream IDs are not ESPN event IDs.
        event_id = row["game_id"] if row["sport"] != "NHL" else ""
        if not event_id:
            event = find_event({**row, "game_id": ""}, fetcher, scoreboards)
            event_id = event and event.get("id")
        if not event_id:
            continue
        try:
            note = box_note(json.loads(fetcher(ESPN.format(sport_path(row), f"summary?event={event_id}"))), row)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"Boxscore unavailable {event_id}: {exc}", file=sys.stderr)
            continue
        if note:
            row["driver"] = note


def add_forensics(rows, fetcher=fetch):
    """Attach box-score evidence to every graded PLAY and PASS row, fetching each game once."""
    scoreboards, summaries = {}, {}
    for row in rows:
        path = sport_path(row)
        if row.get("forensics") or not row["result"] or not path:
            continue
        event_id = row.get("espn_event_id") or (row["game_id"] if row["sport"] != "NHL" else "")
        if not event_id:
            event = find_event({**row, "game_id": ""}, fetcher, scoreboards)
            event_id = event and str(event.get("id"))
        if not event_id:
            continue
        key = path, event_id
        if key not in summaries:
            try:
                summaries[key] = json.loads(fetcher(ESPN.format(path, f"summary?event={event_id}")))
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                print(f"Boxscore unavailable {key}: {exc}", file=sys.stderr)
                summaries[key] = {}
        if row["player"]:
            found = forensics.player_forensics(summaries[key], row)
        else:
            found = forensics.game_forensics(summaries[key], row["sport"])
        if found:
            row["forensics"] = {"event_id": event_id, **found}


def driver_note(row):
    if row.get("driver"):
        return row["driver"]
    parts = re.split(r"\s*[;|]\s*", row["reason"])
    for pattern in (r"\b(OUT|DOUBT)\b", r"\bpace\b|plays/min|\bmph\b|goalies:"):
        for part in parts:
            if re.search(pattern, part, re.I) and not part.lower().startswith("no reported"):
                return f"Pregame: {part[:70]}"
    if row["actual"] is not None and row["line"] is not None:
        return f"No box detail; finished {row['actual'] - row['line']:+.1f} vs line"
    return "No box detail"


def grade(picks, fetcher=fetch):
    scoreboards, summaries = {}, {}
    for row in picks.values():
        if row["result"] and row["actual"] is not None and (row["repo"] != "NFL-Player-Props" or row.get("espn_verified")):
            continue
        path = sport_path(row)
        event = find_event(row, fetcher, scoreboards)
        if not event:
            continue
        start = timestamp(event.get("date"))
        if start:
            row["scheduled_at"] = start.isoformat()
            row["date"] = start.astimezone(ET).date().isoformat()
        if not final(event):
            continue
        if row["player"]:
            key = path, str(event["id"])
            if key not in summaries:
                try:
                    summaries[key] = json.loads(fetcher(ESPN.format(path, f"summary?event={event['id']}")))
                except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                    print(f"Boxscore unavailable {key}: {exc}", file=sys.stderr)
                    summaries[key] = {}
            actual = player_stat(summaries[key], row)
        else:
            scores = [number(c.get("score")) for c in teams(event)]
            actual = sum(scores) if len(scores) == 2 and all(s is not None for s in scores) else None
        if actual is None:
            continue
        row["actual"] = actual
        if row["repo"] == "NFL-Player-Props":
            row["espn_verified"] = True
            row["espn_event_id"] = str(event["id"])
            row["driver"] = box_note(summaries[key], row)
            scores = [f"{(c.get('team') or {}).get('abbreviation', '')} {c.get('score', '')}" for c in teams(event)]
            if len(scores) == 2:
                row["driver"] = "; ".join(filter(None, (", ".join(scores), row["driver"])))
        if (not row["result"] or row["repo"] == "NFL-Player-Props") and row["line"] is not None and row["side"]:
            diff = actual - row["line"]
            row["result"] = "PUSH" if diff == 0 else ("WIN" if (diff > 0) == (row["side"] == "over") else "LOSS")


def metrics(rows):
    wins = sum(r["result"] == "WIN" for r in rows)
    losses = sum(r["result"] == "LOSS" for r in rows)
    pushes = sum(r["result"] == "PUSH" for r in rows)
    priced = [r for r in rows if r["result"] in ("WIN", "LOSS") and r["odds"] is not None and abs(r["odds"]) >= 100]
    profit = sum((-1 if r["result"] == "LOSS" else (r["odds"] / 100 if r["odds"] > 0 else 100 / -r["odds"])) for r in priced)
    errors = [r["actual"] - r["projection"] for r in rows if r["actual"] is not None and r["projection"] is not None]
    return {"wins": wins, "losses": losses, "pushes": pushes,
            "win_pct": round(100 * wins / (wins + losses), 2) if wins + losses else None,
            "roi_pct": round(100 * profit / len(priced), 2) if priced else None,
            "priced_bets": len(priced), "projection_error": round(sum(errors) / len(errors), 2) if errors else None}


def bucket(p):
    if p is None:
        return "Unknown"
    return "<65%" if p < .65 else "65.0%-69.9%" if p < .70 else "70.0%-74.9%" if p < .75 else "75.0%+"


def grouped(rows, fields):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[field] for field in fields)].append(row)
    return [{**dict(zip(fields, key)), **metrics(group)} for key, group in sorted(groups.items())]


def analytics(picks, today=None):
    today = today or datetime.now(ET).date()
    # Copy only rows that need correcting so driver notes still reach the originals.
    rows = [r if forensics.sane_projection(r) == r.get("projection") else {**r, "projection": None}
            for r in picks.values()]
    graded = [r for r in rows if r["result"]]
    props = [{**r, "bucket": bucket(r["probability"])} for r in graded if r["repo"] in ("NBA-Player-Props", "NHL-Player-Props", "NFL-Player-Props")]
    alerts = []
    for sport in REPOS.values():
        name = sport[0]
        if any(a.get("sport") == name and a["type"] == "projection_drift" for a in alerts):
            continue
        recent = [r for r in rows if r["sport"] == name and r["category"] == "Total" and r["date"] and
                  (today - timedelta(days=6)).isoformat() <= r["date"] <= today.isoformat()]
        # Average per game: Over and Under rows for one game must not count twice.
        games = defaultdict(list)
        for r in recent:
            if r["actual"] is not None and r["projection"] is not None:
                games[r["date"], text(r["matchup"])].append(r["actual"] - r["projection"])
        errors = [sum(values) / len(values) for values in games.values()]
        if errors and sum(errors) / len(errors) < -4:
            alerts.append({"type": "projection_drift", "sport": name, "sample": len(errors),
                           "message": f"{name} totals over-projected by {-sum(errors)/len(errors):.2f} points per game over 7 days."})
    vetoes = defaultdict(list)
    for row in graded:
        reason = row["reason"].strip()
        if row["decision"] == "PASS" and reason and not re.search(r";|\band\b", reason, re.I):
            vetoes[(row["sport"], reason)].append(row)
    for (sport, reason), group in sorted(vetoes.items()):
        m = metrics(group)
        if m["win_pct"] is not None and m["win_pct"] > 57:
            alerts.append({"type": "missed_gem", "sport": sport, "sample": m["wins"] + m["losses"],
                           "message": f"{sport} PASS segment '{reason}' won {m['win_pct']:.2f}% (single stated reason; consensus not verified)."})
    totals = [r for r in graded if not r["player"] and r["category"] == "Total"]
    player_props = [r for r in graded if r["repo"].endswith("Player-Props")]
    nfl_props = [r for r in rows if r["repo"] == "NFL-Player-Props"]
    recent_nfl = []
    dates = sorted({r["date"] for r in nfl_props if r["date"] and r["date"] <= today.isoformat()}, reverse=True)[:5]
    for day in dates:
        day_rows = [r for r in nfl_props if r["date"] == day]
        for market in ("Anytime TD", "Passing Yards", "Rushing Yards", "Receiving Yards", "Receptions", "Passing Attempts"):
            candidates = [r for r in day_rows if r["category"] == market]
            if candidates:
                recent_nfl.append(max(candidates, key=lambda r: (bool(r.get("espn_verified")), bool(r["result"]),
                                                                 r["decision"] == "PLAY")))
    recent_by_repo = defaultdict(list)
    for row in sorted(graded, key=lambda r: r["date"], reverse=True):
        recent_by_repo[row["repo"]].append(row)
    groups = sorted(recent_by_repo.values(), key=lambda group: group[0]["date"], reverse=True)
    recent = [row for batch in zip_longest(*groups) for row in batch if row is not None][:10]
    return {"overall": grouped(graded, ("sport", "decision")),
            "game_totals": grouped(totals, ("sport", "decision")),
            "player_props": grouped(player_props, ("sport", "decision")), "prop_tiers": grouped(props, ("sport", "bucket", "market_type", "category")),
            "prop_buckets": grouped(props, ("sport", "bucket")), "alerts": alerts,
            "nfl_prop_markets": grouped([r for r in player_props if r["repo"] == "NFL-Player-Props"], ("category", "decision")),
            "recent_nfl_audit": recent_nfl,
            "nfl_prop_verification": {"total": len(nfl_props),
                                      "espn_verified": sum(bool(r.get("espn_verified")) for r in nfl_props),
                                      "pending_through_today": sum(not r["result"] and bool(r["date"]) and
                                                                   r["date"] <= today.isoformat() for r in nfl_props)},
            "forensics": forensics.analyze(rows, metrics),
            "yesterday_plays": sorted((r for r in graded if r["decision"] == "PLAY" and
                                        r.get("tier") in forensics.PLAY_TIERS and
                                        (r["player"] or r["side"] == "over") and
                                        r["date"] == (today - timedelta(days=1)).isoformat()),
                                       key=lambda r: (r["sport"], r["repo"], r["player"] or r["matchup"])),
            "recent_audit": recent,
            "pending": sum(not r["result"] for r in rows), "total_picks": len(rows)}


def pct(value):
    return "—" if value is None else f"{value:.2f}%"


def safe(value):
    return str("—" if value is None or value == "" else value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def table_row(labels, r):
    r = r or {**metrics([])}
    return (f"| {' | '.join(labels)} | {r['wins']}-{r['losses']}-{r['pushes']} | {pct(r['win_pct'])} | "
            f"{pct(r['roi_pct'])} | {r['priced_bets']} |")


def render(data):
    lines = ["# Sports Model Tracker"]
    for title, key, sports in (("Game Totals", "game_totals", SPORTS), ("Player Props", "player_props", PROP_SPORTS)):
        found = {(r["sport"], r["decision"]): r for r in data[key]}
        lines += ["", f"## {title} — PLAY vs. PASS by Sport", "",
                  "| Sport | Decision | W-L-P | Win % | ROI % | Priced Bets |", "|---|---|---:|---:|---:|---:|"]
        lines += [table_row((s, d), found.get((s, d))) for s in sports for d in ("PLAY", "PASS")]
    found = {(r["sport"], r["bucket"]): r for r in data["prop_buckets"]}
    lines += ["", "## Prop Win % by Probability Bucket", "",
              "Buckets combine PLAY and hypothetical PASS picks; they do not establish an exact optimal cutoff.",
              "",
              "| Sport | Bucket | W-L-P | Win % | ROI % | Priced Bets |", "|---|---|---:|---:|---:|---:|"]
    for sport in PROP_SPORTS:
        buckets = BUCKETS + (("Unknown",) if (sport, "Unknown") in found else ())
        lines += [table_row((sport, b), found.get((sport, b))) for b in buckets]
    markets = {(r["category"], r["decision"]): r for r in data["nfl_prop_markets"]}
    lines += ["", "## NFL Props — Hit Rate & ROI by Market", "",
              "The final pre-game snapshot is not a confirmed wager. Unverified results use source-ledger grades.",
              "",
              "| Market | Decision | W-L-P | Hit % | ROI % | Priced Bets |", "|---|---|---:|---:|---:|---:|"]
    for market in ("Anytime TD", "Passing Yards", "Rushing Yards", "Receiving Yards", "Receptions", "Passing Attempts"):
        lines += [table_row((market, decision), markets.get((market, decision))) for decision in ("PLAY", "PASS")]
    lines += ["", "## Recent NFL Prop Box-Score Audit", "",
              "Dates are scheduled game dates in ET. ESPN-verified rows include the final score and available player usage; other actuals and results are upstream and have not been independently verified.",
              f"ESPN-verified: {data['nfl_prop_verification']['espn_verified']} of {data['nfl_prop_verification']['total']} NFL picks. "
              f"Pending through the current ET date: {data['nfl_prop_verification']['pending_through_today']}.",
              "", "| Date (ET) | Player | Market | Side / line | Projection | Actual | Result | Evidence / box-score context |",
              "|---|---|---|---|---:|---:|---|---|"]
    for r in data["recent_nfl_audit"]:
        note = ("ESPN: " + r.get("driver", "box score")) if r.get("espn_verified") else "Source ledger; ESPN not verified"
        if r.get("espn_verified") and r.get("source_result") and r["source_result"] != r["result"]:
            note += f"; source result {r['source_result']}, actual {r.get('source_actual')}"
        lines.append(f"| {safe(r['date'])} | {safe(r['player'])} ({safe(r['team'])}) | {safe(r['category'])} | {safe(r['side'])} {safe(r['line'])} | {safe(r['projection'])} | {safe(r['actual'])} | {safe(r['result'] or 'PENDING')} | {safe(note)} |")
    lines += ["", "## Top Automated Calibration Insights", ""]
    lines += [f"- {safe(a['message'])} (n={a['sample']})" for a in data["alerts"][:5]] or ["- No alerts yet."]
    lines += forensics.render(data["forensics"])
    lines += ["", "## Yesterday's Graded PLAY Picks", "",
              "TOP PRIORITY and STRONG LEAN Overs and player props only.", "",
              "| Date (ET) | Sport | Pick | Tier | Side / line | Result | Actual |",
              "|---|---|---|---|---|---|---:|"]
    for r in data["yesterday_plays"]:
        lines.append(f"| {safe(r['date'])} | {safe(r['repo'])} | {safe(r['player'] or r['matchup'])} {safe(r['market'])} | {safe(r['tier'])} | {safe(r['side'])} {safe(r['line'])} | {r['result']} | {safe(r['actual'])} |")
    lines += ["", "## Recent Box-Score Audit", "", "| Date (ET) | Sport | Pick | Decision | Result | Actual | Error | Driver / Box-Score Note |",
              "|---|---|---|---|---|---:|---:|---|"]
    for r in data["recent_audit"]:
        error = r["actual"] - r["projection"] if r["actual"] is not None and r["projection"] is not None else None
        lines.append(f"| {safe(r['date'])} | {safe(r['sport'])} | {safe(r['player'] or r['matchup'])} {safe(r['market'])} {safe(r['line'])} | {r['decision']} | {r['result']} | {safe(r['actual'])} | {f'{error:+.2f}' if error is not None else '—'} | {safe(driver_note(r))} |")
    lines += ["", f"Pending: {data['pending']} of {data['total_picks']} picks.",
              "Win % excludes pushes. ROI uses one-unit stakes on graded picks with valid American odds; missing odds are excluded. PASS returns are hypothetical.",
              "Probability tiers use published model probabilities only; unknown values are not inferred. Full market/category breakdown and sample sizes are in `analytics_insights.json`.", ""]
    return "\n".join(lines)


def main():
    RESULTS.mkdir(exist_ok=True)
    cache_path = RESULTS / "audit_log.json"
    try:
        saved = json.loads(cache_path.read_text())
    except FileNotFoundError:
        saved = []
    schedules, failed = {}, set()
    fresh = ingest(schedules=schedules, failed=failed)
    plays = [row for row in fresh.values() if row.get("source") == "readme"]
    ledger = index_by_day(saved)
    for play in plays:
        enrich(play, ledger[play["repo"], play["date"]])
    picks = {}
    for row in saved:
        event_id = row.get("source_event_id") or row.get("game_id")
        known = schedules.get((row["repo"], event_id))
        if known:
            row["date"], row["scheduled_at"] = known["date"], known["scheduled_at"]
            if not row.get("player") and known.get("matchup"):
                row["matchup"] = known["matchup"]
        # Drop cached ledger PLAYs and README picks no longer in a final snapshot.
        if row.get("source") == "readme":
            if row["repo"] not in failed and identity(row) not in fresh:
                continue
        elif row["decision"] != "PASS":
            continue
        merge_snapshot(picks, row)
    for row in fresh.values():
        merge_snapshot(picks, row)
    shown = {key: row for key, row in picks.items() if row.get("source") == "readme"}
    picks = {**pass_only(picks, list(shown.values())), **shown}
    grade(picks)
    # ESPN may correct a source date, so rebuild keys before aggregation.
    corrected = {}
    for row in picks.values():
        merge_snapshot(corrected, row)
    picks = corrected
    for row in picks.values():
        row["projection"] = forensics.sane_projection(row)
    add_forensics(picks.values())
    preview = analytics(picks)
    add_drivers(preview["recent_audit"] + preview["yesterday_plays"])
    insights = analytics(picks)
    cache_path.write_text(json.dumps(list(picks.values()), indent=2, allow_nan=False) + "\n")
    (RESULTS / "analytics_insights.json").write_text(json.dumps(insights, indent=2, allow_nan=False) + "\n")
    (RESULTS / "README.md").write_text(render(insights))


if __name__ == "__main__":
    main()
