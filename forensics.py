"""Extract ESPN box-score evidence and turn it into calibration insights."""

import re
from collections import Counter, defaultdict
from statistics import mean, median


PLAY_TIERS = ("TOP PRIORITY", "STRONG LEAN")
# Published projections outside these ranges are upstream arithmetic errors, not forecasts.
TOTAL_RANGES = {"NBA": (150, 320), "CBB": (80, 240), "CFB": (10, 130), "NFL": (10, 100),
                "NHL": (1, 15), "Soccer": (0.1, 10)}
CUT = "Volume/Minutes Cut (Blowout/Bench)"
LOW = "Low Opportunity Volume"
COLD = "Cold Shooting Variance (Got Volume)"
ROLE = "Role/Depth Shift"
MIN_SAMPLE = 10


def sane_projection(row):
    value = row.get("projection")
    if value is None or row.get("player") or row.get("sport") not in TOTAL_RANGES:
        return value
    low, high = TOTAL_RANGES[row["sport"]]
    return value if low <= value <= high else None


def _num(value):
    try:
        return float(str(value).strip().rstrip("%"))
    except ValueError:
        return None


def _clock(value):
    match = re.fullmatch(r"(\d+):(\d{2})", str(value or ""))
    return round(int(match.group(1)) + int(match.group(2)) / 60, 2) if match else _num(value)


def _part(value, index):
    parts = re.split(r"[-/]", str(value or ""))
    return _num(parts[index]) if len(parts) > index else None


