# Sports Model Tracker

Run `python auditor.py` to ingest the nine model repositories, audit completed games against ESPN, and update the [dashboard](results/README.md), `results/analytics_insights.json`, and persistent `results/audit_log.json`. Python's standard library is sufficient; run offline tests with `python -m unittest discover -s tests` (or `pytest`).

Missing sources, ambiguous games, absent players, unknown lines and unsupported leagues remain ungraded rather than being guessed. If the NFL daily slate is absent, its published `nfl_slate.json` is used instead. ESPN soccer coverage is limited to the leagues mapped in `auditor.py`. Historical results published upstream are retained. The audit log preserves previously ingested daily picks when upstream slates change.

NHL and NFL player props are read from each repository's `data/daily_props_log.csv`. Game totals and player props are reported separately, with the number of priced bets behind each ROI. Recent-audit driver notes come from ESPN box scores, falling back to the model's pregame note.

Dates use the scheduled start in Eastern Time, including daylight saving time, rather than the audit run date. Picks are deduplicated by game date, sport, matchup or player, and market; line, side, and price changes do not create extra picks. When source snapshot and start times are available, the latest pre-game snapshot is selected and post-start updates are excluded. Legacy records without snapshot times cannot be independently established as pre-game; where times are unavailable, source order is used. Known scheduled starts in fresh history also correct older cached dates. The yesterday recap contains graded PLAY picks only; the recent audit samples across repositories so one sport cannot crowd out the others.

The NFL market and probability tables include both PLAY and hypothetical PASS picks (split by decision in the market table). The recent NFL audit samples up to one pick per market for each of the five latest scheduled kickoff dates in ET. Source-ledger actuals and results are labeled separately from ESPN-verified box scores; a verified ESPN result supersedes a conflicting source result, which remains in the audit log. Missing players, missing stat groups and did-not-play records remain unverified. Touchdown grading uses rushing, receiving, return, fumble and defensive touchdown entries in the player's ESPN box-score groups, not passing touchdowns.

## Box-score forensics

Every graded PLAY and PASS row gets ESPN box-score evidence (`forensics.py`), cached in `audit_log.json`. The dashboard's **Deep Box-Score & Calibration Insights** section compares PLAY with PASS/LEAN by market, summarizes period scoring and efficiency, and labels prop outcomes by volume. Usual volume is the player's median over at least three audited games; otherwise fixed floors apply. The labels and the red-zone touch count (matched from play text) are heuristics. ESPN does not supply snap counts or rebound chances. Recommendations appear only once their sample thresholds are met.

Total projections outside plausible sport ranges (upstream arithmetic errors) are ignored, and drift is averaged per game. Yesterday's recap lists only explicit TOP PRIORITY and STRONG LEAN Overs and player props.

## PLAY picks come from upstream READMEs

`readme_picks.py` reads each repository's `results/README.md` history, so `git` and access to GitHub are required. A pick is PLAY only if it was shown as PLAY in the last snapshot committed before its game started. This includes parlay legs listed with an explicit PLAY tier; "Paper-track only" sections are ignored. CSV/JSON logs supply only PASS picks and game facts for grading (IDs, actuals, results); their PLAY rows are discarded, including from the cached audit log. If a repository's history cannot be read, its previously cached README picks are kept.

PASS totals also use NHL's `tracking/paper_tracking.csv` and NFL's `data/nfl_settled_log.csv`. TOP PRIORITY, STRONG LEAN, LEAN and TOP PLAY tiers count as PLAY; explicit PASS, NO PLAY, GATED and PARLAY ONLY decisions count as PASS. Composite-score suffixes do not change the decision. Published odds embedded in selections such as `OVER 41.5 / -146` or `Over 5.5 (-135)` are included; missing prices are never inferred from the total line.

Win percentage excludes pushes. ROI uses a one-unit stake and published American odds, excludes unpriced bets and pushes, and treats PASS bets as hypothetical. Projection error is actual minus projected. Prop buckets use published model probabilities, not historical hit rates. Drift and single-stated-reason PASS alerts are descriptive, not proof of multi-factor consensus or statistical significance; sample sizes are included.

The workflow runs at 14:15 UTC daily and manually. This is 9:15 AM Eastern Standard Time, but 10:15 AM during daylight saving time: GitHub cron uses UTC and does not automatically follow Eastern time.
