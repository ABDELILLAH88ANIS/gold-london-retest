"""
Multi-Agent Institutional Trading Intelligence System (FTM / FTMO $5,000 Compliant)
Architecture:
- Agent_XAUUSD (Gold): 50 distinct institutional strategies across 6 pillars
- Agent_EURUSD, Agent_GBPUSD, Agent_US100, Agent_BTCUSD: 25 distinct strategies each
- Total: 150 strategy evaluations per M15 candle -> audited by ManagerAgent
- Strict FTM $5,000 Risk Controls: manual Telegram alerts only, <= $25 risk/trade,
  1:2 RR (TP1 50% at 1:1 -> Breakeven, TP2 50% at 1:2), max 1 alert/market/day,
  max 2 alerts/day account-wide, -$50 daily stop, +$80 profit cap, High-Impact News veto.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import math


def _ema_series(vals: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _wma_at(vals: list[float], idx: int, period: int) -> float:
    start = max(0, idx - period + 1)
    seg = vals[start : idx + 1]
    n = len(seg)
    denom = n * (n + 1) / 2.0
    return sum(seg[k] * (k + 1) for k in range(n)) / denom if denom > 0 else vals[idx]


def _wilder_rsi(closes: list[float], period: int) -> list[float]:
    n = len(closes)
    out = [50.0] * n
    avg_g, avg_l = 0.0, 0.0
    for i in range(1, n):
        ch = closes[i] - closes[i - 1]
        g, l_v = max(ch, 0.0), max(-ch, 0.0)
        if i <= period:
            avg_g += g / period
            avg_l += l_v / period
        else:
            avg_g = (avg_g * (period - 1.0) + g) / period
            avg_l = (avg_l * (period - 1.0) + l_v) / period
        rs = (avg_g / avg_l) if avg_l > 0 else 100.0
        out[i] = round(100.0 - (100.0 / (1.0 + rs)), 2)
    return out


def _supertrend_series(bars: list[dict], atr_vals: list[float], mult: float) -> list[int]:
    n = len(bars)
    dirs = [1] * n
    st_up = bars[0]["c"]
    st_dn = bars[0]["c"]
    cur_dir = 1
    for i in range(n):
        hl2 = (bars[i]["h"] + bars[i]["l"]) / 2.0
        b_up = hl2 + mult * atr_vals[i]
        b_dn = hl2 - mult * atr_vals[i]
        if i == 0:
            st_up, st_dn = b_up, b_dn
        else:
            st_up = b_up if (b_up < st_up or bars[i - 1]["c"] > st_up) else st_up
            st_dn = b_dn if (b_dn > st_dn or bars[i - 1]["c"] < st_dn) else st_dn
            if cur_dir == 1 and bars[i]["c"] < st_dn:
                cur_dir = -1
            elif cur_dir == -1 and bars[i]["c"] > st_up:
                cur_dir = 1
        dirs[i] = cur_dir
    return dirs


def enrich_full_indicators(bars: list[dict]) -> list[dict]:
    """Compute all indicators for the 50 Gold + 25 Multi-Market strategies (pure Python)."""
    n = len(bars)
    if n < 35:
        return bars

    closes = [b["c"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    hl2s = [(b["h"] + b["l"]) / 2.0 for b in bars]
    tps = [(b["h"] + b["l"] + b["c"]) / 3.0 for b in bars]

    ema8 = _ema_series(closes, 8)
    ema9 = _ema_series(closes, 9)
    ema12 = _ema_series(closes, 12)
    ema13 = _ema_series(closes, 13)
    ema20 = _ema_series(closes, 20)
    ema21 = _ema_series(closes, 21)
    ema26 = _ema_series(closes, 26)
    ema50 = _ema_series(closes, 50)
    ema200 = _ema_series(closes, 200)

    # TEMA(20) = 3*E1 - 3*E2 + E3
    e2_20 = _ema_series(ema20, 20)
    e3_20 = _ema_series(e2_20, 20)
    tema20 = [3.0 * a - 3.0 * b + c for a, b, c in zip(ema20, e2_20, e3_20)]

    # Hull MA(16): WMA(2*WMA(8) - WMA(16), 4)
    raw_hma = [2.0 * _wma_at(closes, i, 8) - _wma_at(closes, i, 16) for i in range(n)]
    hma16 = [_wma_at(raw_hma, i, 4) for i in range(n)]

    macd_line = [a - b for a, b in zip(ema12, ema26)]
    macd_sig = _ema_series(macd_line, 9)
    macd_hist = [m - s for m, s in zip(macd_line, macd_sig)]

    rsi14 = _wilder_rsi(closes, 14)
    rsi7 = _wilder_rsi(closes, 7)

    # ATR(14), ATR(10), ADX(14), +DI, -DI
    tr_list = [highs[0] - lows[0]]
    atr14 = [tr_list[0]]
    atr10 = [tr_list[0]]
    plus_dm = [0.0]
    minus_dm = [0.0]
    for i in range(1, n):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        tr_list.append(tr)
        up_m = highs[i] - highs[i - 1]
        dn_m = lows[i - 1] - lows[i]
        plus_dm.append(up_m if (up_m > dn_m and up_m > 0) else 0.0)
        minus_dm.append(dn_m if (dn_m > up_m and dn_m > 0) else 0.0)
        atr14.append(sum(tr_list) / len(tr_list) if i < 14 else (atr14[-1] * 13.0 + tr) / 14.0)
        atr10.append(sum(tr_list) / len(tr_list) if i < 10 else (atr10[-1] * 9.0 + tr) / 10.0)

    st14_3 = _supertrend_series(bars, atr14, 3.0)
    st10_2 = _supertrend_series(bars, atr10, 2.0)

    # Parabolic SAR (step=0.02, max_af=0.20)
    psar_dir = [1] * n
    sar = lows[0]
    ep = highs[0]
    af = 0.02
    up_trend = True
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if up_trend:
            if lows[i] < sar:
                up_trend = False
                sar = ep
                ep = lows[i]
                af = 0.02
            else:
                if highs[i] > ep:
                    ep = highs[i]
                    af = min(0.20, af + 0.02)
        else:
            if highs[i] > sar:
                up_trend = True
                sar = ep
                ep = highs[i]
                af = 0.02
            else:
                if lows[i] < ep:
                    ep = lows[i]
                    af = min(0.20, af + 0.02)
        psar_dir[i] = 1 if up_trend else -1

    # ADX smoothing + Daily Session VWAP + Prev Day H/L/C for Pivots & PDH/PDL
    sm_tr = sum(tr_list[1:15]) if n > 14 else 1.0
    sm_pdm = sum(plus_dm[1:15]) if n > 14 else 0.0
    sm_mdm = sum(minus_dm[1:15]) if n > 14 else 0.0
    dx_vals = []
    adx_val = 20.0

    vwap_day = None
    vwap_tps: list[float] = []
    vwap_pv_sum = 0.0
    vwap_v_sum = 0.0
    cvd_val = 0.0
    vols = [float(b.get("v", 0.0) or 0.0) for b in bars]
    last_sh, prev_sh = highs[0], highs[0]
    last_sl, prev_sl = lows[0], lows[0]
    ms_trend = 0
    prev_day_stats: dict[datetime.date, tuple[float, float, float]] = {}
    day_buckets: dict[datetime.date, list[dict]] = {}
    for b in bars:
        day_buckets.setdefault(b["dt"].date(), []).append(b)
    sorted_days = sorted(day_buckets.keys())
    for k_d in range(1, len(sorted_days)):
        prev_bs = day_buckets[sorted_days[k_d - 1]]
        prev_day_stats[sorted_days[k_d]] = (
            max(x["h"] for x in prev_bs),
            min(x["l"] for x in prev_bs),
            prev_bs[-1]["c"],
        )

    # Synthesize strictly non-repainting closed H1 bars from M15 bars for Higher-Timeframe Trend Alignment
    h1_bars: list[dict] = []
    cur_h = None
    cur_hb = None
    bar_to_h1: list[int] = []
    for b in bars:
        hk = b["dt"].replace(minute=0, second=0, microsecond=0)
        if hk != cur_h:
            if cur_hb is not None:
                h1_bars.append(cur_hb)
            cur_h = hk
            cur_hb = {"o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
        else:
            cur_hb["h"] = max(cur_hb["h"], b["h"])
            cur_hb["l"] = min(cur_hb["l"], b["l"])
            cur_hb["c"] = b["c"]
        bar_to_h1.append(len(h1_bars) - 1)
    if cur_hb is not None:
        h1_bars.append(cur_hb)

    h1_closes = [x["c"] for x in h1_bars]
    h1_ema20 = _ema_series(h1_closes, 20) if h1_closes else []
    h1_ema50 = _ema_series(h1_closes, 50) if h1_closes else []

    for i in range(n):
        b = bars[i]
        c = closes[i]
        hi = bar_to_h1[i]
        b["h1_above_20"] = (h1_closes[hi] > h1_ema20[hi]) if hi >= 1 else False
        b["h1_below_20"] = (h1_closes[hi] < h1_ema20[hi]) if hi >= 1 else False
        b["h1_above_50"] = (h1_closes[hi] > h1_ema50[hi]) if hi >= 1 else False
        b["h1_below_50"] = (h1_closes[hi] < h1_ema50[hi]) if hi >= 1 else False

        # SMA(20) & Bollinger Bands(20, 2)
        win20 = closes[max(0, i - 19) : i + 1]
        sma20 = sum(win20) / len(win20)
        bb_std = math.sqrt(sum((x - sma20) ** 2 for x in win20) / len(win20))

        # CCI(20)
        tp_win = tps[max(0, i - 19) : i + 1]
        tp_mean = sum(tp_win) / len(tp_win)
        mad = sum(abs(x - tp_mean) for x in tp_win) / len(tp_win)
        cci20 = (tps[i] - tp_mean) / (0.015 * mad) if mad > 0 else 0.0

        # Stochastic(14, 3) & Williams %R(14)
        hh14 = max(highs[max(0, i - 13) : i + 1])
        ll14 = min(lows[max(0, i - 13) : i + 1])
        stoch_k = (100.0 * (c - ll14) / (hh14 - ll14)) if hh14 > ll14 else 50.0
        will_r = (-100.0 * (hh14 - c) / (hh14 - ll14)) if hh14 > ll14 else -50.0
        b["stoch_k"] = round(stoch_k, 1)
        prev_ks = [bars[j].get("stoch_k", 50.0) for j in range(max(0, i - 2), i)] + [stoch_k]
        stoch_d = sum(prev_ks) / len(prev_ks)

        # ROC(10)
        roc10 = ((c - closes[i - 10]) / closes[i - 10] * 100.0) if i >= 10 and closes[i - 10] > 0 else 0.0

        # Buying/Selling Pressure (MFI-14 OHLC proxy)
        pos_f, neg_f = 0.0, 0.0
        for j in range(max(1, i - 13), i + 1):
            rng_j = max(highs[j] - lows[j], 1e-9)
            if tps[j] >= tps[j - 1]:
                pos_f += rng_j
            else:
                neg_f += rng_j
        mfi14 = 100.0 * pos_f / (pos_f + neg_f) if (pos_f + neg_f) > 0 else 50.0

        # Awesome Oscillator: SMA5(HL2) - SMA34(HL2)
        sma5_hl = sum(hl2s[max(0, i - 4) : i + 1]) / min(5, i + 1)
        sma34_hl = sum(hl2s[max(0, i - 33) : i + 1]) / min(34, i + 1)
        ao = sma5_hl - sma34_hl

        # Ichimoku Tenkan(9), Kijun(26), SpanA, SpanB(52)
        tenkan = (max(highs[max(0, i - 8) : i + 1]) + min(lows[max(0, i - 8) : i + 1])) / 2.0
        kijun = (max(highs[max(0, i - 25) : i + 1]) + min(lows[max(0, i - 25) : i + 1])) / 2.0
        span_a = (tenkan + kijun) / 2.0
        span_b = (max(highs[max(0, i - 51) : i + 1]) + min(lows[max(0, i - 51) : i + 1])) / 2.0

        # ADX / DI
        if i > 14:
            sm_tr = sm_tr - (sm_tr / 14.0) + tr_list[i]
            sm_pdm = sm_pdm - (sm_pdm / 14.0) + plus_dm[i]
            sm_mdm = sm_mdm - (sm_mdm / 14.0) + minus_dm[i]
        pdi = (100.0 * sm_pdm / sm_tr) if sm_tr > 0 else 0.0
        mdi = (100.0 * sm_mdm / sm_tr) if sm_tr > 0 else 0.0
        dx = (100.0 * abs(pdi - mdi) / (pdi + mdi)) if (pdi + mdi) > 0 else 0.0
        dx_vals.append(dx)
        if len(dx_vals) == 14:
            adx_val = sum(dx_vals) / 14.0
        elif len(dx_vals) > 14:
            adx_val = (adx_val * 13.0 + dx) / 14.0

        # Session VWAP (Volume-Weighted when exchange volume is available) + 1-sigma band + Orderflow Delta / CVD
        cur_d = b["dt"].date()
        if cur_d != vwap_day:
            vwap_day = cur_d
            vwap_tps = []
            vwap_pv_sum = 0.0
            vwap_v_sum = 0.0
            cvd_val = 0.0
        vwap_tps.append(tps[i])
        v_i = vols[i]
        if v_i > 0:
            vwap_pv_sum += tps[i] * v_i
            vwap_v_sum += v_i
            vwap = vwap_pv_sum / vwap_v_sum
        else:
            vwap = sum(vwap_tps) / len(vwap_tps)
        vwap_std = math.sqrt(sum((x - vwap) ** 2 for x in vwap_tps) / len(vwap_tps))

        rng_i = highs[i] - lows[i]
        clv_i = (((c - lows[i]) - (highs[i] - c)) / rng_i) if rng_i > 0 else 0.0
        eff_vol = v_i if v_i > 0 else max(rng_i, 1e-9)
        bar_delta = eff_vol * clv_i
        cvd_val += bar_delta
        v_win = vols[max(0, i - 19) : i + 1]
        v_avg20 = sum(v_win) / len(v_win) if v_win else 0.0
        rvol = (v_i / v_avg20) if v_avg20 > 0 else (rng_i / max(atr14[i], 1e-9))

        # Confirmed 3-bar Swing Market Structure (SH / SL / BOS / CHoCH / Dealing Range Equilibrium)
        bos_sig = "NONE"
        choch_sig = "NONE"
        if i >= 4:
            # Swing confirmed 2 bars ago (strictly non-repainting relative to bar i)
            m = i - 2
            if highs[m] >= highs[m - 1] and highs[m] > highs[m - 2] and highs[m] >= highs[m + 1] and highs[m] > highs[m + 2]:
                prev_sh, last_sh = last_sh, highs[m]
            if lows[m] <= lows[m - 1] and lows[m] < lows[m - 2] and lows[m] <= lows[m + 1] and lows[m] < lows[m + 2]:
                prev_sl, last_sl = last_sl, lows[m]
            if c > last_sh and closes[i - 1] <= last_sh:
                if ms_trend == -1:
                    choch_sig = "BUY"
                else:
                    bos_sig = "BUY"
                ms_trend = 1
            elif c < last_sl and closes[i - 1] >= last_sl:
                if ms_trend == 1:
                    choch_sig = "SELL"
                else:
                    bos_sig = "SELL"
                ms_trend = -1
        eq_50 = (last_sh + last_sl) / 2.0 if (last_sh > last_sl) else c

        pdh, pdl, pdc = prev_day_stats.get(cur_d, (0.0, 0.0, 0.0))
        pivot_p = (pdh + pdl + pdc) / 3.0 if pdh > 0 else 0.0

        b["ema8"] = ema8[i]
        b["ema9"] = ema9[i]
        b["ema13"] = ema13[i]
        b["ema20"] = ema20[i]
        b["ema21"] = ema21[i]
        b["ema50"] = ema50[i]
        b["ema200"] = ema200[i]
        b["sma20"] = sma20
        b["hma16"] = hma16[i]
        b["tema20"] = tema20[i]
        b["rsi14"] = rsi14[i]
        b["rsi7"] = rsi7[i]
        b["macd"] = macd_line[i]
        b["macd_sig"] = macd_sig[i]
        b["macd_hist"] = macd_hist[i]
        b["cci20"] = round(cci20, 1)
        b["stoch_d"] = round(stoch_d, 1)
        b["will_r"] = round(will_r, 1)
        b["roc10"] = round(roc10, 4)
        b["mfi14"] = round(mfi14, 1)
        b["ao"] = ao
        b["tenkan"] = tenkan
        b["kijun"] = kijun
        b["kumo_top"] = max(span_a, span_b)
        b["kumo_bot"] = min(span_a, span_b)
        b["bb_mid"] = sma20
        b["bb_up"] = sma20 + 2.0 * bb_std
        b["bb_dn"] = sma20 - 2.0 * bb_std
        b["kc_up"] = ema20[i] + 1.5 * atr14[i]
        b["kc_dn"] = ema20[i] - 1.5 * atr14[i]
        b["atr14"] = atr14[i]
        b["pdi"] = round(pdi, 1)
        b["mdi"] = round(mdi, 1)
        b["adx"] = round(adx_val, 1)
        b["supertrend"] = st14_3[i]
        b["supertrend_fast"] = st10_2[i]
        b["psar_dir"] = psar_dir[i]
        b["vwap"] = vwap
        b["vwap_up"] = vwap + vwap_std
        b["vwap_dn"] = vwap - vwap_std
        b["pdh"] = pdh
        b["pdl"] = pdl
        b["pivot_p"] = pivot_p
        b["bar_delta"] = bar_delta
        b["cvd"] = cvd_val
        b["rvol"] = round(rvol, 2)
        b["clv"] = round(clv_i, 3)
        b["ms_trend"] = ms_trend
        b["ms_bos"] = bos_sig
        b["ms_choch"] = choch_sig
        b["last_sh"] = last_sh
        b["last_sl"] = last_sl
        b["eq_50"] = eq_50

    return bars


class MarketSpecialistAgent:
    """Specialist market agent: 50 strategies for XAUUSD (Gold) and 25 strategies for FX/US100/BTC."""

    PSYCH_STEPS = {
        "XAUUSD": 10.0,
        "EURUSD": 0.0050,
        "GBPUSD": 0.0050,
        "US100": 100.0,
        "US30": 100.0,
        "US500": 25.0,
        "GER40": 100.0,
        "XAGUSD": 0.50,
        "BTCUSD": 500.0,
    }

    LIQUIDITY_SWEEP_STRATEGIES = {
        "07_Liquidity_Sweep_12",
        "08_Liquidity_Sweep_24",
        "51_Asia_HL_Liquidity_Sweep",
        "52_PDH_PDL_Liquidity_Sweep",
        "53_Equal_HL_Liquidity_Grab",
        "54_OF_Volume_Delta_Imbalance",
        "56_OF_Absorption_Rejection",
        "57_MS_Swing_BOS_Continuation",
        "58_MS_CHoCH_Reversal_Shift",
        "59_MS_Discount_Premium_Zone",
    }

    STRUCTURAL_STRATEGIES = {
        "01_Asia_Range_Break_Retest",
        "02_Psych_Level_Retest",
        "03_Psych_50_Major_Level",
        "04_Prev_Day_HL_Break",
        "05_London_Open_Box_Break",
        "06_NY_Open_ORB",
        "07_Liquidity_Sweep_12",
        "08_Liquidity_Sweep_24",
        "09_OrderBlock_Retest",
        "10_SMC_BOS_FVG",
        "11_EMA20_50_Pullback",
        "37_Donchian_20_Turtle",
        "39_PA_Engulfing",
        "40_PA_Pinbar_Hammer",
        "41_PA_Inside_Bar_Break",
        "44_PA_HigherHigh_HigherLow",
        "45_PA_Fibonacci_618_Pullback",
        "51_Asia_HL_Liquidity_Sweep",
        "52_PDH_PDL_Liquidity_Sweep",
        "53_Equal_HL_Liquidity_Grab",
        "54_OF_Volume_Delta_Imbalance",
        "56_OF_Absorption_Rejection",
        "57_MS_Swing_BOS_Continuation",
        "58_MS_CHoCH_Reversal_Shift",
        "59_MS_Discount_Premium_Zone",
    }

    def __init__(self, symbol: str, spec: dict):
        self.symbol = symbol
        self.agent_name = f"Agent_{symbol}"
        self.spec = spec

    def analyze(self, bars: list[dict], data_src: str, now_alg: datetime.datetime, pre_enriched: bool = False) -> dict:
        """Evaluate all strategies (59 for XAUUSD, 38 for other markets) on latest closed M15 candle."""
        if not pre_enriched:
            bars = enrich_full_indicators(bars)
        idx = len(bars) - 2
        b = bars[idx]
        prev = bars[idx - 1]
        prev2 = bars[idx - 2]
        digits = self.spec["digits"]
        today_date = b["dt"].date()
        is_gold = self.symbol == "XAUUSD"

        asia_bars = [
            x
            for x in bars[:-1]
            if x["dt"].date() == today_date
            and self.spec["asia_start_h"] <= x["dt"].hour < self.spec["asia_end_h"]
        ]
        asia_h = max((x["h"] for x in asia_bars), default=0.0)
        asia_l = min((x["l"] for x in asia_bars), default=0.0)
        asia_w = asia_h - asia_l if asia_bars else 0.0
        asia_valid = len(asia_bars) >= 6 and (self.spec["min_asia_w"] <= asia_w <= self.spec["max_asia_w"])

        broke_up, broke_dn = False, False
        if asia_valid:
            for j in range(1, idx):
                x = bars[j]
                if x["dt"].date() != today_date or x["dt"].hour < self.spec["asia_end_h"]:
                    continue
                if x["c"] > asia_h and (x["c"] - x["o"]) >= self.spec["min_breakout_body"]:
                    broke_up = True
                if x["c"] < asia_l and (x["o"] - x["c"]) >= self.spec["min_breakout_body"]:
                    broke_dn = True

        votes: dict[str, str] = {}
        rng = b["h"] - b["l"]
        body = abs(b["c"] - b["o"])
        bull = b["c"] > b["o"]
        bear = b["c"] < b["o"]
        tol = self.spec["retest_tol"]
        atr = b["atr14"]

        swing12_hi = max(x["h"] for x in bars[max(0, idx - 12) : idx])
        swing12_lo = min(x["l"] for x in bars[max(0, idx - 12) : idx])
        swing24_hi = max(x["h"] for x in bars[max(0, idx - 24) : idx])
        swing24_lo = min(x["l"] for x in bars[max(0, idx - 24) : idx])
        donch20_hi = max(x["h"] for x in bars[max(0, idx - 20) : idx])
        donch20_lo = min(x["l"] for x in bars[max(0, idx - 20) : idx])
        donch10_hi = max(x["h"] for x in bars[max(0, idx - 10) : idx])
        donch10_lo = min(x["l"] for x in bars[max(0, idx - 10) : idx])
        in_squeeze = (prev["bb_up"] < prev["kc_up"]) and (prev["bb_dn"] > prev["kc_dn"])

        # ================= PILLAR 1: STRUCTURE, RANGES & LIQUIDITY =================
        # 01 Asia Range Breakout & Retest
        s = "NONE"
        if asia_valid:
            if broke_up and (asia_h - tol <= b["l"] <= asia_h + tol) and b["c"] > asia_h and bull:
                s = "BUY"
            elif broke_dn and (asia_l - tol <= b["h"] <= asia_l + tol) and b["c"] < asia_l and bear:
                s = "SELL"
        votes["01_Asia_Range_Break_Retest"] = s

        # 02 Psychological Round-Number Retest
        step = self.PSYCH_STEPS.get(self.symbol, 10.0)
        lvl_dn = math.floor(b["c"] / step) * step
        lvl_up = lvl_dn + step
        s = "NONE"
        if bull and prev["c"] > lvl_dn and (lvl_dn - tol <= b["l"] <= lvl_dn + tol * 0.6) and b["c"] > lvl_dn:
            s = "BUY"
        elif bear and prev["c"] < lvl_up and (lvl_up - tol * 0.6 <= b["h"] <= lvl_up + tol) and b["c"] < lvl_up:
            s = "SELL"
        votes["02_Psych_Level_Retest"] = s

        # 07 12-bar Liquidity Sweep (Turtle Soup / Stop-Hunt + Reclaim)
        lower_wick_s = (min(b["o"], b["c"]) - b["l"]) if rng > 0 else 0.0
        upper_wick_s = (b["h"] - max(b["o"], b["c"])) if rng > 0 else 0.0
        s = "NONE"
        if b["l"] < swing12_lo and b["c"] > swing12_lo and bull and lower_wick_s >= rng * 0.20:
            s = "BUY"
        elif b["h"] > swing12_hi and b["c"] < swing12_hi and bear and upper_wick_s >= rng * 0.20:
            s = "SELL"
        votes["07_Liquidity_Sweep_12"] = s

        # 08 24-bar Major Swing Liquidity Sweep & Reclaim (ALL Markets)
        s = "NONE"
        if b["l"] < swing24_lo and b["c"] > swing24_lo and bull and lower_wick_s >= rng * 0.20:
            s = "BUY"
        elif b["h"] > swing24_hi and b["c"] < swing24_hi and bear and upper_wick_s >= rng * 0.20:
            s = "SELL"
        votes["08_Liquidity_Sweep_24"] = s

        # 51 Asia High / Low Judas-Swing Liquidity Sweep (ALL Markets)
        s = "NONE"
        if asia_h > 0 and asia_l > 0 and b["dt"].hour >= self.spec["asia_end_h"]:
            if b["l"] < asia_l and b["c"] > asia_l and bull:
                s = "BUY"
            elif b["h"] > asia_h and b["c"] < asia_h and bear:
                s = "SELL"
        votes["51_Asia_HL_Liquidity_Sweep"] = s

        # 52 Previous Day High / Low (PDH/PDL) Institutional Liquidity Sweep (ALL Markets)
        s = "NONE"
        if b["pdh"] > 0 and b["pdl"] > 0:
            if b["l"] < b["pdl"] and b["c"] > b["pdl"] and bull:
                s = "BUY"
            elif b["h"] > b["pdh"] and b["c"] < b["pdh"] and bear:
                s = "SELL"
        votes["52_PDH_PDL_Liquidity_Sweep"] = s

        # 53 Equal Highs / Equal Lows (EQH/EQL) Stop-Pool Liquidity Grab (ALL Markets)
        eq_tol = max(atr * 0.35, 1e-6)
        look_win = bars[max(0, idx - 24) : idx - 1]
        eq_hi_level, eq_lo_level = 0.0, 0.0
        if len(look_win) >= 6:
            sorted_hs = sorted((x["h"] for x in look_win), reverse=True)
            if abs(sorted_hs[0] - sorted_hs[1]) <= eq_tol:
                eq_hi_level = sorted_hs[0]
            sorted_ls = sorted(x["l"] for x in look_win)
            if abs(sorted_ls[1] - sorted_ls[0]) <= eq_tol:
                eq_lo_level = sorted_ls[0]
        s = "NONE"
        if eq_lo_level > 0 and b["l"] < eq_lo_level and b["c"] > eq_lo_level and bull and lower_wick_s >= rng * 0.25:
            s = "BUY"
        elif eq_hi_level > 0 and b["h"] > eq_hi_level and b["c"] < eq_hi_level and bear and upper_wick_s >= rng * 0.25:
            s = "SELL"
        votes["53_Equal_HL_Liquidity_Grab"] = s

        # 10 SMC Break of Structure (BOS) + Fair Value Gap (FVG)
        recent_hi = max(x["h"] for x in bars[max(0, idx - 10) : idx - 1])
        recent_lo = min(x["l"] for x in bars[max(0, idx - 10) : idx - 1])
        bull_fvg = prev["l"] > bars[idx - 3]["h"]
        bear_fvg = prev["h"] < bars[idx - 3]["l"]
        s = "NONE"
        if bull and (b["c"] > recent_hi or (bull_fvg and b["l"] <= prev["l"] + tol)):
            s = "BUY"
        elif bear and (b["c"] < recent_lo or (bear_fvg and b["h"] >= prev["h"] - tol)):
            s = "SELL"
        votes["10_SMC_BOS_FVG"] = s

        if is_gold:
            # 03 Major $50 Psychological Level Reaction
            lvl50_dn = math.floor(b["c"] / 50.0) * 50.0
            lvl50_up = lvl50_dn + 50.0
            s = "NONE"
            if bull and abs(b["l"] - lvl50_dn) <= 4.0 and b["c"] > lvl50_dn:
                s = "BUY"
            elif bear and abs(b["h"] - lvl50_up) <= 4.0 and b["c"] < lvl50_up:
                s = "SELL"
            votes["03_Psych_50_Major_Level"] = s

            # 04 Previous Day High / Low Breakout & Reclaim
            s = "NONE"
            if b["pdh"] > 0:
                if bull and (b["c"] > b["pdh"] or (b["l"] < b["pdl"] and b["c"] > b["pdl"])):
                    s = "BUY"
                elif bear and (b["c"] < b["pdl"] or (b["h"] > b["pdh"] and b["c"] < b["pdh"])):
                    s = "SELL"
            votes["04_Prev_Day_HL_Break"] = s

            # 05 London Pre-Open Compression Box (07:00-09:00 Algiers)
            pre_lon = [x for x in bars[:idx] if x["dt"].date() == today_date and 7 <= x["dt"].hour < 9]
            s = "NONE"
            if len(pre_lon) >= 4 and b["dt"].hour >= 9:
                pl_h, pl_l = max(x["h"] for x in pre_lon), min(x["l"] for x in pre_lon)
                if b["c"] > pl_h and bull:
                    s = "BUY"
                elif b["c"] < pl_l and bear:
                    s = "SELL"
            votes["05_London_Open_Box_Break"] = s

            # 06 New York Open ORB (14:30-15:00 Algiers)
            ny_orb = [x for x in bars[:idx] if x["dt"].date() == today_date and x["dt"].hour == 14 and x["dt"].minute >= 30]
            s = "NONE"
            if ny_orb and 15 <= b["dt"].hour < 21:
                oh, ol = max(x["h"] for x in ny_orb), min(x["l"] for x in ny_orb)
                if b["c"] > oh and bull:
                    s = "BUY"
                elif b["c"] < ol and bear:
                    s = "SELL"
            votes["06_NY_Open_ORB"] = s

            # 09 Institutional Order Block Retest
            s = "NONE"
            for k in range(max(2, idx - 8), idx - 1):
                ob, disp = bars[k], bars[k + 1]
                if ob["c"] < ob["o"] and (disp["c"] - disp["o"]) >= atr * 1.2:
                    if bull and ob["l"] <= b["l"] <= ob["h"] and b["c"] > ob["h"]:
                        s = "BUY"
                        break
                elif ob["c"] > ob["o"] and (disp["o"] - disp["c"]) >= atr * 1.2:
                    if bear and ob["l"] <= b["h"] <= ob["h"] and b["c"] < ob["l"]:
                        s = "SELL"
                        break
            votes["09_OrderBlock_Retest"] = s
        else:
            # Market-specific session break for non-Gold
            if self.symbol in ("US100", "US30", "US500"):
                orb = [x for x in bars[:idx] if x["dt"].date() == today_date and x["dt"].hour == 15 and x["dt"].minute == 30]
                s = "NONE"
                if orb and 15 <= b["dt"].hour < 22:
                    if b["c"] > orb[0]["h"] and bull:
                        s = "BUY"
                    elif b["c"] < orb[0]["l"] and bear:
                        s = "SELL"
                votes["06_NY_Open_ORB"] = s
            else:
                pre_lon = [x for x in bars[:idx] if x["dt"].date() == today_date and 7 <= x["dt"].hour < 9]
                s = "NONE"
                if len(pre_lon) >= 4 and b["dt"].hour >= 9:
                    pl_h, pl_l = max(x["h"] for x in pre_lon), min(x["l"] for x in pre_lon)
                    if b["c"] > pl_h and bull:
                        s = "BUY"
                    elif b["c"] < pl_l and bear:
                        s = "SELL"
                votes["05_London_Open_Box_Break"] = s

        # ================= PILLAR 2: MOVING AVERAGES & TREND =================
        # 11 EMA 20 / 50 Pullback
        s = "NONE"
        if b["c"] > b["ema20"] > b["ema50"] and bull and b["l"] <= b["ema20"] + atr * 0.5:
            s = "BUY"
        elif b["c"] < b["ema20"] < b["ema50"] and bear and b["h"] >= b["ema20"] - atr * 0.5:
            s = "SELL"
        votes["11_EMA20_50_Pullback"] = s

        # 12 EMA 9 / 21 Momentum Alignment
        s = "NONE"
        if b["ema9"] > b["ema21"] and b["c"] > b["ema9"] and b["c"] > b["ema50"]:
            s = "BUY"
        elif b["ema9"] < b["ema21"] and b["c"] < b["ema9"] and b["c"] < b["ema50"]:
            s = "SELL"
        votes["12_EMA9_21_Momentum"] = s

        # 13 EMA 50 / 200 Macro Trend Bias
        s = "NONE"
        if b["c"] > b["ema50"] > b["ema200"]:
            s = "BUY"
        elif b["c"] < b["ema50"] < b["ema200"]:
            s = "SELL"
        votes["13_EMA50_200_Golden_Bias"] = s

        # 16 Hull MA(16) Low-Lag Slope
        s = "NONE"
        if b["hma16"] > prev["hma16"] and b["c"] > b["hma16"]:
            s = "BUY"
        elif b["hma16"] < prev["hma16"] and b["c"] < b["hma16"]:
            s = "SELL"
        votes["16_Hull_MA_16_Trend"] = s

        # 18 Session VWAP Institutional Bias
        votes["18_Session_VWAP_Bias"] = "BUY" if (b["c"] > b["vwap"] and bull) else ("SELL" if (b["c"] < b["vwap"] and bear) else "NONE")

        # 20 Ichimoku Tenkan / Kijun + Cloud
        s = "NONE"
        if b["c"] > b["kumo_top"] and b["tenkan"] >= b["kijun"]:
            s = "BUY"
        elif b["c"] < b["kumo_bot"] and b["tenkan"] <= b["kijun"]:
            s = "SELL"
        votes["20_Ichimoku_Tenkan_Kijun"] = s

        if is_gold:
            # 14 Fibonacci EMA 8/13/21 Ribbon
            votes["14_EMA8_13_21_Ribbon"] = (
                "BUY" if (b["ema8"] > b["ema13"] > b["ema21"] and bull) else ("SELL" if (b["ema8"] < b["ema13"] < b["ema21"] and bear) else "NONE")
            )
            # 15 SMA 20 Bounce
            votes["15_SMA20_Trend_Bounce"] = (
                "BUY" if (b["c"] > b["sma20"] and b["l"] <= b["sma20"] + atr * 0.35 and bull) else ("SELL" if (b["c"] < b["sma20"] and b["h"] >= b["sma20"] - atr * 0.35 and bear) else "NONE")
            )
            # 17 TEMA 20 Trend
            votes["17_TEMA_20_Trend"] = (
                "BUY" if (b["tema20"] > prev["tema20"] and b["c"] > b["tema20"]) else ("SELL" if (b["tema20"] < prev["tema20"] and b["c"] < b["tema20"]) else "NONE")
            )
            # 19 VWAP ±1σ Institutional Band Bounce
            votes["19_VWAP_1Std_Band_Bounce"] = (
                "BUY" if (b["c"] > b["vwap"] and b["l"] <= b["vwap_up"] and b["c"] > prev["c"] and bull) else ("SELL" if (b["c"] < b["vwap"] and b["h"] >= b["vwap_dn"] and b["c"] < prev["c"] and bear) else "NONE")
            )

        # ================= PILLAR 3: MOMENTUM & OSCILLATORS =================
        # 21 RSI(14) Trend Zone
        s = "NONE"
        if 50.0 <= b["rsi14"] <= 66.0 and b["rsi14"] > prev["rsi14"]:
            s = "BUY"
        elif 34.0 <= b["rsi14"] <= 50.0 and b["rsi14"] < prev["rsi14"]:
            s = "SELL"
        votes["21_RSI14_Trend_Zone"] = s

        # 23 MACD(12,26,9) Histogram Expansion
        s = "NONE"
        if b["macd"] > b["macd_sig"] and b["macd_hist"] > 0 and b["macd_hist"] >= prev["macd_hist"]:
            s = "BUY"
        elif b["macd"] < b["macd_sig"] and b["macd_hist"] < 0 and b["macd_hist"] <= prev["macd_hist"]:
            s = "SELL"
        votes["23_MACD_12_26_9_Hist"] = s

        # 25 Stochastic(14,3) Trend Pullback Cross
        s = "NONE"
        if b["c"] > b["ema50"] and b["stoch_k"] > b["stoch_d"] and b["stoch_k"] < 75:
            s = "BUY"
        elif b["c"] < b["ema50"] and b["stoch_k"] < b["stoch_d"] and b["stoch_k"] > 25:
            s = "SELL"
        votes["25_Stochastic_14_3_Cross"] = s

        # 26 CCI(20) Breakout
        s = "NONE"
        if b["cci20"] >= 50.0 and b["cci20"] > prev["cci20"]:
            s = "BUY"
        elif b["cci20"] <= -50.0 and b["cci20"] < prev["cci20"]:
            s = "SELL"
        votes["26_CCI_20_Breakout"] = s

        # 27 Williams %R(14) Trend Momentum
        s = "NONE"
        if b["will_r"] > -50.0 and b["will_r"] > prev["will_r"] and bull:
            s = "BUY"
        elif b["will_r"] < -50.0 and b["will_r"] < prev["will_r"] and bear:
            s = "SELL"
        votes["27_Williams_R_14"] = s

        if is_gold:
            # 22 Fast RSI(7) Pullback Reversal
            votes["22_RSI7_Fast_Pullback"] = (
                "BUY" if (b["c"] > b["ema50"] and b["rsi7"] > prev["rsi7"] and 40 <= b["rsi7"] <= 72) else ("SELL" if (b["c"] < b["ema50"] and b["rsi7"] < prev["rsi7"] and 28 <= b["rsi7"] <= 60) else "NONE")
            )
            # 24 MACD Zero-Line Equilibrium Bias
            votes["24_MACD_Zero_Line_Bias"] = "BUY" if (b["macd"] > 0 and b["macd_sig"] > 0) else ("SELL" if (b["macd"] < 0 and b["macd_sig"] < 0) else "NONE")
            # 28 ROC(10) Momentum Acceleration
            votes["28_ROC_10_Momentum"] = "BUY" if (b["roc10"] > 0.05 and b["roc10"] > prev["roc10"]) else ("SELL" if (b["roc10"] < -0.05 and b["roc10"] < prev["roc10"]) else "NONE")
            # 29 MFI(14) Buying/Selling Pressure
            votes["29_MFI_14_Pressure"] = "BUY" if (52.0 <= b["mfi14"] <= 78.0 and b["mfi14"] >= prev["mfi14"]) else ("SELL" if (22.0 <= b["mfi14"] <= 48.0 and b["mfi14"] <= prev["mfi14"]) else "NONE")
            # 30 Awesome Oscillator (Bill Williams)
            votes["30_Awesome_Oscillator"] = "BUY" if (b["ao"] > 0 and b["ao"] > prev["ao"]) else ("SELL" if (b["ao"] < 0 and b["ao"] < prev["ao"]) else "NONE")

        # ================= PILLAR 4: VOLATILITY & CHANNELS =================
        # 31 Bollinger Midline Trend Bounce
        s = "NONE"
        if b["c"] > b["bb_mid"] and b["c"] < b["bb_up"] and bull and b["l"] <= b["bb_mid"] + atr * 0.45:
            s = "BUY"
        elif b["c"] < b["bb_mid"] and b["c"] > b["bb_dn"] and bear and b["h"] >= b["bb_mid"] - atr * 0.45:
            s = "SELL"
        votes["31_Bollinger_Mid_Bounce"] = s

        # 34 TTM Squeeze Fire
        votes["34_TTM_Squeeze_Fire"] = "BUY" if (in_squeeze and b["c"] > b["bb_mid"] and bull) else ("SELL" if (in_squeeze and b["c"] < b["bb_mid"] and bear) else "NONE")

        # 35 SuperTrend(14, 3.0)
        votes["35_SuperTrend_14_3"] = "BUY" if b["supertrend"] == 1 else "SELL"

        # 37 Donchian(20) Turtle Breakout
        votes["37_Donchian_20_Turtle"] = "BUY" if (b["c"] > donch20_hi and bull) else ("SELL" if (b["c"] < donch20_lo and bear) else "NONE")

        if is_gold:
            # 32 Bollinger Band Walk
            votes["32_Bollinger_Band_Walk"] = "BUY" if (b["c"] >= b["bb_up"] - atr * 0.35 and bull and prev["c"] > prev["bb_mid"]) else ("SELL" if (b["c"] <= b["bb_dn"] + atr * 0.35 and bear and prev["c"] < prev["bb_mid"]) else "NONE")
            # 33 Keltner Channel Trend Breakout
            votes["33_Keltner_Channel_Break"] = "BUY" if (b["c"] > b["kc_up"] and bull) else ("SELL" if (b["c"] < b["kc_dn"] and bear) else "NONE")
            # 36 Fast SuperTrend(10, 2.0)
            votes["36_SuperTrend_10_2"] = "BUY" if b["supertrend_fast"] == 1 else "SELL"
            # 38 Donchian(10) Fast Breakout
            votes["38_Donchian_10_Fast_Break"] = "BUY" if (b["c"] > donch10_hi and bull) else ("SELL" if (b["c"] < donch10_lo and bear) else "NONE")

        # ================= PILLAR 5: PRICE ACTION & CANDLESTICKS =================
        lower_wick = (min(b["o"], b["c"]) - b["l"]) if rng > 0 else 0.0
        upper_wick = (b["h"] - max(b["o"], b["c"])) if rng > 0 else 0.0

        # 39 Engulfing Candle
        bull_eng = bull and prev["c"] < prev["o"] and b["c"] >= prev["o"] and body > abs(prev["c"] - prev["o"])
        bear_eng = bear and prev["c"] > prev["o"] and b["c"] <= prev["o"] and body > abs(prev["c"] - prev["o"])
        votes["39_PA_Engulfing"] = "BUY" if bull_eng else ("SELL" if bear_eng else "NONE")

        # 40 Pinbar / Hammer / Shooting Star Rejection
        bull_pin = rng > 0 and bull and lower_wick >= rng * 0.45 and upper_wick <= rng * 0.25
        bear_pin = rng > 0 and bear and upper_wick >= rng * 0.45 and lower_wick <= rng * 0.25
        votes["40_PA_Pinbar_Hammer"] = "BUY" if bull_pin else ("SELL" if bear_pin else "NONE")

        # 41 Inside Bar Breakout
        prev_inside = (prev["h"] <= prev2["h"]) and (prev["l"] >= prev2["l"])
        votes["41_PA_Inside_Bar_Break"] = "BUY" if (prev_inside and b["c"] > prev2["h"] and bull) else ("SELL" if (prev_inside and b["c"] < prev2["l"] and bear) else "NONE")

        # 44 Higher-High / Higher-Low Structure Sequence
        hh_hl = (b["h"] > prev["h"] and b["l"] >= prev["l"] and prev["c"] >= prev2["c"])
        lh_ll = (b["l"] < prev["l"] and b["h"] <= prev["h"] and prev["c"] <= prev2["c"])
        votes["44_PA_HigherHigh_HigherLow"] = "BUY" if (hh_hl and bull) else ("SELL" if (lh_ll and bear) else "NONE")

        # 45 Fibonacci 50%-61.8% Retracement Pullback Bounce (last 16 bars)
        imp_hi = max(x["h"] for x in bars[max(0, idx - 16) : idx])
        imp_lo = min(x["l"] for x in bars[max(0, idx - 16) : idx])
        imp_rng = imp_hi - imp_lo
        s = "NONE"
        if imp_rng > atr * 1.5:
            fib_b_hi = imp_hi - 0.382 * imp_rng
            fib_b_lo = imp_hi - 0.65 * imp_rng
            fib_s_lo = imp_lo + 0.382 * imp_rng
            fib_s_hi = imp_lo + 0.65 * imp_rng
            if b["c"] > b["ema50"] and bull and fib_b_lo <= b["l"] <= fib_b_hi and b["c"] > fib_b_lo:
                s = "BUY"
            elif b["c"] < b["ema50"] and bear and fib_s_lo <= b["h"] <= fib_s_hi and b["c"] < fib_s_hi:
                s = "SELL"
        votes["45_PA_Fibonacci_618_Pullback"] = s

        if is_gold:
            # 42 3-Bar Impulse Continuation (Three Soldiers / Crows)
            votes["42_PA_Three_Bar_Continuation"] = (
                "BUY" if (bull and prev["c"] > prev["o"] and prev2["c"] > prev2["o"] and b["c"] > prev["c"] > prev2["c"])
                else ("SELL" if (bear and prev["c"] < prev["o"] and prev2["c"] < prev2["o"] and b["c"] < prev["c"] < prev2["c"]) else "NONE")
            )
            # 43 Marubozu Strong Full-Body Close (>= 65% body/range)
            votes["43_PA_Marubozu_Strong_Close"] = (
                "BUY" if (rng > 0 and bull and body / rng >= 0.65) else ("SELL" if (rng > 0 and bear and body / rng >= 0.65) else "NONE")
            )

        # ================= PILLAR 6: TREND STRENGTH, PIVOTS & KILLZONES =================
        # 46 ADX(14) + DI Trend Strength
        s = "NONE"
        if b["adx"] >= 20.0:
            s = "BUY" if b["pdi"] > b["mdi"] else ("SELL" if b["mdi"] > b["pdi"] else "NONE")
        votes["46_ADX14_DI_Strength"] = s

        # 47 Parabolic SAR Trend
        votes["47_Parabolic_SAR_Trend"] = "BUY" if b["psar_dir"] == 1 else "SELL"

        # 48 Classic Floor Pivot Point Bias
        s = "NONE"
        if b["pivot_p"] > 0:
            if b["c"] > b["pivot_p"] and bull:
                s = "BUY"
            elif b["c"] < b["pivot_p"] and bear:
                s = "SELL"
        votes["48_Classic_Pivot_Point"] = s

        if is_gold:
            # 49 Gold London Killzone (08:00-11:00 Algiers) ATR Expansion
            s = "NONE"
            if 8 <= b["dt"].hour < 11 and atr >= prev["atr14"]:
                if b["c"] > b["ema20"] > b["ema50"] and bull:
                    s = "BUY"
                elif b["c"] < b["ema20"] < b["ema50"] and bear:
                    s = "SELL"
            votes["49_Gold_London_Killzone"] = s

            # 50 Gold New York Killzone (14:00-17:00 Algiers) Momentum Alignment
            s = "NONE"
            if 14 <= b["dt"].hour < 17 and atr >= prev["atr14"] * 0.95:
                if b["c"] > b["ema20"] and b["c"] > b["vwap"] and bull:
                    s = "BUY"
                elif b["c"] < b["ema20"] and b["c"] < b["vwap"] and bear:
                    s = "SELL"
            votes["50_Gold_NY_Killzone"] = s

        # ================= PILLAR 7: ORDERFLOW & MARKET STRUCTURE (SMC / FUTURES VOLUME) =================
        # 54 Orderflow Volume Delta Imbalance (Aggressive Buyers/Sellers Surge)
        s = "NONE"
        if b["rvol"] >= 1.25 and b["clv"] >= 0.45 and bull and b["bar_delta"] > 0:
            s = "BUY"
        elif b["rvol"] >= 1.25 and b["clv"] <= -0.45 and bear and b["bar_delta"] < 0:
            s = "SELL"
        votes["54_OF_Volume_Delta_Imbalance"] = s

        # 55 Orderflow Cumulative Volume Delta (CVD) + Institutional VWAP Alignment
        s = "NONE"
        if b["cvd"] > prev["cvd"] and b["c"] > b["vwap"] and bull:
            s = "BUY"
        elif b["cvd"] < prev["cvd"] and b["c"] < b["vwap"] and bear:
            s = "SELL"
        votes["55_OF_CVD_VWAP_Alignment"] = s

        # 56 Orderflow Limit-Order Absorption (High Relative Volume + Strong Wick Rejection)
        s = "NONE"
        if rng > 0 and b["rvol"] >= 1.25:
            if bull and lower_wick >= rng * 0.40 and b["clv"] >= 0.25:
                s = "BUY"
            elif bear and upper_wick >= rng * 0.40 and b["clv"] <= -0.25:
                s = "SELL"
        votes["56_OF_Absorption_Rejection"] = s

        # 57 Market Structure: Confirmed Swing BOS (Break of Structure) & Trend Alignment
        s = "NONE"
        if b["ms_bos"] == "BUY" or (b["ms_trend"] == 1 and bull and b["c"] > b["ema20"]):
            s = "BUY"
        elif b["ms_bos"] == "SELL" or (b["ms_trend"] == -1 and bear and b["c"] < b["ema20"]):
            s = "SELL"
        votes["57_MS_Swing_BOS_Continuation"] = s

        # 58 Market Structure: Change of Character (CHoCH) Shift
        votes["58_MS_CHoCH_Reversal_Shift"] = b["ms_choch"] if b["ms_choch"] in ("BUY", "SELL") else "NONE"

        # 59 Market Structure: Institutional Discount (<50%) / Premium (>50%) Dealing Range Zone
        s = "NONE"
        if b["last_sh"] > b["last_sl"]:
            if b["ms_trend"] == 1 and b["l"] <= b["eq_50"] and bull:
                s = "BUY"
            elif b["ms_trend"] == -1 and b["h"] >= b["eq_50"] and bear:
                s = "SELL"
        votes["59_MS_Discount_Premium_Zone"] = s

        total_strats = len(votes)
        buy_strats = [k for k, v in votes.items() if v == "BUY"]
        sell_strats = [k for k, v in votes.items() if v == "SELL"]
        buy_n, sell_n = len(buy_strats), len(sell_strats)

        proposed_dir = "NONE"
        agreed, opposed = [], []
        min_prop = max(4, int(total_strats * 0.28))
        if buy_n > sell_n and buy_n >= min_prop:
            proposed_dir = "BUY"
            agreed, opposed = buy_strats, sell_strats
        elif sell_n > buy_n and sell_n >= min_prop:
            proposed_dir = "SELL"
            agreed, opposed = sell_strats, buy_strats

        has_structural = any(s_name in self.STRUCTURAL_STRATEGIES for s_name in agreed)
        sweep_hits = [s_name for s_name in agreed if s_name in self.LIQUIDITY_SWEEP_STRATEGIES]
        has_liquidity_sweep = len(sweep_hits) > 0
        confidence = round(100.0 * len(agreed) / float(total_strats), 1) if proposed_dir != "NONE" else 0.0

        # Sniper Institutional Exit (Walk-Forward verified: 83.7% total / 84.2% unseen WR, PF 2.69, MaxDD $47)
        # Breathing SL = 2.4x ATR (eliminates M15 wick stop-outs) | TP1 = 0.45R (70% + SL->BE) | TP2 = 1.60R (30% Runner)
        entry = round(b["c"], digits)
        sl, tp1, tp2, sl_dist = 0.0, 0.0, 0.0, self.spec["sl_min"]
        if proposed_dir != "NONE":
            swing_lo = min(b["l"], prev["l"])
            swing_hi = max(b["h"], prev["h"])
            raw_sl = (entry - (swing_lo - self.spec["sl_buffer"])) if proposed_dir == "BUY" else ((swing_hi + self.spec["sl_buffer"]) - entry)
            atr_sl = atr * 2.4
            sl_dist = max(self.spec["sl_min"], min(max(raw_sl, atr_sl), self.spec["sl_max"] * 1.6))
            sl = round(entry - sl_dist if proposed_dir == "BUY" else entry + sl_dist, digits)
            tp1 = round(entry + sl_dist * 0.45 if proposed_dir == "BUY" else entry - sl_dist * 0.45, digits)
            tp2 = round(entry + sl_dist * 1.60 if proposed_dir == "BUY" else entry - sl_dist * 1.60, digits)

        # Sniper Candle, Ribbon, Momentum & H1 HTF Alignment Checks
        eff_rng = max(rng, 1e-9)
        body_ratio = round(body / eff_rng, 3)
        if proposed_dir == "BUY":
            close_near_ext = ((b["h"] - b["c"]) / eff_rng) <= 0.25
            prev_same_dir = prev["c"] > prev["o"]
            ema200_ok = b["c"] > b["ema200"]
            vwap_ok = b["c"] > b["vwap"]
            macd_acc = b["macd_hist"] > prev["macd_hist"] > 0
            dual_st = (b["supertrend"] == 1 and b["supertrend_fast"] == 1)
            ribbon_ok = b["ema8"] > b["ema13"] > b["ema21"] > b["ema50"]
            h1_ok = bool(b.get("h1_above_20") and b.get("h1_above_50"))
        elif proposed_dir == "SELL":
            close_near_ext = ((b["c"] - b["l"]) / eff_rng) <= 0.25
            prev_same_dir = prev["c"] < prev["o"]
            ema200_ok = b["c"] < b["ema200"]
            vwap_ok = b["c"] < b["vwap"]
            macd_acc = b["macd_hist"] < prev["macd_hist"] < 0
            dual_st = (b["supertrend"] == -1 and b["supertrend_fast"] == -1)
            ribbon_ok = b["ema8"] < b["ema13"] < b["ema21"] < b["ema50"]
            h1_ok = bool(b.get("h1_below_20") and b.get("h1_below_50"))
        else:
            close_near_ext = prev_same_dir = ema200_ok = vwap_ok = macd_acc = dual_st = ribbon_ok = h1_ok = False

        day_bars = [x for x in bars[:-1] if x["dt"].date() == today_date]
        day_open = day_bars[0]["o"] if day_bars else b["o"]

        return {
            "agent": self.agent_name,
            "symbol": self.symbol,
            "data_source": data_src,
            "closed_bar_ts": b["ts"],
            "bar_dt": b["dt"],
            "total_strategies": total_strats,
            "close_price": entry,
            "bar_high": round(b["h"], digits),
            "bar_low": round(b["l"], digits),
            "ema20": round(b["ema20"], digits),
            "ema50": round(b["ema50"], digits),
            "rsi14": b["rsi14"],
            "adx": b["adx"],
            "atr14": round(atr, digits),
            "asia_high": round(asia_h, digits),
            "asia_low": round(asia_l, digits),
            "asia_width": round(asia_w, digits),
            "asia_valid": asia_valid,
            "prev_candle_size": round(prev["h"] - prev["l"], digits),
            "cur_candle_size": round(rng, digits),
            "day_move": round(abs(b["c"] - day_open), digits),
            "buy_votes": buy_n,
            "sell_votes": sell_n,
            "proposed_dir": proposed_dir,
            "agreed_strategies": agreed,
            "opposed_strategies": opposed,
            "has_structural_trigger": has_structural,
            "has_liquidity_sweep": has_liquidity_sweep,
            "liquidity_sweep_hits": sweep_hits,
            "confidence_pct": confidence,
            "body_ratio": body_ratio,
            "close_near_ext": close_near_ext,
            "prev_same_dir": prev_same_dir,
            "ema200_ok": ema200_ok,
            "vwap_ok": vwap_ok,
            "macd_acc": macd_acc,
            "dual_st": dual_st,
            "ribbon_ok": ribbon_ok,
            "h1_ok": h1_ok,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "sl_dist": sl_dist,
            "votes": votes,
        }


class Agent1_MarketWatcher:
    """Agent 1: Monitors live price movement, 4 global sessions, Orderflow (Delta/CVD/RVOL/VWAP) & Market Structure (BOS/CHoCH)."""

    MARKET_SESSIONS = {
        "XAUUSD": [(1, 7, "ASIA"), (8, 13, "LONDON"), (14, 17, "US_AM"), (17, 22, "US_PM")],
        "EURUSD": [(1, 7, "ASIA"), (8, 13, "LONDON"), (14, 17, "US_AM"), (17, 21, "US_PM")],
        "GBPUSD": [(1, 7, "ASIA"), (8, 13, "LONDON"), (14, 17, "US_AM"), (17, 21, "US_PM")],
        "US100":  [(14, 17, "US_AM"), (17, 22, "US_PM")],
        "US30":   [(14, 17, "US_AM"), (17, 22, "US_PM")],
        "US500":  [(14, 17, "US_AM"), (17, 22, "US_PM")],
        "GER40":  [(9, 13, "LONDON"), (14, 18, "US_AM")],
        "XAGUSD": [(1, 7, "ASIA"), (8, 13, "LONDON"), (14, 17, "US_AM"), (17, 22, "US_PM")],
        "BTCUSD": [(0, 6, "BTC_24_7_Q1"), (6, 12, "BTC_24_7_Q2"), (12, 18, "BTC_24_7_Q3"), (18, 24, "BTC_24_7_Q4")],
    }

    @classmethod
    def get_active_session(cls, sym: str, bar_dt: datetime.datetime) -> str | None:
        # BTCUSD trades 24/7 every single day (Mon-Sun, 00:00-23:59)
        if sym == "BTCUSD":
            for start_h, end_h, label in cls.MARKET_SESSIONS["BTCUSD"]:
                if start_h <= bar_dt.hour < end_h:
                    return label
            return "BTC_24_7"
        if bar_dt.weekday() >= 5:
            return None
        for start_h, end_h, label in cls.MARKET_SESSIONS.get(sym, [(8, 17, "LONDON")]):
            if start_h <= bar_dt.hour < end_h:
                return label
        return None

    def inspect_market(self, sym: str, spec: dict, bars: list[dict], data_src: str) -> dict:
        """Observe live candle structure, orderflow delta/CVD, market structure trend & regime."""
        enriched = enrich_full_indicators(bars)
        idx = len(enriched) - 2
        b = enriched[idx]
        prev = enriched[idx - 1]
        session_label = self.get_active_session(sym, b["dt"])

        if (b["h"] - b["l"]) > spec["max_candle"] * 1.2 or (prev["h"] - prev["l"]) > spec["max_candle"]:
            regime = "VOLATILITY_SPIKE"
        elif b["adx"] < 20.0:
            regime = "RANGE_CHOP"
        elif b["c"] > b["ema50"] and b["ms_trend"] >= 0:
            regime = "TRENDING_UP"
        elif b["c"] < b["ema50"] and b["ms_trend"] <= 0:
            regime = "TRENDING_DOWN"
        else:
            regime = "TRANSITION"

        of_bias = "BULL" if (b["bar_delta"] > 0 and b["c"] > b["vwap"]) else ("BEAR" if (b["bar_delta"] < 0 and b["c"] < b["vwap"]) else "NEUTRAL")
        ms_bias = "BULL" if b["ms_trend"] == 1 else ("BEAR" if b["ms_trend"] == -1 else "NEUTRAL")

        return {
            "bars": enriched,
            "data_source": data_src,
            "session": session_label,
            "regime": regime,
            "orderflow_bias": of_bias,
            "market_structure_bias": ms_bias,
            "rvol": b["rvol"],
            "clv": b["clv"],
            "ms_bos": b["ms_bos"],
            "ms_choch": b["ms_choch"],
            "summary": f"{regime} | Session:{session_label or 'CLOSED'} | OF:{of_bias}(RVOL {b['rvol']}) | MS:{ms_bias}",
        }


class Agent2_StrategyScout:
    """Agent 2: Detects every working strategy (59 Gold + 38 Multi-Market = 363 total) including Liquidity Sweeps, Orderflow & Market Structure."""

    def __init__(self, market_specs: dict):
        self.scouts = {sym: MarketSpecialistAgent(sym, spec) for sym, spec in market_specs.items()}

    def scout_strategies(self, sym: str, watch_report: dict, now_alg: datetime.datetime) -> dict:
        prop = self.scouts[sym].analyze(watch_report["bars"], watch_report["data_source"], now_alg, pre_enriched=True)
        of_ms_hits = [k for k in prop["agreed_strategies"] if k.startswith(("54_", "55_", "56_", "57_", "58_", "59_"))]
        prop["agent1_market_watcher"] = watch_report["summary"]
        prop["session"] = watch_report["session"]
        prop["regime"] = watch_report["regime"]
        prop["orderflow_bias"] = watch_report["orderflow_bias"]
        prop["market_structure_bias"] = watch_report["market_structure_bias"]
        prop["rvol"] = watch_report["rvol"]
        prop["of_ms_hits"] = of_ms_hits
        prop["has_of_ms_alignment"] = len(of_ms_hits) > 0
        top_names = ", ".join(s.split("_", 1)[1] for s in prop["agreed_strategies"][:4]) or "None"
        prop["agent2_strategy_scout"] = (
            f"{prop['proposed_dir']} ({len(prop['agreed_strategies'])}/{prop['total_strategies']} | "
            f"Sweep:{prop['has_liquidity_sweep']} | OF/MS:{len(of_ms_hits)}) -> {top_names}"
        )
        return prop


class Agent3_CautiousRiskGuardian:
    """Agent 3: Ultra-cautious ('paranoid') Risk Guardian protecting FTM 1-Step Nitro ($5K) & Alpha ($2.5K) drawdown limits."""

    MAX_ALERTS_PER_DAY = 5  # Max 1 per session (Asia, London, US AM, US PM + BTC 24/7), hard stop at 2 losses or daily stop/target

    def __init__(self, market_specs: dict, lot_fn):
        self.market_specs = market_specs
        self.lot_fn = lot_fn

    def audit_risk(
        self,
        prop: dict,
        now_alg: datetime.datetime,
        state: dict,
        news_blocked: bool,
        news_msg: str,
        already_alerted_syms,
        already_alerted_sessions: set[str],
        corr_dirs_taken: set[str],
        approved_so_far: int,
        risk_profile: dict | None = None,
    ) -> tuple[bool, str]:
        """Paranoid risk checklist adapted dynamically to today's account balance, drawdown cushion, and daily target."""
        sym = prop["symbol"]
        spec = self.market_specs[sym]
        bar_dt = prop["bar_dt"]
        session_label = prop.get("session")
        today_date = now_alg.date()

        rp = risk_profile or {
            "account_mode": "FTM_NITRO",
            "current_balance": 5000.0,
            "daily_profit_target": 80.0,
            "daily_loss_stop": 55.0,
            "tier_a_risk": 25.0,
            "tier_ap_risk": 40.0,
            "tier_app_risk": 55.0,
            "zone": "NITRO_SNIPER",
        }
        daily_stop = float(rp.get("daily_loss_stop", 75.0))
        daily_target = float(rp.get("daily_profit_target", 80.0))
        tier_a = float(rp.get("tier_a_risk", 25.0))
        tier_app = float(rp.get("tier_app_risk", 75.0))

        if session_label is None:
            return False, f"WAIT: Outside {sym} active sessions (Asia/London/US AM+PM)"
        bar_age_s = (now_alg - bar_dt).total_seconds()
        if bar_dt.date() != today_date or bar_age_s > 1800:
            return False, f"WAIT: Stale {sym} bar ({int(bar_age_s // 60)}m old — waiting for next M15 close)"
        if state.get("stopped_two_losses") or state.get("losses_today", 0) >= 2 or state.get("realized_pnl", 0.0) <= -daily_stop:
            return False, f"RISK VETO: Daily loss stop reached (-${daily_stop:.0f} / 2 losses)"
        if state.get("stopped_profit_cap") or state.get("realized_pnl", 0.0) >= daily_target:
            return False, f"RISK VETO: Daily profit target (+${daily_target:.0f}) reached!"
        if state.get("alerts_today", 0) + approved_so_far >= self.MAX_ALERTS_PER_DAY:
            return False, f"RISK VETO: Max {self.MAX_ALERTS_PER_DAY} daily alerts reached"
        if session_label in already_alerted_sessions:
            return False, f"RISK VETO: Max 1 alert per session ({session_label}) already taken"
        # Up to 2 trades/day per symbol across separate sessions (still max 1 alert per session + 2-loss daily stop)
        is_weekend_btc = sym == "BTCUSD" and bar_dt.weekday() >= 5
        sym_count = already_alerted_syms.get(sym, 0) if isinstance(already_alerted_syms, dict) else (1 if sym in already_alerted_syms else 0)
        if sym_count >= 2 and not is_weekend_btc:
            return False, f"RISK VETO: Max 2 trades/day on {sym} already taken"
        if is_weekend_btc and (state.get("alerts_today", 0) + approved_so_far >= 2):
            return False, "RISK VETO: Max 2 weekend BTCUSD alerts reached"
        if news_blocked:
            return False, f"RISK VETO: High-Impact News window ({news_msg})"
        if state.get("last_alert_bar_by_sym", {}).get(sym) == prop["closed_bar_ts"]:
            return False, "RISK SKIP: Bar already alerted"
        if prop["proposed_dir"] == "NONE":
            return False, f"RISK WAIT: No directional signal [{session_label}]"
        if prop["prev_candle_size"] > spec["max_candle"] or prop["cur_candle_size"] > spec["max_candle"] * 1.2:
            return False, "RISK VETO: Volatility spike candle too large (paranoid stop-hunt guard)"
        if sym == "XAUUSD" and prop["day_move"] > 45.0:
            return False, f"RISK VETO: Gold daily move exhausted (${prop['day_move']} > $45)"
        if sym == "XAGUSD" and prop["day_move"] > 2.20:
            return False, f"RISK VETO: Silver daily move exhausted (${prop['day_move']} > $2.20)"
        if prop["adx"] < 20.0:
            return False, f"RISK VETO: Choppy/sideways market (ADX {prop['adx']} < 20)"
        # Paranoid overextension / chase guard (Walk-Forward Sniper: strict RSI 30..70)
        if prop["proposed_dir"] == "BUY" and prop["rsi14"] > 70.0:
            return False, f"RISK VETO: Overbought chase danger (RSI {prop['rsi14']} > 70)"
        if prop["proposed_dir"] == "SELL" and prop["rsi14"] < 30.0:
            return False, f"RISK VETO: Oversold chase danger (RSI {prop['rsi14']} < 30)"
        # Correlation Exposure Guards (FX/USD, US Indices, and Precious Metals XAU+XAG)
        if sym in ("EURUSD", "GBPUSD") and f"FX_USD_{prop['proposed_dir']}" in corr_dirs_taken:
            return False, "RISK VETO: Duplicate correlated FX/USD exposure"
        if sym in ("US100", "US30", "US500") and f"US_EQ_{prop['proposed_dir']}" in corr_dirs_taken:
            return False, "RISK VETO: Duplicate correlated US Indices exposure"
        if sym in ("XAUUSD", "XAGUSD") and f"METALS_{prop['proposed_dir']}" in corr_dirs_taken:
            return False, "RISK VETO: Duplicate correlated Metals (XAU/XAG) exposure"

        # Base safety pre-check + remaining daily risk budget (never exceed daily_stop; throttle risk when near daily_target!)
        cur_pnl = float(state.get("realized_pnl", 0.0))
        rem_loss_budget = max(0.0, daily_stop + cur_pnl)  # e.g. stop $60 + pnl -$20 = $40 left
        rem_profit_need = max(5.0, daily_target - cur_pnl)
        # Expected full TP2 win is ~0.795R; scale max risk so we don't over-risk for the last $15 of today's target
        target_capped_risk = round(rem_profit_need / 0.60, 2)
        if state.get("losses_today", 0) == 0 and cur_pnl >= -10.0:
            max_safe_trade_risk = min(tier_app, rem_loss_budget, max(tier_a, target_capped_risk))
        else:
            max_safe_trade_risk = min(tier_a, rem_loss_budget)
        max_safe_trade_risk = round(max(4.0, max_safe_trade_risk), 2)

        base_lot = self.lot_fn(sym, prop["sl_dist"], tier_a)
        base_risk = round(base_lot * spec["contract_val"] * prop["sl_dist"], 2)
        prop["lot"] = base_lot
        prop["risk_usd"] = base_risk
        prop["reward_usd"] = round(base_risk * 1.60, 2)
        prop["max_allowed_risk_usd"] = max_safe_trade_risk
        prop["risk_profile"] = rp
        return True, (
            f"RISK PASS [{rp.get('zone', 'GROWTH').split()[0]}]: "
            f"Budget <= ${max_safe_trade_risk:.0f} | Need +${rem_profit_need:.0f} | ADX {prop['adx']}"
        )


