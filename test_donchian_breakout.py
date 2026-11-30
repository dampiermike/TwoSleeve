#!/usr/bin/env python3
"""
Donchian breakout signal vs v1.2's WMA/SMA crossover.

Replaces:
  Entry latch + WMA-cross-above  ->  close[i] >= donchian_high[i-1]
                                     AND close[i] > SMA[i]  (trend filter)
  Vehicle exit wma_cross_below   ->  close[i] <= donchian_low[i-1]

  (Both lookups use bar i-1 to keep it strictly causal: yesterday's
   N-bar high/low is fully known at today's close.)

Keeps unchanged: HVol≤16% entry gate, cooldown, TP, hard stop, vol exit,
VIX spike (v1.2), defensive rotation, BIL cash state, GLD safety sleeve,
annual rebalance. SMA periods unchanged (QQQ=175, SPY=200) — used as the
Turtle-style trend filter Faith documented.

Sweep (both sleeves share the same Donchian recipe):
  Entry lookback ∈ {20, 40, 55, 100}
  Exit lookback  ∈ {10, 20}
  → 4 × 2 = 8 candidates + baseline.

Walk-forward: 2000-2014 IS / 2015-2026 OOS, same split as B1/B4/A1/TSMOM/KAMA.
"""

import json, math
from datetime import date
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
DATA_DIR  = WORKSPACE / "json"

# v1.2 spec
TOTAL_CAPITAL   = 100_000.0
SAFETY_INIT     = 10_000.0
EQ_ALLOC_EACH   = 45_000.0
BACKTEST_START  = date(2000, 1, 1)
SPLIT_DATE      = date(2015, 1, 1)
CASH_TICKER     = "BIL"
VIX_TICKER      = "VIX_INDX"
VOL_PERIOD      = 20
VOL_ENTRY_MAX   = 16.0
VOL_EXIT_THRESH = 30.0
TAKE_PROFIT_PCT = 200.0
STOP_LOSS_PCT   = 12.0
DEF_STOP_PCT    = 18.0
COOLDOWN_DAYS   = 30
VIX_MA_PERIOD   = 20
VIX_SPIKE_MULT  = 2.0

EQUITY_CONFIGS = [
    ("QQQ", "TQQQ", "QQQ", 10, 175),
    ("SPY", "SPXL", "SPY",  5, 200),
]

# Donchian sweep
ENTRY_LOOKBACKS = [20, 40, 55, 100]
EXIT_LOOKBACKS  = [10, 20]


def compute_hvol(c, w):
    n, out = len(c), [None]*len(c)
    for i in range(w, n):
        lr = [math.log(c[j]/c[j-1]) for j in range(i-w+1, i+1)]
        m = sum(lr)/w; v = sum((r-m)**2 for r in lr)/(w-1)
        out[i] = math.sqrt(v*252)*100.0
    return out

def compute_wma(c, p):
    n, out = len(c), [None]*len(c); denom = p*(p+1)/2
    for i in range(p-1, n):
        out[i] = sum(c[i-p+1+j]*(j+1) for j in range(p)) / denom
    return out

def compute_sma(c, p):
    n, out = len(c), [None]*len(c)
    if n < p: return out
    s = sum(c[:p]); out[p-1] = s/p
    for i in range(p, n):
        s += c[i] - c[i-p]; out[i] = s/p
    return out

def compute_donchian_high(c, n_lb):
    """donchian_high[i] = max(c[i-n_lb+1 .. i])."""
    n, out = len(c), [None]*len(c)
    for i in range(n_lb - 1, n):
        out[i] = max(c[i - n_lb + 1 : i + 1])
    return out

def compute_donchian_low(c, n_lb):
    n, out = len(c), [None]*len(c)
    for i in range(n_lb - 1, n):
        out[i] = min(c[i - n_lb + 1 : i + 1])
    return out


def load_ticker(t):
    path = DATA_DIR / f"{t}.json" if t == VIX_TICKER else DATA_DIR / f"{t}_US.json"
    raw = json.load(open(path))
    raw = [r for r in raw if date.fromisoformat(r["date"]) >= BACKTEST_START]
    raw.sort(key=lambda r: r["date"])
    return {r["date"]: r for r in raw}


