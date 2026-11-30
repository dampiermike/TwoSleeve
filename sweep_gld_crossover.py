#!/usr/bin/env python3
"""
Sweep: GLD safety-sleeve TIMING crossover (fast/slow window, SMA vs WMA fast leg).

Goal: find a crossover that LOWERS the overall strategy's max drawdown WITHOUT
cutting CAGR / terminal equity versus plain buy-and-hold GLD.

Held fixed at the current spec: GLD weight = 10%, annual rebalance, full v1.3
engine (per-sleeve WMA/SMA, cash->BIL, VIX spike exit). Equity-sleeve logic and
timing are unchanged — only the GLD sleeve's gold<->BIL rule varies.

Rule: hold GLD while fast_MA(GLD) > slow_MA(GLD); rotate to cash (BIL) otherwise.
Executes at next open. Runs on the rescaled (continuous) GLD data. stdlib only.
"""

import json, math
from datetime import date
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
DATA_DIR  = WORKSPACE / "json"

TOTAL_CAPITAL   = 100_000.0
SAFETY_ALLOC    = 0.10
BACKTEST_START  = date(2000, 1, 1)
BACKTEST_END    = date(2026, 5, 22)
CASH_TICKER     = "BIL"
SAFETY_TICKER   = "GLD"

VOL_PERIOD      = 20
VOL_ENTRY_MAX   = 16.0
VOL_EXIT_THRESH = 30.0
TAKE_PROFIT_PCT = 200.0
STOP_LOSS_PCT   = 12.0
DEF_STOP_PCT    = 18.0
COOLDOWN_DAYS   = 30

VIX_TICKER      = "VIX_INDX"
VIX_MA_PERIOD   = 20
VIX_SPIKE_MULT  = 2.0

EQUITY_CONFIGS = [
    ("QQQ", "TQQQ", "QQQ", 10, 175),
    ("SPY", "SPXL", "SPY",  5, 200),
]

# Crossover sweep axes
FAST_WINS = [10, 20, 30, 50]
SLOW_WINS = [100, 150, 200, 250]
FAST_TYPES = ["sma", "wma"]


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

def load_ticker(t):
    path = DATA_DIR / f"{t}.json" if t == VIX_TICKER else DATA_DIR / f"{t}_US.json"
    raw = json.load(open(path))
    raw = [r for r in raw if BACKTEST_START <= date.fromisoformat(r["date"]) <= BACKTEST_END]
    raw.sort(key=lambda r: r["date"])
    return {r["date"]: r for r in raw}


print("Loading data...", flush=True)
tickers = {SAFETY_TICKER, CASH_TICKER, VIX_TICKER}
for s, v, d, _, _ in EQUITY_CONFIGS: tickers |= {s, v, d}
raw_data = {t: load_ticker(t) for t in tickers}
common   = sorted(set.intersection(*[set(raw_data[t].keys()) for t in tickers]))
n = len(common)
print(f"  {n} bars  {common[0]} -> {common[-1]}\n")

arrays = {}
for tk, d in raw_data.items():
    closes = [d[day]["close"]          for day in common]
    adjs   = [d[day]["adjusted_close"] for day in common]
    opens  = [d[day]["open"]           for day in common]
    ratios = [a/c if c else 1.0 for a, c in zip(adjs, closes)]
    arrays[tk] = dict(closes=closes, adj=adjs, opens=opens, ratio=ratios)
for s, v, d, wma, sma in EQUITY_CONFIGS:
    c = arrays[s]["closes"]
    arrays[s]["wma"]  = compute_wma(c, wma)
    arrays[s]["sma"]  = compute_sma(c, sma)
    arrays[s]["hvol"] = compute_hvol(c, VOL_PERIOD)
vix_close = arrays[VIX_TICKER]["closes"]
vix_sma   = compute_sma(vix_close, VIX_MA_PERIOD)

# Precompute every GLD MA we might need, once
gld_close = arrays[SAFETY_TICKER]["closes"]
GLD_MA = {}
for p in set(FAST_WINS + SLOW_WINS):
    GLD_MA[("sma", p)] = compute_sma(gld_close, p)
    GLD_MA[("wma", p)] = compute_wma(gld_close, p)


