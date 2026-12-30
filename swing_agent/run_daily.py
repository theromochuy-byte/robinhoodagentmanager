"""Daily automation pipeline: fetch → exit-check → scan → notify → commit.

Designed to be called by GitHub Actions on a schedule. Uses yfinance for
data (no Robinhood auth required). Sends an email digest via notify.py.

Modes:
  morning   8:15 AM CT  full refresh + exit check + scan + notify
  midday   12:00 PM CT  quotes-only exit check + notify (proximity alerts)
  evening   3:15 PM CT  full refresh + exit check + scan + notify + commit

Usage:
  python3 -m swing_agent.run_daily --mode morning
  python3 -m swing_agent.run_daily --mode midday
  python3 -m swing_agent.run_daily --mode evening
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT           = Path(__file__).resolve().parent.parent
DATA           = ROOT / "data"
REPORTS        = ROOT / "reports"
LIVE_LEDGER    = DATA / "paper_trades_live.json"
PNL_LOG        = DATA / "daily_pnl_log.json"
SHADOW_LEDGER  = DATA / "paper_trades_shadow.json"
SHADOW_UNIVERSE = DATA / "universe_shadow.txt"


def _load_ledger() -> list[dict]:
    if LIVE_LEDGER.exists():
        return json.loads(LIVE_LEDGER.read_text())
    return []


def _save_ledger(trades: list[dict]) -> None:
    LIVE_LEDGER.write_text(json.dumps(trades, indent=2))


# ---------------------------------------------------------------------------
# Data refresh
# ---------------------------------------------------------------------------

def full_refresh() -> None:
    print("=== DATA REFRESH (yfinance) ===")
    from swing_agent.fetch_yf import (
        _load_universe, fetch_daily, fetch_4hour, save
    )
    syms = _load_universe()

    print(f"  Fetching daily bars for {len(syms)} symbols...")
    day_data = fetch_daily(syms)
    saved_d  = save(day_data, "_day")
    print(f"  Saved {len(saved_d)} daily files.")

    print(f"  Fetching 4-hour bars for {len(syms)} symbols...")
    h4_data  = fetch_4hour(syms)
    saved_h  = save(h4_data, "_4hour")
    print(f"  Saved {len(saved_h)} 4-hour files.")


# ---------------------------------------------------------------------------
# Exit checker — applies closing quotes to open positions
# ---------------------------------------------------------------------------

def _fetch_intraday_session(symbols: list[str]) -> dict[str, dict[str, float]]:
    """Fetch today's session open/high/low per symbol; empty dict on failure."""
    if not symbols:
        return {}
    try:
        from swing_agent.fetch_yf import fetch_intraday_session
        return fetch_intraday_session(symbols)
    except Exception as e:
        print(f"  WARNING: intraday session fetch failed: {e}", file=sys.stderr)
        return {}


from swing_agent.config import (
    TIME_STOP_TRADING_DAYS, TIME_STOP_MIN_PROGRESS_FRAC,
    RISK_PCT, STARTING_EQUITY,
    TARGET_FULL_R, PARTIAL_EXIT_FRAC, BREAKEVEN_BUFFER_R,
    PARTIAL_EXIT_TIME_STOP_DAYS,
    FAST_LOSS_R, FAST_LOSS_DAYS,
)


# ---------------------------------------------------------------------------
# Pending-fill resolver — morning step, runs before check_exits
# ---------------------------------------------------------------------------

def _next_session_open(sym: str, signal_time: str) -> tuple[str, float] | None:
    """(date, open) of the first daily bar after the signal's session, or None if that
    session has not opened yet. Reads data/<SYM>_day.json, which every data refresh rewrites."""
    from swing_agent.dataio import bars_to_df
    path = DATA / f"{sym}_day.json"
    if not path.exists() or not signal_time:
        return None
    try:
        d = bars_to_df(json.loads(path.read_text()), sym)
    except Exception as e:
        print(f"  WARNING: {sym} daily bars unreadable for fill: {e}", file=sys.stderr)
        return None
    later = d[d["begins_at"].str[:10] > signal_time[:10]]
    if later.empty:
        return None
    bar = later.iloc[0]
    return str(bar["begins_at"])[:10], float(bar["open"])