print("Loading data...", flush=True)
tickers = {"GLD", CASH_TICKER, VIX_TICKER}
for s, v, d, _, _ in EQUITY_CONFIGS: tickers |= {s, v, d}
raw_data = {t: load_ticker(t) for t in tickers}
common = sorted(set.intersection(*[set(raw_data[t].keys()) for t in tickers]))
n = len(common)
split_idx = next((i for i, d in enumerate(common) if date.fromisoformat(d) >= SPLIT_DATE), n)
print(f"  {n} bars  {common[0]} -> {common[-1]}")
print(f"  IS:  {common[0]} -> {common[split_idx-1]}   ({split_idx} bars)")
print(f"  OOS: {common[split_idx]} -> {common[-1]}   ({n - split_idx} bars)\n")

arrays = {}
for tk, d in raw_data.items():
    closes = [d[day]["close"]          for day in common]
    adjs   = [d[day]["adjusted_close"] for day in common]
    opens  = [d[day]["open"]           for day in common]
    ratios = [a/c if c else 1.0 for a, c in zip(adjs, closes)]
    arrays[tk] = dict(closes=closes, adj=adjs, opens=opens, ratio=ratios)

# Baseline indicators for v1.2 run
for sig, _, _, wma, sma in EQUITY_CONFIGS:
    c = arrays[sig]["closes"]
    arrays[sig]["wma"]  = compute_wma(c, wma)
    arrays[sig]["sma"]  = compute_sma(c, sma)
    arrays[sig]["hvol"] = compute_hvol(c, VOL_PERIOD)

vix_close = arrays[VIX_TICKER]["closes"]
vix_sma   = compute_sma(vix_close, VIX_MA_PERIOD)

# Pre-compute Donchian high/low for every lookback × signal ticker
donchian_high_cache = {}
donchian_low_cache  = {}
for sig, _, _, _, _ in EQUITY_CONFIGS:
    c = arrays[sig]["closes"]
    for L in ENTRY_LOOKBACKS:
        donchian_high_cache[(sig, L)] = compute_donchian_high(c, L)
    for L in EXIT_LOOKBACKS:
        donchian_low_cache[(sig, L)]  = compute_donchian_low(c, L)


