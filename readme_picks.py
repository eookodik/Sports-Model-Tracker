"""Read the PLAY picks that upstream repositories displayed in results/README.md.

A pick counts only when it is PLAY in the last snapshot committed before its game starts.
"""

import html
import re
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


ET = ZoneInfo("America/New_York")
README = "results/README.md"
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MONTH_DAY = re.compile(r"\b(" + "|".join(MONTHS) + r")[a-z]*\.? (\d{1,2})\b(?:, (\d{4}))?", re.I)
CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})(?:\s*([AP]M))?", re.I)
SIDE_LINE = re.compile(r"\b(over|under|o|u)\s*(\d+(?:\.\d+)?)", re.I)
ODDS = re.compile(r"(?<![\w.])([+\-\u2212]\d{3,})(?![\d.%])")
TIERS = r"(?:TOP PRIORITY|STRONG LEAN|TOP PLAY|LEAN)"


def git_history(repo):
    """Return (commit time, markdown) for every published version of an upstream README."""
    with tempfile.TemporaryDirectory() as directory:
        def git(*args):
            # --git-dir keeps bare clones usable when safe.bareRepository is "explicit".
            return subprocess.run(["git", f"--git-dir={directory}", *args], check=True, capture_output=True,
                                  timeout=600).stdout.decode("utf-8-sig")

        subprocess.run(["git", "clone", "--quiet", "--bare", f"https://github.com/eookodik/{repo}.git", directory],
                       check=True, capture_output=True, timeout=600)
        log = git("log", "--format=%H %cI", "--", README).splitlines()
        return [(datetime.fromisoformat(when.replace("Z", "+00:00")), git("show", f"{sha}:{README}"))
                for sha, when in (line.split() for line in log)
                if git("ls-tree", "--name-only", sha, README).strip()]


def label(value):
    """Map a displayed decision cell to PLAY, PASS or None."""
    value = re.sub(r"[*`]", "", value).split(":")[0].strip().upper()
    if re.match(r"(PASS|NO PLAY|GATED|PARLAY)\b", value):
        return "PASS"
    value = re.sub(r"\s*\(\s*\d+(?:\.\d+)?\s*\)$", "", value)
    match = re.fullmatch(rf"(?:(PLAY)|CLEARS [\d.]+)?\s*[·\-\u2013\u2014]?\s*(\(?{TIERS}\)?)?", value)
    return "PLAY" if match and (match.group(1) or match.group(2)) else None


def tier_of(shown, column, heading):
    """Find the explicit tier in the decision cell, then a Tier column, then the section heading."""
    for value in (shown.split(":")[0], column):
        match = re.search(r"TOP PRIORITY|STRONG LEAN|TOP PLAY|\bLEAN\b", value.upper())
        if match:
            return match.group()
    found = set(re.findall(r"TOP PRIORITY|STRONG LEAN|\bLEAN\b", heading.upper()))
    return found.pop() if len(found) == 1 else ""


def cells(line):
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [html.unescape(c.replace("\\|", "|")).strip() for c in re.split(r"(?<!\\)\|", line)]


def tables(markdown):
    """Yield (headings, preceding context line, row) for each Markdown table row."""
    lines = markdown.splitlines()
    headings, context, header = {}, "", None
    for index, line in enumerate(lines):
        line = line.strip()
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            headings = {k: v for k, v in headings.items() if k < level}
            headings[level] = line.lstrip("# ")
            context, header = "", None
        elif "|" not in line:
            header = None
            context = line or context
        elif re.fullmatch(r"[\s|:-]+", line):
            continue
        elif index + 1 < len(lines) and re.fullmatch(r"(?=.*-)[\s|:-]*\|[\s|:-]*", lines[index + 1].strip()):
            header = [c.lower() for c in cells(line)]
        elif header:
            yield " / ".join(headings.values()), context, dict(zip(header, cells(line)))


def month_day(value, anchor):
    match = MONTH_DAY.search(value)
    if not match:
        return None
    month, day = MONTHS.index(match.group(1).lower()) + 1, int(match.group(2))
    years = [int(match.group(3))] if match.group(3) else [anchor.year - 1, anchor.year, anchor.year + 1]
    try:
        return min((date(y, month, day) for y in years), key=lambda d: abs(d - anchor))
    except ValueError:
        return None


def slate_date(markdown, committed):
    for line in markdown.splitlines()[:12]:
        if not re.match(r"\s*(#|\[20|\**_?(Last )?(Updated|Generated)|\*\*Season)", line, re.I):
            continue
        stamp = re.search(r"\d{4}-\d{2}-\d{2}(T[\d:.]+(?:Z|[+\-]\d\d:\d\d))?", line)
        if stamp and stamp.group(1):
            return datetime.fromisoformat(stamp.group().replace("Z", "+00:00")).astimezone(ET).date()
        if stamp:
            return date.fromisoformat(stamp.group())
        named = month_day(line, committed.astimezone(ET).date())
        if named:
            return named
    return committed.astimezone(ET).date()