def resolve_pending_fills(quotes: dict[str, float] | None = None) -> list[dict]:
    """Convert pending_fill trades to entered at the next session's opening price.

    The scanner logs triggers as pending_fill with signal_price (the bar close that
    triggered). The fill is the open of the first trading session after the signal's
    session, read from the refreshed daily bars, so a late or skipped scheduled run
    still fills at the price a market-on-open order would have got. Until that session
    has opened, the trade stays pending. Risk parameters are recomputed from the fill;
    the stop level is unchanged. Trades that open at or below their stop are voided.

    quotes is unused and kept only so older callers keep working.

    Returns list of newly-filled trades (status changed to entered this run).
    """
    trades = _load_ledger()
    filled = []
    now = datetime.now(timezone.utc).isoformat()

    for t in trades:
        if t.get("status") != "pending_fill":
            continue

        sym = t["symbol"]
        nxt = _next_session_open(sym, t.get("signal_time", ""))
        if nxt is None:
            continue  # next session has not opened yet — leave pending
        session_date, price = nxt
        session_open_time = f"{session_date}T14:30:00+00:00"

        stop = t["stop"]  # absolute level from pattern, does not change
        signal_price = t.get("signal_price", price)

        if price <= stop:
            # Gapped through stop overnight — void without entering
            t["status"] = "voided"
            t["void_reason"] = "gapped_through_stop"
            t["fill_price"] = price
            t["fill_time"] = now
            t["fill_session"] = session_date
            t["fill_slip"] = round(price - signal_price, 4)
            print(f"  [Fill] {sym} VOIDED — opened at {price:.2f} on {session_date}, below stop {stop:.2f}")
            continue

        risk = price - stop
        shares = (STARTING_EQUITY * RISK_PCT) / risk
        max_notional = STARTING_EQUITY * 0.25
        if shares * price > max_notional:
            shares = max_notional / price

        fill_slip = round(price - signal_price, 4)
        slip_pct = round(fill_slip / signal_price * 100, 2) if signal_price else 0.0

        t["status"] = "entered"
        t["entry"] = round(price, 4)
        t["entry_time"] = session_open_time
        t["fill_time"] = now
        t["fill_session"] = session_date
        t["fill_slip"] = fill_slip
        t["fill_slip_pct"] = slip_pct
        t["risk_per_share"] = round(risk, 4)
        t["target_1R"]   = round(price + risk, 4)
        t["target_1_5R"] = round(price + TARGET_FULL_R * risk, 4)
        t["target_2R"]   = round(price + 2 * risk, 4)   # kept for log compat
        t["target_3R"]   = round(price + 3 * risk, 4)   # kept for log compat
        t["shares"] = round(shares, 4)

        direction = "gap-up" if fill_slip > 0 else "gap-down" if fill_slip < 0 else "flat"
        print(f"  [Fill] {sym} filled at {session_date} open {price:.2f}  "
              f"signal={signal_price:.2f}  slip={fill_slip:+.2f} ({slip_pct:+.2f}%)  [{direction}]")
        filled.append(t)

    _save_ledger(trades)
    return filled


def _stamp_shadow_retest_on_close(t: dict, exit_price: float, final_status: str) -> None:
    """Resolve the shadow retest outcome when the actual trade closes."""
    if not t.get("retest_detected") or t.get("retest_outcome") != "pending":
        return
    r_entry = t.get("retest_entry_price", 0)
    r_risk  = t.get("retest_risk_per_share", 0)
    if not r_risk:
        return
    r_1_5r = t.get("retest_1_5r", r_entry + 1.5 * r_risk)
    if exit_price >= r_1_5r:
        t["retest_outcome"] = "target_hit"
    elif final_status in ("stopped", "partial_win") and exit_price <= t.get("retest_stop", 0):
        t["retest_outcome"] = "stopped"
    elif final_status in ("time_stop", "partial_time_stop"):
        t["retest_outcome"] = "time_stop"
    else:
        t["retest_outcome"] = final_status
    t["retest_exit_r"] = round((exit_price - r_entry) / r_risk, 3)


def _stamp_bars_since_break(t: dict, now_iso: str) -> None:
    """Add bars_since_break_at_exit to a closing trade record.

    bars_since_break on the entry is the age at signal time. This field
    captures the age at exit so we can correlate early vs late entries
    with outcome after enough trades accumulate.
    """
    break_time_str = t.get("break_time") or t.get("last_bar_time", "")
    if not break_time_str:
        return
    try:
        break_dt = datetime.fromisoformat(str(break_time_str).replace("Z", "+00:00"))
        exit_dt  = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        # 1-hour bars: elapsed hours × trading-hours fraction ≈ bars elapsed
        elapsed_hours = (exit_dt - break_dt).total_seconds() / 3600
        # ~6.5 trading hours per day, 5 days per 7
        bars_elapsed = round(elapsed_hours * (6.5 / 24) * (5 / 7))
        t["bars_since_break_at_exit"] = bars_elapsed
        t["bars_since_break_at_entry"] = t.get("bars_since_break")
    except Exception:
        pass