def run(mode, entry_lb=20, exit_lb=10):
    """
    mode = 'baseline' -> v1.2 WMA/SMA. Otherwise 'donchian' with given lookbacks.
    """
    is_dch = mode == "donchian"
    min_idx_dch = max(VOL_PERIOD, VIX_MA_PERIOD, entry_lb, exit_lb,
                      *(c[3] for c in EQUITY_CONFIGS), *(c[4] for c in EQUITY_CONFIGS))
    min_idx_base = max(VOL_PERIOD, VIX_MA_PERIOD,
                       *(c[3] for c in EQUITY_CONFIGS), *(c[4] for c in EQUITY_CONFIGS))
    min_idx = min_idx_dch if is_dch else min_idx_base

    def mk(signal, vehicle, defensive, wma, sma):
        return dict(signal=signal, vehicle=vehicle, defensive=defensive,
                    wma_period=wma, sma_period=sma,
                    state="cash", next_state=None,
                    v_shares=0.0, v_entry=0.0, d_shares=0.0, d_entry=0.0,
                    c_shares=0.0, cash=0.0, equity=EQ_ALLOC_EACH,
                    wma_was_below=True, entry_eligible=False, cooldown=0, trades=0)
    sl_list = [mk(*cfg) for cfg in EQUITY_CONFIGS]
    cash_adj0 = arrays[CASH_TICKER]["adj"][0]
    for sl in sl_list:
        sl["c_shares"] = EQ_ALLOC_EACH / cash_adj0
    gld_shares = SAFETY_INIT / arrays["GLD"]["adj"][0]
    gld_equity = SAFETY_INIT
    portfolio = []
    prev_year = int(common[0][:4])

    for i in range(n):
        day = common[i]

        for sl in sl_list:
            if sl["next_state"] is None: continue
            veh, dfn = sl["vehicle"], sl["defensive"]
            vo = arrays[veh]["opens"][i]         * arrays[veh]["ratio"][i]
            do = arrays[dfn]["opens"][i]         * arrays[dfn]["ratio"][i]
            co = arrays[CASH_TICKER]["opens"][i] * arrays[CASH_TICKER]["ratio"][i]
            if sl["state"] == "vehicle":
                sl["cash"] = sl["v_shares"]*vo; sl["trades"] += 1
                sl["v_shares"] = 0.0; sl["v_entry"] = 0.0
            elif sl["state"] == "defensive":
                sl["cash"] = sl["d_shares"]*do; sl["trades"] += 1
                sl["d_shares"] = 0.0; sl["d_entry"] = 0.0
            elif sl["state"] == "cash":
                sl["cash"] = sl["c_shares"]*co; sl["c_shares"] = 0.0
            if sl["next_state"] == "vehicle":
                sl["v_shares"] = sl["cash"]/vo; sl["v_entry"] = vo
            elif sl["next_state"] == "defensive":
                sl["d_shares"] = sl["cash"]/do; sl["d_entry"] = do
            elif sl["next_state"] == "cash":
                sl["c_shares"] = sl["cash"]/co
            sl["cash"] = 0.0
            sl["state"] = sl["next_state"]; sl["next_state"] = None

        for sl in sl_list:
            if sl["cooldown"] > 0: sl["cooldown"] -= 1

        for sl in sl_list:
            if sl["state"] == "vehicle":
                sl["equity"] = sl["v_shares"] * arrays[sl["vehicle"]]["adj"][i]
            elif sl["state"] == "defensive":
                sl["equity"] = sl["d_shares"] * arrays[sl["defensive"]]["adj"][i]
            else:
                sl["equity"] = sl["c_shares"] * arrays[CASH_TICKER]["adj"][i]
        gld_equity = gld_shares * arrays["GLD"]["adj"][i]

        cur_year = int(day[:4])
        if cur_year > prev_year:
            total_eq = sum(s["equity"] for s in sl_list) + gld_equity
            eq_t  = total_eq * (EQ_ALLOC_EACH / TOTAL_CAPITAL)
            gld_t = total_eq * (SAFETY_INIT   / TOTAL_CAPITAL)
            for sl in sl_list:
                if sl["state"] == "vehicle":
                    sl["v_shares"] = eq_t / arrays[sl["vehicle"]]["adj"][i]
                elif sl["state"] == "defensive":
                    sl["d_shares"] = eq_t / arrays[sl["defensive"]]["adj"][i]
                else:
                    sl["c_shares"] = eq_t / arrays[CASH_TICKER]["adj"][i]
                sl["equity"] = eq_t
            gld_shares = gld_t / arrays["GLD"]["adj"][i]
            gld_equity = gld_t
        prev_year = cur_year

        portfolio.append(sum(s["equity"] for s in sl_list) + gld_equity)
        if i < min_idx: continue

        vix_now = vix_close[i]; vix_ma_now = vix_sma[i]
        vix_spike = (vix_ma_now is not None and vix_now > vix_ma_now * VIX_SPIKE_MULT)

        for sl in sl_list:
            sig, veh = sl["signal"], sl["vehicle"]
            hva = arrays[sig]["hvol"]
            hv = hva[i] if hva[i] is not None else 0.0
            c = arrays[sig]["closes"]

            # ── Signal computation ─────────────────────────────────────────────
            if is_dch:
                dh = donchian_high_cache[(sig, entry_lb)][i-1] if i >= 1 else None
                dl = donchian_low_cache[(sig,  exit_lb)][i-1]  if i >= 1 else None
                sma = arrays[sig]["sma"][i]
                if dh is None or dl is None or sma is None: continue
                signal_long  = (c[i] >= dh) and (c[i] > sma)   # breakout + trend filter
                signal_short = (c[i] <= dl)                      # Donchian-low exit
            else:
                wa, sa = arrays[sig]["wma"], arrays[sig]["sma"]
                if any(x is None for x in [wa[i], sa[i], wa[i-1], sa[i-1]]): continue
                w, wp = wa[i], wa[i-1]; s, sp = sa[i], sa[i-1]
                cab = wp <= sp and w > s; cbl = wp >= sp and w < s
                signal_long  = None    # via latch path
                signal_short = cbl

            # ── Vehicle exits ──────────────────────────────────────────────────
            if sl["state"] == "vehicle" and sl["next_state"] is None:
                vad = arrays[veh]["adj"][i]
                do_tp = vad >= sl["v_entry"] * (1 + TAKE_PROFIT_PCT/100)
                do_sl = vad <= sl["v_entry"] * (1 - STOP_LOSS_PCT/100)
                do_v  = hv >= VOL_EXIT_THRESH
                do_trend_exit = signal_short
                do_spike = vix_spike
                if do_tp or do_sl or do_v or do_trend_exit or do_spike:
                    if do_sl: sl["cooldown"] = COOLDOWN_DAYS
                    sl["wma_was_below"] = False; sl["next_state"] = "defensive"

            # ── Defensive stop -> cash ─────────────────────────────────────────
            if sl["state"] == "defensive" and sl["next_state"] is None:
                dad = arrays[sl["defensive"]]["adj"][i]
                if sl["d_entry"] > 0 and dad <= sl["d_entry"] * (1 - DEF_STOP_PCT/100):
                    sl["cooldown"] = COOLDOWN_DAYS; sl["next_state"] = "cash"

            # ── Entry logic ────────────────────────────────────────────────────
            if sl["state"] in ("cash", "defensive") and sl["next_state"] is None:
                if is_dch:
                    # No latch — just check breakout + trend + HVol + cooldown
                    if (signal_long and hv <= VOL_ENTRY_MAX
                            and i + 1 < n and sl["cooldown"] == 0):
                        sl["next_state"] = "vehicle"
                else:
                    # v1.2 baseline WMA/SMA latch path
                    wa, sa = arrays[sig]["wma"], arrays[sig]["sma"]
                    w, wp = wa[i], wa[i-1]; s, sp = sa[i], sa[i-1]
                    cab = wp <= sp and w > s
                    if w < s: sl["wma_was_below"] = True; sl["entry_eligible"] = False
                    if cab and sl["wma_was_below"]: sl["entry_eligible"] = True; sl["wma_was_below"] = False
                    if sl["entry_eligible"] and w < s: sl["entry_eligible"] = False; sl["wma_was_below"] = True
                    if (sl["entry_eligible"] and hv <= VOL_ENTRY_MAX
                            and w > s and i + 1 < n and sl["cooldown"] == 0):
                        sl["next_state"] = "vehicle"
                        sl["entry_eligible"] = False; sl["wma_was_below"] = False

    for sl in sl_list:
        if sl["state"] == "vehicle":
            sl["equity"] = sl["v_shares"] * arrays[sl["vehicle"]]["adj"][-1]
        elif sl["state"] == "defensive":
            sl["equity"] = sl["d_shares"] * arrays[sl["defensive"]]["adj"][-1]
        else:
            sl["equity"] = sl["c_shares"] * arrays[CASH_TICKER]["adj"][-1]
    gld_equity = gld_shares * arrays["GLD"]["adj"][-1]
    portfolio[-1] = sum(s["equity"] for s in sl_list) + gld_equity
    return portfolio, sum(s["trades"] for s in sl_list)


