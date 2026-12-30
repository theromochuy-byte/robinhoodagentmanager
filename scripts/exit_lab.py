#!/usr/bin/env python3
"""Exit-rule lab: how much open profit do trades give back, and which exit rules keep more of it?
(paper/backtest only)

1. Live paper ledger: for each filled trade, the best price reached (MFE) and worst (MAE) in R,
   against the R actually realized, from daily bars in data/<SYM>_day.json.
2. Exit rules replayed on daily bars, for the ledger trades and for the backtest's pattern
   retest entries (reports/filter_funnel.json, one open trade per stock at a time):
     current      50% at 1R, stop to entry+0.15R, rest at 1.5R, 12-day time stop
     be_at_0.5R   current, plus stop to breakeven once the trade has been +0.5R
     lock_0.25R   current, plus stop to entry+0.25R once the trade has been +0.75R
     trail_0.5R   once +0.5R, stop trails 0.5R below the highest high (never lowered)
     chandelier   stop trails 3 x ATR(14) below the highest high; 1R partial kept
     targets_half 50% at 0.5R, stop to breakeven, rest at 1R, 12-day time stop
R = entry minus the trade's original stop. Daily bars: the stop is checked against the low
before the high is credited, so a bar that hits both counts as a stop (conservative).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swing_agent.dataio import bars_to_df
from swing_agent.indicators import atr

DATA = ROOT / "data"
TIME_STOP = 12
SLIPPAGE = 0.0005
_cache: dict[str, pd.DataFrame] = {}


def daily(sym: str) -> pd.DataFrame | None:
    if sym not in _cache:
        p = DATA / f"{sym}_day.json"
        if not p.exists():
            _cache[sym] = None
        else:
            d = bars_to_df(json.load(open(p)), sym).reset_index(drop=True)
            d["date"] = pd.to_datetime(d["begins_at"]).dt.strftime("%Y-%m-%d")
            d["atr"] = atr(d, 14)
            _cache[sym] = d
    return _cache[sym]


def path(sym, entry_time, exit_time=None):
    d = daily(sym)
    if d is None:
        return None
    a = entry_time[:10]
    seg = d[d["date"] >= a] if exit_time is None else d[(d["date"] >= a) & (d["date"] <= exit_time[:10])]
    return seg.reset_index(drop=True) if len(seg) else None


def simulate(seg, entry, stop, rule):
    risk = entry - stop
    r = lambda px: (px - entry) / risk
    peak, partial, cur_stop = entry, False, stop
    banked = 0.0
    for i in range(len(seg)):
        lo, hi, cl = seg.at[i, "low"], seg.at[i, "high"], seg.at[i, "close"]
        if i > 0 and lo <= cur_stop:
            px = min(cur_stop, seg.at[i, "open"])
            return banked + (0.5 if partial else 1.0) * r(px), "stop" if cur_stop < entry else "protect"
        peak = max(peak, hi)
        pr = r(peak)
        t1, tf = (0.5, 1.0) if rule == "targets_half" else (1.0, 1.5)
        if not partial and pr >= t1:
            partial, banked = True, 0.5 * t1
            cur_stop = max(cur_stop, entry + (0.0 if rule == "targets_half" else 0.15 * risk))
        if partial and pr >= tf:
            return banked + 0.5 * tf, "target"
        if rule == "be_at_0.5R" and pr >= 0.5:
            cur_stop = max(cur_stop, entry)
        elif rule == "lock_0.25R" and pr >= 0.75:
            cur_stop = max(cur_stop, entry + 0.25 * risk)
        elif rule == "trail_0.5R" and pr >= 0.5:
            cur_stop = max(cur_stop, peak - 0.5 * risk)
        elif rule == "chandelier":
            cur_stop = max(cur_stop, peak - 3 * seg.at[i, "atr"])
        if i >= TIME_STOP and not partial:
            return r(cl), "time"
        if partial and i >= TIME_STOP + 10:
            return banked + 0.5 * r(cl), "time"
    return None, "open"


RULES = ["current", "be_at_0.5R", "lock_0.25R", "trail_0.5R", "chandelier", "targets_half"]


def summarize(results, label):
    print(f"\n{label}")
    print(f"  {'rule':14s} {'n':>4s} {'win%':>6s} {'avg R':>7s} {'total R':>8s}   exits")
    for rule in RULES:
        rs = [x for x in results[rule] if x[0] is not None]
        n = len(rs)
        if not n:
            continue
        v = [x[0] - 2 * SLIPPAGE * x[2] for x in rs]
        ex = {}
        for x in rs:
            ex[x[1]] = ex.get(x[1], 0) + 1
        print(f"  {rule:14s} {n:4d} {100 * sum(a > 0 for a in v) / n:6.1f} {sum(v) / n:+7.3f} {sum(v):+8.1f}   {ex}")


def main():
    ledger = json.load(open(DATA / "paper_trades_live.json"))
    filled = [t for t in ledger if t.get("entry") and t.get("status") != "voided"]

    print("1) Live paper trades: best and worst point reached vs. what was kept")
    print(f"  {'sym':6s} {'status':12s} {'stop%':>6s} {'peak R':>7s} {'worst R':>8s} {'kept R':>7s} {'gave back':>9s}")
    rows = []
    for t in sorted(filled, key=lambda t: t["entry_time"]):
        risk = t["entry"] - t["stop"]
        seg = path(t["symbol"], t["entry_time"], t.get("exit_time"))
        if seg is None or risk <= 0:
            continue
        mfe = (seg["high"].max() - t["entry"]) / risk
        mae = (seg["low"].min() - t["entry"]) / risk
        if t.get("realized_pnl") is not None:
            sh = t.get("shares") or 0
            orig = sh + (t.get("partial_exit_shares") or 0)
            kept = t["realized_pnl"] / (risk * orig) if orig else 0
        else:
            kept = (t.get("last_price", t["entry"]) - t["entry"]) / risk
        rows.append((t["symbol"], t["status"], 100 * risk / t["entry"], mfe, mae, kept))
        print(f"  {t['symbol']:6s} {t['status']:12s} {100 * risk / t['entry']:5.1f}% {mfe:+7.2f} {mae:+8.2f} {kept:+7.2f} {mfe - kept:+9.2f}")
    closed = [r for r in rows if r[1] not in ("entered",)]
    print(f"\n  Closed trades: {len(closed)}. Average peak {sum(r[3] for r in closed) / len(closed):+.2f}R, "
          f"average kept {sum(r[5] for r in closed) / len(closed):+.2f}R.")
    for lo, hi in ((0.5, 1.0), (0.25, 0.5)):
        g = [r for r in closed if lo <= r[3] < hi]
        if g:
            print(f"  Reached +{lo}R to +{hi}R but not 1R: {len(g)} trades, kept {sum(r[5] for r in g) / len(g):+.2f}R on average")
    print(f"  Average stop distance: {sum(r[2] for r in rows) / len(rows):.1f}% below entry")

    lres = {k: [] for k in RULES}
    for t in filled:
        if t["status"] == "entered":
            continue
        seg = path(t["symbol"], t["entry_time"])
        if seg is None:
            continue
        for rule in RULES:
            r, why = simulate(seg, t["entry"], t["stop"], rule)
            lres[rule].append((r, why, t["entry"] / (t["entry"] - t["stop"])))
    summarize(lres, "2) Exit rules replayed on the closed live paper trades")

    funnel = json.load(open(ROOT / "reports" / "filter_funnel.json"))
    picked, busy = [], {}
    for x in sorted(funnel, key=lambda x: x["entry_time"]):
        if not (x.get("pattern") and x.get("depth_ok")):
            continue
        if x["entry_time"] < busy.get(x["symbol"], ""):
            continue
        picked.append(x)
        busy[x["symbol"]] = x["exit_time"]
    bres = {k: [] for k in RULES}
    for x in picked:
        seg = path(x["symbol"], x["entry_time"])
        if seg is None or len(seg) < 2:
            continue
        stop = x["entry"] - x["risk_per_share"]
        for rule in RULES:
            r, why = simulate(seg, x["entry"], stop, rule)
            bres[rule].append((r, why, x["entry"] / x["risk_per_share"]))
    summarize(bres, f"3) Exit rules on backtest pattern retest entries (Dec 2025 - Nov 2026, {len(picked)} entries)")


if __name__ == "__main__":
    main()