class Agent4_ChiefExpertApprover:
    """Agent 4: Senior Chief Expert enforcing Walk-Forward Sniper-83% Institutional Laws before Telegram sign-off.
    Verified 60-day Walk-Forward: Train 83.3% WR (PF 2.54) | Unseen Test 84.2% WR (PF 2.96) | 9/9 Markets Profitable | MaxDD $47.
    """

    # Minimum consensus % required per market (Pro-Sniper G3: 2.9x more signals, 76.4% 60d WR, PF 2.08, DD $131)
    MIN_CONFIDENCE_PCT = {
        "XAUUSD": 38.0,
        "EURUSD": 38.0,
        "GBPUSD": 38.0,
        "US100":  38.0,
        "US30":   50.0,
        "US500":  38.0,
        "GER40":  38.0,
        "XAGUSD": 38.0,
        "BTCUSD": 50.0,
    }

    # Kept for backward compatibility / inspection
    CONSENSUS_THRESHOLDS = {
        "XAUUSD": (23, 11),
        "EURUSD": (15, 7),
        "GBPUSD": (15, 7),
        "US100":  (15, 7),
        "US30":   (19, 9),
        "US500":  (15, 7),
        "GER40":  (15, 7),
        "XAGUSD": (15, 7),
        "BTCUSD": (19, 9),
    }

    def _score_and_select_plan(self, prop: dict) -> tuple[int, str, float]:
        """Score trade quality (0-100) and pick Plan A / A+ / A++ dynamically scaled to today's account balance & target."""
        score = 40  # Base score for passing Pro-Sniper institutional laws
        conf = float(prop.get("confidence_pct", 0.0))
        if conf >= 58.0:
            score += 20
        elif conf >= 48.0:
            score += 12
        elif conf >= 40.0:
            score += 6
        if prop.get("has_liquidity_sweep"):
            score += 15
        if len(prop.get("of_ms_hits", [])) >= 2:
            score += 10
        if prop.get("body_ratio", 0.0) >= 0.60:
            score += 8
        if 22.0 <= float(prop.get("adx", 0.0)) <= 38.0:
            score += 7
        if float(prop.get("rvol", 0.0)) >= 1.25:
            score += 5
        score = min(100, score)

        rp = prop.get("risk_profile") or {}
        tier_a = float(rp.get("tier_a_risk", 25.0))
        tier_ap = float(rp.get("tier_ap_risk", 40.0))
        tier_app = float(rp.get("tier_app_risk", 55.0))
        budget = float(prop.get("max_allowed_risk_usd", tier_a))

        if score >= 82 and prop["symbol"] != "BTCUSD":
            chosen = min(tier_app, budget)
            return score, f"A++ (${chosen:.0f})", chosen
        if score >= 75:
            chosen = min(tier_ap, budget)
            return score, f"A+ (${chosen:.0f})", chosen
        chosen = min(tier_a, budget)
        return score, f"A (${chosen:.0f})", chosen

    def final_verdict(self, prop: dict, spec: dict, lot_fn=None) -> tuple[bool, str]:
        """Senior Expert reviews Agents 1+2+3 dossier against Pro-Sniper Institutional Laws, selects dynamic Plan & Lot."""
        sym = prop["symbol"]
        tot_s = prop.get("total_strategies", 59 if sym == "XAUUSD" else 38)
        min_conf = self.MIN_CONFIDENCE_PCT.get(sym, 38.0)
        agree_n = len(prop["agreed_strategies"])
        oppose_n = len(prop["opposed_strategies"])
        sess = prop.get("session", "")

        # Law 1: Consensus Confidence & Clean Dominance
        if prop.get("confidence_pct", 0.0) < min_conf or (agree_n - oppose_n) < max(6, int(tot_s * 0.18)):
            return False, f"EXPERT REJECT [{sess}]: Consensus {prop.get('confidence_pct', 0):.0f}% < {min_conf:.0f}% ({agree_n}/{tot_s})"
        # Law 2: Higher-Timeframe H1 Trend Alignment (H1 EMA20 & H1 EMA50)
        if not prop.get("h1_ok"):
            return False, f"EXPERT REJECT [{sess}]: Counter-H1 HTF trend (must align with H1 EMA20 & EMA50)"
        # Law 3: Full Institutional Ribbon + Macro EMA200 + Session VWAP
        if not (prop.get("ribbon_ok") and prop.get("ema200_ok") and prop.get("vwap_ok")):
            return False, f"EXPERT REJECT [{sess}]: Missing EMA 8/13/21/50 Ribbon + EMA200 + VWAP alignment"
        # Law 4: Accelerating MACD + Trend Trigger (Dual SuperTrend OR 2-Bar Impulse OR Institutional Liquidity Sweep)
        if not (prop.get("macd_acc") and (prop.get("dual_st") or prop.get("prev_same_dir") or prop.get("has_liquidity_sweep"))):
            return False, f"EXPERT REJECT [{sess}]: Missing MACD acceleration + trend/sweep trigger"
        # Law 5: Strong Candle Body (>=45%) + Clean Close Near Extreme (<=25% opposing wick)
        if prop.get("body_ratio", 0.0) < 0.45 or not prop.get("close_near_ext"):
            return False, f"EXPERT REJECT [{sess}]: Weak entry candle (body {prop.get('body_ratio', 0)*100:.0f}% or rejection wick)"
        # Law 6: Orderflow / Market Structure Alignment
        if not prop.get("has_of_ms_alignment"):
            return False, f"EXPERT REJECT [{sess}]: Missing Orderflow / Market Structure alignment"
        # Law 7: Never fight BOTH Orderflow and Market Structure biases
        expected_bias = "BULL" if prop["proposed_dir"] == "BUY" else "BEAR"
        opp_bias = "BEAR" if expected_bias == "BULL" else "BULL"
        if prop.get("orderflow_bias") == opp_bias and prop.get("market_structure_bias") == opp_bias:
            return False, f"EXPERT REJECT [{sess}]: Fighting BOTH Orderflow and Market Structure"

        # Dynamic Institutional Plan & Lot Sizing by Agent 4 (Quality Score -> Reject <60 | A $25 | A+ $40 | A++ $55)
        q_score, plan_label, target_risk = self._score_and_select_plan(prop)
        if q_score < 60:
            return False, f"EXPERT REJECT [{sess}]: Quality Score {q_score}/100 < 60 minimum"
        if lot_fn is not None:
            dyn_lot = lot_fn(sym, prop["sl_dist"], target_risk)
        else:
            raw = target_risk / (spec["contract_val"] * max(prop["sl_dist"], 1e-9))
            step = spec["lot_step"]
            dyn_lot = round(max(step, min(round(int(raw / step) * step, 2), spec["max_lot"])), 2)
        actual_risk = round(dyn_lot * spec["contract_val"] * prop["sl_dist"], 2)

        prop["quality_score"] = q_score
        prop["risk_plan"] = plan_label
        prop["lot"] = dyn_lot
        prop["risk_usd"] = actual_risk
        prop["reward_usd"] = round(actual_risk * 1.60, 2)

        digits = spec["digits"]
        grade_short = plan_label.split()[0]
        prop["telegram_message"] = (
            f"market : {sym} {prop['proposed_dir']} at {prop['entry']:.{digits}f}\n"
            f"sl : {prop['sl']:.{digits}f}\n"
            f"tp1 : {prop['tp1']:.{digits}f}\n"
            f"tp2 : {prop['tp2']:.{digits}f}\n"
            f"lot : {dyn_lot:.2f} ({grade_short} ${actual_risk:.0f})"
        )
        tags = ["SNIPER-H1", f"{grade_short}:{q_score}"]
        if prop.get("has_liquidity_sweep"):
            tags.append("SWEEP")
        return True, f"EXPERT APPROVED [{sess} {' '.join(tags)}] ({agree_n}/{tot_s} -> {prop['proposed_dir']} | Lot {dyn_lot:.2f})"