def window_metrics(curve, lo, hi):
    seg = curve[lo:hi+1]
    if len(seg) < 2: return None
    init, final = seg[0], seg[-1]
    years = (date.fromisoformat(common[hi]) - date.fromisoformat(common[lo])).days / 365.25
    cagr = ((final/init)**(1/years) - 1)*100 if (init > 0 and years > 0) else 0.0
    peak = init; max_dd = 0.0
    for eq in seg:
        if eq > peak: peak = eq
        dd = (eq - peak)/peak * 100
        if dd < max_dd: max_dd = dd
    dr = [(seg[i]-seg[i-1])/seg[i-1] for i in range(1, len(seg)) if seg[i-1] > 0]
    if len(dr) < 2: return None
    mu = sum(dr)/len(dr); sig = (sum((r-mu)**2 for r in dr)/(len(dr)-1))**0.5
    sharpe = mu/sig * math.sqrt(252) if sig > 0 else 0.0
    return dict(final=final, cagr=cagr, max_dd=max_dd, sharpe=sharpe)


# Baseline
b_curve, b_trades = run("baseline")
base_is   = window_metrics(b_curve, 0, split_idx-1)
base_oos  = window_metrics(b_curve, split_idx, n-1)
base_full = window_metrics(b_curve, 0, n-1)

print("=" * 124)
print(f"  DONCHIAN BREAKOUT vs v1.2 WMA/SMA   IS={common[0]}..{common[split_idx-1]}   "
      f"OOS={common[split_idx]}..{common[-1]}")
