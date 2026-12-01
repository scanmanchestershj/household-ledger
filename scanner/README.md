# Daily full-market scanner

`scan.py` runs every weekday at 8:15 PM IST through `.github/workflows/daily-scan.yml`,
writes `data/daily_shortlist.csv`, `data/shortlist_meta.json` and `data/pick_history.csv`,
and the app's "Daily Full-Market Shortlist" panel (Investment Screener) reads them.

Run it by hand: GitHub, Actions tab, "Daily full-market scan", Run workflow.
Locally: `pip install -r scanner/requirements.txt && python scanner/scan.py`
(`MAX_STOCKS=40 python scanner/scan.py` for a quick test).

Settings (environment variables): MIN_MCAP_CR (500), MIN_TURNOVER_CR (1), MARGIN_OF_SAFETY (0.30), STAGE2_N (300).