def game_time(value, slate, repo):
    """Return (game date, ET start or None) for a time cell or section context."""
    day = None
    iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
    numeric = re.search(r"\b(\d{1,2})/(\d{1,2})\s+\d", value)
    if iso:
        day = date(*map(int, iso.groups()))
    elif numeric:
        month, number = map(int, numeric.groups())
        day = min((date(y, month, number) for y in (slate.year - 1, slate.year, slate.year + 1)),
                  key=lambda d: abs(d - slate))
    else:
        day = month_day(value, slate)
    weekday = re.search(r"\b(" + "|".join(WEEKDAYS) + r")\b", value, re.I)
    if not day and weekday:
        target = WEEKDAYS.index(weekday.group(1).lower())
        if repo.startswith("NFL"):
            # NFL weeks run Wednesday through Tuesday, and slates keep earlier games listed.
            first = slate + timedelta(days=1)
            first -= timedelta(days=(first.weekday() - 2) % 7)
        else:
            first = slate - timedelta(days=2)
        day = first + timedelta(days=(target - first.weekday()) % 7)
    day = day or slate
    clock = CLOCK.search(value)
    if not clock:
        return day, None
    hour, minute, half = int(clock.group(1)), int(clock.group(2)), (clock.group(3) or "").upper()
    if half:
        hour = hour % 12 + (12 if half == "PM" else 0)
    if hour > 23 or minute > 59:
        return day, None
    return day, datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


def get(row, *names):
    return next((row[n] for n in names if row.get(n) not in (None, "", "—")), "")


def projection(row):
    value = get(row, "projection", "ensemble proj", "vn proj", "expected td", "model total", "projected goals",
                "proj xg", "proj", "proj (a-h)", "proj a-h", "proj / l10", "proj / ln", "player proj", "total")
    total = re.search(r"\(([\d.]+)\)", value)
    pair = re.fullmatch(r"\s*([\d.]+)\s*[-\u2013]\s*([\d.]+)\s*", value)
    if total:
        return total.group(1)
    if pair:
        return str(round(float(pair.group(1)) + float(pair.group(2)), 2))
    match = re.match(r"\s*(\d+(?:\.\d+)?)", value)
    return match.group(1) if match else ""


def odds_in(value):
    match = ODDS.search(value)
    return match.group(1) if match else ""


def prop_picks(row, repo):
    player = get(row, "player", "player / team")
    team = get(row, "team", "team (game)", "team (matchup)")
    matchup = get(row, "matchup", "game")
    split = re.fullmatch(r"(.*?)\s*(?:\(([A-Z]{2,4})\)|/\s*([A-Z]{2,4}))", player)
    if split:
        player, team = split.group(1), team or split.group(2) or split.group(3)
    nested = re.fullmatch(r"([A-Z]{2,4})\s*\((.+)\)", team)
    if nested:
        team, matchup = nested.group(1), matchup or nested.group(2)
    cell = get(row, "pick / odds", "prop", "line / odds", "line (main/alt) / odds", "main line / odds", "pick")
    market = get(row, "market", "stat")
    line_cell = get(row, "over line", "line")
    pick = SIDE_LINE.search(cell)
    plus = re.match(r"\s*(\d+)\+\s*(.+)", cell)
    side, line = "over", ""
    if pick:
        side, line = "under" if pick.group(1).lower().startswith("u") else "over", pick.group(2)
        market = market or cell[:pick.start()].strip() or re.split(r"\s*[(/]", cell[pick.end():].strip())[0]
    elif plus:
        line, market = str(int(plus.group(1)) - .5), market or plus.group(2)
    elif "anytime td" in cell.lower():
        line, market = ".5", market or "Anytime TD"
    else:
        side_only = re.search(r"\b(over|under)\b", cell, re.I)
        side = side_only.group(1).lower() if side_only else "over"
        market = market or re.sub(r"\b(over|under)\b", "", cell, flags=re.I).strip()
        line = line_cell
    if not market or not line:
        return []
    return [{"player": player, "team": team, "matchup": matchup, "market": market, "side": side, "line": line,
             "odds": get(row, "fanduel price") or odds_in(get(row, "odds") if "odds" in row else cell)
             or (get(row, "odds") if get(row, "odds").replace(".", "").isdigit() else ""),
             "is_alternate": "(alt)" in cell.lower() or "alternate" in market.lower()}]