print("=" * 124)
print(f"\n  BASELINE v1.2 (WMA/SMA cross)")
print(f"    IS   Sharpe {base_is['sharpe']:.4f}   CAGR {base_is['cagr']:+.2f}%   MaxDD {base_is['max_dd']:+.2f}%")
print(f"    OOS  Sharpe {base_oos['sharpe']:.4f}   CAGR {base_oos['cagr']:+.2f}%   MaxDD {base_oos['max_dd']:+.2f}%")
print(f"    full Sharpe {base_full['sharpe']:.4f}   Final ${base_full['final']:,.0f}   "
      f"CAGR {base_full['cagr']:+.2f}%   MaxDD {base_full['max_dd']:+.2f}%   Trades {b_trades}")

print()
print("─" * 124)
print("  DONCHIAN CANDIDATES")
print(f"  {'Config':<22}  {'IS Shp':>7}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>13}  {'Trades':>6}")
print("─" * 124)

cands = []
for elb in ENTRY_LOOKBACKS:
    for xlb in EXIT_LOOKBACKS:
        label = f"entry={elb} exit={xlb}"
        curve, trades = run("donchian", elb, xlb)
        is_m   = window_metrics(curve, 0, split_idx-1)
        oos_m  = window_metrics(curve, split_idx, n-1)
        full_m = window_metrics(curve, 0, n-1)
        cands.append((label, is_m, oos_m, full_m, trades, elb, xlb))

cands.sort(key=lambda r: r[1]["sharpe"], reverse=True)
for label, is_m, oos_m, full_m, trades, *_ in cands:
    d_is   = is_m["sharpe"]  - base_is["sharpe"]
    d_oos  = oos_m["sharpe"] - base_oos["sharpe"]
    d_full = full_m["sharpe"]- base_full["sharpe"]
    mark = "  ★ BOTH" if (d_is > 0 and d_oos > 0) else ""
    print(f"  {label:<22}  {is_m['sharpe']:>7.4f}  {d_is:>+7.4f}  "
          f"{oos_m['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{full_m['sharpe']:>9.4f}  {d_full:>+7.4f}  ${full_m['final']:>12,.0f}  {trades:>6}")

print()
print("=" * 124)
print("  PURE WALK-FORWARD VALIDATION")
print("=" * 124)
print("  Top 5 candidates by IS Sharpe:")
for label, is_m, oos_m, full_m, trades, *_ in cands[:5]:
    d_oos = oos_m["sharpe"] - base_oos["sharpe"]
    holds = "✓ holds OOS"  if d_oos > 0 else "✗ FAILS OOS"
    print(f"    {label:<22}  IS Sharpe {is_m['sharpe']:.4f}  -> OOS Sharpe {oos_m['sharpe']:.4f}  "
          f"(baseline OOS {base_oos['sharpe']:.4f}, ΔOOS {d_oos:+.4f})   {holds}")

w = cands[0]
print(f"\n  IS-WINNER: {w[0]}")
print(f"    IS  : Sharpe {w[1]['sharpe']:.4f}  vs baseline {base_is['sharpe']:.4f}  "
      f"(Δ {w[1]['sharpe']-base_is['sharpe']:+.4f})")
print(f"    OOS : Sharpe {w[2]['sharpe']:.4f}  vs baseline {base_oos['sharpe']:.4f}  "
      f"(Δ {w[2]['sharpe']-base_oos['sharpe']:+.4f})")
print(f"    full: Sharpe {w[3]['sharpe']:.4f}  Final ${w[3]['final']:,.0f}  "
      f"CAGR {w[3]['cagr']:+.2f}%  MaxDD {w[3]['max_dd']:+.2f}%  Trades {w[4]}")
v_is = "✓" if w[1]["sharpe"]  > base_is["sharpe"]  else "✗"
v_oos= "✓" if w[2]["sharpe"] > base_oos["sharpe"] else "✗"
print(f"\n  Walk-forward verdict:  IS {v_is}   OOS {v_oos}")
if v_is == "✓" and v_oos == "✓":
    print("  → Donchian holds on both halves. Worth considering as v1.3.")
else:
    print("  → Donchian does NOT hold walk-forward. Reject.")