def run(gld_cfg):
    """gld_cfg = None for buy&hold, else (fast_type, fast_win, slow_win)."""
    eq_alloc_each = (TOTAL_CAPITAL - TOTAL_CAPITAL*SAFETY_ALLOC) / 2
    safety_init   = TOTAL_CAPITAL * SAFETY_ALLOC
    timed = gld_cfg is not None
    if timed:
        ft, fw, sw = gld_cfg
        fast_ma = GLD_MA[(ft, fw)]; slow_ma = GLD_MA[("sma", sw)]
        min_idx = max(VOL_PERIOD, VIX_MA_PERIOD, sw,
                      *(c[3] for c in EQUITY_CONFIGS), *(c[4] for c in EQUITY_CONFIGS))
    else:
        min_idx = max(VOL_PERIOD, VIX_MA_PERIOD,
                      *(c[3] for c in EQUITY_CONFIGS), *(c[4] for c in EQUITY_CONFIGS))

    def make_sleeve(signal, vehicle, defensive, wma, sma):
        return dict(signal=signal, vehicle=vehicle, defensive=defensive,
                    state="cash", next_state=None,
                    v_shares=0.0, v_entry=0.0, d_shares=0.0, d_entry=0.0,
                    c_shares=0.0, cash=eq_alloc_each, equity=eq_alloc_each,
                    wma_was_below=True, entry_eligible=False, cooldown=0)
    eq_sleeves = [make_sleeve(*cfg) for cfg in EQUITY_CONFIGS]
    cash_adj0 = arrays[CASH_TICKER]["adj"][0]
    for sl in eq_sleeves:
        sl["c_shares"] = sl["cash"] / cash_adj0; sl["cash"] = 0.0

    gld_shares = safety_init / arrays[SAFETY_TICKER]["adj"][0]
    gld_c_shares = 0.0; gld_equity = safety_init
    gld_state = "gld"; gld_next = None; gld_switches = 0

    portfolio = []
    prev_year = int(common[0][:4])

    for i in range(n):
        day = common[i]
        for sl in eq_sleeves:
            if sl["next_state"] is None: continue
            veh = sl["vehicle"]; dfn = sl["defensive"]
            vo = arrays[veh]["opens"][i] * arrays[veh]["ratio"][i]
            do = arrays[dfn]["opens"][i] * arrays[dfn]["ratio"][i]
            co = arrays[CASH_TICKER]["opens"][i] * arrays[CASH_TICKER]["ratio"][i]
            if sl["state"] == "vehicle":
                sl["cash"] = sl["v_shares"]*vo; sl["v_shares"] = 0.0; sl["v_entry"] = 0.0
            elif sl["state"] == "defensive":
                sl["cash"] = sl["d_shares"]*do; sl["d_shares"] = 0.0; sl["d_entry"] = 0.0
            elif sl["state"] == "cash":
                sl["cash"] = sl["c_shares"]*co; sl["c_shares"] = 0.0
            if sl["next_state"] == "vehicle":
                sl["v_shares"] = sl["cash"]/vo; sl["v_entry"] = vo; sl["cash"] = 0.0
            elif sl["next_state"] == "defensive":
                sl["d_shares"] = sl["cash"]/do; sl["d_entry"] = do; sl["cash"] = 0.0
            elif sl["next_state"] == "cash":
                sl["c_shares"] = sl["cash"]/co; sl["cash"] = 0.0
            sl["state"] = sl["next_state"]; sl["next_state"] = None

        if timed and gld_next is not None and gld_next != gld_state:
            go = arrays[SAFETY_TICKER]["opens"][i] * arrays[SAFETY_TICKER]["ratio"][i]
            bo = arrays[CASH_TICKER]["opens"][i]   * arrays[CASH_TICKER]["ratio"][i]
            if gld_state == "gld":
                gld_c_shares = (gld_shares*go) / bo; gld_shares = 0.0
            else:
                gld_shares = (gld_c_shares*bo) / go; gld_c_shares = 0.0
            gld_state = gld_next; gld_switches += 1
        gld_next = None

        for sl in eq_sleeves:
            if sl["cooldown"] > 0: sl["cooldown"] -= 1

        for sl in eq_sleeves:
            if sl["state"] == "vehicle":
                sl["equity"] = sl["v_shares"] * arrays[sl["vehicle"]]["adj"][i]
            elif sl["state"] == "defensive":
                sl["equity"] = sl["d_shares"] * arrays[sl["defensive"]]["adj"][i]
            else:
                sl["equity"] = sl["c_shares"] * arrays[CASH_TICKER]["adj"][i]
        if gld_state == "gld":
            gld_equity = gld_shares * arrays[SAFETY_TICKER]["adj"][i]
        else:
            gld_equity = gld_c_shares * arrays[CASH_TICKER]["adj"][i]

        cur_year = int(day[:4])
        if cur_year > prev_year:
            total_eq = sum(sl["equity"] for sl in eq_sleeves) + gld_equity
            eq_t  = total_eq * (eq_alloc_each / TOTAL_CAPITAL)
            gld_t = total_eq * (safety_init   / TOTAL_CAPITAL)
            for sl in eq_sleeves:
                if sl["state"] == "vehicle":
                    sl["v_shares"] = eq_t / arrays[sl["vehicle"]]["adj"][i]
                elif sl["state"] == "defensive":
                    sl["d_shares"] = eq_t / arrays[sl["defensive"]]["adj"][i]
                else:
                    sl["c_shares"] = eq_t / arrays[CASH_TICKER]["adj"][i]
                sl["equity"] = eq_t
            if gld_state == "gld":
                gld_shares   = gld_t / arrays[SAFETY_TICKER]["adj"][i]
            else:
                gld_c_shares = gld_t / arrays[CASH_TICKER]["adj"][i]
            gld_equity = gld_t
        prev_year = cur_year

        portfolio.append(sum(sl["equity"] for sl in eq_sleeves) + gld_equity)
        if i < min_idx: continue

        vix_spike = (vix_sma[i] is not None and vix_close[i] > vix_sma[i]*VIX_SPIKE_MULT)
        for sl in eq_sleeves:
            sig = sl["signal"]; veh = sl["vehicle"]
            wa = arrays[sig]["wma"]; sa = arrays[sig]["sma"]; hva = arrays[sig]["hvol"]
            if any(v is None for v in [wa[i], sa[i], wa[i-1], sa[i-1]]): continue
            w, wp = wa[i], wa[i-1]; s, sp = sa[i], sa[i-1]
            hv = hva[i] if hva[i] is not None else 0.0
            cab = wp <= sp and w > s; cbl = wp >= sp and w < s
            if sl["state"] == "vehicle" and sl["next_state"] is None:
                vad = arrays[veh]["adj"][i]
                do_tp = vad >= sl["v_entry"]*(1+TAKE_PROFIT_PCT/100)
                do_sl = vad <= sl["v_entry"]*(1-STOP_LOSS_PCT/100)
                if do_tp or do_sl or hv >= VOL_EXIT_THRESH or cbl or vix_spike:
                    if do_sl: sl["cooldown"] = COOLDOWN_DAYS
                    sl["wma_was_below"] = False; sl["next_state"] = "defensive"
            if sl["state"] == "defensive" and sl["next_state"] is None:
                dad = arrays[sl["defensive"]]["adj"][i]
                if sl["d_entry"] > 0 and dad <= sl["d_entry"]*(1-DEF_STOP_PCT/100):
                    sl["cooldown"] = COOLDOWN_DAYS; sl["next_state"] = "cash"
            if sl["state"] in ("cash", "defensive") and sl["next_state"] is None:
                if w < s: sl["wma_was_below"] = True; sl["entry_eligible"] = False
                if cab and sl["wma_was_below"]: sl["entry_eligible"] = True; sl["wma_was_below"] = False
                if sl["entry_eligible"] and w < s: sl["entry_eligible"] = False; sl["wma_was_below"] = True
            if sl["state"] in ("cash", "defensive") and sl["next_state"] is None:
                if (sl["entry_eligible"] and hv <= VOL_ENTRY_MAX
                        and w > s and i+1 < n and sl["cooldown"] == 0):
                    sl["next_state"] = "vehicle"; sl["entry_eligible"] = False; sl["wma_was_below"] = False

        if timed and fast_ma[i] is not None and slow_ma[i] is not None and i+1 < n:
            gld_next = "gld" if fast_ma[i] > slow_ma[i] else "cash"

    for sl in eq_sleeves:
        if sl["state"] == "vehicle":
            sl["equity"] = sl["v_shares"] * arrays[sl["vehicle"]]["adj"][-1]
        elif sl["state"] == "defensive":
            sl["equity"] = sl["d_shares"] * arrays[sl["defensive"]]["adj"][-1]
        else:
            sl["equity"] = sl["c_shares"] * arrays[CASH_TICKER]["adj"][-1]
    gld_equity = (gld_shares*arrays[SAFETY_TICKER]["adj"][-1] if gld_state == "gld"
                  else gld_c_shares*arrays[CASH_TICKER]["adj"][-1])
    portfolio[-1] = sum(sl["equity"] for sl in eq_sleeves) + gld_equity

    final_eq = portfolio[-1]
    years = (date.fromisoformat(common[-1]) - date.fromisoformat(common[0])).days / 365.25
    cagr = ((final_eq/TOTAL_CAPITAL)**(1/years) - 1)*100
    peak = TOTAL_CAPITAL; max_dd = 0.0
    for eq in portfolio:
        if eq > peak: peak = eq
        dd = (eq - peak)/peak*100
        if dd < max_dd: max_dd = dd
    dr = [(portfolio[i]-portfolio[i-1])/portfolio[i-1] for i in range(1, len(portfolio)) if portfolio[i-1]]
    mu = sum(dr)/len(dr); sig = (sum((r-mu)**2 for r in dr)/(len(dr)-1))**0.5
    sharpe = mu/sig*math.sqrt(252) if sig else 0.0
    calmar = cagr/abs(max_dd) if max_dd else 0.0
    return dict(final_eq=final_eq, cagr=cagr, max_dd=max_dd, sharpe=sharpe,
                calmar=calmar, switches=gld_switches)


