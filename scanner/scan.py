#!/usr/bin/env python3
"""
Daily full-market value scanner (NSE + BSE) for the Household Ledger app.

Flow (runs on GitHub Actions after the Indian market closes, about 8:15 PM IST):
  1. Universe : NSE EQUITY_L.csv + official NSE daily bhavcopy (prices, turnover);
                BSE daily bhavcopy adds BSE-only companies (best effort).
  2. Filters  : mainboard EQ only (no SME / trade-for-trade), minimum market cap and
                minimum daily traded value, so illiquid micro-caps are excluded.
  3. Stage 1  : Yahoo Finance fundamentals for every stock that passes the filters.
  4. Stage 2  : the best candidates get promoter holding, pledge, ROCE and ROE from
                Screener.in (polite, one request per second).
  5. Score    : 100-point model (value 30, quality 25, promoter integrity 20,
                investor signals 10, trend 10, risk 5), intrinsic value = average of the
                Graham number, earnings power and a cautious free-cash-flow DCF.
  6. Output   : data/daily_shortlist.csv, data/shortlist_meta.json, data/pick_history.csv

Research shortlist only, not investment advice. Free sources can be incomplete: every
missing field is flagged, never treated as zero risk.
"""
import csv, datetime as dt, io, json, math, os, re, sys, time, random
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
OUT_DIR = os.getenv("OUT_DIR", "data")
MIN_MCAP_CR = float(os.getenv("MIN_MCAP_CR", "500"))        # exclude micro-caps
MIN_TURNOVER_CR = float(os.getenv("MIN_TURNOVER_CR", "1"))  # day's traded value, Rs crore
MOS = float(os.getenv("MARGIN_OF_SAFETY", "0.30"))
STAGE2_N = int(os.getenv("STAGE2_N", "300"))
MAX_STOCKS = int(os.getenv("MAX_STOCKS", "0"))              # 0 = no cap (testing only)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
NOTES = []


def log(*a):
    print(*a, flush=True)


def get(url, headers=None, tries=3, timeout=30):
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(headers or {})
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=h, timeout=timeout)
            if r.status_code == 200 and r.content:
                return r
            last = "HTTP %s" % r.status_code
        except Exception as e:  # noqa
            last = str(e)
        time.sleep(1.5 * (i + 1))
    raise RuntimeError("%s -> %s" % (url, last))


def num(v):
    try:
        f = float(str(v).replace(",", "").strip())
        return f if math.isfinite(f) else None
    except Exception:  # noqa
        return None


# ---------------------------------------------------------------- universe
def nse_universe():
    """Returns (rows, trade_date). Each row: symbol, name, price, turnover_cr, isin, exchange."""
    names = {}
    try:
        txt = get("https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
                  {"Referer": "https://www.nseindia.com/"}).text
        for r in csv.DictReader(io.StringIO(txt)):
            r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
            names[r.get("SYMBOL")] = (r.get("NAME OF COMPANY"), r.get("ISIN NUMBER"), r.get("SERIES"))
    except Exception as e:  # noqa
        NOTES.append("NSE equity list unavailable (%s)" % e)
    today = dt.datetime.now(IST).date()
    for back in range(0, 8):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        url = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_%s.csv" % d.strftime("%d%m%Y")
        try:
            txt = get(url, {"Referer": "https://www.nseindia.com/"}, tries=2).text
        except Exception:  # noqa
            continue
        rows = []
        for r in csv.DictReader(io.StringIO(txt)):
            r = {k.strip().upper(): (v or "").strip() for k, v in r.items() if k}
            if r.get("SERIES") != "EQ":  # mainboard only: no SME (SM/ST), no trade-for-trade (BE)
                continue
            sym = r.get("SYMBOL")
            price, lacs = num(r.get("CLOSE_PRICE")), num(r.get("TURNOVER_LACS"))
            if not sym or not price or price <= 0:
                continue
            nm, isin, _ = names.get(sym, (sym, "", ""))
            rows.append({"symbol": sym + ".NS", "code": sym, "name": nm or sym, "price": price,
                         "turnover_cr": (lacs or 0) / 100.0, "isin": isin, "exchange": "NSE"})
        if len(rows) > 500:
            return rows, d
    raise RuntimeError("NSE bhavcopy not found for the last week")


