#!/usr/bin/env python3
"""
Safety-sleeve composition test — sweep the GLD / TLT mix.

v1.2 baseline holds 100% GLD as the 10% safety sleeve. This test sweeps
the mix:
    gld_weight ∈ {1.00, 0.75, 0.50, 0.25, 0.00}
    tlt_weight = 1.00 − gld_weight

Total safety allocation stays at 10%. Both GLD and TLT are spliced
back to 2000-01-03, so no synthetic build is needed.

Every other v1.2 component held identical: per-sleeve WMA/SMA cross,
HVol gate, cooldown, TP, hard stop, vol exit, VIX spike, defensive
rotation, BIL cash state.

Walk-forward split at 2015-01-01.

Hypothesis: TLT has negative correlation with equities in deflationary
crashes (2008, 2020) — should help DD. But TLT was destroyed in 2022
when rates spiked — so the 2022-23 OOS window will pressure-test it.
"""

import json, math
from datetime import date
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
DATA_DIR  = WORKSPACE / "json"

TOTAL_CAPITAL   = 100_000.0
SAFETY_ALLOC    = 0.10
SAFETY_INIT     = TOTAL_CAPITAL * SAFETY_ALLOC
EQ_ALLOC_EACH   = (TOTAL_CAPITAL - SAFETY_INIT) / 2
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

EQUITY_CONFIGS  = [
    ("QQQ", "TQQQ", "QQQ", 10, 175),
    ("SPY", "SPXL", "SPY",  5, 200),
]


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

def load(t):
    name = f"{t}.json" if t == VIX_TICKER else f"{t}_US.json"
    raw = json.load(open(DATA_DIR / name))
    raw = [r for r in raw if date.fromisoformat(r["date"]) >= BACKTEST_START]
    raw.sort(key=lambda r: r["date"])
    return {r["date"]: r for r in raw}


print("Loading data...", flush=True)
# 8 tickers: 5 strategy + GLD + TLT + VIX
tickers = {"GLD", "TLT", CASH_TICKER, VIX_TICKER}
for s, v, d, _, _ in EQUITY_CONFIGS: tickers |= {s, v, d}
raw_data = {t: load(t) for t in tickers}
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
for sig, _, _, wma, sma in EQUITY_CONFIGS:
    c = arrays[sig]["closes"]
    arrays[sig]["wma"]  = compute_wma(c, wma)
    arrays[sig]["sma"]  = compute_sma(c, sma)
    arrays[sig]["hvol"] = compute_hvol(c, VOL_PERIOD)
vix_close = arrays[VIX_TICKER]["closes"]
vix_sma   = compute_sma(vix_close, VIX_MA_PERIOD)

MIN_IDX = max(VOL_PERIOD, VIX_MA_PERIOD,
              *(c[3] for c in EQUITY_CONFIGS), *(c[4] for c in EQUITY_CONFIGS))


def run(gld_weight):
    """
    Safety sleeve split: gld_weight * SAFETY_INIT into GLD,
    (1-gld_weight) * SAFETY_INIT into TLT. Both buy-and-hold,
    rebalanced annually back to the same split.
    """
    tlt_weight = 1.0 - gld_weight

    def mk(signal, vehicle, defensive, wma, sma):
        return dict(signal=signal, vehicle=vehicle, defensive=defensive,
                    wma_period=wma, sma_period=sma,
                    state="cash", next_state=None,
                    v_shares=0.0, v_entry=0.0, d_shares=0.0, d_entry=0.0,
                    c_shares=0.0, cash=0.0, equity=EQ_ALLOC_EACH,
                    wma_was_below=True, entry_eligible=False, cooldown=0)
    sl_list = [mk(*cfg) for cfg in EQUITY_CONFIGS]
    cash_adj0 = arrays[CASH_TICKER]["adj"][0]
    for sl in sl_list:
        sl["c_shares"] = EQ_ALLOC_EACH / cash_adj0

    # Safety sleeve — initial split
    gld_shares = (SAFETY_INIT * gld_weight) / arrays["GLD"]["adj"][0] if gld_weight > 0 else 0.0
    tlt_shares = (SAFETY_INIT * tlt_weight) / arrays["TLT"]["adj"][0] if tlt_weight > 0 else 0.0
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
                sl["cash"] = sl["v_shares"]*vo
                sl["v_shares"] = 0.0; sl["v_entry"] = 0.0
            elif sl["state"] == "defensive":
                sl["cash"] = sl["d_shares"]*do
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
        safety_equity = gld_shares * arrays["GLD"]["adj"][i] + tlt_shares * arrays["TLT"]["adj"][i]

        cur_year = int(day[:4])
        if cur_year > prev_year:
            total_eq = sum(s["equity"] for s in sl_list) + safety_equity
            eq_t     = total_eq * (EQ_ALLOC_EACH / TOTAL_CAPITAL)
            safety_t = total_eq * (SAFETY_INIT   / TOTAL_CAPITAL)
            for sl in sl_list:
                if sl["state"] == "vehicle":
                    sl["v_shares"] = eq_t / arrays[sl["vehicle"]]["adj"][i]
                elif sl["state"] == "defensive":
                    sl["d_shares"] = eq_t / arrays[sl["defensive"]]["adj"][i]
                else:
                    sl["c_shares"] = eq_t / arrays[CASH_TICKER]["adj"][i]
                sl["equity"] = eq_t
            # Rebalance safety sleeve to target weights
            gld_target = safety_t * gld_weight
            tlt_target = safety_t * tlt_weight
            gld_shares = gld_target / arrays["GLD"]["adj"][i] if gld_weight > 0 else 0.0
            tlt_shares = tlt_target / arrays["TLT"]["adj"][i] if tlt_weight > 0 else 0.0
            safety_equity = gld_target + tlt_target
        prev_year = cur_year

        portfolio.append(sum(s["equity"] for s in sl_list) + safety_equity)
        if i < MIN_IDX: continue

        vix_now = vix_close[i]; vix_ma_now = vix_sma[i]
        vix_spike = (vix_ma_now is not None and vix_now > vix_ma_now * VIX_SPIKE_MULT)

        for sl in sl_list:
            sig, veh = sl["signal"], sl["vehicle"]
            wa, sa = arrays[sig]["wma"], arrays[sig]["sma"]
            hva = arrays[sig]["hvol"]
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
    safety_equity = gld_shares * arrays["GLD"]["adj"][-1] + tlt_shares * arrays["TLT"]["adj"][-1]
    portfolio[-1] = sum(s["equity"] for s in sl_list) + safety_equity
    return portfolio