if __name__ == "__main__":
    base = run(None)
    print("=" * 104)
    print(f"  GLD CROSSOVER SWEEP  —  10% gold weight, annual rebalance  (baseline = buy & hold)")
    print("=" * 104)
    print(f"  {'config':<18}{'Final $':>15}{'CAGR':>9}{'MaxDD':>9}{'Sharpe':>9}{'Calmar':>9}{'switch':>8}   notes")
    print("-" * 104)
    def line(label, m, base):
        note = ""
        if m["max_dd"] > base["max_dd"] + 1e-9 and m["cagr"] >= base["cagr"] - 1e-9:
            note = "** DD better & CAGR kept **"
        elif m["max_dd"] > base["max_dd"] + 1e-9:
            note = "DD better (CAGR lower)"
        print(f"  {label:<18}${m['final_eq']:>13,.0f}{m['cagr']:>+8.2f}%{m['max_dd']:>+8.2f}%"
              f"{m['sharpe']:>9.4f}{m['calmar']:>9.4f}{m['switches']:>8}   {note}")
    line("buy&hold (base)", base, base)
    print("-" * 104)
    results = []
    for ft in FAST_TYPES:
        for fw in FAST_WINS:
            for sw in SLOW_WINS:
                if fw >= sw: continue
                m = run((ft, fw, sw))
                results.append(((ft, fw, sw), m))
    # sort by max_dd (best/least-negative first)
    for cfg, m in sorted(results, key=lambda x: -x[1]["max_dd"]):
        ft, fw, sw = cfg
        line(f"{ft} {fw}/{sw}", m, base)