def bse_only(trade_date, nse_isins):
    """BSE-listed companies that are not on NSE (best effort)."""
    url = "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_%s_F_0000.CSV" % trade_date.strftime("%Y%m%d")
    try:
        txt = get(url, {"Referer": "https://www.bseindia.com/"}, tries=2).text
    except Exception as e:  # noqa
        NOTES.append("BSE bhavcopy unavailable, BSE-only stocks skipped (%s)" % str(e)[:80])
        return []
    out = []
    for r in csv.DictReader(io.StringIO(txt)):
        r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
        isin, code = r.get("isin", ""), r.get("fininstrmid", "")
        if not isin.startswith("INE") or isin in nse_isins or not re.fullmatch(r"\d{6}", code):
            continue
        if r.get("sctysrs", "") not in ("A", "B", "X"):
            continue
        price, val = num(r.get("clspric")), num(r.get("ttltrfval"))
        if not price or price <= 0:
            continue
        out.append({"symbol": code + ".BO", "code": code, "name": r.get("fininstrmnm") or code, "price": price,
                    "turnover_cr": (val or 0) / 1e7, "isin": isin, "exchange": "BSE"})
    if not out:
        NOTES.append("BSE bhavcopy parsed but returned no BSE-only stocks")
    return out


# ---------------------------------------------------------------- data
def yahoo(sym):
    import yfinance as yf
    last = None
    for i in range(3):
        try:
            info = yf.Ticker(sym).info or {}
            if info.get("marketCap") or info.get("trailingEps") is not None:
                return info
            last = "empty"
        except Exception as e:  # noqa
            last = str(e)
        time.sleep(1.0 + random.random() * (i + 1))
    return None


def screener(code):
    out = {}
    for suffix in ("/consolidated/", "/"):
        try:
            r = requests.get("https://www.screener.in/company/%s%s" % (code, suffix),
                             headers={"User-Agent": UA, "Accept": "text/html"}, timeout=25)
        except Exception:  # noqa
            continue
        if r.status_code != 200:
            continue
        html = r.text
        m = re.search(r"Promoters[\s\S]{0,200}?</td>((?:\s*<td[^>]*>\s*[\d.,]+%\s*</td>)+)", html, re.I)
        if m:
            cells = re.findall(r"([\d.,]+)%", m.group(1))
            if cells:
                out["promoter"] = num(cells[-1])
        m = re.search(r"Pledged percentage[\s\S]{0,250}?<span class=\"number\">\s*([\d.,]+)\s*</span>", html, re.I)
        if m:
            out["pledge"] = num(m.group(1))
        for key in ("ROCE", "ROE"):
            m = re.search(r"<span class=\"name\">\s*%s\s*</span>\s*<span class=\"nowrap value\">\s*(?:<span class=\"number\">)?\s*(-?[\d.,]+)" % key, html, re.I)
            if m:
                out[key.lower()] = num(m.group(1))
        if out.get("promoter") is not None or out.get("roce") is not None:
            break
    return out


# ---------------------------------------------------------------- model
def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def scaled(v, lo, hi, pts):
    return 0.0 if v is None else clamp((v - lo) / (hi - lo), 0, 1) * pts


def fundamentals(info, price):
    """Normalise Yahoo's info dict."""
    mc = num(info.get("marketCap"))
    de = num(info.get("debtToEquity"))
    g = num(info.get("earningsGrowth"))
    rg = num(info.get("revenueGrowth"))
    return {
        "price": price, "eps": num(info.get("trailingEps")), "bv": num(info.get("bookValue")),
        "mcap_cr": mc / 1e7 if mc else None, "mcap": mc,
        "roe": (num(info.get("returnOnEquity")) or 0) * 100 if info.get("returnOnEquity") is not None else None,
        "de": de / 100.0 if de is not None else None,
        "fcf": num(info.get("freeCashflow")), "ocf": num(info.get("operatingCashflow")),
        "growth": g * 100 if g is not None else None, "rev_growth": rg * 100 if rg is not None else None,
        "ma50": num(info.get("fiftyDayAverage")), "ma200": num(info.get("twoHundredDayAverage")),
        "lo52": num(info.get("fiftyTwoWeekLow")), "hi52": num(info.get("fiftyTwoWeekHigh")),
        "insider": (num(info.get("heldPercentInsiders")) or 0) * 100 if info.get("heldPercentInsiders") is not None else None,
        "sector": info.get("sector") or "", "pe": num(info.get("trailingPE")),
    }