def _key(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _competitors(summary):
    competitions = (summary.get("header") or {}).get("competitions") or [{}]
    return competitions[0].get("competitors") or []


def _margin(summary):
    scores = [_num(c.get("score")) for c in _competitors(summary)]
    return abs(scores[0] - scores[1]) if len(scores) == 2 and None not in scores else None


def _periods(summary):
    lines = [[_num(s.get("displayValue", s.get("value"))) for s in c.get("linescores") or []]
             for c in _competitors(summary)]
    if len(lines) != 2 or not lines[0] or len(lines[0]) != len(lines[1]) or None in lines[0] + lines[1]:
        return []
    return [a + b for a, b in zip(*lines)]


def _team_stats(summary):
    stats = defaultdict(list)
    for team in (summary.get("boxscore") or {}).get("teams") or []:
        for stat in team.get("statistics") or []:
            stats[stat.get("name")].append(stat.get("displayValue"))
    return stats


def _total(stats, name, index=0):
    values = [_part(v, index) for v in stats.get(name, [])]
    return sum(values) if len(values) == 2 and None not in values else None


def _ratio(made, attempted, scale=100):
    return round(scale * made / attempted, 1) if made is not None and attempted else None


def game_forensics(summary, sport):
    stats, periods = _team_stats(summary), _periods(summary)
    out = {}
    if periods:
        out["periods"] = periods
    if sport in ("NBA", "NFL", "CFB") and len(periods) >= 4:
        out["first_half"], out["second_half"] = sum(periods[:2]), sum(periods[2:4])
    elif sport == "CBB" and len(periods) >= 2:
        out["first_half"], out["second_half"] = periods[0], periods[1]
    spread = next((_num(p.get("spread")) for p in summary.get("pickcenter") or [] if p.get("spread") is not None), None)
    if spread is not None:
        out["spread"] = abs(spread)
    if sport in ("NBA", "CBB"):
        fg = "fieldGoalsMade-fieldGoalsAttempted"
        three = "threePointFieldGoalsMade-threePointFieldGoalsAttempted"
        free = "freeThrowsMade-freeThrowsAttempted"
        out["fg_pct"] = _ratio(_total(stats, fg), _total(stats, fg, 1))
        out["three_pct"] = _ratio(_total(stats, three), _total(stats, three, 1))
        out["ft_rate"] = _ratio(_total(stats, free, 1), _total(stats, fg, 1))
    elif sport == "NHL":
        out["sog"] = _total(stats, "shotsTotal")
        out["pp_goals"] = _total(stats, "powerPlayGoals")
        out["goalie_sv"] = _starting_goalies(summary)
    elif sport in ("NFL", "CFB"):
        out["yards"] = _total(stats, "totalYards")
        out["turnovers"] = _total(stats, "turnovers")
        out["rz_td_pct"] = _ratio(_total(stats, "redZoneAttempts"), _total(stats, "redZoneAttempts", 1))
    elif sport == "Soccer":
        out["shots"] = _total(stats, "totalShots")
        out["shots_on_target"] = _total(stats, "shotsOnTarget")
        possession = [_num(v) for v in stats.get("possessionPct", [])]
        if len(possession) == 2 and None not in possession:
            out["possession_gap"] = round(abs(possession[0] - possession[1]), 1)
        out.update(_soccer_events(summary))
        out["red_cards"] = _total(stats, "redCards") if "redCards" in stats else out.get("red_cards")
    return {k: v for k, v in out.items() if v not in (None, [])}


def _soccer_events(summary):
    events = summary.get("keyEvents") or []
    if not events:
        return {}
    goals = [e for e in events if e.get("scoringPlay") and not e.get("shootout")
             and (e.get("period") or {}).get("number") in (1, 2)]
    first = sum(e["period"]["number"] == 1 for e in goals)
    return {"first_half": first, "second_half": len(goals) - first,
            "early_goal": any(e["period"]["number"] == 1 and (e.get("clock") or {}).get("value", 9999) <= 900
                              for e in goals),
            "red_cards": sum("red card" in str((e.get("type") or {}).get("text", "")).lower() for e in events)}


def _athletes(summary):
    for team in (summary.get("boxscore") or {}).get("players") or []:
        for group in team.get("statistics") or []:
            labels = [str(x).upper() for x in group.get("labels") or group.get("names") or []]
            for athlete in group.get("athletes") or []:
                yield (team.get("team") or {}, _key(group.get("name")), athlete,
                       dict(zip(labels, athlete.get("stats") or [])))


def _starting_goalies(summary):
    goalies = defaultdict(list)
    for team, group, athlete, stats in _athletes(summary):
        if group.startswith("goal") or "SV%" in stats:
            goalies[team.get("abbreviation")].append((bool(athlete.get("starter")), _clock(stats.get("TOI")) or 0, stats))
    result = []
    for candidates in goalies.values():
        stats = max(candidates, key=lambda g: g[:2])[2]
        saves, faced = _num(stats.get("SV")), _num(stats.get("SA"))
        pct = _num(stats.get("SV%"))
        if pct is None and saves is not None and faced:
            pct = saves / faced
        if pct is not None:
            result.append(round(pct / 100 if pct > 1 else pct, 3))
    return result


def player_forensics(summary, row):
    """Return the player's box-score volume, or None when the player cannot be found."""
    found = [(group, athlete, stats) for _, group, athlete, stats in _athletes(summary)
             if _key((athlete.get("athlete") or {}).get("displayName")) == _key(row["player"])]
    if not found:
        return None
    out = {"margin": _margin(summary)}
    if any(athlete.get("didNotPlay") for _, athlete, _ in found):
        out["dnp"] = True
    elif row["sport"] == "NBA":
        stats = found[0][2]
        out.update(starter=found[0][1].get("starter"), minutes=_clock(stats.get("MIN")),
                   fga=_part(stats.get("FG"), 1), three_pa=_part(stats.get("3PT"), 1),
                   fta=_part(stats.get("FT"), 1))
    elif row["sport"] == "NHL":
        stats = found[0][2]
        # ESPN labels skater shots on goal "S"; its "SOG" column is shootout goals.
        shots = _num(stats.get("S", stats.get("SOG")))
        missed = _num(stats.get("SM"))
        out.update(toi=_clock(stats.get("TOI")), pp_toi=_clock(stats.get("PPTOI")), sog=shots,
                   attempts=None if shots is None or missed is None else shots + missed)
    else:
        for group, _, stats in found:
            if group == "receiving":
                out["targets"] = _num(stats.get("TGTS"))
            elif group == "rushing":
                out["carries"] = _num(stats.get("CAR"))
            elif group == "passing":
                out["pass_attempts"] = (_part(stats["C/ATT"], 1) if "C/ATT" in stats
                                        else _num(stats.get("ATT")))
        out["rz_touches"] = _red_zone_touches(summary, row["player"])
    return {k: v for k, v in out.items() if v is not None}


def _red_zone_touches(summary, player):
    """Count rushes and catches inside the 20 by matching ESPN's abbreviated play text."""
    drives = (summary.get("drives") or {}).get("previous") or []
    parts = player.split()
    if not drives or len(parts) < 2:
        return None
    name = rf"{re.escape(parts[0][0])}\.\s?{re.escape(parts[1])}\b"
    count = 0
    for play in (p for drive in drives for p in drive.get("plays") or []):
        kind = str((play.get("type") or {}).get("text", "")).lower()
        yards = (play.get("start") or {}).get("yardsToEndzone")
        text = str(play.get("text", ""))
        if yards is None or yards > 20 or "no play" in text.lower():
            continue
        if "rush" in kind:
            count += bool(re.match(rf"(?:\([^)]*\)\s*)*{name}", text))
        elif "reception" in kind or "passing touchdown" in kind:
            count += bool(re.search(rf"\bto {name}", text))
    return count


def _volume(row):
    """Return (playing time, opportunity, minimum opportunity needed) for a prop."""
    box, category, line = row["forensics"], row["category"], row.get("line") or 0
    if row["sport"] == "NBA":
        time = box.get("minutes")
        if category == "3PM":
            return time, box.get("three_pa"), 2 * line
        if category in ("Points", "PRA"):
            shots = box.get("fga")
            opportunity = None if shots is None else shots + .44 * box.get("fta", 0)
            return time, opportunity, line * (.7 if category == "Points" else .45)
        return time, time, 24
    if row["sport"] == "NHL":
        if category == "SOG":
            return box.get("toi"), box.get("attempts", box.get("sog")), line * 1.25
        return box.get("toi"), box.get("sog"), 2
    targets, carries = box.get("targets"), box.get("carries")
    if category == "Receiving Yards":
        return None, targets or 0, max(3, line / 12)
    if category == "Receptions":
        return None, targets or 0, line * 1.3
    if category == "Rushing Yards":
        return None, carries or 0, line / 5
    if category in ("Passing Yards", "Passing Attempts"):
        return None, box.get("pass_attempts"), line / 8 if category == "Passing Yards" else line * .9
    return None, (targets or 0) + (carries or 0), 6


def baselines(rows):
    """Median playing time and opportunity per player across audited games."""
    games = defaultdict(dict)
    for row in rows:
        if row.get("player") and row.get("forensics") and not row["forensics"].get("dnp"):
            time, opportunity, _ = _volume(row)
            games[row["sport"], _key(row["player"]), row["category"]][row["forensics"].get("event_id")] = (time, opportunity)
    result = {}
    for key, values in games.items():
        if len(values) >= 3:
            result[key] = tuple(median(v) if (v := [x[i] for x in values.values() if x[i] is not None]) else None
                                for i in (0, 1))
    return result


def root_cause(row, usual=None):
    box = row.get("forensics")
    if not box or row.get("result") not in ("WIN", "LOSS"):
        return None
    if box.get("dnp"):
        return ROLE
    time, opportunity, needed = _volume(row)
    usual_time, usual_opportunity = usual or (None, None)
    floor = {"NBA": 22, "NHL": 13}.get(row["sport"])
    short = time is not None and (time < .8 * usual_time if usual_time else time < floor)
    fell = (usual_opportunity and opportunity is not None and row["sport"] == "NFL"
            and opportunity < .6 * usual_opportunity)
    if row["result"] == "WIN":
        return "Hit: Volume Confirmed" if opportunity is not None and opportunity >= needed else "Hit: Beat Low Volume"
    if row.get("side") == "under":
        return "Under Miss: Volume/Efficiency Spike"
    blowout = (box.get("margin") or 0) >= {"NBA": 15, "NHL": 3, "NFL": 17}.get(row["sport"], 99)
    if (short or fell) and (blowout or box.get("starter") is False):
        return CUT
    if (short and usual_time) or fell:
        return ROLE
    if opportunity is None:
        return None
    if short or opportunity < needed:
        return LOW
    return COLD


def tier_group(row):
    """LEAN is reported with PASS because it is not played."""
    return "PASS" if row["decision"] == "PASS" or row.get("tier") == "LEAN" else "PLAY"


def _games(rows):
    """One entry per game, since a game can carry several Over/Under rows."""
    games = {}
    for row in sorted(rows, key=lambda r: (tier_group(r) != "PLAY", r.get("side") != "over")):
        if not row["player"] and row.get("forensics"):
            games.setdefault((row["sport"], row["forensics"].get("event_id")), row)
    return list(games.values())


def _average(values, digits=2):
    values = [v for v in values if v is not None]
    return round(mean(values), digits) if values else None


def _error(row):
    projection = sane_projection(row)
    return row["actual"] - projection if row.get("actual") is not None and projection is not None else None


def _stalled(row):
    box = row["forensics"]
    drag = box.get("spread", 0) >= 8.5 or "b2b" in row.get("reason", "").lower()
    return drag and box.get("second_half") is not None and box["first_half"] - box["second_half"] >= 8


def game_summary(rows):
    by_sport = defaultdict(list)
    for row in _games(rows):
        by_sport[row["sport"]].append(row)
    result = []
    for sport, games in sorted(by_sport.items()):
        def avg(field):
            return _average(g["forensics"].get(field) for g in games)
        details = {"NBA": ("fg_pct", "three_pct", "ft_rate"), "CBB": ("fg_pct", "three_pct", "ft_rate"),
                   "NHL": ("sog", "pp_goals"), "NFL": ("yards", "turnovers", "rz_td_pct"),
                   "CFB": ("yards", "turnovers", "rz_td_pct"),
                   "Soccer": ("shots_on_target", "shots", "possession_gap", "red_cards")}[sport]
        metrics = {name: avg(name) for name in details}
        if sport == "NHL":
            metrics["starter_sv"] = _average((s for g in games for s in g["forensics"].get("goalie_sv", [])), 3)
        if sport == "Soccer":
            metrics["early_goal_games"] = sum(bool(g["forensics"].get("early_goal")) for g in games)
        periods = [g["forensics"]["periods"] for g in games if g["forensics"].get("periods")]
        length = {"NHL": 3, "NBA": 4, "NFL": 4, "CFB": 4, "CBB": 2, "Soccer": 2}[sport]
        result.append({"sport": sport, "games": len(games),
                       "periods": [_average(p[i] for p in periods if len(p) > i) for i in range(length)],
                       "first_half": avg("first_half"), "second_half": avg("second_half"),
                       "projection_error": _average(_error(g) for g in games),
                       "stalled": sum(_stalled(g) for g in games), **metrics})
    return result


def root_causes(rows):
    usual = baselines(rows)
    counts = Counter()
    for row in rows:
        if row.get("player"):
            cause = root_cause(row, usual.get((row["sport"], _key(row["player"]), row["category"])))
            if cause:
                counts[row["sport"], row["category"], tier_group(row), cause] += 1
    return [{"sport": s, "market": m, "decision": d, "cause": c, "count": n}
            for (s, m, d, c), n in sorted(counts.items())]


def recommendations(rows, comparison, causes):
    notes = []
    games = _games(rows)
    halves = [g for g in games if g["sport"] in ("NBA", "CBB") and g["forensics"].get("second_half") is not None]
    drag = [g for g in halves if g["forensics"].get("spread", 0) >= 8.5 or "b2b" in g.get("reason", "").lower()]
    other = [g for g in halves if g not in drag]
    if len(drag) >= MIN_SAMPLE and len(other) >= MIN_SAMPLE:
        change = [_average(g["forensics"]["second_half"] - g["forensics"]["first_half"] for g in group)
                  for group in (drag, other)]
        if change[0] < change[1] - 2:
            notes.append(f"2H blowout drag: spread >= 8.5/B2B games moved {change[0]:+.1f} points 1H to 2H vs "
                         f"{change[1]:+.1f} otherwise (n={len(drag)}/{len(other)}); trim those totals by about "
                         f"{change[1] - change[0]:.1f} points.")
    threes = {}
    for row in rows:
        if row.get("category") == "3PM" and row.get("side") == "over" and row["result"] in ("WIN", "LOSS"):
            attempts = (row.get("forensics") or {}).get("three_pa")
            if attempts is not None:
                threes[row["date"], _key(row["player"]), row["line"]] = (attempts <= 4, row["result"] == "WIN")
    low = [won for is_low, won in threes.values() if is_low]
    high = [won for is_low, won in threes.values() if not is_low]
    if len(low) >= MIN_SAMPLE and len(high) >= MIN_SAMPLE and mean(low) < mean(high) - .1:
        notes.append(f"Low-attempt 3PA trap: 3PM overs hit {mean(low):.0%} on <=4 attempts vs {mean(high):.0%} "
                     f"above (n={len(low)}/{len(high)}); gate players projected under 5 3PA.")
    hot = [e for g in games if g["sport"] == "NHL" and any(s >= .92 for s in g["forensics"].get("goalie_sv", []))
           if (e := _error(g)) is not None]
    if len(hot) >= MIN_SAMPLE and mean(hot) < -.4:
        notes.append(f"Goalie SV% override: games with a starter at .920+ finished {mean(hot):+.2f} goals vs "
                     f"projection (n={len(hot)}); lower totals when a confirmed starter is in form.")
    nfl = [c for c in causes if c["sport"] == "NFL" and not c["cause"].startswith(("Hit", "Under"))]
    misses = sum(c["count"] for c in nfl)
    shifted = sum(c["count"] for c in nfl if c["cause"] in (ROLE, LOW))
    if misses >= MIN_SAMPLE and shifted / misses >= .35:
        notes.append(f"NFL target-share/depth shifts: {shifted / misses:.0%} of classified prop misses lacked "
                     f"opportunity (n={misses}); require recent targets/carries before promoting a prop.")
    for item in comparison:
        label = f"{item['sport']} {item['market']}"
        play, passed = item["PLAY"], item["PASS"]
        decided = [x["wins"] + x["losses"] for x in (play, passed)]
        if min(decided) >= 2 * MIN_SAMPLE and passed["win_pct"] > max(play["win_pct"], 52.4):
            notes.append(f"{label}: PASS/LEAN won {passed['win_pct']:.1f}% vs PLAY {play['win_pct']:.1f}% "
                         f"(n={decided[1]}/{decided[0]}); review its gating.")
        elif decided[0] >= 2 * MIN_SAMPLE and play["win_pct"] < 50:
            notes.append(f"{label}: PLAY won only {play['win_pct']:.1f}% (n={decided[0]}); tighten the threshold.")
    return notes


def analyze(rows, metrics):
    graded = [r for r in rows if r["result"]]
    groups = defaultdict(lambda: {"PLAY": [], "PASS": []})
    for row in graded:
        market = row["category"] if row["player"] else "Game Total"
        groups[row["sport"], market][tier_group(row)].append(row)
    comparison = [{"sport": sport, "market": market, **{d: metrics(g[d]) for d in ("PLAY", "PASS")}}
                  for (sport, market), g in sorted(groups.items())]
    causes = root_causes(graded)
    eligible = len(graded)
    return {"comparison": comparison, "games": game_summary(graded), "root_causes": causes,
            "recommendations": recommendations(graded, comparison, causes),
            "coverage": {"with_box_score": sum(bool(r.get("forensics")) for r in graded), "graded": eligible}}


def _show(value, suffix=""):
    return "—" if value is None else f"{value}{suffix}"


def render(data):
    coverage = data["coverage"]
    lines = ["", "## Deep Box-Score & Calibration Insights", "",
             f"Box-score coverage: {coverage['with_box_score']} of {coverage['graded']} graded picks. "
             "PLAY excludes LEAN, which is grouped with PASS here. Error is actual minus projected.",
             "", "### Model adjustment recommendations", ""]
    lines += [f"- {note}" for note in data["recommendations"]] or ["- No segment meets the sample thresholds yet."]
    lines += ["", "### PLAY vs. PASS by market", "",
              "| Sport | Market | PLAY W-L-P | PLAY Win % | PLAY ROI % | PLAY Error | PASS W-L-P | PASS Win % | PASS ROI % | PASS Error |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for item in data["comparison"]:
        cells = [item["sport"], item["market"]]
        for d in ("PLAY", "PASS"):
            m = item[d]
            cells += [f"{m['wins']}-{m['losses']}-{m['pushes']}", _show(m["win_pct"]), _show(m["roi_pct"]),
                      _show(m["projection_error"])]
        lines.append(f"| {' | '.join(cells)} |")
    lines += ["", "### Game box-score diagnosis", "",
              "Stalled = spread >= 8.5 or B2B with 2H at least 8 points below 1H.", "",
              "| Sport | Games | Avg by period | 1H | 2H | Proj. error | Stalled | Box-score averages |",
              "|---|---:|---|---:|---:|---:|---:|---|"]
    names = {"fg_pct": "FG%", "three_pct": "3P%", "ft_rate": "FT rate", "sog": "SOG", "pp_goals": "PP goals",
             "starter_sv": "starter SV%", "yards": "yards", "turnovers": "turnovers", "rz_td_pct": "RZ TD%",
             "shots_on_target": "on target", "shots": "shots", "possession_gap": "possession gap",
             "red_cards": "red cards", "early_goal_games": "early-goal games"}
    for g in data["games"]:
        periods = "/".join(_show(v) for v in g["periods"])
        details = ", ".join(f"{label} {g[k]}" for k, label in names.items() if g.get(k) is not None)
        lines.append(f"| {g['sport']} | {g['games']} | {periods} | {_show(g['first_half'])} | "
                     f"{_show(g['second_half'])} | {_show(g['projection_error'])} | {g['stalled']} | {details or '—'} |")
    if not data["games"]:
        lines.append("| — | 0 | — | — | — | — | 0 | Awaiting box scores |")
    totals = Counter()
    for item in data["root_causes"]:
        totals[item["sport"], item["decision"], item["cause"]] += item["count"]
    lines += ["", "### Player-prop root causes", "",
              "Heuristic labels from box-score volume; ESPN does not publish snap counts or rebound chances.", "",
              "| Sport | Decision | Root cause | Picks |", "|---|---|---|---:|"]
    lines += [f"| {s} | {d} | {c} | {n} |" for (s, d, c), n in sorted(totals.items())] or ["| — | — | Awaiting box scores | 0 |"]
    return lines
