"""
Gold & Multi-Market Institutional Liquidity Sweep & Consensus Scanner (24/5 Cloud)
Scans 9 markets across ALL 4 global sessions (Asia, London, New York AM, New York PM — Mon-Fri):
- Metals: XAUUSD (Gold — 59 Strategies), XAGUSD (Silver — 38 Strategies)
- Indices: US100 (Nasdaq), US30 (Dow Jones), US500 (S&P 500), GER40 (DAX)
- Forex & Crypto: EURUSD, GBPUSD, BTCUSD
Includes a dedicated 5-Strategy Institutional Liquidity Sweep Suite + strict FTM/Alpha risk controls.
"""

import argparse
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from gold_london_retest_db import DB_PATH, get_connection, init_db, send_telegram_text
from multi_agent_system import ManagerAgent

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "cloud_state.json")
ACCOUNT_CONFIG_PATH = os.path.join(BASE_DIR, "account_config.json")
NEWS_CACHE_PATH = os.path.join(BASE_DIR, "news_cache.json")
ALGIERS_TZ = datetime.timezone(datetime.timedelta(hours=1))

_SCAN_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_LAST_STATUS: dict | None = None
_NEWS_CACHE: dict = {"fetched_at": 0.0, "events": None, "last_fail_at": 0.0}
_TG_POLLER_STARTED = False
_ENTRY_WATCHER_STARTED = False