def intrinsic(f):
    price, eps, bv, mc = f["price"], f["eps"], f["bv"], f["mcap"]
    shares = mc / price if mc and price else None
    g = f["growth"]
    parts = {}
    if eps and eps > 0 and bv and bv > 0:
        parts["Graham number"] = math.sqrt(22.5 * eps * bv)
    if eps and eps > 0:
        gg = 5.0 if g is None else clamp(g, 0, 20)
        parts["Earnings power"] = eps * clamp(8 + gg * 0.6, 8, 22)
    if f["fcf"] and f["fcf"] > 0 and shares:
        gr = (4.0 if g is None else clamp(g * 0.6, 2, 12)) / 100.0
        disc, tg, c, pv = 0.13, 0.04, f["fcf"] / shares, 0.0
        for y in range(1, 6):
            c *= 1 + gr
            pv += c / (1 + disc) ** y
        pv += (c * (1 + tg) / (disc - tg)) / (1 + disc) ** 5
        parts["Cash-flow DCF"] = pv
    if not parts:
        return None, parts
    return sum(parts.values()) / len(parts), parts


def score(f, sc=None, mos=MOS):
    """sc = Screener data (promoter, pledge, roce, roe) or None. Returns a result dict."""
    sc = sc or {}
    price = f["price"]
    iv, parts = intrinsic(f)
    flags, gate = [], ""
    gap = (iv - price) / price * 100 if iv and price else None
    v = 0 if gap is None else round(clamp(gap / 60, 0, 1) * 30)
    if gap is None:
        flags.append("Value unavailable")
    if len(parts) == 1:
        flags.append("Single valuation method")
    if iv and iv > 2.5 * price:
        flags.append("Value gap above 150%: verify data")
        gate = gate or "review"
    roce = sc.get("roce")
    roe = sc.get("roe") if sc.get("roe") is not None else f["roe"]
    q = scaled(roce if roce is not None else f["roe"], 8, 22, 8) + scaled(roe, 8, 20, 5) \
        + scaled(f["rev_growth"], 5, 18, 4) + (2 if (f["ocf"] or 0) > 0 else 0) + (2 if (f["fcf"] or 0) > 0 else 0)
    de = f["de"]
    q += 0 if de is None else 4 if de <= 0.3 else 3 if de <= 0.7 else 1.5 if de <= 1.2 else 0
    q = round(min(q, 25))
    pl, ph = sc.get("pledge"), sc.get("promoter")
    psrc = "Screener.in" if (ph is not None or pl is not None) else ""
    if ph is None and f["insider"] is not None:
        ph, psrc = f["insider"], "Yahoo insiders (unverified)"
    p = 0
    if pl is None:
        p += 3
        flags.append("Pledge unverified")
        gate = gate or "review"
    else:
        p += 12 if pl <= 0.5 else 8 if pl < 10 else 4 if pl < 25 else 0
        if pl >= 25:
            flags.append("High pledge %.0f%%" % pl)
            gate = "exclude"
        elif pl >= 10:
            flags.append("Pledge %.0f%%" % pl)
    p += 0 if ph is None else 8 if ph >= 50 else 6 if ph >= 35 else 4 if ph >= 25 else 2
    if ph is None:
        flags.append("Promoter holding unknown")
    inv = 0 if ph is None else (10 if ph >= 60 else 8 if ph >= 45 else 6 if ph >= 30 else 3)
    if psrc.startswith("Yahoo"):
        inv = round(inv * 0.6)
    t = 0.0
    if f["ma200"]:
        t += 3 if price > f["ma200"] else 0
    if f["ma50"]:
        t += 2 if price > f["ma50"] else 0
    if f["ma50"] and f["ma200"]:
        t += 2 if f["ma50"] > f["ma200"] else 0
    if f["lo52"] and f["hi52"] and f["hi52"] > f["lo52"]:
        t += 3 * clamp((price - f["lo52"]) / (f["hi52"] - f["lo52"]), 0, 1)
    t = round(min(t, 10))
    risk = 5.0
    if f["mcap_cr"] is not None and f["mcap_cr"] < 1000:
        risk -= 1
    if de is not None and de > 1.5:
        risk -= 1.5
        flags.append("High debt")
    miss = sum(1 for k in ("eps", "bv", "fcf", "roe") if f.get(k) is None)
    if miss >= 2:
        risk -= 1
        flags.append("Data gaps")
    risk = max(0, round(risk))
    total = clamp(v + q + p + inv + t + risk, 0, 100)
    eh = iv * (1 - mos) if iv else None
    el = eh * 0.88 if eh else None
    if eh is None:
        acc = "Value data missing: validate first"
    elif price <= eh:
        acc = "Inside the accumulation zone"
    elif price <= eh * 1.15:
        acc = "Near the zone: %.0f%% above its top" % ((price / eh - 1) * 100)
    else:
        acc = "Wait: %.0f%% above the zone" % ((price / eh - 1) * 100)
    clean_pledge = pl is not None and pl < 10
    high = bool(total >= 75 and gap and gap > 0 and not gate and len(parts) >= 2 and clean_pledge and "Value gap above 150%: verify data" not in flags)
    return {"score": round(total), "v": v, "q": q, "p": p, "inv": inv, "t": t, "risk": risk, "iv": iv, "gap": gap,
            "entry_low": el, "entry_high": eh, "exit_low": iv, "exit_high": iv * 1.15 if iv else None,
            "acc": acc, "flags": flags, "gate": gate, "high": high, "parts": parts,
            "promoter": ph, "psrc": psrc, "pledge": pl, "roce": roce, "roe": roe}