def window_metrics(curve, lo, hi):
    seg = curve[lo:hi+1]
    if len(seg) < 2: return None
    init, final = seg[0], seg[-1]
    years = (date.fromisoformat(common[hi]) - date.fromisoformat(common[lo])).days / 365.25
    cagr = ((final/init)**(1/years) - 1)*100 if (init > 0 and years > 0) else 0.0
    peak = init; max_dd = 0.0; peak_d = common[lo]; trough_d = common[lo]; max_peak_d = peak_d
    for k, eq in enumerate(seg):
        if eq > peak: peak = eq; peak_d = common[lo + k]
        dd = (eq - peak)/peak * 100
        if dd < max_dd:
            max_dd = dd; trough_d = common[lo + k]; max_peak_d = peak_d
    dr = [(seg[i]-seg[i-1])/seg[i-1] for i in range(1, len(seg)) if seg[i-1] > 0]
    if len(dr) < 2: return None
    mu = sum(dr)/len(dr); sig = (sum((r-mu)**2 for r in dr)/(len(dr)-1))**0.5
    sharpe = mu/sig * math.sqrt(252) if sig > 0 else 0.0
    return dict(final=final, cagr=cagr, max_dd=max_dd, sharpe=sharpe,
                dd_peak=max_peak_d, dd_trough=trough_d)


# Sweep
WEIGHTS = [1.00, 0.75, 0.50, 0.25, 0.00]
results = []
for gw in WEIGHTS:
    curve = run(gw)
    is_m   = window_metrics(curve, 0, split_idx-1)
    oos_m  = window_metrics(curve, split_idx, n-1)
    full_m = window_metrics(curve, 0, n-1)
    label = f"GLD={gw*100:.0f}%/TLT={(1-gw)*100:.0f}%"
    results.append((label, is_m, oos_m, full_m, gw))

# Baseline = 100% GLD (first entry)
_, base_is, base_oos, base_full, _ = results[0]

print("=" * 132)
print(f"  SAFETY-SLEEVE GLD/TLT BLEND SWEEP   IS={common[0]}..{common[split_idx-1]}   "
      f"OOS={common[split_idx]}..{common[-1]}")
print("=" * 132)
print(f"\n  BASELINE v1.2 (100% GLD)")
print(f"    IS   Sharpe {base_is['sharpe']:.4f}   CAGR {base_is['cagr']:+.2f}%   MaxDD {base_is['max_dd']:+.2f}%   "
      f"(peak {base_is['dd_peak']} -> trough {base_is['dd_trough']})")
print(f"    OOS  Sharpe {base_oos['sharpe']:.4f}   CAGR {base_oos['cagr']:+.2f}%   MaxDD {base_oos['max_dd']:+.2f}%   "
      f"(peak {base_oos['dd_peak']} -> trough {base_oos['dd_trough']})")
print(f"    full Sharpe {base_full['sharpe']:.4f}   Final ${base_full['final']:,.0f}   CAGR {base_full['cagr']:+.2f}%   "
      f"MaxDD {base_full['max_dd']:+.2f}%")

print()
print("─" * 132)
print(f"  {'Mix':<22}  {'IS Shp':>7}  {'ΔIS':>8}  {'OOS Shp':>8}  {'ΔOOS':>8}  "
      f"{'Full Shp':>9}  {'ΔFull':>8}  {'Final $':>14}  {'Full MaxDD':>11}")
print("─" * 132)
for label, is_m, oos_m, full_m, gw in results:
    d_is   = is_m["sharpe"]  - base_is["sharpe"]
    d_oos  = oos_m["sharpe"] - base_oos["sharpe"]
    d_full = full_m["sharpe"]- base_full["sharpe"]
    mark = "  ★ BOTH" if (gw < 1.0 and d_is > 0 and d_oos > 0) else ""
    marker = " ← v1.2" if gw == 1.0 else ""
    print(f"  {label:<22}  {is_m['sharpe']:>7.4f}  {d_is:>+7.4f}  "
          f"{oos_m['sharpe']:>8.4f}  {d_oos:>+7.4f}  "
          f"{full_m['sharpe']:>9.4f}  {d_full:>+7.4f}  ${full_m['final']:>13,.0f}  "
          f"{full_m['max_dd']:>+10.2f}%{marker}{mark}")

print()
print("=" * 132)
print("  KEY DRAWDOWN PERIODS — what happened to each variant in known crashes?")
print("=" * 132)
print("  These are the FULL-PERIOD drawdowns. The same dates show what each safety mix did.")
print()
for label, _, _, full_m, gw in results:
    print(f"  {label:<22}  MaxDD {full_m['max_dd']:>+7.2f}%   peak {full_m['dd_peak']} -> trough {full_m['dd_trough']}")