def check_exits(
    quotes: dict[str, float],
    intraday_highs: dict[str, float] | None = None,
    intraday_lows: dict[str, float] | None = None,
    session_opens: dict[str, float] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Check open positions against quotes. Returns (closes, still_open, newly_partial).

    Exit rules (evaluated in order):
      1. If 1R touched and partial exit not yet done → execute 50% exit at 1R,
         move stop to entry + BREAKEVEN_BUFFER_R (0.15R buffer above entry).
      2. quote <= effective_stop                     → stopped out (or partial_win if
                                                       partial exit already booked)
      3. quote >= target_1_5R (TARGET_FULL_R = 1.5R) → full exit of remaining shares
      4. held > TIME_STOP_TRADING_DAYS with no 1R touch → time stop

    Stop ladder:
      Before 1R: original stop
      After partial exit: entry + BREAKEVEN_BUFFER_R * risk  (not entry — small buffer)

    intraday_highs: optional {symbol: today_high} used for milestone detection (touched_1r).
    intraday_lows / session_opens: optional {symbol: today_low / today_open}. Stops act like
    resting stop orders: if today's low crossed the effective stop, the exit fills at the stop,
    or at today's open when the stock opened below it (a gap). Without a low, the current
    quote decides, as before. A breakeven stop raised today is checked against the quote
    only, since today's low may predate the raise.
    """
    if intraday_highs is None:
        intraday_highs = {}
    if intraday_lows is None:
        intraday_lows = {}
    if session_opens is None:
        session_opens = {}

    trades  = _load_ledger()
    closes  = []
    updated = []
    now     = datetime.now(timezone.utc).isoformat()

    for t in trades:
        if t.get("status") != "entered":
            updated.append(t)
            continue

        sym   = t["symbol"]
        price = quotes.get(sym)
        if price is None:
            updated.append(t)
            continue

        entry      = t["entry"]
        risk       = t.get("risk_per_share", 0)
        stop       = t["stop"]
        target_1r  = entry + risk
        target_full = t.get("target_1_5R", entry + TARGET_FULL_R * risk)
        be_stop    = round(entry + BREAKEVEN_BUFFER_R * risk, 4)

        # Use intraday high for milestone detection only; stops/targets use close.
        high_price = max(price, intraday_highs.get(sym, price))

        touched_1r        = t.get("touched_1r", False)
        partial_exit_done = t.get("partial_exit_done", False)
        newly_touched_1r  = False

        if not touched_1r and high_price >= target_1r:
            touched_1r       = True
            newly_touched_1r = True
            t["touched_1r"]  = True

        low_today = intraday_lows.get(sym)
        stop_crossed_today = low_today is not None and low_today <= stop

        # Fast-loss quick exit: close early if down >= FAST_LOSS_R within
        # FAST_LOSS_DAYS trading days and 1R has never been touched.
        # A stop crossed today takes precedence and fills at the stop below.
        if FAST_LOSS_R < 0 and not touched_1r and not partial_exit_done and not stop_crossed_today:
            entry_time_str = t.get("entry_time", "")
            try:
                entry_dt   = datetime.fromisoformat(entry_time_str.replace("Z", "+00:00"))
                days_held  = (datetime.now(timezone.utc) - entry_dt).total_seconds() / 86400
                current_r  = (price - entry) / risk if risk > 0 else 0.0
                if days_held * (5 / 7) <= FAST_LOSS_DAYS and current_r <= FAST_LOSS_R:
                    pnl = round((price - entry) * t.get("shares", 0), 2)
                    t["status"]       = "stopped"
                    t["exit_price"]   = price
                    t["exit_reason"]  = "fast_loss"
                    t["exit_time"]    = now
                    t["realized_pnl"] = pnl
                    t["days_held"]    = round(days_held, 1)
                    _stamp_shadow_retest_on_close(t, price, "fast_loss")
                    _stamp_bars_since_break(t, now)
                    closes.append(t)
                    print(f"  [FastLoss] {sym}: closed at ${price:.2f} ({current_r:.2f}R) "
                          f"after {days_held * (5/7):.1f} trading days "
                          f"(threshold {FAST_LOSS_R}R within {FAST_LOSS_DAYS}d)")
                    continue
            except Exception:
                pass

        # Execute partial exit if 1R has been touched and not yet done.
        # This handles both the first time 1R is crossed THIS run and the
        # migration case where touched_1r was already True from a prior run.
        if touched_1r and not partial_exit_done:
            orig_shares    = t.get("shares", 0)
            partial_shares = round(orig_shares * PARTIAL_EXIT_FRAC, 4)
            remaining      = round(orig_shares - partial_shares, 4)
            partial_pnl    = round((target_1r - entry) * partial_shares, 2)

            t["partial_exit_done"]   = True
            t["partial_exit_price"]  = round(target_1r, 4)
            t["partial_exit_shares"] = partial_shares
            t["partial_exit_pnl"]    = partial_pnl
            t["shares"]              = remaining
            t["stop_moved_to_be_at"] = now
            partial_exit_done = True

            print(f"  [Partial] {sym}: {partial_shares} sh @ {target_1r:.2f} (+1R, "
                  f"+${partial_pnl:.2f}), stop → {be_stop:.2f} "
                  f"(+{BREAKEVEN_BUFFER_R}R buffer), {remaining} sh → {TARGET_FULL_R}R")

        # Effective stop: buffer level after partial exit, original stop before.
        effective_stop = be_stop if partial_exit_done else stop

        # Resting-stop fill: did today's low cross the stop? A breakeven stop raised
        # today (or this run) is judged on the quote only.
        be_raised_today = partial_exit_done and (
            t.get("stop_moved_to_be_at", "")[:10] == now[:10]
        )
        low_crossed = (low_today is not None and not be_raised_today
                       and low_today <= effective_stop)

        if low_crossed or price <= effective_stop:
            if partial_exit_done:
                outcome     = "partial_win"
                exit_reason = "be_stop"
            else:
                outcome     = "stopped"
                exit_reason = "stop"
            open_today = session_opens.get(sym)
            if low_crossed and open_today is not None and open_today <= effective_stop:
                fill, t["stop_fill"] = open_today, "gap_open"
            elif low_crossed:
                fill, t["stop_fill"] = effective_stop, "resting"
            else:
                fill, t["stop_fill"] = price, "quote"
            remaining_pnl     = round((fill - entry) * t.get("shares", 0), 2)
            t["status"]       = outcome
            t["exit_price"]   = round(fill, 4)
            t["exit_reason"]  = exit_reason
            t["exit_time"]    = now
            t["realized_pnl"] = round(t.get("partial_exit_pnl", 0.0) + remaining_pnl, 2)
            t["touched_1r"]   = touched_1r
            _stamp_shadow_retest_on_close(t, price, outcome)
            _stamp_bars_since_break(t, now)
            closes.append(t)

        elif price >= target_full:
            remaining_pnl     = round((price - entry) * t.get("shares", 0), 2)
            t["status"]       = "target_hit"
            t["exit_price"]   = price
            t["exit_reason"]  = f"{TARGET_FULL_R}R"
            t["exit_time"]    = now
            t["realized_pnl"] = round(t.get("partial_exit_pnl", 0.0) + remaining_pnl, 2)
            t["touched_1r"]   = True
            _stamp_shadow_retest_on_close(t, price, "target_hit")
            _stamp_bars_since_break(t, now)
            closes.append(t)

        else:
            # Post-partial-exit time stop: remaining half hasn't reached 1.5R within
            # PARTIAL_EXIT_TIME_STOP_DAYS trading days after the partial exit fired.
            if partial_exit_done and PARTIAL_EXIT_TIME_STOP_DAYS > 0:
                be_at_str = t.get("stop_moved_to_be_at", "")
                try:
                    be_dt = datetime.fromisoformat(be_at_str.replace("Z", "+00:00"))
                    days_since_partial = (datetime.now(timezone.utc) - be_dt).total_seconds() / 86400
                    if days_since_partial * (5 / 7) >= PARTIAL_EXIT_TIME_STOP_DAYS:
                        remaining_pnl     = round((price - entry) * t.get("shares", 0), 2)
                        t["status"]       = "partial_win"
                        t["exit_price"]   = price
                        t["exit_reason"]  = "partial_time_stop"
                        t["exit_time"]    = now
                        t["realized_pnl"] = round(t.get("partial_exit_pnl", 0.0) + remaining_pnl, 2)
                        t["touched_1r"]   = True
                        t["days_held"]    = round(days_since_partial, 1)
                        _stamp_shadow_retest_on_close(t, price, "partial_time_stop")
                        _stamp_bars_since_break(t, now)
                        closes.append(t)
                        print(f"  [PartialTimeStop] {sym}: remaining half closed at ${price:.2f} "
                              f"after {days_since_partial * (5/7):.1f} trading days post-partial "
                              f"(limit: {PARTIAL_EXIT_TIME_STOP_DAYS}d)")
                        continue
                except Exception:
                    pass

            # Time stop: exit if held long enough without showing a sign of working.
            # Exempt if 1R has ever been touched (partial exit already executed).
            if not touched_1r:
                entry_time_str = t.get("entry_time", "")
                try:
                    entry_dt  = datetime.fromisoformat(entry_time_str.replace("Z", "+00:00"))
                    days_held = (datetime.now(timezone.utc) - entry_dt).total_seconds() / 86400
                    if days_held * (5 / 7) >= TIME_STOP_TRADING_DAYS:
                        progress = (price - entry) / risk if risk > 0 else 0.0
                        sign_of_working = (
                            TIME_STOP_MIN_PROGRESS_FRAC > 0
                            and progress >= TIME_STOP_MIN_PROGRESS_FRAC
                        )
                        if not sign_of_working:
                            t["status"]           = "time_stop"
                            t["exit_price"]       = price
                            t["exit_reason"]      = "time_stop"
                            t["exit_time"]        = now
                            t["realized_pnl"]     = round((price - entry) * t.get("shares", 0), 2)
                            t["days_held"]        = round(days_held, 1)
                            t["progress_at_exit"] = round(progress * 100, 1)
                            _stamp_shadow_retest_on_close(t, price, "time_stop")
                            _stamp_bars_since_break(t, now)
                            closes.append(t)
                            continue
                except Exception:
                    pass

            t["last_price"]     = price
            t["unrealized_pnl"] = round((price - entry) * t.get("shares", 0), 2)
            t["touched_1r"]     = touched_1r
            t["checked_at"]     = now

            # ── Shadow retest tracker (Entry B comparison) ───────────────────
            # Detect whether a retest of the neckline has occurred since entry.
            # A retest bar is one where: low <= neckline * 1.005 AND close > open
            # AND close >= neckline (bullish reaction at the neckline).
            # We only record the FIRST qualifying retest; subsequent ones are ignored.
            # The shadow outcome is updated each run until the trade closes.
            neckline = t.get("neckline", entry)
            if not t.get("retest_detected") and intraday_lows.get(sym) is not None:
                low_today = intraday_lows[sym]
                # Check if today's bar touched the neckline zone and closed bullishly above it
                if low_today <= neckline * 1.005 and price >= neckline and price > t.get("open_price", price * 0.999):
                    retest_entry  = neckline
                    retest_risk   = round(retest_entry - stop, 4)
                    if retest_risk > 0:
                        t["retest_detected"]       = True
                        t["retest_date"]           = now
                        t["retest_entry_price"]    = round(retest_entry, 4)
                        t["retest_stop"]           = round(stop, 4)
                        t["retest_risk_per_share"] = round(retest_risk, 4)
                        t["retest_1r"]             = round(retest_entry + retest_risk, 4)
                        t["retest_1_5r"]           = round(retest_entry + 1.5 * retest_risk, 4)
                        t["retest_outcome"]        = "pending"
                        print(f"  [ShadowRetest] {sym}: retest detected at ${retest_entry:.2f}  "
                              f"shadow_risk=${retest_risk:.2f}  shadow_1R=${t['retest_1r']:.2f}")

            # Update shadow retest outcome if retest has been detected and not yet resolved
            if t.get("retest_detected") and t.get("retest_outcome") == "pending":
                r_entry = t.get("retest_entry_price", entry)
                r_risk  = t.get("retest_risk_per_share", risk)
                r_1r    = t.get("retest_1r", r_entry + r_risk)
                r_1_5r  = t.get("retest_1_5r", r_entry + 1.5 * r_risk)
                if r_risk > 0:
                    if price >= r_1_5r:
                        t["retest_outcome"] = "target_hit"
                        t["retest_exit_r"]  = round((price - r_entry) / r_risk, 3)
                    elif price <= stop:
                        t["retest_outcome"] = "stopped"
                        t["retest_exit_r"]  = round((price - r_entry) / r_risk, 3)
                    else:
                        t["retest_exit_r"]  = round((price - r_entry) / r_risk, 3)

            # Progress tracking toward full target (1.5R)
            target_span = target_full - entry
            if risk and price > entry and target_span > 0:
                progress_pct = (price - entry) / target_span
                entry_time   = t.get("entry_time", "")
                if progress_pct > 0.01 and entry_time:
                    try:
                        entry_dt          = datetime.fromisoformat(entry_time.replace("Z", "+00:00"))
                        now_dt            = datetime.now(timezone.utc)
                        days_held         = (now_dt - entry_dt).total_seconds() / 86400
                        trading_days_held = days_held * (5 / 7)
                        est_total         = trading_days_held / progress_pct
                        est_remaining     = max(0.0, est_total - trading_days_held)
                        t["progress_pct"]      = round(progress_pct * 100, 1)
                        t["est_days_to_target"] = round(est_remaining, 1)
                        t["days_held"]         = round(days_held, 1)
                    except Exception:
                        pass

            updated.append(t)

    # Persist closes + open remainder
    _save_ledger(closes + updated)
    # Surface positions where partial exit fired this run
    newly_at_be = [t for t in updated if t.get("stop_moved_to_be_at") == now]
    return closes, updated, newly_at_be


# ---------------------------------------------------------------------------
# Scanner wrapper — returns only trades added THIS run
# ---------------------------------------------------------------------------

def run_scan() -> list[dict]:
    """Run scanner; return list of new trade dicts entered today."""
    print("=== DAILY SCAN ===")
    before = {id(t) for t in _load_ledger() if t.get("status") == "entered"}

    subprocess.run(
        [sys.executable, "-m", "swing_agent.scanner"],
        cwd=ROOT, check=False,
    )

    after_trades = _load_ledger()
    new_entries  = [
        t for t in after_trades
        if t.get("status") == "entered" and id(t) not in before
    ]
    # id() won't survive reload — compare by (symbol, type, entry_time) instead
    # Re-derive: any trade with entry_date == today
    today = str(date.today())
    new_entries = [
        t for t in after_trades
        if t.get("status") == "entered"
        and (t.get("entry_date", "") == today
             or (t.get("entry_time", "") or "").startswith(today))
    ]
    print(f"  {len(new_entries)} new entries today.")
    return new_entries


def run_shadow_scan() -> list[dict]:
    """Scan shadow universe (sector ETFs + momentum names) in complete isolation.

    Reads data/universe_shadow.txt and writes exclusively to
    data/paper_trades_shadow.json — the live ledger is never touched.
    """
    print("=== SHADOW SCAN ===")
    if not SHADOW_UNIVERSE.exists():
        print("  universe_shadow.txt not found — skipping shadow scan.")
        return []

    syms = [
        line.strip() for line in SHADOW_UNIVERSE.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not syms:
        print("  No symbols in universe_shadow.txt — skipping.")
        return []

    if not SHADOW_LEDGER.exists():
        SHADOW_LEDGER.write_text("[]")

    from swing_agent.scanner import run_scan as scanner_run_scan
    scanner_run_scan(syms, ledger_path=SHADOW_LEDGER)

    today = str(date.today())
    shadow_trades = json.loads(SHADOW_LEDGER.read_text())
    new_entries = [
        t for t in shadow_trades
        if t.get("status") in ("entered", "pending_fill")
        and (t.get("entry_date", "") == today
             or (t.get("entry_time", "") or "").startswith(today)
             or (t.get("signal_time", "") or "").startswith(today))
    ]
    print(f"  {len(new_entries)} shadow entries/signals today.")
    return new_entries


# ---------------------------------------------------------------------------
# Daily P&L snapshot — appended once per run for each open position
# ---------------------------------------------------------------------------

def snapshot_daily_pnl(quotes: dict[str, float], mode: str) -> None:
    """Append one row per open position to data/daily_pnl_log.json.

    Each row captures: date, mode, symbol, price, entry, stop, target_1R,
    target_2R, unrealized_pnl, pnl_r (in R multiples), days_held,
    touched_1r, and pct_to_1r / pct_to_2r (how far along each milestone).
    This lets us reconstruct the peak-and-drawback curve for every trade.
    """
    trades = _load_ledger()
    open_t = [t for t in trades if t.get("status") == "entered"]
    if not open_t:
        return

    now_dt  = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    today   = str(date.today())

    rows: list[dict] = []
    for t in open_t:
        sym   = t["symbol"]
        price = quotes.get(sym, t.get("last_price", t["entry"]))
        entry = t["entry"]
        risk  = t.get("risk_per_share", 0)
        shares = t.get("shares", 0)
        t1r    = t.get("target_1R",   entry + risk)
        t2r    = t.get("target_2R",   entry + 2 * risk)
        t_full = t.get("target_1_5R", entry + TARGET_FULL_R * risk)
        upnl  = round((price - entry) * shares, 2)
        pnl_r = round((price - entry) / risk, 3) if risk else None

        days_held = None
        entry_time_str = t.get("entry_time", "")
        if entry_time_str:
            try:
                et = datetime.fromisoformat(entry_time_str.replace("Z", "+00:00"))
                days_held = round((now_dt - et).total_seconds() / 86400, 1)
            except Exception:
                pass

        pct_to_1r     = round((price - entry) / (t1r - entry) * 100, 1) if (t1r - entry) else None
        pct_to_2r     = round((price - entry) / (t2r - entry) * 100, 1) if (t2r - entry) else None
        pct_to_target = round((price - entry) / (t_full - entry) * 100, 1) if (t_full - entry) else None

        rows.append({
            "date":           today,
            "time":           now_iso,
            "mode":           mode,
            "symbol":         sym,
            "price":          round(price, 4),
            "entry":          round(entry, 4),
            "stop":           t.get("stop", 0),
            "target_1R":      round(t1r, 4),
            "target_1_5R":    round(t_full, 4),
            "target_2R":      round(t2r, 4),
            "unrealized_pnl": upnl,
            "pnl_r":          pnl_r,
            "days_held":      days_held,
            "touched_1r":     t.get("touched_1r", False),
            "partial_exit_done": t.get("partial_exit_done", False),
            "pct_to_1r":      pct_to_1r,
            "pct_to_target":  pct_to_target,
            "pct_to_2r":      pct_to_2r,
        })

    if not rows:
        return

    existing: list[dict] = []
    if PNL_LOG.exists():
        try:
            existing = json.loads(PNL_LOG.read_text())
        except Exception:
            existing = []

    PNL_LOG.write_text(json.dumps(existing + rows, indent=2))
    print(f"  P&L snapshot: {len(rows)} row(s) appended to daily_pnl_log.json")


# ---------------------------------------------------------------------------
# Scan report retention — keep 60 days, delete older reports
# ---------------------------------------------------------------------------

def purge_old_scan_reports(keep_days: int = 60) -> None:
    """Delete scan_YYYY-MM-DD.json reports older than keep_days from data/.

    The archive summary (scan_report_archive_summary.json) is always kept.
    Runs once per evening to prevent unbounded growth.
    """
    from datetime import timedelta
    cutoff = date.today() - timedelta(days=keep_days)
    deleted = 0
    for p in REPORTS.glob("scan_*.json"):
        # skip non-daily-report files
        stem = p.stem  # e.g. "scan_2026-07-04"
        if not stem.startswith("scan_") or stem == "scan_report_archive_summary":
            continue
        date_part = stem[len("scan_"):]
        try:
            report_date = date.fromisoformat(date_part)
        except ValueError:
            continue
        if report_date < cutoff:
            p.unlink()
            deleted += 1
    if deleted:
        print(f"  Purged {deleted} scan report(s) older than {keep_days} days.")
    else:
        print(f"  No scan reports to purge (all within {keep_days} days).")


# ---------------------------------------------------------------------------
# Git commit + push
# ---------------------------------------------------------------------------

def git_commit_push(mode: str) -> None:
    print("=== COMMITTING ===")
    if mode in ("morning", "midday"):
        # Persist the live ledger and P&L log — exits and new entries must
        # survive container recycles before the evening full commit.
        subprocess.run(["git", "add", str(LIVE_LEDGER), str(PNL_LOG)], cwd=ROOT)
    else:
        subprocess.run(["git", "add", "data/", "reports/"], cwd=ROOT)
    result = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=ROOT
    )
    if result.returncode == 0:
        print("  Nothing to commit.")
        return
    today = str(date.today())
    msg = f"auto: {mode} run {today} — data refresh, exit check, scan"
    subprocess.run(["git", "commit", "-m", msg], cwd=ROOT, check=True)
    branch_result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, cwd=ROOT
    )
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else "claude/wonderful-cerf-sa7c0d"
    subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=ROOT, check=True,
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# NYSE market holidays — update each December for the following year.
_NYSE_HOLIDAYS = {
    "2026-01-01",  # New Year's Day
    "2026-01-19",  # MLK Day
    "2026-02-16",  # Presidents' Day
    "2026-04-03",  # Good Friday
    "2026-05-25",  # Memorial Day
    "2026-07-03",  # Independence Day (observed)
    "2026-09-07",  # Labor Day
    "2026-11-26",  # Thanksgiving
    "2026-12-25",  # Christmas
    "2027-01-01",  # New Year's Day
    "2027-01-18",  # MLK Day
    "2027-02-15",  # Presidents' Day
    "2027-03-26",  # Good Friday
    "2027-05-31",  # Memorial Day
    "2027-07-05",  # Independence Day (observed)
    "2027-09-06",  # Labor Day
    "2027-11-25",  # Thanksgiving
    "2027-12-24",  # Christmas (observed)
}


def _is_market_holiday(d: date | None = None) -> bool:
    # New York date, so a late evening run that lands after midnight UTC is judged by its trading day.
    from zoneinfo import ZoneInfo
    return str(d or datetime.now(ZoneInfo("America/New_York")).date()) in _NYSE_HOLIDAYS


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--mode" not in args:
        print("Usage: python3 -m swing_agent.run_daily --mode [morning|midday|evening]")
        sys.exit(1)

    mode = args[args.index("--mode") + 1]
    if mode not in ("morning", "midday", "evening"):
        print(f"Unknown mode: {mode}. Use morning, midday, or evening.", file=sys.stderr)
        sys.exit(1)

    if _is_market_holiday():
        print("Market holiday (New York date) — skipping run.")
        sys.exit(0)

    from swing_agent.fetch_yf import _load_open_symbols, fetch_quotes
    from swing_agent.notify   import send_digest

    new_entries:  list[dict] = []
    closes:       list[dict] = []
    newly_at_be:  list[dict] = []
    newly_filled: list[dict] = []

    if mode in ("morning", "evening"):
        full_refresh()

    # Always fetch live quotes for open + pending positions
    open_syms = _load_open_symbols()
    quotes: dict[str, float] = {}
    if open_syms:
        print(f"  Fetching live quotes for {len(open_syms)} open symbols...")
        quotes = fetch_quotes(open_syms)

    # Resolve pending fills BEFORE the exit check, every run: a fill only happens at the
    # open of a session after the signal, so it is safe whenever the run lands.
    print("=== RESOLVE PENDING FILLS ===")
    newly_filled = resolve_pending_fills()
    if newly_filled:
        print(f"  {len(newly_filled)} position(s) filled at open.")
    else:
        print("  No pending fills.")

    if open_syms:
        # Fetch intraday highs for milestone detection (1R/2R touch via wick)
        # and intraday lows for shadow retest detection (neckline touch)
        session = _fetch_intraday_session(open_syms)
        intraday_highs = {s: v["high"] for s, v in session.items()}
        intraday_lows  = {s: v["low"] for s, v in session.items()}
        session_opens  = {s: v["open"] for s, v in session.items()}

        closes, _, newly_at_be = check_exits(quotes, intraday_highs, intraday_lows, session_opens)
        if closes:
            print(f"  {len(closes)} positions closed.")
        if newly_at_be:
            print(f"  {len(newly_at_be)} position(s) crossed 1R — stop moved to breakeven.")

    if mode in ("morning", "evening"):
        new_entries = run_scan()

    if mode in ("morning", "evening"):
        try:
            run_shadow_scan()
        except Exception as _e:
            print(f"  WARNING: shadow scan failed: {_e}", file=sys.stderr)

    # Daily P&L snapshot — append one row per open position
    print("=== P&L SNAPSHOT ===")
    snapshot_daily_pnl(quotes, mode)

    # Send email digest
    print("=== SENDING EMAIL DIGEST ===")
    send_digest(new_entries, closes, quotes, newly_at_be=newly_at_be,
                newly_filled=newly_filled, trades=_load_ledger())

    if mode in ("morning", "midday"):
        git_commit_push(mode)

    if mode == "evening":
        print("=== SCAN REPORT RETENTION ===")
        purge_old_scan_reports(keep_days=60)

        print("=== BACKTEST ===")
        try:
            result = subprocess.run(
                [sys.executable, "-m", "swing_agent.backtest_daily"],
                cwd=ROOT, capture_output=True, text=True, timeout=300
            )
            if result.stdout:
                print(result.stdout.rstrip())
            if result.returncode != 0 and result.stderr:
                print(f"  WARNING: backtest stderr: {result.stderr[:500]}", file=sys.stderr)
        except Exception as e:
            print(f"  WARNING: backtest failed: {e}", file=sys.stderr)
        git_commit_push(mode)