# ---------------------------------------------------------------- main
FIELDS = ["rank", "symbol", "name", "exchange", "sector", "price", "intrinsic_value", "value_gap_pct",
          "entry_low", "entry_high", "exit_low", "exit_high", "accumulation_status", "score", "value_score",
          "quality_score", "promoter_score", "investor_score", "trend_score", "risk_score", "promoter_pct",
          "promoter_source", "pledge_pct", "roce", "roe", "debt_equity", "market_cap_cr", "turnover_cr",
          "methods", "flags", "gate", "high_conviction", "data_date"]


def r2(x):
    return "" if x is None else round(x, 2)


def main():
    t0 = time.time()
    rows, d = nse_universe()
    log("NSE mainboard stocks in bhavcopy:", len(rows), "date", d)
    isins = {r["isin"] for r in rows if r["isin"]}
    rows += bse_only(d, isins)
    total_listed = len(rows)
    # Publish the full NSE + BSE list so the in-app scanners (which run on Vercel, where the BSE site blocks
    # live requests) can use the complete universe instead of NSE only.
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(os.path.join(OUT_DIR, "universe.json"), "w", encoding="utf-8") as fh:
            json.dump({"date": str(d), "count": total_listed,
                       "list": [{"symbol": r["symbol"], "name": r["name"], "ex": r["exchange"]} for r in rows]},
                      fh, separators=(",", ":"))
    except Exception as e:  # noqa
        NOTES.append("could not write universe.json (%s)" % e)
    rows = [r for r in rows if r["turnover_cr"] >= MIN_TURNOVER_CR]
    log("After turnover filter (>= Rs %.1f cr):" % MIN_TURNOVER_CR, len(rows))
    if MAX_STOCKS:
        rows = rows[:MAX_STOCKS]

    stage1 = []
    def work(r):
        info = yahoo(r["symbol"])
        return r, info
    done = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(work, r) for r in rows]
        for fu in as_completed(futs):
            done += 1
            r, info = fu.result()
            if done % 100 == 0:
                log("  Yahoo %d / %d" % (done, len(rows)))
            if not info:
                continue
            f = fundamentals(info, r["price"])
            if f["mcap_cr"] is None or f["mcap_cr"] < MIN_MCAP_CR:
                continue
            stage1.append((r, f))
    log("Stocks with data and market cap >= Rs %.0f cr: %d" % (MIN_MCAP_CR, len(stage1)))
    if len(rows) and len(stage1) < 0.2 * len(rows) and not MAX_STOCKS:
        log("Too few stocks returned data from Yahoo; keeping yesterday's file.")
        sys.exit(1)

    prelim = []
    for r, f in stage1:
        s = score(f, None)
        prelim.append((s["v"] + s["q"] + s["t"] + s["risk"], r, f))
    prelim.sort(key=lambda x: -x[0])
    cands = {id(x[1]) for x in prelim[:STAGE2_N] if x[2] and (score(x[2])["gap"] or -1) > 0}

    sc_data = {}
    n = 0
    for _, r, f in prelim:
        if id(r) not in cands or r["exchange"] != "NSE":
            continue
        sc_data[r["symbol"]] = screener(r["code"])
        n += 1
        if n % 25 == 0:
            log("  Screener %d / %d" % (n, len(cands)))
        time.sleep(1.0)

    out = []
    for r, f in stage1:
        s = score(f, sc_data.get(r["symbol"]))
        out.append((r, f, s))
    out.sort(key=lambda x: (-x[2]["score"], -(x[2]["gap"] or -999)))

    os.makedirs(OUT_DIR, exist_ok=True)
    ds = d.isoformat()
    with open(os.path.join(OUT_DIR, "daily_shortlist.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(FIELDS)
        for i, (r, f, s) in enumerate(out, 1):
            w.writerow([i, r["symbol"], r["name"], r["exchange"], f["sector"], r2(f["price"]), r2(s["iv"]), r2(s["gap"]),
                        r2(s["entry_low"]), r2(s["entry_high"]), r2(s["exit_low"]), r2(s["exit_high"]), s["acc"],
                        s["score"], s["v"], s["q"], s["p"], s["inv"], s["t"], s["risk"], r2(s["promoter"]), s["psrc"],
                        r2(s["pledge"]), r2(s["roce"]), r2(s["roe"]), r2(f["de"]), r2(f["mcap_cr"]), r2(r["turnover_cr"]),
                        "; ".join("%s %.0f" % (k, v) for k, v in s["parts"].items()), "; ".join(s["flags"]), s["gate"],
                        "yes" if s["high"] else "", ds])
    picks = [x for x in out if x[2]["high"]]
    picks.sort(key=lambda x: (-x[2]["score"], -(x[2]["gap"] or 0)))
    top = None
    if picks:
        r, f, s = picks[0]
        top = {"symbol": r["symbol"], "name": r["name"], "price": r2(f["price"]), "intrinsic_value": r2(s["iv"]),
               "gap_pct": r2(s["gap"]), "entry_low": r2(s["entry_low"]), "entry_high": r2(s["entry_high"]),
               "exit_low": r2(s["exit_low"]), "exit_high": r2(s["exit_high"]), "score": s["score"],
               "status": s["acc"], "pledge_pct": r2(s["pledge"]), "promoter_pct": r2(s["promoter"])}
    meta = {"data_date": ds, "generated_at": dt.datetime.now(IST).isoformat(timespec="minutes"),
            "listed_in_universe": total_listed, "after_liquidity_filter": len(rows), "scored": len(out),
            "high_conviction": len(picks), "screener_checked": len(sc_data),
            "filters": {"min_market_cap_cr": MIN_MCAP_CR, "min_daily_turnover_cr": MIN_TURNOVER_CR, "margin_of_safety": MOS},
            "top_pick": top, "notes": NOTES,
            "sources": "NSE/BSE daily bhavcopy, Yahoo Finance, Screener.in. Research shortlist, not advice."}
    with open(os.path.join(OUT_DIR, "shortlist_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    hp = os.path.join(OUT_DIR, "pick_history.csv")
    new = not os.path.exists(hp)
    with open(hp, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["data_date", "symbol", "name", "price", "intrinsic_value", "entry_low", "entry_high", "score"])
        if top and not (not new and ds in open(hp, encoding="utf-8").read().split("\n", 1)[1]):
            w.writerow([ds, top["symbol"], top["name"], top["price"], top["intrinsic_value"], top["entry_low"], top["entry_high"], top["score"]])
    log("Done in %.1f min: %d scored, %d high conviction." % ((time.time() - t0) / 60, len(out), len(picks)))


if __name__ == "__main__":
    main()
