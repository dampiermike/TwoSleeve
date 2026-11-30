#!/usr/bin/env python3
"""
A1 — Hull Moving Average (HMA) crossover vs the existing WMA(fast) / SMA(slow).

Hull's formula:
    HMA(n) = WMA( 2·WMA(n/2) − WMA(n), sqrt(n) )

HMA reduces lag versus WMA of comparable length. The hope: faster cross-below
truncates losing-trade tails -> lower σ -> better Sharpe.

Methodology (mirrors A1 / B4 walk-forward style):
  1. Per-sleeve sweep — for QQQ→TQQQ, run all 25 (fast, slow) combos with
     SPY held at v1.2 baseline (WMA=5/SMA=200). Then for SPY→SPXL, run all
     25 combos with QQQ held at v1.2 baseline (WMA=10/SMA=175).
     Each run is the FULL v1.2 portfolio (BIL cash state + VIX spike exit).
  2. Joint test — each sleeve uses its IS-best HMA configuration together.
  3. Walk-forward split at 2015-01-01 (IS/OOS).

Grid (per sleeve):
    Fast HMA period ∈ {5, 8, 10, 13, 16}
    Slow SMA period ∈ {100, 150, 175, 200, 250}
"""

import json, math
from datetime import date
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
DATA_DIR  = WORKSPACE / "json"

# v1.2 spec (unchanged base)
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

# v1.2 per-sleeve baseline WMA/SMA
BASELINE_CONFIGS = [
    ("QQQ", "TQQQ", "QQQ", 10, 175),
    ("SPY", "SPXL", "SPY",  5, 200),
]

# A1 sweep
FAST_GRID = [5, 8, 10, 13, 16]
SLOW_GRID = [100, 150, 175, 200, 250]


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

