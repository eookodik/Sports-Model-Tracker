# Sports Model Tracker

Run `python auditor.py` to ingest the nine model repositories, audit completed games against ESPN, and update the [dashboard](results/README.md), `results/analytics_insights.json`, and persistent `results/audit_log.json`. Python's standard library is sufficient; run offline tests with `python -m unittest discover -s tests` (or `pytest`).

Missing sources, ambiguous games, absent players, unknown lines and unsupported leagues remain ungraded rather than being guessed. If the NFL daily slate is absent, its published `nfl_slate.json` is used instead. ESPN soccer coverage is limited to the leagues mapped in `auditor.py`. Historical results published upstream are retained. The audit log preserves previously ingested daily picks when upstream slates change.

NHL and NFL player props are read from each repository's `data/daily_props_log.csv`. Game totals and player props are reported separately, with the number of priced bets behind each ROI. Recent-audit driver notes come from ESPN box scores, falling back to the model's pregame note.

Historical game totals also use NHL's `tracking/paper_tracking.csv` (latest snapshot per pick, including both sides and annotated PASS decisions) and NFL's `data/nfl_settled_log.csv`. NFL TOP PRIORITY and STRONG LEAN tiers count as PLAY; LEAN and PASS count as PASS. NHL TOP PLAY counts as PLAY. Published odds embedded in selections such as `OVER 41.5 / -146` or `Over 5.5 (-135)` are included; missing prices are never inferred from the total line.

Win percentage excludes pushes. ROI uses a one-unit stake and published American odds, excludes unpriced bets and pushes, and treats PASS bets as hypothetical. Projection error is actual minus projected. Prop buckets use published model probabilities, not historical hit rates. Drift and single-stated-reason PASS alerts are descriptive, not proof of multi-factor consensus or statistical significance; sample sizes are included.

The workflow runs at 14:15 UTC daily and manually. This is 9:15 AM Eastern Standard Time, but 10:15 AM during daylight saving time: GitHub cron uses UTC and does not automatically follow Eastern time.