def total_picks(row, matchup):
    """Yield one dict per totals bet displayed in a row, each with its own decision."""
    base = {"matchup": matchup}
    ratings = [side for side in ("over", "under") if f"{side} rating" in row]
    if ratings:
        for side in ratings:
            column = next((k for k in row if k.startswith(side) and k.endswith("%")), "")
            line = re.match(r"\s*(\d+(?:\.\d+)?)", row.get(column, ""))
            sign = re.search(r"[+\-](\d+(?:\.\d+)?)", column)
            total = get(row, "market total")
            if not line and sign and total:
                offset = float(sign.group(1)) * (-1 if side == "over" else 1)
                line = re.match(r"(.+)", str(float(total) + offset))
            if line:
                yield {**base, "side": side, "line": line.group(1), "label": row[f"{side} rating"]}
        return
    verdicts = [k for k in row if re.fullmatch(r"verdict [\d.]+", k)]
    if verdicts:
        for column in verdicts:
            line = column.split()[1]
            price = get(row, "fd line / fallback", "fd line")
            yield {**base, "side": "over", "line": line, "label": row[column],
                   "odds": odds_in(price) if f"Over {line}" in price else ""}
        return
    decision = get(row, "decision", "tier", "decision / reason", "rating")
    cell = get(row, "pick / odds", "pick/odds", "pick", "market", "clearance call")
    pick = SIDE_LINE.search(cell)
    side, line, odds = "", "", ""
    if pick:
        side = "under" if pick.group(1).lower().startswith("u") else "over"
        line, odds = pick.group(2), odds_in(cell[pick.end():].split("<br>")[0]) or odds_in(get(row, "odds"))
    elif get(row, "clearance call").startswith("CLEARS"):
        line = re.search(r"[\d.]+", cell).group()
        side, odds = "over", odds_in(get(row, f"market o{line}", f"fd o{line}"))
    else:
        for column, value in row.items():
            if column.startswith(("buy-down", "over -")) and (number := re.match(r"\s*(\d+(?:\.\d+)?)", value)):
                side, line = "over", number.group(1)
                odds = odds_in(get(row, "alt price"))
    if side:
        yield {**base, "side": side, "line": line, "odds": odds, "label": decision}


def parse_readme(markdown, repo, committed):
    slate = slate_date(markdown, committed)
    picks = []
    for heading, context, row in tables(markdown):
        if "paper" in heading.lower():
            continue
        is_prop = repo.endswith("Player-Props")
        section = heading.split(" / ")[-1]
        matchup = get(row, "matchup", "match", "game")
        if not matchup and re.search(r" @ | vs\.? | at ", section):
            matchup = section
        if not (get(row, "player", "player / team") if is_prop else matchup):
            continue
        when = get(row, "start et", "time (et)", "time", "et", "kickoff", "tip-off et", "tip et", "tip-off (et)",
                   "puck drop (et)", "puck drop et")
        if not re.search(r"\d{4}-\d{2}-\d{2}|" + MONTH_DAY.pattern, when, re.I):
            dated = re.match(r"\d{4}-\d{2}-\d{2}[^-]*ET", context)
            headed = month_day(section, slate)
            if dated:
                when = dated.group()
            elif headed:
                when = f"{headed.isoformat()} {when}"
        day, start = game_time(when, slate, repo)
        league = get(row, "league") or (re.split(r" [\u2014-] ", section)[-1] if " \u2014 " in section else "")
        if not league and " - " in context:
            league = context.split(" - ")[1]
        common = {"date": day.isoformat(), "scheduled_at": start.isoformat() if start else "",
                  "snapshot_at": committed.isoformat(), "slate": slate, "league": league,
                  "projection": projection(row),
                  "probability": get(row, "win %", "win%", "hit estimate", "model probability").split(" (")[0],
                  "reason": get(row, "reason")}
        if is_prop:
            shown = get(row, "decision", "tier", "decision / reason", "label")
            found = [{**pick, "label": shown} for pick in prop_picks(row, repo)]
        else:
            found = list(total_picks(row, matchup))
        for pick in found:
            shown = pick.pop("label")
            verdict = label(shown)
            if verdict:
                picks.append({**common, **pick, "decision": verdict,
                              "play_tier": tier_of(shown, get(row, "tier"), section) if verdict == "PLAY" else ""})
    return picks


def final_plays(history, repo, key):
    """Keep picks that were PLAY in the last snapshot published before their game."""
    snapshots = []
    for committed, markdown in sorted(history, key=lambda item: item[0]):
        snapshots.append((committed, slate_date(markdown, committed), parse_readme(markdown, repo, committed)))

    def pregame(committed, row):
        if row["scheduled_at"]:
            return committed < datetime.fromisoformat(row["scheduled_at"])
        return committed.astimezone(ET).date().isoformat() <= row["date"]

    latest = {}
    for committed, _, rows in snapshots:
        for row in rows:
            if pregame(committed, row):
                latest[key(row)] = row
    plays = []
    for pick_key, last in latest.items():
        covering = [rows for committed, slate, rows in snapshots
                    if pregame(committed, last) and slate.isoformat() <= last["date"]]
        if not covering:
            continue
        shown = [r for r in covering[-1] if r["decision"] == "PLAY" and key(r) == pick_key]
        # A pick can repeat in parlay or watchlist tables that omit its tier.
        play = next((r for r in shown if r["play_tier"]), shown[0] if shown else None)
        if play:
            plays.append({k: v for k, v in play.items() if k != "slate"})
    return plays