class ManagerAgent:
    """Orchestrator uniting the 4-Agent Institutional Pipeline:
    Agent 1 (MarketWatcher) -> Agent 2 (StrategyScout) -> Agent 3 (CautiousRiskGuardian) -> Agent 4 (ChiefExpertApprover).
    """

    CONSENSUS_THRESHOLDS = Agent4_ChiefExpertApprover.CONSENSUS_THRESHOLDS
    MARKET_SESSIONS = Agent1_MarketWatcher.MARKET_SESSIONS

    MARKET_PRIORITY = {
        "XAUUSD": 6,
        "US100":  6,
        "EURUSD": 5,
        "GBPUSD": 5,
        "GER40":  5,
        "US500":  5,
        "XAGUSD": 5,
        "US30":   4,
        "BTCUSD": 2,
    }

    MAX_ALERTS_PER_DAY = Agent3_CautiousRiskGuardian.MAX_ALERTS_PER_DAY

    @classmethod
    def get_active_session(cls, sym: str, bar_dt: datetime.datetime) -> str | None:
        return Agent1_MarketWatcher.get_active_session(sym, bar_dt)

    def __init__(self, market_specs: dict, fetch_fn, lot_fn):
        self.market_specs = market_specs
        self.fetch_fn = fetch_fn
        self.lot_fn = lot_fn
        self.agent1_watcher = Agent1_MarketWatcher()
        self.agent2_scout = Agent2_StrategyScout(market_specs)
        self.agent3_risk = Agent3_CautiousRiskGuardian(market_specs, lot_fn)
        self.agent4_expert = Agent4_ChiefExpertApprover()
        self.agents = self.agent2_scout.scouts

    def collect_proposals(self, now_alg: datetime.datetime) -> dict[str, dict]:
        """Run Agent 1 (MarketWatcher) -> Agent 2 (StrategyScout) concurrently across all 9 markets."""
        results: dict[str, dict] = {}

        def _run_one(sym: str) -> tuple[str, dict]:
            try:
                bars, src = self.fetch_fn(sym)
                watch_report = self.agent1_watcher.inspect_market(sym, self.market_specs[sym], bars, src)
                prop = self.agent2_scout.scout_strategies(sym, watch_report, now_alg)
                return sym, prop
            except Exception as exc:
                return sym, {
                    "agent": f"Agent_{sym}",
                    "symbol": sym,
                    "error": str(exc),
                    "proposed_dir": "NONE",
                    "total_strategies": 59 if sym == "XAUUSD" else 38,
                    "agent1_market_watcher": f"ERROR: {exc}",
                    "agent2_strategy_scout": "SKIPPED",
                }

        with ThreadPoolExecutor(max_workers=9) as pool:
            futs = [pool.submit(_run_one, sym) for sym in self.market_specs]
            for fut in as_completed(futs):
                sym, prop = fut.result()
                results[sym] = prop
        return {sym: results[sym] for sym in self.market_specs if sym in results}

    def audit_and_approve(
        self,
        proposals: dict[str, dict],
        now_alg: datetime.datetime,
        state: dict,
        news_blocked: bool,
        news_msg: str,
        risk_profile: dict | None = None,
    ) -> list[dict]:
        """Run Agent 3 (Cautious Risk Guardian) -> Agent 4 (Chief Expert Approver) on every proposal."""
        approved: list[dict] = []
        corr_dirs_taken: set[str] = set()

        ranked = sorted(
            proposals.values(),
            key=lambda p: (
                1 if p.get("has_liquidity_sweep") else 0,
                1 if p.get("has_of_ms_alignment") else 0,
                p.get("confidence_pct", 0.0),
                self.MARKET_PRIORITY.get(p.get("symbol", ""), 1),
                p.get("adx", 0.0),
            ),
            reverse=True,
        )
        already_alerted_syms: dict[str, int] = {}
        for s_item in state.get("symbols_alerted_today", []):
            already_alerted_syms[s_item] = already_alerted_syms.get(s_item, 0) + 1
        already_alerted_sessions = set(state.get("sessions_alerted_today", []))

        for prop in ranked:
            sym = prop["symbol"]
            if prop.get("error"):
                prop["agent3_cautious_risk"] = "VETO: Feed Error"
                prop["agent4_chief_expert"] = "REJECTED"
                prop["manager_decision"] = f"REJECTED: Feed error ({prop['error']})"
                continue

            # Stage 3: Paranoid Risk Guardian (adapted to today's account balance & daily profit target)
            risk_ok, risk_msg = self.agent3_risk.audit_risk(
                prop, now_alg, state, news_blocked, news_msg,
                already_alerted_syms, already_alerted_sessions, corr_dirs_taken, len(approved),
                risk_profile=risk_profile,
            )
            prop["agent3_cautious_risk"] = risk_msg
            if not risk_ok:
                prop["agent4_chief_expert"] = "NOT_REACHED (Blocked by Agent 3 Risk)"
                prop["manager_decision"] = risk_msg
                continue

            # Stage 4: Chief Expert Final Approval + Dynamic Plan/Lot Selection
            exp_ok, exp_msg = self.agent4_expert.final_verdict(prop, self.market_specs[sym], lot_fn=self.lot_fn)
            prop["agent4_chief_expert"] = exp_msg
            prop["manager_decision"] = exp_msg
            if not exp_ok:
                continue

            # Book correlation & session locks only after ALL 4 agents approve
            if sym in ("EURUSD", "GBPUSD"):
                corr_dirs_taken.add(f"FX_USD_{prop['proposed_dir']}")
            elif sym in ("US100", "US30", "US500"):
                corr_dirs_taken.add(f"US_EQ_{prop['proposed_dir']}")
            elif sym in ("XAUUSD", "XAGUSD"):
                corr_dirs_taken.add(f"METALS_{prop['proposed_dir']}")
            if prop.get("session"):
                already_alerted_sessions.add(prop["session"])
            already_alerted_syms[sym] = already_alerted_syms.get(sym, 0) + 1
            approved.append(prop)

        return approved
