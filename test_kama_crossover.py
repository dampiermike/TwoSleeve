#!/usr/bin/env python3
"""
KAMA — Kaufman Adaptive Moving Average as fast leg vs v1.2's WMA.

Kaufman's adaptive smoothing:
  ER[i]   = |c[i] - c[i-n]| / sum(|c[j] - c[j-1]| for j in i-n+1..i)
  SC[i]   = (ER[i] * (fast_sc - slow_sc) + slow_sc)^2
            fast_sc = 2/(2+1) = 2/3,   slow_sc = 2/(30+1) = 2/31
  KAMA[i] = KAMA[i-1] + SC[i] * (c[i] - KAMA[i-1])
  Seed: KAMA[n-1] = SMA(c[0:n])  (n = ER period)

In trending regimes ER -> 1 -> SC -> fast_sc^2 -> KAMA tracks price.
In choppy regimes  ER -> 0 -> SC -> slow_sc^2 -> KAMA flattens.

Methodology (mirrors A1 / TSMOM walk-forwards):
  1. Per-sleeve sweep — 3 ER periods, other sleeve held at v1.2 baseline.
  2. Joint test — each sleeve uses its IS-best KAMA ER period together.
  3. Walk-forward split 2000-2014 IS / 2015-2026 OOS.

Slow SMA leg unchanged from v1.2 baseline (QQQ=175, SPY=200).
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

# v1.2 baseline per-sleeve WMA/SMA
BASELINE_CONFIGS = [
    ("QQQ", "TQQQ", "QQQ", 10, 175),
    ("SPY", "SPXL", "SPY",  5, 200),
]

# KAMA sweep — ER period only (fast/slow SC fixed at Kaufman defaults)
ER_GRID  = [10, 14, 20]
KAMA_FAST = 2
KAMA_SLOW = 30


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

def compute_kama(c, er_period=10, fast=KAMA_FAST, slow=KAMA_SLOW):
    """Kaufman Adaptive Moving Average."""
    n = len(c)
    out = [None]*n
    if n < er_period + 1: return out

    fast_sc = 2.0 / (fast + 1)
    slow_sc = 2.0 / (slow + 1)
    sc_range = fast_sc - slow_sc

    # Seed KAMA at index er_period-1 with SMA of the first er_period closes.
    out[er_period - 1] = sum(c[:er_period]) / er_period

    for i in range(er_period, n):
        direction  = abs(c[i] - c[i - er_period])
        # Rolling-sum-able window of one-bar moves (j: i-er_period+1 .. i)
        volatility = sum(abs(c[j] - c[j-1]) for j in range(i - er_period + 1, i + 1))
        er = direction / volatility if volatility > 0 else 0.0
        sc = (er * sc_range + slow_sc) ** 2
        out[i] = out[i-1] + sc * (c[i] - out[i-1])
    return out


def load_ticker(t):
    path = DATA_DIR / f"{t}.json" if t == VIX_TICKER else DATA_DIR / f"{t}_US.json"
    raw = json.load(open(path))
    raw = [r for r in raw if date.fromisoformat(r["date"]) >= BACKTEST_START]
    raw.sort(key=lambda r: r["date"])
    return {r["date"]: r for r in raw}


print("Loading data...", flush=True)
tickers = {"GLD", CASH_TICKER, VIX_TICKER}
for s, v, d, _, _ in BASELINE_CONFIGS: tickers |= {s, v, d}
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

for sig, _, _, _, _ in BASELINE_CONFIGS:
    arrays[sig]["hvol"] = compute_hvol(arrays[sig]["closes"], VOL_PERIOD)

vix_close = arrays[VIX_TICKER]["closes"]
vix_sma   = compute_sma(vix_close, VIX_MA_PERIOD)

# Pre-compute KAMA for each (signal_ticker, ER period) and SMA-slow for baseline
kama_cache = {}
for sig, _, _, _, _ in BASELINE_CONFIGS:
    c = arrays[sig]["closes"]
    for er in ER_GRID:
        kama_cache[(sig, er)] = compute_kama(c, er, KAMA_FAST, KAMA_SLOW)

slow_arr = {}
for sig, _, _, _, sp in BASELINE_CONFIGS:
    slow_arr[(sig, sp)] = compute_sma(arrays[sig]["closes"], sp)


def run(configs):
    """configs: list of (signal, vehicle, defensive, fast_param, slow_period, fast_type).
       fast_type in {'WMA', 'KAMA'}. WMA + SMA = baseline v1.2 leg."""
    fast_arr_local = {}
    slow_arr_local = {}
    for sig, _, _, fp, sp, ft in configs:
        if ft == "WMA":
            fast_arr_local[sig] = compute_wma(arrays[sig]["closes"], fp)
        else:  # KAMA
            fast_arr_local[sig] = kama_cache[(sig, fp)]
        slow_arr_local[sig] = slow_arr.get((sig, sp)) or compute_sma(arrays[sig]["closes"], sp)

    min_idx = max(VOL_PERIOD, VIX_MA_PERIOD,
                  *(c[3] for c in configs), *(c[4] for c in configs))

    def mk(signal, vehicle, defensive, fast_p, slow_p, ft):
        return dict(signal=signal, vehicle=vehicle, defensive=defensive,
                    fast_period=fast_p, slow_period=slow_p, fast_type=ft,
                    state="cash", next_state=None,
                    v_shares=0.0, v_entry=0.0, d_shares=0.0, d_entry=0.0,
                    c_shares=0.0, cash=0.0, equity=EQ_ALLOC_EACH,
                    wma_was_below=True, entry_eligible=False, cooldown=0)
    sl_list = [mk(*cfg) for cfg in configs]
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
                sl["cash"] = sl["v_shares"]*vo; sl["v_shares"] = 0.0; sl["v_entry"] = 0.0
            elif sl["state"] == "defensive":
                sl["cash"] = sl["d_shares"]*do; sl["d_shares"] = 0.0; sl["d_entry"] = 0.0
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
            wa = fast_arr_local[sig]; sa = slow_arr_local[sig]; hva = arrays[sig]["hvol"]
            if any(x is None for x in [wa[i], sa[i], wa[i-1], sa[i-1]]):
                continue
            w, wp = wa[i], wa[i-1]; s, sp = sa[i], sa[i-1]
            hv = hva[i] if hva[i] is not None else 0.0
            cab = wp <= sp and w > s; cbl = wp >= sp and w < s

            if sl["state"] == "vehicle" and sl["next_state"] is None:
                vad = arrays[veh]["adj"][i]
                do_tp = vad >= sl["v_entry"] * (1 + TAKE_PROFIT_PCT/100)
                do_sl = vad <= sl["v_entry"] * (1 - STOP_LOSS_PCT/100)
                do_v  = hv >= VOL_EXIT_THRESH
                do_w  = cbl
                do_spike = vix_spike
                if do_tp or do_sl or do_v or do_w or do_spike:
                    if do_sl: sl["cooldown"] = COOLDOWN_DAYS
                    sl["wma_was_below"] = False; sl["next_state"] = "defensive"

            if sl["state"] == "defensive" and sl["next_state"] is None:
                dad = arrays[sl["defensive"]]["adj"][i]
                if sl["d_entry"] > 0 and dad <= sl["d_entry"] * (1 - DEF_STOP_PCT/100):
                    sl["cooldown"] = COOLDOWN_DAYS; sl["next_state"] = "cash"

            if sl["state"] in ("cash", "defensive") and sl["next_state"] is None:
                if w < s: sl["wma_was_below"] = True; sl["entry_eligible"] = False
                if cab and sl["wma_was_below"]: sl["entry_eligible"] = True; sl["wma_was_below"] = False
                if sl["entry_eligible"] and w < s: sl["entry_eligible"] = False; sl["wma_was_below"] = True

            if sl["state"] in ("cash", "defensive") and sl["next_state"] is None:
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
    return portfolio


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


def evaluate(label, configs):
    curve = run(configs)
    return dict(label=label,
                is_m=window_metrics(curve, 0, split_idx-1),
                oos_m=window_metrics(curve, split_idx, n-1),
                full_m=window_metrics(curve, 0, n-1),
                configs=configs)


# Baseline v1.2
baseline_configs = [(s, v, d, fp, sp, "WMA") for s, v, d, fp, sp in BASELINE_CONFIGS]
base = evaluate("baseline v1.2 (WMA/SMA)", baseline_configs)

print("=" * 120)
print(f"  KAMA WALK-FORWARD   IS={common[0]}..{common[split_idx-1]}   "
      f"OOS={common[split_idx]}..{common[-1]}")
print("=" * 120)
print(f"\n  BASELINE v1.2 (QQQ WMA10/SMA175 + SPY WMA5/SMA200)")
print(f"    IS   Sharpe {base['is_m']['sharpe']:.4f}  CAGR {base['is_m']['cagr']:+.2f}%  MaxDD {base['is_m']['max_dd']:+.2f}%")
print(f"    OOS  Sharpe {base['oos_m']['sharpe']:.4f}  CAGR {base['oos_m']['cagr']:+.2f}%  MaxDD {base['oos_m']['max_dd']:+.2f}%")
print(f"    full Sharpe {base['full_m']['sharpe']:.4f}  Final ${base['full_m']['final']:,.0f}")

# ── Sweep QQQ sleeve (SPY at baseline) ────────────────────────────────────────
print()
print("─" * 120)
print("  SWEEP 1 — QQQ sleeve KAMA(ER)/SMA175, SPY held at baseline WMA5/SMA200")
print("─" * 120)
qqq_results = []
for er in ER_GRID:
    cfg = [("QQQ", "TQQQ", "QQQ", er, 175, "KAMA"),
           ("SPY", "SPXL", "SPY",  5, 200, "WMA")]
    qqq_results.append(evaluate(f"QQQ KAMA(ER={er})/SMA175", cfg))

print(f"  {'Config':<26}  {'IS Shp':>7}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>14}")
for r in sorted(qqq_results, key=lambda x: x["is_m"]["sharpe"], reverse=True):
    d_is   = r["is_m"]["sharpe"]  - base["is_m"]["sharpe"]
    d_oos  = r["oos_m"]["sharpe"] - base["oos_m"]["sharpe"]
    d_full = r["full_m"]["sharpe"]- base["full_m"]["sharpe"]
    mark = "  ★ BOTH" if (d_is > 0 and d_oos > 0) else ""
    print(f"  {r['label']:<26}  {r['is_m']['sharpe']:>7.4f}  {d_is:>+7.4f}  "
          f"{r['oos_m']['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{r['full_m']['sharpe']:>9.4f}  {d_full:>+7.4f}  ${r['full_m']['final']:>13,.0f}{mark}")

# ── Sweep SPY sleeve (QQQ at baseline) ────────────────────────────────────────
print()
print("─" * 120)
print("  SWEEP 2 — SPY sleeve KAMA(ER)/SMA200, QQQ held at baseline WMA10/SMA175")
print("─" * 120)
spy_results = []
for er in ER_GRID:
    cfg = [("QQQ", "TQQQ", "QQQ", 10, 175, "WMA"),
           ("SPY", "SPXL", "SPY", er, 200, "KAMA")]
    spy_results.append(evaluate(f"SPY KAMA(ER={er})/SMA200", cfg))

print(f"  {'Config':<26}  {'IS Shp':>7}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>14}")
for r in sorted(spy_results, key=lambda x: x["is_m"]["sharpe"], reverse=True):
    d_is   = r["is_m"]["sharpe"]  - base["is_m"]["sharpe"]
    d_oos  = r["oos_m"]["sharpe"] - base["oos_m"]["sharpe"]
    d_full = r["full_m"]["sharpe"]- base["full_m"]["sharpe"]
    mark = "  ★ BOTH" if (d_is > 0 and d_oos > 0) else ""
    print(f"  {r['label']:<26}  {r['is_m']['sharpe']:>7.4f}  {d_is:>+7.4f}  "
          f"{r['oos_m']['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{r['full_m']['sharpe']:>9.4f}  {d_full:>+7.4f}  ${r['full_m']['final']:>13,.0f}{mark}")

# ── Joint test ────────────────────────────────────────────────────────────────
qqq_best = sorted(qqq_results, key=lambda x: x["is_m"]["sharpe"], reverse=True)[0]
spy_best = sorted(spy_results, key=lambda x: x["is_m"]["sharpe"], reverse=True)[0]
qqq_er = qqq_best["configs"][0][3]
spy_er = spy_best["configs"][1][3]

joint_cfg = [("QQQ", "TQQQ", "QQQ", qqq_er, 175, "KAMA"),
             ("SPY", "SPXL", "SPY", spy_er, 200, "KAMA")]
joint = evaluate(f"JOINT QQQ KAMA(ER={qqq_er}) + SPY KAMA(ER={spy_er})", joint_cfg)

print()
print("=" * 120)
print("  JOINT TEST — both sleeves use their IS-best KAMA configuration")
print("=" * 120)
print(f"  QQQ IS-best: KAMA(ER={qqq_er})/SMA175   "
      f"(alone: IS {qqq_best['is_m']['sharpe']:.4f}, OOS {qqq_best['oos_m']['sharpe']:.4f})")
print(f"  SPY IS-best: KAMA(ER={spy_er})/SMA200   "
      f"(alone: IS {spy_best['is_m']['sharpe']:.4f}, OOS {spy_best['oos_m']['sharpe']:.4f})")
print(f"\n  JOINT result:")
print(f"    IS   Sharpe {joint['is_m']['sharpe']:.4f}  CAGR {joint['is_m']['cagr']:+.2f}%  MaxDD {joint['is_m']['max_dd']:+.2f}%")
print(f"    OOS  Sharpe {joint['oos_m']['sharpe']:.4f}  CAGR {joint['oos_m']['cagr']:+.2f}%  MaxDD {joint['oos_m']['max_dd']:+.2f}%")
print(f"    full Sharpe {joint['full_m']['sharpe']:.4f}  Final ${joint['full_m']['final']:,.0f}")
print(f"\n  vs baseline v1.2:")
print(f"    IS    Δ Sharpe {joint['is_m']['sharpe']-base['is_m']['sharpe']:+.4f}")
print(f"    OOS   Δ Sharpe {joint['oos_m']['sharpe']-base['oos_m']['sharpe']:+.4f}")
print(f"    full  Δ Sharpe {joint['full_m']['sharpe']-base['full_m']['sharpe']:+.4f}   "
      f"Δ Final ${joint['full_m']['final']-base['full_m']['final']:+,.0f}")
v_is = "✓" if joint['is_m']['sharpe']  > base['is_m']['sharpe']  else "✗"
v_oos= "✓" if joint['oos_m']['sharpe'] > base['oos_m']['sharpe'] else "✗"
print(f"\n  Walk-forward verdict:  IS {v_is}   OOS {v_oos}")
if v_is == "✓" and v_oos == "✓":
    print("  → KAMA holds on both halves. Worth considering as v1.3.")
else:
    print("  → KAMA does NOT hold walk-forward. Reject.")