def load_account_config() -> dict:
    """Load dynamic account balance, peak balance (for trailing DD), daily target, and mode."""
    default = {
        "account_mode": os.environ.get("ACCOUNT_MODE", "FTM_NITRO").strip().upper(),
        "initial_balance": float(os.environ.get("INITIAL_BALANCE", "5000")),
        "current_balance": float(os.environ.get("ACCOUNT_BALANCE", "5000")),
        "peak_balance": float(os.environ.get("PEAK_BALANCE", os.environ.get("ACCOUNT_BALANCE", "5000"))),
        "daily_profit_target": float(os.environ.get("DAILY_PROFIT_TARGET", "80")),
        "updated_at": "",
    }
    if os.path.exists(ACCOUNT_CONFIG_PATH):
        try:
            with open(ACCOUNT_CONFIG_PATH, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            for k, v in default.items():
                saved.setdefault(k, v)
            return saved
        except Exception:
            pass
    return default


def save_account_config(cfg: dict) -> dict:
    """Validate and persist dynamic account config to account_config.json."""
    mode = str(cfg.get("account_mode", "FTM_NITRO")).strip().upper()
    if mode not in ("FTM_NITRO", "FTM_EVAL", "FTM_FUNDED", "ALPHA_DIRECT"):
        mode = "FTM_NITRO"
    init_bal = max(500.0, float(cfg.get("initial_balance", 2500.0 if mode == "ALPHA_DIRECT" else 5000.0)))
    cur_bal = max(100.0, float(cfg.get("current_balance", init_bal)))
    raw_peak = float(cfg.get("peak_balance", max(init_bal, cur_bal)))
    peak_bal = max(init_bal, cur_bal, raw_peak)
    daily_tgt = max(5.0, float(cfg.get("daily_profit_target", 15.0 if mode == "ALPHA_DIRECT" else 80.0)))
    clean = {
        "account_mode": mode,
        "initial_balance": round(init_bal, 2),
        "current_balance": round(cur_bal, 2),
        "peak_balance": round(peak_bal, 2),
        "daily_profit_target": round(daily_tgt, 2),
        "updated_at": datetime.datetime.now(ALGIERS_TZ).strftime("%Y-%m-%d %H:%M Algiers"),
    }
    with open(ACCOUNT_CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, indent=2)
    return clean


def compute_dynamic_risk_profile(cfg: dict) -> dict:
    """Compute exact safe risk tiers (A / A+ / A++) and daily stop for FTM_NITRO (6% trailing+lock), FTM_EVAL, FTM_FUNDED, ALPHA_DIRECT."""
    mode = cfg.get("account_mode", "FTM_NITRO")
    init_b = float(cfg.get("initial_balance", 5000.0))
    cur_b = float(cfg.get("current_balance", init_b))
    peak_b = max(init_b, cur_b, float(cfg.get("peak_balance", init_b)))
    daily_tgt = float(cfg.get("daily_profit_target", 80.0))
    ratio = cur_b / max(init_b, 1.0)
    dd_locked = False

    if mode == "FTM_NITRO":
        # 1-Step Nitro: 10% target (+$500), 6% trailing DD ($300) locked at initial balance once +6% ($5,300) reached, 50% consistency (<=$200/day safe)
        max_dd_amt = init_b * 0.06
        if peak_b >= init_b * 1.06:
            floor = init_b
            dd_locked = True
        else:
            floor = peak_b - max_dd_amt
        cushion = max(0.0, cur_b - floor)
        # Hard consistency safety ceiling: 40% of 10% target (= 4% of account = $200 on $5K), safely under 50% ($250) rule!
        daily_tgt = min(daily_tgt, round(init_b * 0.04, 2))
        scale = cur_b / 5000.0
        if dd_locked:
            tier_app = round(max(35.0, min(70.0 * scale, cushion * 0.25)), 2)
            tier_ap = round(min(tier_app, max(25.0, 50.0 * scale)), 2)
            tier_a = round(min(tier_ap, max(18.0, 25.0 * scale)), 2)
            daily_stop = round(max(35.0, min(75.0 * scale, cushion * 0.25)), 2)
            zone = "NITRO_LOCKED (Floor Frozen at $5,000!)"
        elif cushion <= init_b * 0.03:
            # <= $150 cushion left -> Ultra-defensive
            tier_a = round(max(10.0, 12.0 * scale), 2)
            tier_ap = round(max(14.0, 18.0 * scale), 2)
            tier_app = round(max(18.0, 25.0 * scale), 2)
            daily_stop = round(max(20.0, min(30.0 * scale, cushion * 0.25)), 2)
            zone = "NITRO_DEFENSIVE (Protect 6% Trailing Floor)"
        elif cushion < init_b * 0.052:
            # $150..$260 cushion -> Controlled rebound
            tier_a = round(max(14.0, 18.0 * scale), 2)
            tier_ap = round(max(22.0, 28.0 * scale), 2)
            tier_app = round(max(30.0, 38.0 * scale), 2)
            daily_stop = round(max(35.0, min(45.0 * scale, cushion * 0.22)), 2)
            zone = "NITRO_RECOVERY (Rebuild Cushion)"
        else:
            # Fresh / healthy >= $260 cushion before +6% lock
            tier_a = round(max(18.0, 25.0 * scale), 2)
            tier_ap = round(max(30.0, 40.0 * scale), 2)
            tier_app = round(max(40.0, min(55.0 * scale, init_b * 0.011)), 2)
            daily_stop = round(max(40.0, min(55.0 * scale, init_b * 0.011)), 2)
            zone = "NITRO_SNIPER (6% Trailing -> Lock at +6%)"
    elif mode == "ALPHA_DIRECT":
        floor = peak_b - (init_b * 0.05)
        cushion = max(0.0, cur_b - floor)
        scale = min(1.0, cur_b / 2500.0)
        tier_a = round(max(4.0, 6.0 * scale), 2)
        tier_ap = round(max(5.0, 8.0 * scale), 2)
        tier_app = round(max(6.0, min(10.0 * scale, init_b * 0.004)), 2)
        daily_stop = round(max(12.0, min(18.0 * scale, cushion * 0.25)), 2)
        zone = "ALPHA_SAFE (1% Hard Breach Guard)"
    elif mode == "FTM_FUNDED":
        floor = init_b * 0.90
        cushion = max(0.0, cur_b - floor)
        scale = cur_b / 5000.0
        tier_a = round(max(12.0, 20.0 * scale), 2)
        tier_ap = round(max(18.0, 30.0 * scale), 2)
        tier_app = round(max(24.0, min(38.0 * scale, init_b * 0.0076)), 2)
        daily_stop = round(max(35.0, min(75.0 * scale, cushion * 0.25)), 2)
        zone = "FTM_FUNDED (Shield 1% Guard <= $38)"
    else:
        floor = init_b * 0.90
        cushion = max(0.0, cur_b - floor)
        scale = cur_b / 5000.0
        if ratio <= 0.94:
            tier_a = round(max(10.0, 15.0 * scale), 2)
            tier_ap = round(max(15.0, 20.0 * scale), 2)
            tier_app = round(max(20.0, 25.0 * scale), 2)
            daily_stop = round(max(25.0, min(40.0 * scale, cushion * 0.25)), 2)
            zone = "DEFENSIVE (Balance <= 94% — Protect Floor)"
        elif ratio < 1.0:
            tier_a = round(max(15.0, 25.0 * scale), 2)
            tier_ap = round(max(25.0, 35.0 * scale), 2)
            tier_app = round(max(35.0, 50.0 * scale), 2)
            daily_stop = round(max(40.0, min(60.0 * scale, cushion * 0.25)), 2)
            zone = "RECOVERY (Balance < 100% — Controlled Rebound)"
        else:
            tier_a = round(max(20.0, 25.0 * scale), 2)
            tier_ap = round(max(35.0, 50.0 * scale), 2)
            tier_app = round(max(50.0, min(75.0 * scale, init_b * 0.015)), 2)
            daily_stop = round(max(50.0, min(75.0 * scale, init_b * 0.015)), 2)
            zone = "GROWTH (Balance >= 100% — Full Sniper)"

    return {
        "account_mode": mode,
        "initial_balance": init_b,
        "current_balance": cur_b,
        "peak_balance": round(peak_b, 2),
        "daily_profit_target": daily_tgt,
        "static_floor": round(floor, 2),
        "dd_locked": dd_locked,
        "drawdown_cushion": round(cushion, 2),
        "zone": zone,
        "tier_a_risk": tier_a,
        "tier_ap_risk": tier_ap,
        "tier_app_risk": tier_app,
        "daily_loss_stop": daily_stop,
    }

MARKET_SPECS: dict[str, dict] = {
    "XAUUSD": {
        "label": "Gold (XAUUSD)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 8.0,
        "max_asia_w": 65.0,
        "min_breakout_body": 0.50,
        "retest_tol": 3.5,
        "sl_zone_depth": 3.5,
        "max_candle": 12.0,
        "sl_buffer": 1.0,
        "sl_min": 4.5,
        "sl_max": 11.0,
        "rsi_buy_max": 68.0,
        "rsi_sell_min": 32.0,
        "contract_val": 100.0,
        "max_lot": 0.08,
        "lot_step": 0.01,
        "swissquote": ("XAU", "USD"),
        "max_spot_basis": 35.0,
        "feeds": [("okx", "XAUT-USDT"), ("okx", "PAXG-USDT"), ("yahoo", "GC=F"), ("binance", "PAXGUSDT")],
    },
    "EURUSD": {
        "label": "EUR/USD",
        "digits": 5,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 0.0010,
        "max_asia_w": 0.0045,
        "min_breakout_body": 0.0002,
        "retest_tol": 0.0007,
        "sl_zone_depth": 0.0007,
        "max_candle": 0.0025,
        "sl_buffer": 0.0003,
        "sl_min": 0.0008,
        "sl_max": 0.0018,
        "rsi_buy_max": 68.0,
        "rsi_sell_min": 32.0,
        "contract_val": 100000.0,
        "max_lot": 0.60,
        "lot_step": 0.01,
        "swissquote": ("EUR", "USD"),
        "max_spot_basis": 0.0030,
        "feeds": [("yahoo", "EURUSD=X"), ("binance", "EURUSDT")],
    },
    "GBPUSD": {
        "label": "GBP/USD",
        "digits": 5,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 0.0012,
        "max_asia_w": 0.0050,
        "min_breakout_body": 0.00025,
        "retest_tol": 0.0008,
        "sl_zone_depth": 0.0008,
        "max_candle": 0.0030,
        "sl_buffer": 0.0003,
        "sl_min": 0.0010,
        "sl_max": 0.0020,
        "rsi_buy_max": 68.0,
        "rsi_sell_min": 32.0,
        "contract_val": 100000.0,
        "max_lot": 0.60,
        "lot_step": 0.01,
        "swissquote": ("GBP", "USD"),
        "max_spot_basis": 0.0035,
        "feeds": [("yahoo", "GBPUSD=X")],
    },
    "US100": {
        "label": "Nasdaq 100 (US100)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 50.0,
        "max_asia_w": 320.0,
        "min_breakout_body": 10.0,
        "retest_tol": 22.0,
        "sl_zone_depth": 22.0,
        "max_candle": 95.0,
        "sl_buffer": 10.0,
        "sl_min": 35.0,
        "sl_max": 90.0,
        "rsi_buy_max": 66.0,
        "rsi_sell_min": 34.0,
        "contract_val": 1.0,
        "max_lot": 1.50,
        "lot_step": 0.01,
        "feeds": [("yahoo", "^NDX"), ("yahoo", "NQ=F")],
    },
    "US30": {
        "label": "Dow Jones 30 (US30)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 50.0,
        "max_asia_w": 360.0,
        "min_breakout_body": 10.0,
        "retest_tol": 22.0,
        "sl_zone_depth": 22.0,
        "max_candle": 95.0,
        "sl_buffer": 10.0,
        "sl_min": 35.0,
        "sl_max": 90.0,
        "rsi_buy_max": 66.0,
        "rsi_sell_min": 34.0,
        "contract_val": 1.0,
        "max_lot": 1.50,
        "lot_step": 0.01,
        "feeds": [("yahoo", "^DJI"), ("yahoo", "YM=F")],
    },
    "US500": {
        "label": "S&P 500 (US500)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 10.0,
        "max_asia_w": 65.0,
        "min_breakout_body": 1.5,
        "retest_tol": 3.5,
        "sl_zone_depth": 3.5,
        "max_candle": 18.0,
        "sl_buffer": 1.5,
        "sl_min": 6.0,
        "sl_max": 16.0,
        "rsi_buy_max": 66.0,
        "rsi_sell_min": 34.0,
        "contract_val": 1.0,
        "max_lot": 1.50,
        "lot_step": 0.01,
        "feeds": [("yahoo", "^GSPC"), ("yahoo", "ES=F")],
    },
    "GER40": {
        "label": "DAX 40 (GER40)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 8,
        "min_asia_w": 35.0,
        "max_asia_w": 240.0,
        "min_breakout_body": 8.0,
        "retest_tol": 16.0,
        "sl_zone_depth": 16.0,
        "max_candle": 70.0,
        "sl_buffer": 8.0,
        "sl_min": 30.0,
        "sl_max": 75.0,
        "rsi_buy_max": 66.0,
        "rsi_sell_min": 34.0,
        "contract_val": 1.0,
        "max_lot": 1.50,
        "lot_step": 0.01,
        "feeds": [("yahoo", "^GDAXI")],
    },
    "XAGUSD": {
        "label": "Silver (XAGUSD)",
        "digits": 3,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 0.25,
        "max_asia_w": 2.20,
        "min_breakout_body": 0.03,
        "retest_tol": 0.10,
        "sl_zone_depth": 0.10,
        "max_candle": 0.60,
        "sl_buffer": 0.05,
        "sl_min": 0.20,
        "sl_max": 0.65,
        "rsi_buy_max": 68.0,
        "rsi_sell_min": 32.0,
        "contract_val": 5000.0,
        "max_lot": 0.05,
        "lot_step": 0.01,
        "swissquote": ("XAG", "USD"),
        "max_spot_basis": 1.50,
        "feeds": [("okx", "XAG-USDT-SWAP"), ("yahoo", "SI=F")],
    },
    "BTCUSD": {
        "label": "Bitcoin (BTCUSD - 24/7)",
        "digits": 2,
        "asia_start_h": 0,
        "asia_end_h": 6,
        "min_asia_w": 350.0,
        "max_asia_w": 2200.0,
        "min_breakout_body": 35.0,
        "retest_tol": 160.0,
        "sl_zone_depth": 160.0,
        "max_candle": 600.0,
        "sl_buffer": 45.0,
        "sl_min": 250.0,
        "sl_max": 700.0,
        "rsi_buy_max": 66.0,
        "rsi_sell_min": 34.0,
        "contract_val": 1.0,
        "max_lot": 0.25,
        "lot_step": 0.01,
        "feeds": [("okx", "BTC-USDT"), ("yahoo", "BTC-USD"), ("binance", "BTCUSDT")],
    },
}


def load_telegram_credentials() -> tuple[str, str]:
    """Load Bot Token and Chat ID from env vars first, then fallback to SQLite DB."""
    env_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    env_cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if env_tok and env_cid:
        return env_tok, env_cid

    if os.path.exists(DB_PATH):
        init_db(DB_PATH)
        with get_connection(DB_PATH) as conn:
            row = conn.execute("SELECT bot_token, chat_id FROM telegram_settings WHERE id = 1").fetchone()
            if row:
                return row["bot_token"], row["chat_id"]
    return "", ""


def compute_indicators(bars: list[dict]) -> list[dict]:
    """Calculate EMA(20), EMA(50), and Wilder RSI(14) identically to MT5."""
    if not bars:
        return bars
    k_ema20 = 2.0 / 21.0
    k_ema50 = 2.0 / 51.0
    ema20 = bars[0]["c"]
    ema50 = bars[0]["c"]
    avg_g = 0.0
    avg_l = 0.0
    bars[0]["ema20"] = round(ema20, 6)
    bars[0]["ema50"] = round(ema50, 6)
    bars[0]["rsi14"] = 50.0

    for i in range(1, len(bars)):
        c = bars[i]["c"]
        ema20 = c * k_ema20 + ema20 * (1.0 - k_ema20)
        ema50 = c * k_ema50 + ema50 * (1.0 - k_ema50)
        bars[i]["ema20"] = round(ema20, 6)
        bars[i]["ema50"] = round(ema50, 6)
        ch = c - bars[i - 1]["c"]
        g = max(ch, 0.0)
        l = max(-ch, 0.0)
        if i <= 14:
            avg_g += g / 14.0
            avg_l += l / 14.0
        else:
            avg_g = (avg_g * 13.0 + g) / 14.0
            avg_l = (avg_l * 13.0 + l) / 14.0
        rs = (avg_g / avg_l) if avg_l > 0 else 100.0
        bars[i]["rsi14"] = round(100.0 - (100.0 / (1.0 + rs)), 2)
    return bars


def _fetch_okx(inst_id: str) -> tuple[list[dict], str]:
    url = f"https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar=15m&limit=300"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = list(reversed(payload.get("data", [])))
    bars = []
    for k in rows:
        dt = datetime.datetime.fromtimestamp(int(k[0]) / 1000.0, ALGIERS_TZ)
        bars.append(
            {
                "dt": dt,
                "ts": dt.strftime("%Y-%m-%d %H:%M"),
                "o": float(k[1]),
                "h": float(k[2]),
                "l": float(k[3]),
                "c": float(k[4]),
                "v": float(k[5]) if len(k) > 5 and k[5] else 0.0,
            }
        )
    return compute_indicators(bars), f"OKX_{inst_id}"


def _fetch_binance(symbol: str) -> tuple[list[dict], str]:
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=15m&limit=250"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    bars = []
    for k in data:
        dt = datetime.datetime.fromtimestamp(k[0] / 1000.0, ALGIERS_TZ)
        bars.append(
            {
                "dt": dt,
                "ts": dt.strftime("%Y-%m-%d %H:%M"),
                "o": float(k[1]),
                "h": float(k[2]),
                "l": float(k[3]),
                "c": float(k[4]),
                "v": float(k[5]) if len(k) > 5 and k[5] else 0.0,
            }
        )
    return compute_indicators(bars), f"BINANCE_{symbol}"


def _fetch_swissquote_spot(base: str, quote: str) -> tuple[float | None, str]:
    """Fetch 0-second-delay institutional Spot Bid/Ask mid price matching MT5 Spot (XAUUSD, EURUSD, GBPUSD)."""
    url = f"https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{base}/{quote}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, list) and data:
        prices = data[0].get("spreadProfilePrices") or []
        if prices:
            bid = float(prices[0]["bid"])
            ask = float(prices[0]["ask"])
            if bid > 0 and ask > 0:
                return round((bid + ask) / 2.0, 5), f"SWISSQUOTE_{base}{quote}"
    return None, "swissquote_empty"


def _fetch_yahoo(symbol: str) -> tuple[list[dict], str]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=15m&range=15d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = payload["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    vols = q.get("volume") or [0.0] * len(res["timestamp"])
    bars = []
    for t, o, h, l, c, v in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"], vols):
        if None in (o, h, l, c):
            continue
        dt = datetime.datetime.fromtimestamp(t, ALGIERS_TZ)
        # Strip Yahoo's unaligned live-tick pseudo-bar (e.g. 18:58:25) so bars[-2] is ALWAYS the true closed M15 candle
        if dt.minute % 15 != 0 or dt.second != 0:
            continue
        bars.append(
            {
                "dt": dt,
                "ts": dt.strftime("%Y-%m-%d %H:%M"),
                "o": float(o),
                "h": float(h),
                "l": float(l),
                "c": float(c),
                "v": float(v) if v is not None else 0.0,
            }
        )
    return compute_indicators(bars), f"YAHOO_{symbol}"


def fetch_market_bars(market_key: str) -> tuple[list[dict], str]:
    """Fetch M15 bars with multi-provider failover + automatic real-time Swissquote Spot calibration for exact MT5 pricing."""
    spec = MARKET_SPECS[market_key]
    errors = []
    for provider, sym in spec["feeds"]:
        try:
            if provider == "okx":
                bars, src = _fetch_okx(sym)
            elif provider == "yahoo":
                bars, src = _fetch_yahoo(sym)
            else:
                bars, src = _fetch_binance(sym)
            if len(bars) >= 60:
                # Calibrate Spot FX/Gold bars to exact 0s-lag Swissquote MT5 Spot price (fixes PAXG/XAUT offset!)
                sq = spec.get("swissquote")
                if sq:
                    try:
                        spot_px, _ = _fetch_swissquote_spot(sq[0], sq[1])
                        if spot_px is not None:
                            basis = spot_px - bars[-1]["c"]
                            max_b = float(spec.get("max_spot_basis", 35.0))
                            if abs(basis) <= max_b and abs(basis) > 0:
                                digits = spec["digits"]
                                for b in bars:
                                    b["o"] = round(b["o"] + basis, digits)
                                    b["h"] = round(b["h"] + basis, digits)
                                    b["l"] = round(b["l"] + basis, digits)
                                    b["c"] = round(b["c"] + basis, digits)
                                bars = compute_indicators(bars)
                                src = f"{src}+SPOT({basis:+.{min(digits, 2)}f})"
                    except Exception:
                        pass
                return bars, src
        except Exception as exc:
            errors.append(f"{provider}:{sym} -> {exc}")
    raise RuntimeError(f"All feeds failed for {market_key}: " + " | ".join(errors))


def fetch_live_gold_bars() -> tuple[list[dict], str]:
    """Backward-compatible helper for XAUUSD scripts."""
    return fetch_market_bars("XAUUSD")


def fetch_live_price(market_key: str) -> tuple[float | None, str]:
    """Fetch 0-second-delay real-time Spot/Cash price matching MT5 with multi-provider failover."""
    spec = MARKET_SPECS.get(market_key)
    if not spec:
        return None, "unknown_market"
    # Priority 1: Swissquote institutional real-time Spot (XAUUSD, EURUSD, GBPUSD — 0.0s lag!)
    sq = spec.get("swissquote")
    if sq:
        try:
            px, src = _fetch_swissquote_spot(sq[0], sq[1])
            if px is not None and px > 0:
                return px, src
        except Exception:
            pass
    for provider, sym in spec["feeds"]:
        try:
            if provider == "okx":
                url = f"https://www.okx.com/api/v5/market/ticker?instId={sym}"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                rows = data.get("data") or []
                if rows and rows[0].get("last"):
                    return float(rows[0]["last"]), f"OKX_{sym}"
            elif provider == "yahoo":
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1m&range=1d"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                res = payload["chart"]["result"][0]
                meta_px = (res.get("meta") or {}).get("regularMarketPrice")
                if meta_px is not None and float(meta_px) > 0:
                    return float(meta_px), f"YAHOO_{sym}"
                closes = [c for c in (res["indicators"]["quote"][0].get("close") or []) if c is not None]
                if closes:
                    return float(closes[-1]), f"YAHOO_{sym}"
            else:
                url = f"https://api.binance.com/api/v3/ticker/price?symbol={sym}"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("price"):
                    return float(data["price"]), f"BINANCE_{sym}"
        except Exception:
            continue
    return None, "unavailable"


def _load_weekly_news_events() -> tuple[list[dict] | None, str]:
    """Load ForexFactory weekly calendar with 6-hour memory/disk cache to avoid 429 rate limits."""
    now_ts = time.time()
    ttl = 6 * 3600

    if _NEWS_CACHE["events"] is not None and (now_ts - _NEWS_CACHE["fetched_at"]) < ttl:
        return _NEWS_CACHE["events"], "cached"

    if os.path.exists(NEWS_CACHE_PATH):
        try:
            with open(NEWS_CACHE_PATH, "r", encoding="utf-8") as fh:
                disk = json.load(fh)
            if isinstance(disk.get("events"), list) and (now_ts - float(disk.get("fetched_at", 0.0))) < ttl:
                _NEWS_CACHE["events"] = disk["events"]
                _NEWS_CACHE["fetched_at"] = float(disk["fetched_at"])
                return _NEWS_CACHE["events"], "disk-cached"
        except Exception:
            pass

    if (now_ts - _NEWS_CACHE["last_fail_at"]) < 1800 and _NEWS_CACHE["events"] is not None:
        return _NEWS_CACHE["events"], "stale-cached"

    urls = (
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "https://cdn-nfs.faireconomy.media/ff_calendar_thisweek.json",
    )
    last_err = ""
    for url in urls:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                events = json.loads(resp.read().decode("utf-8"))
            if isinstance(events, list):
                _NEWS_CACHE["events"] = events
                _NEWS_CACHE["fetched_at"] = now_ts
                try:
                    with open(NEWS_CACHE_PATH, "w", encoding="utf-8") as fh:
                        json.dump({"fetched_at": now_ts, "events": events}, fh)
                except Exception:
                    pass
                return events, "live"
        except Exception as exc:
            last_err = str(exc)

    _NEWS_CACHE["last_fail_at"] = now_ts
    if _NEWS_CACHE["events"] is not None:
        return _NEWS_CACHE["events"], "stale-cached"
    return None, last_err


def check_usd_high_impact_news(now_alg: datetime.datetime) -> tuple[bool, str]:
    """Check ForexFactory weekly feed for USD/EUR/GBP High-Impact events within +/- 60 minutes."""
    events, err_or_mode = _load_weekly_news_events()
    if events is None:
        return False, f"Calendar unavailable ({err_or_mode})"

    keywords = ("CPI", "NFP", "NON-FARM", "NONFARM", "FOMC", "FED", "POWELL", "PPI", "GDP", "PCE", "RATE")
    for ev in events:
        country = str(ev.get("country", ""))
        if country not in ("USD", "EUR", "GBP"):
            continue
        title = str(ev.get("title", ""))
        impact = str(ev.get("impact", ""))
        if impact != "High" and not (country == "USD" and any(kw in title.upper() for kw in keywords)):
            continue
        date_str = ev.get("date", "")
        if not date_str:
            continue
        try:
            ev_dt = datetime.datetime.fromisoformat(date_str).astimezone(ALGIERS_TZ)
        except Exception:
            continue
        diff_min = abs((now_alg - ev_dt).total_seconds()) / 60.0
        if diff_min <= 60.0:
            return True, f"{country} High News: {title} ({ev_dt.strftime('%H:%M')} Algiers)"
    return False, "No News"


def load_state(today_key: str) -> dict:
    """Load or reset today's account-wide multi-market state from cloud_state.json."""
    default = {
        "day_key": today_key,
        "alerts_today": 0,
        "losses_today": 0,
        "realized_pnl": 0.0,
        "active_signals": [],
        "lost_keys": [],
        "stopped_two_losses": False,
        "stopped_profit_cap": False,
        "sent_two_loss_msg": False,
        "sent_profit_cap_msg": False,
        "sent_morning_brief": False,
        "sent_no_setup_msg": False,
        "last_alert_bar_by_sym": {},
        "symbols_alerted_today": [],
        "sessions_alerted_today": [],
        "used_psych_levels": [],
    }
    with _STATE_LOCK:
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as fh:
                    st = json.load(fh)
                if st.get("day_key") == today_key:
                    for k, v in default.items():
                        st.setdefault(k, v)
                    return st
            except Exception:
                pass
    return default


def save_state(state: dict) -> None:
    """Persist daily state atomically to cloud_state.json while preserving live entry_alert_sent flags."""
    with _STATE_LOCK:
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as fh:
                    disk = json.load(fh)
                if disk.get("day_key") == state.get("day_key"):
                    sent_ids = {
                        s.get("sig_id")
                        for s in disk.get("active_signals", [])
                        if s.get("sig_id") and s.get("entry_alert_sent")
                    }
                    for s in state.get("active_signals", []):
                        if s.get("sig_id") in sent_ids:
                            s["entry_alert_sent"] = True
            except Exception:
                pass
        tmp_path = STATE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp_path, STATE_PATH)


def log_cloud_signal_to_db(sig: dict, tg_msg: str) -> None:
    """Store live cloud signal inside gold_london_retest.db if writable."""
    try:
        init_db(DB_PATH)
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with get_connection(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO signals (
                    run_id, source_type, signal_time_algiers, symbol, direction,
                    entry_price, stop_loss, take_profit, lot_size, ema50, rsi14,
                    asia_high, asia_low, candle_size, outcome, pnl_usd,
                    duration_minutes, telegram_message, created_at
                ) VALUES (NULL, 'CLOUD_SCANNER', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SENT_MANUAL', 0.0, 0.0, ?, ?)
                """,
                (
                    sig["ts"],
                    sig["symbol"],
                    sig["dir"],
                    sig["entry"],
                    sig["sl"],
                    sig["tp"],
                    sig["lot"],
                    sig["ema50"],
                    sig["rsi14"],
                    sig["asia_high"],
                    sig["asia_low"],
                    sig["prev_size"],
                    tg_msg,
                    now_iso,
                ),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def calculate_lot_for_25_risk(market_key: str, sl_dist: float, risk_usd: float = 25.0) -> float:
    """Calculate safe lot size capped at <= risk_usd per trade (supports Agent 4 dynamic plans: $25 / $50 / $75)."""
    spec = MARKET_SPECS[market_key]
    if sl_dist <= 0:
        return spec["lot_step"]
    raw = float(risk_usd) / (spec["contract_val"] * sl_dist)
    step = spec["lot_step"]
    lot = int(raw / step) * step
    lot = max(step, min(round(lot, 2), spec["max_lot"]))
    return round(lot, 2)


def evaluate_market(
    market_key: str,
    now_alg: datetime.datetime,
    state: dict,
    news_blocked: bool,
    news_msg: str,
    bot_token: str,
    chat_id: str,
    dry_run: bool,
) -> dict:
    """Fetch and evaluate one market's latest closed M15 candle."""
    spec = MARKET_SPECS[market_key]
    digits = spec["digits"]
    today_date = now_alg.date()

    bars, data_src = fetch_market_bars(market_key)
    closed_idx = len(bars) - 2
    closed_bar = bars[closed_idx]
    prev_bar = bars[closed_idx - 1]

    # Check if any active signal on this market hit SL or TP
    for sig in state["active_signals"]:
        if sig["symbol"] != market_key or sig.get("resolved"):
            continue
        if sig["dir"] == "BUY":
            if closed_bar["l"] <= sig["sl"]:
                sig["resolved"] = True
                sig["outcome"] = "LOSS"
                state["losses_today"] += 1
                state["realized_pnl"] -= 25.0
                state["lost_keys"].append(f"{market_key}_BUY")
            elif closed_bar["h"] >= sig["tp"]:
                sig["resolved"] = True
                sig["outcome"] = "WIN"
                state["realized_pnl"] += 50.0
        elif sig["dir"] == "SELL":
            if closed_bar["h"] >= sig["sl"]:
                sig["resolved"] = True
                sig["outcome"] = "LOSS"
                state["losses_today"] += 1
                state["realized_pnl"] -= 25.0
                state["lost_keys"].append(f"{market_key}_SELL")
            elif closed_bar["l"] <= sig["tp"]:
                sig["resolved"] = True
                sig["outcome"] = "WIN"
                state["realized_pnl"] += 50.0

    asia_bars = [
        b
        for b in bars[:-1]
        if b["dt"].date() == today_date and spec["asia_start_h"] <= b["dt"].hour < spec["asia_end_h"]
    ]
    asia_high = round(max((b["h"] for b in asia_bars), default=0.0), digits)
    asia_low = round(min((b["l"] for b in asia_bars), default=0.0), digits)
    asia_width = round(asia_high - asia_low, digits) if asia_bars else 0.0
    asia_valid = len(asia_bars) >= 6 and (spec["min_asia_w"] <= asia_width <= spec["max_asia_w"])

    bar_alg = closed_bar["dt"]
    in_window = (
        bar_alg.date() == today_date
        and bar_alg.weekday() < 5
        and 6 <= bar_alg.hour < 18
        and (now_alg - bar_alg).total_seconds() <= 2700
    )

    action_note = "Outside 06:00-18:00 Algiers window"
    if in_window:
        if state["stopped_two_losses"] or state["losses_today"] >= 2:
            action_note = "Stopped: 2 losses reached"
        elif state["stopped_profit_cap"] or state["realized_pnl"] >= 80.0:
            action_note = "Stopped: +$80 daily cap hit"
        elif state["alerts_today"] >= 2:
            action_note = "Max 2 alerts reached today"
        elif not asia_valid:
            action_note = f"Asia width {asia_width:.{digits}f} outside range"
        elif news_blocked:
            action_note = f"Blocked by {news_msg}"
        elif state["last_alert_bar_by_sym"].get(market_key) == closed_bar["ts"]:
            action_note = "Bar already alerted"
        else:
            broke_up, broke_dn = False, False
            for idx in range(1, closed_idx):
                b = bars[idx]
                if b["dt"].date() != today_date or b["dt"].hour < spec["asia_end_h"]:
                    continue
                if b["c"] > asia_high and (b["c"] - b["o"]) >= spec["min_breakout_body"]:
                    broke_up = True
                if b["c"] < asia_low and (b["o"] - b["c"]) >= spec["min_breakout_body"]:
                    broke_dn = True

            prev_size = prev_bar["h"] - prev_bar["l"]
            cur_range = closed_bar["h"] - closed_bar["l"]
            cur_body = abs(closed_bar["c"] - closed_bar["o"])
            sig_dir = None

            if (
                prev_size <= spec["max_candle"]
                and 0 < cur_range <= spec["max_candle"] * 1.2
                and (cur_body / cur_range) >= 0.25
            ):
                if (
                    broke_up
                    and (asia_high - spec["sl_zone_depth"] <= closed_bar["l"] <= asia_high + spec["retest_tol"])
                    and closed_bar["c"] > asia_high
                    and closed_bar["c"] > closed_bar["o"]
                    and closed_bar["ema50"] < closed_bar["c"]
                    and 50.0 <= closed_bar["rsi14"] <= spec["rsi_buy_max"]
                ):
                    sig_dir = "BUY"
                elif (
                    broke_dn
                    and (asia_low - spec["retest_tol"] <= closed_bar["h"] <= asia_low + spec["sl_zone_depth"])
                    and closed_bar["c"] < asia_low
                    and closed_bar["c"] < closed_bar["o"]
                    and closed_bar["ema50"] > closed_bar["c"]
                    and spec["rsi_sell_min"] <= closed_bar["rsi14"] <= 50.0
                ):
                    sig_dir = "SELL"

            if sig_dir and f"{market_key}_{sig_dir}" in state["lost_keys"]:
                strong_rsi = (
                    (55.0 <= closed_bar["rsi14"] <= 63.0)
                    if sig_dir == "BUY"
                    else (37.0 <= closed_bar["rsi14"] <= 45.0)
                )
                if not strong_rsi or (cur_body / cur_range) < 0.50:
                    sig_dir = None
                    action_note = "2nd trade blocked: weaker same-direction setup after loss"

            if sig_dir:
                entry = round(closed_bar["c"], digits)
                raw_dist = (
                    (entry - (min(closed_bar["l"], asia_high) - spec["sl_buffer"]))
                    if sig_dir == "BUY"
                    else ((max(closed_bar["h"], asia_low) + spec["sl_buffer"]) - entry)
                )
                sl_dist = max(spec["sl_min"], min(raw_dist, spec["sl_max"]))
                tp_dist = sl_dist * 2.0
                sl = round(entry - sl_dist if sig_dir == "BUY" else entry + sl_dist, digits)
                tp = round(entry + tp_dist if sig_dir == "BUY" else entry - tp_dist, digits)
                lot = calculate_lot_for_25_risk(market_key, sl_dist)
                risk = round(lot * spec["contract_val"] * sl_dist)
                reward = round(risk * 2.0)

                level_desc = (
                    "Break + Retest of Asia High, EMA50 below price"
                    if sig_dir == "BUY"
                    else "Break + Retest of Asia Low, EMA50 above price"
                )
                tg_msg = (
                    f"{market_key} SIGNAL - {sig_dir}\n"
                    f"Entry: {entry:.{digits}f}\n"
                    f"Stop Loss: {sl:.{digits}f}\n"
                    f"Take Profit: {tp:.{digits}f}\n"
                    f"Lot: {lot:.2f}\n"
                    f"Reason: {level_desc}, RSI {closed_bar['rsi14']:.0f}, No News.\n"
                    f"Risk: ${risk} | Reward: ${reward}\n"
                    f"Time: {bar_alg.strftime('%H:%M')} Algiers Time\n"
                    "Confirm in MT5 manually. Trade duration must be > 5 minutes."
                )

                if not dry_run and bot_token and chat_id:
                    _, info = send_telegram_text(bot_token, chat_id, tg_msg)
                    action_note = f"Signal {sig_dir} sent -> {info}"
                else:
                    action_note = f"Signal {sig_dir} generated (dry_run={dry_run})"

                log_cloud_signal_to_db(
                    {
                        "symbol": market_key,
                        "ts": closed_bar["ts"],
                        "dir": sig_dir,
                        "entry": entry,
                        "sl": sl,
                        "tp": tp,
                        "lot": lot,
                        "ema50": round(closed_bar["ema50"], digits),
                        "rsi14": closed_bar["rsi14"],
                        "asia_high": asia_high,
                        "asia_low": asia_low,
                        "prev_size": round(prev_size, digits),
                    },
                    tg_msg,
                )

                if not dry_run:
                    state["alerts_today"] += 1
                    state["last_alert_bar_by_sym"][market_key] = closed_bar["ts"]
                    state["active_signals"].append(
                        {"symbol": market_key, "dir": sig_dir, "entry": entry, "sl": sl, "tp": tp, "resolved": False}
                    )
            elif action_note == "Outside 06:00-18:00 Algiers window":
                action_note = "In window — waiting for valid Break+Retest setup"

    return {
        "symbol": market_key,
        "data_source": data_src,
        "closed_bar_ts": closed_bar["ts"],
        "close_price": round(closed_bar["c"], digits),
        "ema50": round(closed_bar["ema50"], digits),
        "rsi14": closed_bar["rsi14"],
        "asia_high": asia_high,
        "asia_low": asia_low,
        "asia_width": asia_width,
        "asia_valid": asia_valid,
        "action_note": action_note,
    }


def evaluate_xau_psych_strategy(
    bars: list[dict],
    data_src: str,
    now_alg: datetime.datetime,
    state: dict,
    news_blocked: bool,
    news_msg: str,
    bot_token: str,
    chat_id: str,
    dry_run: bool,
) -> dict:
    """Strategy #2: XAUUSD $10 Psychological Level Retest (With-Trend EMA20/EMA50 + Split TP1/TP2)."""
    today_date = now_alg.date()
    closed_idx = len(bars) - 2
    closed_bar = bars[closed_idx]
    prev_bar = bars[closed_idx - 1]

    # Resolve active XAUUSD_PSYCH signals (70% TP1 at 1:1 -> BE, 30% Runner at 1:2)
    for sig in state["active_signals"]:
        if sig["symbol"] != "XAUUSD_PSYCH" or sig.get("resolved"):
            continue
        if sig["dir"] == "BUY":
            if not sig.get("hit_tp1"):
                if closed_bar["l"] <= sig["sl"]:
                    sig["resolved"] = True
                    state["losses_today"] += 1
                    state["realized_pnl"] -= 25.0
                    state["lost_keys"].append("XAUUSD_PSYCH_BUY")
                elif closed_bar["h"] >= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 32.5
                elif closed_bar["h"] >= sig["tp1"]:
                    sig["hit_tp1"] = True
            else:
                if closed_bar["l"] <= sig["entry"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 17.5
                elif closed_bar["h"] >= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 32.5
        elif sig["dir"] == "SELL":
            if not sig.get("hit_tp1"):
                if closed_bar["h"] >= sig["sl"]:
                    sig["resolved"] = True
                    state["losses_today"] += 1
                    state["realized_pnl"] -= 25.0
                    state["lost_keys"].append("XAUUSD_PSYCH_SELL")
                elif closed_bar["l"] <= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 32.5
                elif closed_bar["l"] <= sig["tp1"]:
                    sig["hit_tp1"] = True
            else:
                if closed_bar["h"] >= sig["entry"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 17.5
                elif closed_bar["l"] <= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += 32.5

    day_bars = [b for b in bars[:-1] if b["dt"].date() == today_date]
    day_open = day_bars[0]["o"] if day_bars else closed_bar["o"]
    lvl_down = float(int(closed_bar["c"] // 10.0) * 10)
    lvl_up = lvl_down + 10.0

    bar_alg = closed_bar["dt"]
    in_window = (
        bar_alg.date() == today_date
        and bar_alg.weekday() < 5
        and 6 <= bar_alg.hour < 18
        and (now_alg - bar_alg).total_seconds() <= 2700
    )

    action_note = "Outside 06:00-18:00 Algiers window"
    if in_window:
        if state["stopped_two_losses"] or state["losses_today"] >= 2:
            action_note = "Stopped: 2 losses reached"
        elif state["stopped_profit_cap"] or state["realized_pnl"] >= 80.0:
            action_note = "Stopped: +$80 daily cap hit"
        elif state["alerts_today"] >= 2:
            action_note = "Max 2 alerts reached today"
        elif news_blocked:
            action_note = f"Blocked by {news_msg}"
        elif state["last_alert_bar_by_sym"].get("XAUUSD_PSYCH") == closed_bar["ts"]:
            action_note = "Bar already alerted"
        elif abs(closed_bar["c"] - day_open) > 40.0:
            action_note = f"Move exhausted ({abs(closed_bar['c'] - day_open):.1f} > $40 from open)"
        else:
            prev_size = prev_bar["h"] - prev_bar["l"]
            cur_range = closed_bar["h"] - closed_bar["l"]
            cur_body = abs(closed_bar["c"] - closed_bar["o"])
            sig_dir, lvl_used = None, None
            used_levels = set(state.get("used_psych_levels", []))

            if (
                prev_size <= 9.0
                and 0 < cur_range <= 9.0
                and cur_body >= 1.5
                and (cur_body / cur_range) >= 0.35
            ):
                if (
                    closed_bar["c"] > closed_bar["ema20"] > closed_bar["ema50"]
                    and 50.0 <= closed_bar["rsi14"] <= 65.0
                    and closed_bar["c"] > closed_bar["o"]
                    and prev_bar["c"] > lvl_down
                    and (lvl_down - 2.5 <= closed_bar["l"] <= lvl_down + 1.5)
                    and closed_bar["c"] > lvl_down
                    and lvl_down not in used_levels
                ):
                    sig_dir, lvl_used = "BUY", lvl_down
                elif (
                    closed_bar["c"] < closed_bar["ema20"] < closed_bar["ema50"]
                    and 35.0 <= closed_bar["rsi14"] <= 50.0
                    and closed_bar["c"] < closed_bar["o"]
                    and prev_bar["c"] < lvl_up
                    and (lvl_up - 1.5 <= closed_bar["h"] <= lvl_up + 2.5)
                    and closed_bar["c"] < lvl_up
                    and lvl_up not in used_levels
                ):
                    sig_dir, lvl_used = "SELL", lvl_up

            if sig_dir and lvl_used is not None:
                entry = round(closed_bar["c"], 2)
                raw_sl = (
                    (entry - (min(closed_bar["l"], lvl_used) - 1.0))
                    if sig_dir == "BUY"
                    else ((max(closed_bar["h"], lvl_used) + 1.0) - entry)
                )
                sl_dist = max(3.0, min(raw_sl, 6.0))
                sl = round(entry - sl_dist if sig_dir == "BUY" else entry + sl_dist, 2)
                tp1 = round(entry + sl_dist if sig_dir == "BUY" else entry - sl_dist, 2)
                tp2 = round(entry + sl_dist * 2.0 if sig_dir == "BUY" else entry - sl_dist * 2.0, 2)
                lot = calculate_lot_for_25_risk("XAUUSD", sl_dist)
                risk = round(lot * 100.0 * sl_dist)
                trend_txt = "Uptrend EMA20 > EMA50" if sig_dir == "BUY" else "Downtrend EMA20 < EMA50"

                tg_msg = (
                    f"XAUUSD PSYCH-LEVEL SIGNAL - {sig_dir}\n"
                    f"Level: {lvl_used:.2f} ($10 Psychological Retest)\n"
                    f"Entry: {entry:.2f}\n"
                    f"Stop Loss: {sl:.2f}\n"
                    f"TP1 (70% Close + Move SL to BE): {tp1:.2f} (1:1)\n"
                    f"TP2 (30% Runner): {tp2:.2f} (1:2)\n"
                    f"Lot: {lot:.2f} (Max Risk: ${risk})\n"
                    f"Reason: Retest of $10 Level {lvl_used:.0f}, {trend_txt}, RSI {closed_bar['rsi14']:.0f}, No News.\n"
                    f"Time: {bar_alg.strftime('%H:%M')} Algiers Time\n"
                    "Confirm in MT5 manually. Trade duration must be > 5 minutes."
                )

                if not dry_run and bot_token and chat_id:
                    _, info = send_telegram_text(bot_token, chat_id, tg_msg)
                    action_note = f"Psych {sig_dir} @ {lvl_used:.0f} sent -> {info}"
                else:
                    action_note = f"Psych {sig_dir} @ {lvl_used:.0f} generated (dry_run={dry_run})"

                log_cloud_signal_to_db(
                    {
                        "symbol": "XAUUSD_PSYCH",
                        "ts": closed_bar["ts"],
                        "dir": sig_dir,
                        "entry": entry,
                        "sl": sl,
                        "tp": tp2,
                        "lot": lot,
                        "ema50": round(closed_bar["ema50"], 2),
                        "rsi14": closed_bar["rsi14"],
                        "asia_high": lvl_up,
                        "asia_low": lvl_down,
                        "prev_size": round(prev_size, 2),
                    },
                    tg_msg,
                )

                if not dry_run:
                    state["alerts_today"] += 1
                    state["last_alert_bar_by_sym"]["XAUUSD_PSYCH"] = closed_bar["ts"]
                    state["used_psych_levels"].append(lvl_used)
                    state["active_signals"].append(
                        {
                            "symbol": "XAUUSD_PSYCH",
                            "dir": sig_dir,
                            "entry": entry,
                            "sl": sl,
                            "tp1": tp1,
                            "tp": tp2,
                            "hit_tp1": False,
                            "resolved": False,
                        }
                    )
            else:
                action_note = f"Watching $10 levels {lvl_down:.0f} / {lvl_up:.0f} (EMA20 {closed_bar['ema20']:.2f})"

    return {
        "symbol": "XAUUSD_PSYCH",
        "data_source": data_src,
        "closed_bar_ts": closed_bar["ts"],
        "close_price": round(closed_bar["c"], 2),
        "ema50": round(closed_bar["ema50"], 2),
        "rsi14": closed_bar["rsi14"],
        "asia_high": lvl_up,
        "asia_low": lvl_down,
        "asia_width": 10.0,
        "asia_valid": abs(closed_bar["c"] - day_open) <= 40.0,
        "action_note": action_note,
    }


def _format_briefing_message(
    now_alg: datetime.datetime, agents_res: dict, news_msg: str, risk_profile: dict | None = None
) -> str:
    total_all = sum(
        a.get("total_strategies", 59 if sym == "XAUUSD" else 38)
        for sym, a in agents_res.items()
    )
    rp = risk_profile or compute_dynamic_risk_profile(load_account_config())
    lines = [
        f"4-AGENT DESK BRIEFING ({now_alg.strftime('%Y-%m-%d %H:%M')} Algiers)",
        "Pipeline: 1.MarketWatcher -> 2.StrategyScout -> 3.CautiousRisk -> 4.ChiefExpert",
        f"Account: {rp['account_mode']} | Balance: ${rp['current_balance']:,.2f} (Floor ${rp['static_floor']:,.0f} | Cushion ${rp['drawdown_cushion']:,.0f})",
        f"Daily Target: +${rp['daily_profit_target']:.0f} | Daily Stop: -${rp['daily_loss_stop']:.0f} | Zone: {rp['zone'].split()[0]}",
        f"Dynamic Risk Plans: A=${rp['tier_a_risk']:.0f} | A+=${rp['tier_ap_risk']:.0f} | A++=${rp['tier_app_risk']:.0f}",
        f"9 Markets ({total_all} Strategies) | News: {news_msg}",
        "",
    ]
    for sym, a in agents_res.items():
        tot = a.get("total_strategies", 59 if sym == "XAUUSD" else 38)
        if a.get("error"):
            lines.append(f"• {sym}: Feed error")
        else:
            tags = []
            if a.get("has_liquidity_sweep"):
                tags.append("SWEEP")
            if a.get("has_of_ms_alignment"):
                tags.append("OF/MS")
            t_str = (" [" + "+".join(tags) + "]") if tags else ""
            lines.append(
                f"• {sym}: {a['close_price']} | B {a['buy_votes']}/{tot} S {a['sell_votes']}/{tot} | "
                f"ADX {a['adx']}{t_str} | {a.get('manager_decision', 'WAIT')}"
            )
    lines.append("\nCommands: /set <balance> <target> | /mode ftm|funded|alpha | /status")
    return "\n".join(lines)


def _resolve_active_signals(proposals: dict[str, dict], state: dict) -> None:
    """Track open approved signals using dynamic trade risk_usd and full candle High/Low."""
    for sig in state.get("active_signals", []):
        if sig.get("resolved"):
            continue
        prop = proposals.get(sig["symbol"])
        if not prop or prop.get("error"):
            continue
        p_hi = prop.get("bar_high", prop["close_price"])
        p_lo = prop.get("bar_low", prop["close_price"])
        r_usd = float(sig.get("risk_usd", 25.0))
        tp1_be_pnl = round(r_usd * (0.70 * 0.45), 2)
        tp2_full_pnl = round(r_usd * (0.70 * 0.45 + 0.30 * 1.60), 2)
        if sig["dir"] == "BUY":
            if not sig.get("hit_tp1"):
                if p_lo <= sig["sl"]:
                    sig["resolved"] = True
                    state["losses_today"] += 1
                    state["realized_pnl"] -= r_usd
                elif p_hi >= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp2_full_pnl
                elif p_hi >= sig.get("tp1", sig["tp"]):
                    sig["hit_tp1"] = True
            else:
                if p_lo <= sig["entry"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp1_be_pnl
                elif p_hi >= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp2_full_pnl
        elif sig["dir"] == "SELL":
            if not sig.get("hit_tp1"):
                if p_hi >= sig["sl"]:
                    sig["resolved"] = True
                    state["losses_today"] += 1
                    state["realized_pnl"] -= r_usd
                elif p_lo <= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp2_full_pnl
                elif p_lo <= sig.get("tp1", sig["tp"]):
                    sig["hit_tp1"] = True
            else:
                if p_hi >= sig["entry"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp1_be_pnl
                elif p_lo <= sig["tp"]:
                    sig["resolved"] = True
                    state["realized_pnl"] += tp2_full_pnl


def evaluate_once(
    strict_mode: bool = False,
    dry_run: bool = False,
    status_report: bool = False,
    send_brief_now: bool = False,
) -> dict:
    """Run all 5 Specialist Market Agents (12 strategies each) -> ManagerAgent Audit -> Telegram."""
    now_alg = datetime.datetime.now(ALGIERS_TZ)
    today_key = now_alg.date().isoformat()
    state = load_state(today_key)
    acc_cfg = load_account_config()
    risk_profile = compute_dynamic_risk_profile(acc_cfg)

    news_blocked, news_msg = check_usd_high_impact_news(now_alg)
    bot_token, chat_id = load_telegram_credentials()

    manager = ManagerAgent(MARKET_SPECS, fetch_market_bars, calculate_lot_for_25_risk)
    proposals = manager.collect_proposals(now_alg)
    _resolve_active_signals(proposals, state)

    daily_stop = float(risk_profile["daily_loss_stop"])
    daily_target = float(risk_profile["daily_profit_target"])
    if state["losses_today"] >= 2 or state["realized_pnl"] <= -daily_stop:
        state["stopped_two_losses"] = True
    if state["realized_pnl"] >= daily_target:
        state["stopped_profit_cap"] = True

    approved = manager.audit_and_approve(
        proposals, now_alg, state, news_blocked, news_msg, risk_profile=risk_profile
    )

    for prop in approved:
        sym = prop["symbol"]
        digits = MARKET_SPECS[sym]["digits"]
        # Real-time live-price slippage guard: never alert if price already ran away (>=40% SL toward TP1) or hit SL!
        live_px, _ = fetch_live_price(sym)
        if live_px is not None:
            sl_d = max(float(prop.get("sl_dist", abs(prop["entry"] - prop["sl"]))), 1e-9)
            d_dir = prop["proposed_dir"]
            if (d_dir == "BUY" and (live_px <= prop["sl"] or live_px >= prop["entry"] + sl_d * 0.40)) or (
                d_dir == "SELL" and (live_px >= prop["sl"] or live_px <= prop["entry"] - sl_d * 0.40)
            ):
                prop["telegram_delivery"] = f"skipped_slippage(live={live_px})"
                prop["manager_decision"] = f"SKIPPED: Live price {live_px} already moved away from entry {prop['entry']}"
                continue
        tg_msg = prop["telegram_message"]
        if live_px is not None:
            lines = tg_msg.splitlines()
            if lines:
                lines[0] = f"{lines[0]} (now {live_px:.{digits}f})"
                tg_msg = "\n".join(lines)
        if not dry_run and bot_token and chat_id:
            _, info = send_telegram_text(bot_token, chat_id, tg_msg)
            prop["telegram_delivery"] = info
        else:
            prop["telegram_delivery"] = f"dry_run={dry_run}"

        log_cloud_signal_to_db(
            {
                "symbol": sym,
                "ts": prop["closed_bar_ts"],
                "dir": prop["proposed_dir"],
                "entry": prop["entry"],
                "sl": prop["sl"],
                "tp": prop["tp2"],
                "lot": prop["lot"],
                "ema50": prop["ema50"],
                "rsi14": prop["rsi14"],
                "asia_high": prop["asia_high"],
                "asia_low": prop["asia_low"],
                "prev_size": prop["prev_candle_size"],
            },
            tg_msg,
        )

        if not dry_run:
            state["alerts_today"] += 1
            state["last_alert_bar_by_sym"][sym] = prop["closed_bar_ts"]
            state["symbols_alerted_today"].append(sym)
            sess_lbl = prop.get("session")
            if sess_lbl and sess_lbl not in state["sessions_alerted_today"]:
                state["sessions_alerted_today"].append(sess_lbl)
            now_epoch = time.time()
            state["active_signals"].append(
                {
                    "sig_id": f"{sym}_{prop['closed_bar_ts']}",
                    "symbol": sym,
                    "dir": prop["proposed_dir"],
                    "entry": prop["entry"],
                    "sl": prop["sl"],
                    "tp1": prop["tp1"],
                    "tp": prop["tp2"],
                    "sl_dist": prop.get("sl_dist", abs(prop["entry"] - prop["sl"])),
                    "lot": prop.get("lot", 0.01),
                    "risk_usd": prop.get("risk_usd", 25.0),
                    "plan": prop.get("risk_plan", "A"),
                    "created_ts": now_epoch,
                    "entry_watch_until": now_epoch + 45 * 60,
                    "entry_alert_sent": False,
                    "hit_tp1": False,
                    "resolved": False,
                }
            )

    if state["stopped_two_losses"] and not state["sent_two_loss_msg"] and not dry_run:
        if bot_token and chat_id:
            send_telegram_text(
                bot_token,
                chat_id,
                f"Stop for today. Daily loss limit (-${daily_stop:.0f} / 2 losses) reached. Protect your balance and come back tomorrow.",
            )
        state["sent_two_loss_msg"] = True

    if state["stopped_profit_cap"] and not state.get("sent_profit_cap_msg") and not dry_run:
        if bot_token and chat_id:
            send_telegram_text(
                bot_token,
                chat_id,
                f"Daily Profit Target (+${daily_target:.0f}) REACHED! Realized: +${state['realized_pnl']:.2f}. Stop for today and protect your gains.",
            )
        state["sent_profit_cap_msg"] = True

    # Sanitize proposals for JSON serialization (drop datetime bar_dt)
    clean_agents: dict[str, dict] = {}
    for sym, p in proposals.items():
        clean_agents[sym] = {k: v for k, v in p.items() if k != "bar_dt"}

    is_weekday = now_alg.weekday() < 5
    telegram_status = "not_triggered"
    if approved:
        telegram_status = "; ".join(f"{p['symbol']}:{p.get('telegram_delivery', 'unknown')}" for p in approved)

    if (
        (is_weekday and 6 <= now_alg.hour <= 9 and not state["sent_morning_brief"] and not dry_run)
        or send_brief_now
    ):
        if bot_token and chat_id:
            brief = _format_briefing_message(now_alg, clean_agents, news_msg, risk_profile=risk_profile)
            ok_tg, info_tg = send_telegram_text(bot_token, chat_id, brief)
            telegram_status = f"briefing({'ok' if ok_tg else 'fail'}:{info_tg})"
            print(f"[Telegram Briefing] {telegram_status}")
        else:
            telegram_status = "briefing(missing_credentials)"
        if not send_brief_now:
            state["sent_morning_brief"] = True

    if (
        is_weekday
        and 22 <= now_alg.hour <= 23
        and state["alerts_today"] == 0
        and not state["sent_no_setup_msg"]
        and not dry_run
    ):
        if bot_token and chat_id:
            ok_tg, info_tg = send_telegram_text(
                bot_token,
                chat_id,
                "ManagerAgent Summary (22:00): No high-consensus or Liquidity Sweep setup today across 9 Market Agents (Asia/London/US AM+PM). No trade.",
            )
            telegram_status = f"eod_summary({'ok' if ok_tg else 'fail'}:{info_tg})"
            print(f"[Telegram EOD] {telegram_status}")
        state["sent_no_setup_msg"] = True

    save_state(state)

    gold = clean_agents.get("XAUUSD", {})
    total_all_strats = sum(a.get("total_strategies", 59 if s == "XAUUSD" else 38) for s, a in clean_agents.items())
    summary = {
        "now_algiers": now_alg.strftime("%Y-%m-%d %H:%M:%S"),
        "architecture": f"4-Agent Pipeline (1.MarketWatcher -> 2.StrategyScout [{total_all_strats} Strategies] -> 3.CautiousRiskGuardian -> 4.ChiefExpertApprover)",
        "window_algiers": "Asia 01-07 | London 08-13 | US AM 14-17 | US PM 17-22 | BTCUSD 24/7 (Mon-Sun)",
        "account_profile": risk_profile,
        "news_blocked": news_blocked,
        "news_status": news_msg,
        "alerts_today": state["alerts_today"],
        "losses_today": state["losses_today"],
        "realized_pnl": state["realized_pnl"],
        "approved_count_this_scan": len(approved),
        "telegram_status": telegram_status,
        "agents": clean_agents,
        "close_price": gold.get("close_price"),
        "data_source": gold.get("data_source"),
        "action_note": gold.get("manager_decision", "Scanned 9 Market Agents"),
    }
    if status_report:
        print(json.dumps(summary, indent=2))
    return summary


def seconds_until_next_m15_close(now_utc: datetime.datetime) -> float:
    """Sleep accurately until 3 seconds after the next 15-minute candle boundary."""
    next_min = ((now_utc.minute // 15) + 1) * 15
    target = now_utc.replace(minute=0, second=3, microsecond=0) + datetime.timedelta(minutes=next_min)
    return max(2.0, (target - now_utc).total_seconds())


def _safe_evaluate(
    strict_mode: bool = False,
    dry_run: bool = False,
    status_report: bool = False,
    send_brief_now: bool = False,
) -> dict:
    """Thread-safe evaluation wrapper updating cached _LAST_STATUS."""
    global _LAST_STATUS
    with _SCAN_LOCK:
        res = evaluate_once(
            strict_mode=strict_mode,
            dry_run=dry_run,
            status_report=status_report,
            send_brief_now=send_brief_now,
        )
        _LAST_STATUS = res
        return res


def run_session_loop(strict_mode: bool = False) -> None:
    """Run across today's 06:00-18:05 Algiers trading session."""
    print("Starting Multi-Market Retest Session Loop (06:00-18:05 Algiers Time)...")
    while True:
        now_alg = datetime.datetime.now(ALGIERS_TZ)
        if now_alg.weekday() >= 5:
            print("Weekend detected — exiting session loop cleanly.")
            break
        _safe_evaluate(strict_mode=strict_mode, status_report=True)
        if now_alg.hour >= 18:
            print("18:00+ Algiers Time reached — session complete.")
            break
        wait_s = seconds_until_next_m15_close(datetime.datetime.now(datetime.timezone.utc))
        time.sleep(wait_s)


def run_daemon(strict_mode: bool = False) -> None:
    """Continuous 24/7 cloud daemon: Mon-Fri all 9 markets across 4 sessions + Sat-Sun 24/7 BTCUSD."""
    print("Starting 24/7 Multi-Market 4-Agent Cloud Daemon (4 Global Sessions + 24/7 BTCUSD)...")
    while True:
        try:
            _safe_evaluate(strict_mode=strict_mode, status_report=True)
        except Exception as exc:
            print(f"[Error] {exc}")
        time.sleep(seconds_until_next_m15_close(datetime.datetime.now(datetime.timezone.utc)))


def _trigger_async_scan(strict_mode: bool = False) -> bool:
    """Launch a background evaluation immediately without blocking HTTP callers."""
    if _SCAN_LOCK.locked():
        return False

    def _job() -> None:
        try:
            _safe_evaluate(strict_mode=strict_mode, status_report=True)
        except Exception as exc:
            print(f"[Async scan error] {exc}")

    threading.Thread(target=_job, daemon=True).start()
    return True


def _format_profile_confirmation(rp: dict) -> str:
    lock_tag = " [LOCKED!]" if rp.get("dd_locked") else ""
    return (
        f"Account Updated Successfully!\n"
        f"Mode: {rp['account_mode']}\n"
        f"Initial: ${rp['initial_balance']:,.2f} | Today: ${rp['current_balance']:,.2f} | Peak: ${rp.get('peak_balance', rp['current_balance']):,.2f}\n"
        f"Red Floor: ${rp['static_floor']:,.2f}{lock_tag} | Cushion: ${rp['drawdown_cushion']:,.2f}\n"
        f"Daily Target: +${rp['daily_profit_target']:.2f} | Daily Stop: -${rp['daily_loss_stop']:.2f}\n"
        f"Active Risk Zone: {rp['zone']}\n"
        f"Agent 4 Plans -> A: ${rp['tier_a_risk']:.0f} | A+: ${rp['tier_ap_risk']:.0f} | A++: ${rp['tier_app_risk']:.0f}"
    )


def _tg_api_post(bot_token: str, method: str, payload_dict: dict) -> dict:
    """Call Telegram Bot API with JSON body safely."""
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload_dict).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _register_telegram_commands(bot_token: str) -> None:
    """Register the official Telegram '/' Command Menu button in @anisgoldbot."""
    commands = [
        {"command": "menu", "description": "فتح القائمة الرئيسية والأزرار السريعة"},
        {"command": "set", "description": "ضبط الرصيد والهدف اليومي (مثال: /set 4800 80)"},
        {"command": "balance", "description": "تحديث رصيد الحساب اليوم (مثال: /balance 4850)"},
        {"command": "target", "description": "تحديث هدف الربح اليومي (مثال: /target 60)"},
        {"command": "mode", "description": "تغيير الحساب: nitro | ftm | funded | alpha"},
        {"command": "status", "description": "عرض الرصيد، خطط اللوت، وربح اليوم"},
        {"command": "scan", "description": "فحص فوري للأسواق الـ 9 وإرسال التقرير"},
        {"command": "help", "description": "شرح جميع الأوامر"},
    ]
    try:
        _tg_api_post(bot_token, "setMyCommands", {"commands": commands})
    except Exception as exc:
        print(f"[Telegram setMyCommands error] {exc}")


def _send_telegram_menu(bot_token: str, chat_id: str, rp: dict) -> None:
    """Send interactive one-tap control menu inside Telegram."""
    text = (
        f"لوحة تحكم الوكلاء الأربعة (4-Agent Desk)\n"
        f"الوضع: {rp['account_mode']} | الرصيد: ${rp['current_balance']:,.2f}\n"
        f"الهدف اليومي: +${rp['daily_profit_target']:.0f} | الوقف: -${rp['daily_loss_stop']:.0f}\n"
        f"الخطط: A=${rp['tier_a_risk']:.0f} | A+=${rp['tier_ap_risk']:.0f} | A++=${rp['tier_app_risk']:.0f}\n\n"
        "اختر من الأزرار بالأسفل أو أرسل:\n"
        "/set 5000 80 (الرصيد ثم الهدف اليومي)"
    )
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "📊 حالة الحساب (/status)", "callback_data": "cmd_status"},
                {"text": "🔍 فحص الأسواق (/scan)", "callback_data": "cmd_scan"},
            ],
            [
                {"text": "⚡ FTM 1-Step Nitro ($5K)", "callback_data": "mode_nitro"},
                {"text": "🎯 Alpha Direct ($2.5K)", "callback_data": "mode_alpha"},
            ],
            [
                {"text": "🏆 FTM 2-Step ($5K)", "callback_data": "mode_ftm"},
                {"text": "🔒 FTM ممول (Shield)", "callback_data": "mode_funded"},
            ],
            [
                {"text": "❓ شرح الأوامر (/help)", "callback_data": "cmd_help"},
            ],
        ]
    }
    try:
        _tg_api_post(
            bot_token,
            "sendMessage",
            {"chat_id": str(chat_id), "text": text, "reply_markup": keyboard},
        )
    except Exception:
        send_telegram_text(bot_token, chat_id, text)


def _handle_telegram_command(text: str, bot_token: str, chat_id: str) -> None:
    """Process /menu, /set, /balance, /target, /mode, /status, /scan, /help commands from authorized Telegram user."""
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].lower().split("@")[0]
    cfg = load_account_config()

    try:
        if cmd in ("/menu", "/start"):
            rp = compute_dynamic_risk_profile(cfg)
            _send_telegram_menu(bot_token, chat_id, rp)
        elif cmd == "/set" and len(parts) >= 3:
            cfg["current_balance"] = float(parts[1].replace("$", "").replace(",", ""))
            cfg["daily_profit_target"] = float(parts[2].replace("$", "").replace(",", ""))
            if len(parts) >= 4:
                cfg["initial_balance"] = float(parts[3].replace("$", "").replace(",", ""))
                cfg["peak_balance"] = max(cfg["initial_balance"], cfg["current_balance"])
            saved = save_account_config(cfg)
            rp = compute_dynamic_risk_profile(saved)
            send_telegram_text(bot_token, chat_id, _format_profile_confirmation(rp))
            _trigger_async_scan()
        elif cmd == "/set":
            send_telegram_text(
                bot_token,
                chat_id,
                "أرسل الأمر متبوعاً برصيد اليوم ثم الهدف اليومي، مثال:\n/set 5000 80\nأو لبدء حساب جديد:\n/set 5000 80 5000",
            )
        elif cmd == "/balance" and len(parts) >= 2:
            cfg["current_balance"] = float(parts[1].replace("$", "").replace(",", ""))
            saved = save_account_config(cfg)
            rp = compute_dynamic_risk_profile(saved)
            send_telegram_text(bot_token, chat_id, _format_profile_confirmation(rp))
            _trigger_async_scan()
        elif cmd == "/balance":
            send_telegram_text(bot_token, chat_id, "أرسل رصيد اليوم بعد الأمر، مثال:\n/balance 4850")
        elif cmd == "/target" and len(parts) >= 2:
            cfg["daily_profit_target"] = float(parts[1].replace("$", "").replace(",", ""))
            saved = save_account_config(cfg)
            rp = compute_dynamic_risk_profile(saved)
            send_telegram_text(bot_token, chat_id, _format_profile_confirmation(rp))
            _trigger_async_scan()
        elif cmd == "/target":
            send_telegram_text(bot_token, chat_id, "أرسل هدف الربح اليومي بعد الأمر، مثال:\n/target 80")
        elif cmd == "/mode" and len(parts) >= 2:
            m = parts[1].lower()
            if m in ("nitro", "1step", "1-step", "ftm_nitro"):
                cfg["account_mode"] = "FTM_NITRO"
                cfg["initial_balance"] = 5000.0
                if cfg["current_balance"] < 3500.0:
                    cfg["current_balance"] = 5000.0
                cfg["peak_balance"] = max(5000.0, cfg["current_balance"])
                cfg["daily_profit_target"] = 80.0
            elif m in ("alpha", "alpha_direct", "direct"):
                cfg["account_mode"] = "ALPHA_DIRECT"
                cfg["initial_balance"] = 2500.0
                if cfg["current_balance"] > 3500.0:
                    cfg["current_balance"] = 2500.0
                cfg["peak_balance"] = max(2500.0, cfg["current_balance"])
                cfg["daily_profit_target"] = 15.0
            elif m in ("funded", "ftm_funded"):
                cfg["account_mode"] = "FTM_FUNDED"
                cfg["initial_balance"] = 5000.0
                if cfg["current_balance"] < 3500.0:
                    cfg["current_balance"] = 5000.0
                cfg["peak_balance"] = max(5000.0, cfg["current_balance"])
                cfg["daily_profit_target"] = 80.0
            else:
                cfg["account_mode"] = "FTM_EVAL"
                cfg["initial_balance"] = 5000.0
                if cfg["current_balance"] < 3500.0:
                    cfg["current_balance"] = 5000.0
                cfg["peak_balance"] = max(5000.0, cfg["current_balance"])
                cfg["daily_profit_target"] = 80.0
            saved = save_account_config(cfg)
            rp = compute_dynamic_risk_profile(saved)
            send_telegram_text(bot_token, chat_id, _format_profile_confirmation(rp))
            _trigger_async_scan()
        elif cmd == "/mode":
            send_telegram_text(
                bot_token,
                chat_id,
                "اختر نوع الحساب:\n/mode nitro (1-Step Nitro $5K — 6% Trailing)\n/mode alpha (Alpha Direct $2.5K)\n/mode ftm (2-Step Plus $5K)\n/mode funded (FTM ممول Shield)",
            )
        elif cmd == "/scan":
            send_telegram_text(bot_token, chat_id, "جاري فحص الأسواق الـ 9 عبر الوكلاء الأربعة...")
            _safe_evaluate(dry_run=True, send_brief_now=True)
        elif cmd == "/status":
            rp = compute_dynamic_risk_profile(cfg)
            today_key = datetime.datetime.now(ALGIERS_TZ).date().isoformat()
            st = load_state(today_key)
            msg = (
                _format_profile_confirmation(rp)
                + f"\n\nToday Stats: Alerts {st['alerts_today']}/5 | Losses {st['losses_today']}/2 | Realized PnL: ${st['realized_pnl']:+.2f}"
            )
            send_telegram_text(bot_token, chat_id, msg)
        elif cmd == "/help":
            help_txt = (
                "قائمة أوامر الوكلاء الأربعة (1-Step Nitro):\n"
                "/menu -> القائمة الرئيسية بالأزرار\n"
                "/set 5000 80 -> ضبط الرصيد ($5000) والهدف اليومي (+$80)\n"
                "/balance 5150 -> تحديث الرصيد (يتتبع القمة والتراجع المتحرك 6% تلقائياً)\n"
                "/target 80 -> تحديث الهدف اليومي (سقف أمان 50% استمرارية <= $200)\n"
                "/mode nitro -> تحدي FTM 1-Step Nitro ($5K — 6% متحرك يُقفل عند +6%)\n"
                "/mode alpha -> حساب Alpha Direct ($2.5K <= $10)\n"
                "/mode ftm -> تحدي FTM 2-Step Plus ($5K)\n"
                "/mode funded -> حساب FTM ممول (Shield <= $38)\n"
                "/status -> حالة الحساب، الخط الأحمر، وخطط اللوت النشطة\n"
                "/scan -> فحص فوري للأسواق الـ 9"
            )
            send_telegram_text(bot_token, chat_id, help_txt)
    except Exception as exc:
        send_telegram_text(bot_token, chat_id, f"خطأ في صيغة الأمر: {exc}\nمثال صحيح: /set 4800 80")


def check_entry_price_reminders(dry_run: bool = False) -> list[dict]:
    """Check pending approved signals against live market prices and send instant '<MARKET> <DIR> — NOW' alert on touch."""
    now_alg = datetime.datetime.now(ALGIERS_TZ)
    today_key = now_alg.date().isoformat()
    state = load_state(today_key)
    now_ts = time.time()

    pending = [
        s for s in state.get("active_signals", [])
        if not s.get("resolved")
        and not s.get("entry_alert_sent")
        and s.get("entry_watch_until", 0) > now_ts
        and now_ts >= s.get("created_ts", 0) + 12.0
    ]
    if not pending:
        return []

    bot_token, chat_id = load_telegram_credentials()
    triggered: list[dict] = []
    mark_done_ids: set[str] = set()

    for sig in pending:
        sym = sig["symbol"]
        spec = MARKET_SPECS.get(sym)
        if not spec:
            continue
        live_px, src = fetch_live_price(sym)
        if live_px is None:
            continue

        digits = spec["digits"]
        entry = float(sig["entry"])
        sl = float(sig["sl"])
        tp1 = float(sig.get("tp1", sig["tp"]))
        sl_dist = float(sig.get("sl_dist", abs(entry - sl)))
        tol = max(sl_dist * 0.12, (10 ** (-digits)) * 2.0)
        d = sig["dir"]
        sig_id = sig.get("sig_id") or f"{sym}_{entry}"

        # Cancel silently if price already hit SL or TP1 before entry touch
        if (d == "BUY" and (live_px <= sl or live_px >= tp1)) or (d == "SELL" and (live_px >= sl or live_px <= tp1)):
            mark_done_ids.add(sig_id)
            continue

        touched = (d == "BUY" and live_px <= entry + tol) or (d == "SELL" and live_px >= entry - tol)
        if not touched:
            continue

        now_msg = (
            f"{sym} {d} — NOW ✅\n"
            f"at {entry:.{digits}f} (Live: {live_px:.{digits}f})"
        )
        if not dry_run and bot_token and chat_id:
            send_telegram_text(bot_token, chat_id, now_msg)
        mark_done_ids.add(sig_id)
        triggered.append({"sig_id": sig_id, "symbol": sym, "dir": d, "entry": entry, "live": live_px, "src": src, "msg": now_msg})

    if mark_done_ids:
        with _STATE_LOCK:
            if os.path.exists(STATE_PATH):
                try:
                    with open(STATE_PATH, "r", encoding="utf-8") as fh:
                        disk = json.load(fh)
                    if disk.get("day_key") == today_key:
                        for s in disk.get("active_signals", []):
                            sid = s.get("sig_id") or f"{s.get('symbol')}_{s.get('entry')}"
                            if sid in mark_done_ids:
                                s["entry_alert_sent"] = True
                        tmp_path = STATE_PATH + ".tmp"
                        with open(tmp_path, "w", encoding="utf-8") as fh:
                            json.dump(disk, fh, indent=2)
                        os.replace(tmp_path, STATE_PATH)
                except Exception:
                    pass
    return triggered


def _start_entry_price_watcher() -> None:
    """Background 15-second real-time price watcher for pending entry 'NOW' reminders (zero API calls when idle)."""
    global _ENTRY_WATCHER_STARTED
    if _ENTRY_WATCHER_STARTED:
        return
    _ENTRY_WATCHER_STARTED = True

    def _watch() -> None:
        while True:
            try:
                check_entry_price_reminders(dry_run=False)
            except Exception as exc:
                print(f"[EntryWatcher error] {exc}")
            time.sleep(15)

    threading.Thread(target=_watch, daemon=True).start()


def _start_telegram_command_poller() -> None:
    """Background thread registering '/' command menu and polling commands/buttons from authorized user."""
    global _TG_POLLER_STARTED
    if _TG_POLLER_STARTED:
        return
    bot_token, auth_chat_id = load_telegram_credentials()
    if not bot_token or not auth_chat_id:
        return
    _TG_POLLER_STARTED = True
    _register_telegram_commands(bot_token)

    def _poll() -> None:
        offset = 0
        try:
            url0 = f"https://api.telegram.org/bot{bot_token}/getUpdates?timeout=1"
            with urllib.request.urlopen(url0, timeout=8) as r0:
                d0 = json.loads(r0.read().decode("utf-8"))
            if d0.get("ok") and d0.get("result"):
                offset = d0["result"][-1]["update_id"] + 1
        except Exception:
            pass

        cb_map = {
            "cmd_status": "/status",
            "cmd_scan": "/scan",
            "cmd_help": "/help",
            "mode_nitro": "/mode nitro",
            "mode_ftm": "/mode ftm",
            "mode_funded": "/mode funded",
            "mode_alpha": "/mode alpha",
        }
        while True:
            try:
                url = f"https://api.telegram.org/bot{bot_token}/getUpdates?timeout=25&offset={offset}"
                with urllib.request.urlopen(url, timeout=35) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    for upd in data.get("result", []):
                        offset = upd["update_id"] + 1
                        if "callback_query" in upd:
                            cq = upd["callback_query"]
                            cid = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
                            cb_data = str(cq.get("data", ""))
                            try:
                                _tg_api_post(bot_token, "answerCallbackQuery", {"callback_query_id": cq["id"]})
                            except Exception:
                                pass
                            if cid == str(auth_chat_id) and cb_data in cb_map:
                                _handle_telegram_command(cb_map[cb_data], bot_token, auth_chat_id)
                        elif "message" in upd:
                            msg = upd.get("message") or {}
                            cid = str((msg.get("chat") or {}).get("id", ""))
                            txt = str(msg.get("text", "")).strip()
                            if cid == str(auth_chat_id) and txt.startswith("/"):
                                _handle_telegram_command(txt, bot_token, auth_chat_id)
            except Exception:
                time.sleep(5)

    threading.Thread(target=_poll, daemon=True).start()


def _render_dashboard_html(st: dict | None) -> str:
    """Render a Multi-Agent Control Room HTML dashboard with live Balance & Daily Profit Target controls."""
    cfg = load_account_config()
    rp = compute_dynamic_risk_profile(cfg)
    mode = rp["account_mode"]
    form_html = (
        "<form method='POST' action='/config' style='background:#161d2b;border:1px solid #2d3e58;padding:14px;border-radius:8px;margin:14px 0;display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;'>"
        f"<div><label>Account Mode</label><br><select name='account_mode' style='padding:6px;background:#0e121a;color:#fff;border:1px solid #38bdf8;'>"
        f"<option value='FTM_NITRO' {'selected' if mode=='FTM_NITRO' else ''}>FTM 1-Step Nitro ($5K — 6% Trailing)</option>"
        f"<option value='ALPHA_DIRECT' {'selected' if mode=='ALPHA_DIRECT' else ''}>Alpha Direct ($2.5K)</option>"
        f"<option value='FTM_EVAL' {'selected' if mode=='FTM_EVAL' else ''}>FTM 2-Step Plus ($5K)</option>"
        f"<option value='FTM_FUNDED' {'selected' if mode=='FTM_FUNDED' else ''}>FTM Funded ($5K Shield 1%)</option>"
        "</select></div>"
        f"<div><label>Initial Size ($)</label><br><input name='initial_balance' type='number' step='1' value='{rp['initial_balance']:.0f}' style='width:95px;padding:6px;background:#0e121a;color:#fff;border:1px solid #2d3e58;'></div>"
        f"<div><label>Today Balance ($)</label><br><input name='current_balance' type='number' step='0.01' value='{rp['current_balance']:.2f}' style='width:110px;padding:6px;background:#0e121a;color:#fff;border:1px solid #38bdf8;'></div>"
        f"<div><label>Peak Balance ($)</label><br><input name='peak_balance' type='number' step='0.01' value='{rp['peak_balance']:.2f}' style='width:105px;padding:6px;background:#0e121a;color:#fff;border:1px solid #2d3e58;'></div>"
        f"<div><label>Daily Profit Target ($)</label><br><input name='daily_profit_target' type='number' step='1' value='{rp['daily_profit_target']:.0f}' style='width:110px;padding:6px;background:#0e121a;color:#fff;border:1px solid #38bdf8;'></div>"
        "<div><button type='submit' style='padding:7px 14px;background:#38bdf8;color:#0e121a;font-weight:bold;border:none;border-radius:4px;cursor:pointer;'>Save & Update 4 Agents</button></div>"
        f"<div style='width:100%;font-size:12px;color:#93c5fd;'>"
        f"<b>Active Zone:</b> {rp['zone']} | <b>Floor:</b> ${rp['static_floor']:,.0f} (Cushion ${rp['drawdown_cushion']:,.0f}) | "
        f"<b>Daily Stop:</b> -${rp['daily_loss_stop']:.0f} | <b>Agent 4 Dynamic Plans:</b> A=${rp['tier_a_risk']:.0f} / A+=${rp['tier_ap_risk']:.0f} / A++=${rp['tier_app_risk']:.0f} "
        f"| <i>Telegram: /set {rp['current_balance']:.0f} {rp['daily_profit_target']:.0f}</i></div>"
        "</form>"
    )

    if not st:
        body = "<p>Multi-Agent System warming up... Refresh or call <a href='/scan'>/scan</a>.</p>"
    else:
        rows_html = []
        for sym, a in st.get("agents", {}).items():
            if a.get("error"):
                rows_html.append(f"<tr><td><b>{a.get('agent', sym)}</b></td><td colspan='4'>Error: {a['error']}</td></tr>")
            else:
                tot = a.get("total_strategies", 59 if sym == "XAUUSD" else 38)
                rows_html.append(
                    f"<tr><td><b>{sym}</b> ({a['close_price']})</td>"
                    f"<td>{a.get('agent1_market_watcher', '-')}</td>"
                    f"<td>B {a['buy_votes']}/{tot} | S {a['sell_votes']}/{tot}<br><small>{a.get('agent2_strategy_scout', '-')}</small></td>"
                    f"<td><small>{a.get('agent3_cautious_risk', '-')}</small></td>"
                    f"<td><b>{a.get('agent4_chief_expert', a.get('manager_decision', 'WAIT'))}</b></td></tr>"
                )
        body = (
            f"<p><b>Algiers Time (GMT+1):</b> {st['now_algiers']} | "
            f"<b>News:</b> {st['news_status']} | "
            f"<b>Alerts:</b> {st['alerts_today']}/5 | <b>Losses:</b> {st['losses_today']}/2 | "
            f"<b>Today PnL:</b> ${st['realized_pnl']:+.2f} / Target +${rp['daily_profit_target']:.0f}</p>"
            f"<table><tr><th>Market</th><th>Agent 1: MarketWatcher</th><th>Agent 2: StrategyScout</th><th>Agent 3: CautiousRisk</th><th>Agent 4: ChiefExpert</th></tr>"
            f"{''.join(rows_html)}</table>"
        )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>4-Agent Institutional Trading Desk (9 Markets | 4 Sessions)</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#0e121a;color:#e5e7eb;padding:24px;max-width:1280px;margin:auto;}"
        "table{width:100%;border-collapse:collapse;margin:16px 0;}th,td{border:1px solid #2d3e58;padding:8px;text-align:left;font-size:12px;vertical-align:top;}"
        "th{background:#161d2b;color:#38bdf8;}a{color:#38bdf8;}label{font-size:12px;color:#cbd5e1;}</style></head><body>"
        "<h2>4-Agent Institutional Desk: 1.MarketWatcher → 2.StrategyScout → 3.CautiousRisk → 4.ChiefExpert</h2>"
        "<p>9 Markets (363 Strategies: Liquidity Sweep + Orderflow + Market Structure) | Asia + London + US AM + US PM + BTC 24/7 | Dynamic Balance & Target Engine</p>"
        f"{form_html}{body}"
        "<p><a href='/scan'>Trigger /scan</a> | <a href='/scan-sync'>Sync /scan-sync</a> | "
        "<a href='/config'>JSON /config</a> | <a href='/test-telegram'>Send Telegram Briefing</a> | <a href='/health'>/health</a></p>"
        "</body></html>"
    )


def run_web_server(strict_mode: bool = False) -> None:
    """Run fast non-blocking HTTP server + 24/7 multi-market scanner + Telegram command listener for Render."""
    port = int(os.environ.get("PORT", "10000"))

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            """Support UptimeRobot/healthcheck HTTP HEAD requests with 200 OK (fixes 501 Not Implemented)."""
            path = self.path.split("?", 1)[0]
            if path in ("/scan", "/"):
                _trigger_async_scan(strict_mode=strict_mode)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/config":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw_body = self.rfile.read(length).decode("utf-8")
                    ctype = self.headers.get("Content-Type", "")
                    if "application/json" in ctype:
                        data = json.loads(raw_body)
                    else:
                        parsed = urllib.parse.parse_qs(raw_body)
                        data = {k: v[0] for k, v in parsed.items() if v}
                    cur = load_account_config()
                    cur.update(data)
                    saved = save_account_config(cur)
                    rp = compute_dynamic_risk_profile(saved)
                    tok, cid = load_telegram_credentials()
                    if tok and cid:
                        send_telegram_text(tok, cid, _format_profile_confirmation(rp))
                    _trigger_async_scan(strict_mode=strict_mode)
                    if "application/json" in ctype:
                        payload = json.dumps({"status": "ok", "profile": rp}, indent=2).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(payload)
                    else:
                        self.send_response(303)
                        self.send_header("Location", "/")
                        self.end_headers()
                except Exception as exc:
                    payload = json.dumps({"error": str(exc)}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                payload = json.dumps({"status": "ok", "service": "multi-market-london-retest"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            elif path == "/config":
                rp = compute_dynamic_risk_profile(load_account_config())
                payload = json.dumps(rp, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            elif path == "/scan":
                started = _trigger_async_scan(strict_mode=strict_mode)
                resp_obj = {"status": "ok", "scan_triggered": started, "last_snapshot": _LAST_STATUS}
                payload = json.dumps(resp_obj, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            elif path == "/scan-sync":
                try:
                    res = _safe_evaluate(strict_mode=strict_mode)
                    payload = json.dumps(res, indent=2).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as exc:
                    payload = json.dumps({"error": str(exc)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
            elif path == "/test-telegram":
                try:
                    res = _safe_evaluate(strict_mode=strict_mode, dry_run=True, send_brief_now=True)
                    payload = json.dumps({"telegram_briefing_sent": True, "snapshot": res}, indent=2).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception as exc:
                    payload = json.dumps({"error": str(exc)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
            else:
                if _LAST_STATUS is None:
                    _trigger_async_scan(strict_mode=strict_mode)
                html = _render_dashboard_html(_LAST_STATUS).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)

        def log_message(self, format: str, *args) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    _trigger_async_scan(strict_mode=strict_mode)
    threading.Thread(target=run_daemon, args=(strict_mode,), daemon=True).start()
    _start_telegram_command_poller()
    _start_entry_price_watcher()
    print(f"Render Multi-Market Web Scanner + Telegram Listener + Entry NOW Watcher listening on 0.0.0.0:{port}")
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-Market London Retest 24/7 Cloud Scanner")
    parser.add_argument("--once", action="store_true", help="Evaluate all 5 markets once and exit")
    parser.add_argument("--session-loop", action="store_true", help="Run continuously through 12:05 Algiers Time")
    parser.add_argument("--daemon", action="store_true", help="Run 24/7 continuously")
    parser.add_argument("--web", action="store_true", help="Run HTTP server + 24/7 scanner thread (Render)")
    parser.add_argument("--strict", action="store_true", help="Keep strict mode flag")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without sending Telegram messages")
    parser.add_argument("--send-brief", action="store_true", help="Send a live 5-market briefing to Telegram now")
    parser.add_argument("--status-report", action="store_true", help="Print JSON diagnostic snapshot")
    args = parser.parse_args()

    if args.web:
        run_web_server(strict_mode=args.strict)
    elif args.session_loop:
        run_session_loop(strict_mode=args.strict)
    elif args.daemon:
        run_daemon(strict_mode=args.strict)
    else:
        _safe_evaluate(
            strict_mode=args.strict,
            dry_run=args.dry_run,
            status_report=args.status_report or args.once,
            send_brief_now=args.send_brief,
        )


if __name__ == "__main__":
    main()