def compute_hma(c, n_period):
    """HMA(n) = WMA( 2·WMA(n/2) − WMA(n), sqrt(n) )."""
    n_half = max(1, n_period // 2)
    n_sqrt = max(1, int(round(n_period ** 0.5)))
    wma_full = compute_wma(c, n_period)
    wma_half = compute_wma(c, n_half)
    # Inner series: 2·WMA(n/2) - WMA(n)
    inner = [None if (wma_full[i] is None or wma_half[i] is None)
             else 2*wma_half[i] - wma_full[i]
             for i in range(len(c))]
    # Outer WMA(sqrt(n)) on the inner series
    out = [None]*len(c)
    first_valid = next((i for i, v in enumerate(inner) if v is not None), len(c))
    if first_valid + n_sqrt - 1 >= len(c): return out
    denom = n_sqrt * (n_sqrt + 1) / 2
    for i in range(first_valid + n_sqrt - 1, len(c)):
        window = inner[i - n_sqrt + 1 : i + 1]
        if any(v is None for v in window): continue
        out[i] = sum(window[j] * (j + 1) for j in range(n_sqrt)) / denom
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

# Pre-compute all HMA fasts and SMA slows we'll need, per signal ticker
hma_cache = {}     # (sig, fast) -> list
sma_cache = {}     # (sig, slow) -> list
for sig, _, _, _, _ in BASELINE_CONFIGS:
    c = arrays[sig]["closes"]
    for fast in FAST_GRID:
        hma_cache[(sig, fast)] = compute_hma(c, fast)
    for slow in SLOW_GRID:
        sma_cache[(sig, slow)] = compute_sma(c, slow)


def run(configs):
    """
    configs is a list of (signal, vehicle, defensive, fast_period, slow_period, fast_type).
    fast_type is 'WMA' or 'HMA'. WMA + SMA = baseline v1.2 leg.
    Returns the full equity curve.
    """
    # Resolve fast indicator arrays
    fast_arr = {}
    slow_arr = {}
    for sig, _, _, fp, sp, ft in configs:
        if ft == "WMA":
            fast_arr[sig] = compute_wma(arrays[sig]["closes"], fp)
        else:
            fast_arr[sig] = hma_cache[(sig, fp)]
        slow_arr[sig] = sma_cache[(sig, sp)]

    min_idx = max(VOL_PERIOD, VIX_MA_PERIOD,
                  *(c[3] for c in configs), *(c[4] for c in configs))

    def mk(signal, vehicle, defensive, fast_period, slow_period, fast_type):
        return dict(signal=signal, vehicle=vehicle, defensive=defensive,
                    fast_period=fast_period, slow_period=slow_period,
                    state="cash", next_state=None,
                    v_shares=0.0, v_entry=0.0,
                    d_shares=0.0, d_entry=0.0,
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

        vix_now = vix_close[i]
        vix_ma_now = vix_sma[i]
        vix_spike  = (vix_ma_now is not None and vix_now > vix_ma_now * VIX_SPIKE_MULT)

        for sl in sl_list:
            sig, veh = sl["signal"], sl["vehicle"]
            wa = fast_arr[sig]; sa = slow_arr[sig]; hva = arrays[sig]["hvol"]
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
    is_m   = window_metrics(curve, 0, split_idx-1)
    oos_m  = window_metrics(curve, split_idx, n-1)
    full_m = window_metrics(curve, 0, n-1)
    return dict(label=label, is_m=is_m, oos_m=oos_m, full_m=full_m, configs=configs)


# Baseline v1.2 (both sleeves WMA/SMA, per-sleeve optimum)
baseline_configs = [(s, v, d, fp, sp, "WMA") for s, v, d, fp, sp in BASELINE_CONFIGS]
base = evaluate("baseline v1.2 (WMA/SMA)", baseline_configs)

print("=" * 120)
print(f"  A1 WALK-FORWARD VALIDATION   IS={common[0]}..{common[split_idx-1]}   "
      f"OOS={common[split_idx]}..{common[-1]}")
print("=" * 120)
print(f"\n  BASELINE v1.2 (QQQ WMA10/SMA175 + SPY WMA5/SMA200)")
print(f"    IS   Sharpe {base['is_m']['sharpe']:.4f}  CAGR {base['is_m']['cagr']:+.2f}%  MaxDD {base['is_m']['max_dd']:+.2f}%")
print(f"    OOS  Sharpe {base['oos_m']['sharpe']:.4f}  CAGR {base['oos_m']['cagr']:+.2f}%  MaxDD {base['oos_m']['max_dd']:+.2f}%")
print(f"    full Sharpe {base['full_m']['sharpe']:.4f}  Final ${base['full_m']['final']:,.0f}")

# ── Sweep QQQ sleeve (SPY held at v1.2 baseline) ──────────────────────────────
print()
print("─" * 120)
print("  SWEEP 1 — QQQ sleeve HMA(fast)/SMA(slow), SPY held at baseline WMA5/SMA200")
print("─" * 120)
qqq_results = []
for fast in FAST_GRID:
    for slow in SLOW_GRID:
        cfg = [
            ("QQQ", "TQQQ", "QQQ", fast, slow, "HMA"),
            ("SPY", "SPXL", "SPY",  5,    200,  "WMA"),
        ]
        r = evaluate(f"QQQ HMA{fast}/SMA{slow}", cfg)
        qqq_results.append(r)

qqq_sorted = sorted(qqq_results, key=lambda r: r["is_m"]["sharpe"], reverse=True)
print(f"  {'Config':<22}  {'IS Shp':>8}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>14}")
for r in qqq_sorted[:10]:
    d_is   = r["is_m"]["sharpe"]  - base["is_m"]["sharpe"]
    d_oos  = r["oos_m"]["sharpe"] - base["oos_m"]["sharpe"]
    d_full = r["full_m"]["sharpe"]- base["full_m"]["sharpe"]
    mark = "  ★ BOTH" if (d_is > 0 and d_oos > 0) else ""
    print(f"  {r['label']:<22}  {r['is_m']['sharpe']:>8.4f}  {d_is:>+7.4f}  "
          f"{r['oos_m']['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{r['full_m']['sharpe']:>9.4f}  {d_full:>+7.4f}  ${r['full_m']['final']:>13,.0f}{mark}")

# ── Sweep SPY sleeve (QQQ held at v1.2 baseline) ──────────────────────────────
print()
print("─" * 120)
print("  SWEEP 2 — SPY sleeve HMA(fast)/SMA(slow), QQQ held at baseline WMA10/SMA175")
print("─" * 120)
spy_results = []
for fast in FAST_GRID:
    for slow in SLOW_GRID:
        cfg = [
            ("QQQ", "TQQQ", "QQQ", 10,   175,  "WMA"),
            ("SPY", "SPXL", "SPY", fast, slow, "HMA"),
        ]
        r = evaluate(f"SPY HMA{fast}/SMA{slow}", cfg)
        spy_results.append(r)

spy_sorted = sorted(spy_results, key=lambda r: r["is_m"]["sharpe"], reverse=True)
print(f"  {'Config':<22}  {'IS Shp':>8}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>14}")
for r in spy_sorted[:10]:
    d_is   = r["is_m"]["sharpe"]  - base["is_m"]["sharpe"]
    d_oos  = r["oos_m"]["sharpe"] - base["oos_m"]["sharpe"]
    d_full = r["full_m"]["sharpe"]- base["full_m"]["sharpe"]
    mark = "  ★ BOTH" if (d_is > 0 and d_oos > 0) else ""
    print(f"  {r['label']:<22}  {r['is_m']['sharpe']:>8.4f}  {d_is:>+7.4f}  "
          f"{r['oos_m']['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{r['full_m']['sharpe']:>9.4f}  {d_full:>+7.4f}  ${r['full_m']['final']:>13,.0f}{mark}")

# ── Joint test: each sleeve uses its IS-best HMA config ───────────────────────
qqq_best = qqq_sorted[0]
spy_best = spy_sorted[0]
qqq_fp, qqq_sp = qqq_best["configs"][0][3], qqq_best["configs"][0][4]
spy_fp, spy_sp = spy_best["configs"][1][3], spy_best["configs"][1][4]

joint_cfg = [
    ("QQQ", "TQQQ", "QQQ", qqq_fp, qqq_sp, "HMA"),
    ("SPY", "SPXL", "SPY", spy_fp, spy_sp, "HMA"),
]
joint = evaluate(f"JOINT QQQ HMA{qqq_fp}/SMA{qqq_sp} + SPY HMA{spy_fp}/SMA{spy_sp}", joint_cfg)

print()
print("=" * 120)
print("  JOINT TEST — both sleeves use their IS-best HMA configurations")
print("=" * 120)
print(f"  QQQ IS-best:  HMA{qqq_fp}/SMA{qqq_sp}   "
      f"(alone: IS Sharpe {qqq_best['is_m']['sharpe']:.4f}, OOS {qqq_best['oos_m']['sharpe']:.4f})")
print(f"  SPY IS-best:  HMA{spy_fp}/SMA{spy_sp}   "
      f"(alone: IS Sharpe {spy_best['is_m']['sharpe']:.4f}, OOS {spy_best['oos_m']['sharpe']:.4f})")
print(f"\n  JOINT result:")
print(f"    IS   Sharpe {joint['is_m']['sharpe']:.4f}  CAGR {joint['is_m']['cagr']:+.2f}%  MaxDD {joint['is_m']['max_dd']:+.2f}%")
print(f"    OOS  Sharpe {joint['oos_m']['sharpe']:.4f}  CAGR {joint['oos_m']['cagr']:+.2f}%  MaxDD {joint['oos_m']['max_dd']:+.2f}%")
print(f"    full Sharpe {joint['full_m']['sharpe']:.4f}  Final ${joint['full_m']['final']:,.0f}")
print()
print(f"  vs baseline v1.2:")
print(f"    IS    Δ Sharpe {joint['is_m']['sharpe']-base['is_m']['sharpe']:+.4f}")
print(f"    OOS   Δ Sharpe {joint['oos_m']['sharpe']-base['oos_m']['sharpe']:+.4f}")
print(f"    full  Δ Sharpe {joint['full_m']['sharpe']-base['full_m']['sharpe']:+.4f}   "
      f"Δ Final ${joint['full_m']['final']-base['full_m']['final']:+,.0f}")

verdict_is  = "✓" if joint['is_m']['sharpe']  > base['is_m']['sharpe']  else "✗"
verdict_oos = "✓" if joint['oos_m']['sharpe'] > base['oos_m']['sharpe'] else "✗"
print(f"\n  Walk-forward verdict:  IS {verdict_is}    OOS {verdict_oos}")
if verdict_is == "✓" and verdict_oos == "✓":
    print("  → A1 holds on both halves. Worth considering as v1.3.")
else:
    print("  → A1 does NOT hold walk-forward. Reject.")
