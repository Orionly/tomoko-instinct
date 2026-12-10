# Decoupled PriceEngine - Autonomous Market Data & Finnhub WebSocket
#
# Real-Time Spot / Ticks: Finnhub WebSocket (OANDA:EUR_USD, etc.)
# Historical Candle Bars: yfinance (H4, H1, M15, D1, W1) with background cache
# Completely decoupled from MetaTrader 5 (MT5).

import os
import time
import json
import math
import asyncio
import logging
import threading
import urllib.request
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional
import pickle
import pandas as pd
import numpy as np
import websockets
import yfinance as yf

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

MT5_TF_MAP = {}
if mt5 is not None:
    MT5_TF_MAP = {
        "M15": mt5.TIMEFRAME_M15,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
        "W1": mt5.TIMEFRAME_W1,
    }

import config
from core.telemetry_bus import emit_flow, STATE_LIVE, STATE_CACHED, STATE_FALLBACK, STATE_ERROR

log = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANDLES_CACHE_FILE = os.path.join(ROOT, "logs", "candles_cache.pkl")

FINNHUB_WS_URL = "wss://ws.finnhub.io"

SYMBOLS_MAP = {
    "EURUSD": "OANDA:EUR_USD",
    "GBPUSD": "OANDA:GBP_USD",
    "USDJPY": "OANDA:USD_JPY",
    "GBPJPY": "OANDA:GBP_JPY",
    "EURJPY": "OANDA:EUR_JPY",
    "EURGBP": "OANDA:EUR_GBP",
    # Note: XAUUSD is exclusively powered by TradingView Spot Oracle for live bid/ask matching TradingView
}

REVERSE_MAP = {v: k for k, v in SYMBOLS_MAP.items()}

YF_MAP = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "GBPJPY": "GBPJPY=X",
    "EURJPY": "EURJPY=X",
    "EURGBP": "EURGBP=X",
    "XAUUSD": "GC=F",  # COMEX Gold Futures (continuous contract, institutional XAUUSD proxy)
}

POINTS_MAP = {
    "EURUSD": 0.00001,
    "GBPUSD": 0.00001,
    "USDJPY": 0.001,
    "GBPJPY": 0.001,
    "EURJPY": 0.001,
    "EURGBP": 0.00001,
    "XAUUSD": 0.01,
}

DEFAULT_SPREADS = {
    "EURUSD": 12,
    "GBPUSD": 15,
    "USDJPY": 14,
    "GBPJPY": 22,
    "EURJPY": 18,
    "EURGBP": 16,
    "XAUUSD": 25,
}

CURRENCY_MAP = {
    "EURUSD": ["EUR", "USD"],
    "GBPUSD": ["GBP", "USD"],
    "USDJPY": ["USD", "JPY"],
    "GBPJPY": ["GBP", "JPY"],
    "EURJPY": ["EUR", "JPY"],
    "EURGBP": ["EUR", "GBP"],
    "XAUUSD": ["XAU", "USD"],
}


def _fetch_tradingview_spot() -> Dict[str, Dict]:
    """
    Queries TradingView public CFD and Forex scanner endpoints.
    Delivers identical institutional quotes to the TradingView desktop/web terminal
    without API keys or monthly quotas.
    """
    headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
    results = {}
    # 1. Gold CFD scan
    try:
        req_cfd = urllib.request.Request(
            "https://scanner.tradingview.com/cfd/scan",
            data=json.dumps({
                "symbols": {"tickers": ["OANDA:XAUUSD", "TVC:GOLD"]},
                "columns": ["close", "bid", "ask"]
            }).encode(),
            headers=headers
        )
        with urllib.request.urlopen(req_cfd, timeout=3.0) as resp:
            d = json.loads(resp.read().decode())
            items = d.get("data", [])
            if items:
                gold_item = next((x for x in items if x.get("s") == "OANDA:XAUUSD"), items[0])
                c, b, a = gold_item.get("d", [0, 0, 0])
                c = float(c or 0)
                b = float(b or 0)
                a = float(a or 0)
                # Guard against stale scanner bid/ask diverging from live close (e.g. frozen metadata)
                bid_ask_valid = (b > 0 and a > 0 and (c <= 0 or abs(((b + a) / 2.0) - c) <= 2.0))
                if bid_ask_valid:
                    mid = round((b + a) / 2.0, 2)
                    bid = b
                    ask = a
                elif c > 0:
                    mid = round(c, 2)
                    bid = round(mid - 0.25, 2)
                    ask = round(mid + 0.25, 2)
                else:
                    mid = 0.0

                if mid > 0:
                    spread_pts = max(1, int(round((ask - bid) / 0.01)))
                    results["XAUUSD"] = {
                        "price": float(mid),
                        "bid": float(bid),
                        "ask": float(ask),
                        "spread": spread_pts,
                        "point": 0.01,
                        "source": "tradingview_oracle",
                    }
    except Exception as e:
        log.debug("[PriceEngine] TV CFD gold note: %s", e)

    # 2. Forex scan
    try:
        fx_map = {
            "OANDA:EURUSD": "EURUSD",
            "OANDA:GBPUSD": "GBPUSD",
            "OANDA:USDJPY": "USDJPY",
            "OANDA:GBPJPY": "GBPJPY",
            "OANDA:EURJPY": "EURJPY",
            "OANDA:EURGBP": "EURGBP",
        }
        req_fx = urllib.request.Request(
            "https://scanner.tradingview.com/forex/scan",
            data=json.dumps({
                "symbols": {"tickers": list(fx_map.keys())},
                "columns": ["close", "bid", "ask"]
            }).encode(),
            headers=headers
        )
        with urllib.request.urlopen(req_fx, timeout=3.0) as resp:
            d = json.loads(resp.read().decode())
            for item in d.get("data", []):
                sym = item.get("s")
                pair = fx_map.get(sym)
                if pair:
                    c, b, a = item.get("d", [0, 0, 0])
                    c = float(c or 0)
                    b = float(b or 0)
                    a = float(a or 0)
                    digits = 3 if "JPY" in pair else 5
                    pt = POINTS_MAP.get(pair, 0.00001)
                    sp = DEFAULT_SPREADS.get(pair, 15)
                    tol = 0.20 if "JPY" in pair else 0.0020
                    bid_ask_valid = (b > 0 and a > 0 and (c <= 0 or abs(((b + a) / 2.0) - c) <= tol))
                    if bid_ask_valid:
                        mid = round((b + a) / 2.0, digits)
                        bid = b
                        ask = a
                    elif c > 0:
                        mid = round(c, digits)
                        bid = round(mid - (sp * pt) / 2.0, digits)
                        ask = round(mid + (sp * pt) / 2.0, digits)
                    else:
                        mid = 0.0

                    if mid > 0:
                        results[pair] = {
                            "price": float(mid),
                            "bid": float(bid),
                            "ask": float(ask),
                            "spread": sp,
                            "point": pt,
                            "source": "tradingview_oracle",
                        }
    except Exception as e:
        log.debug("[PriceEngine] TV Forex note: %s", e)

    return results


def _fetch_gold_spot() -> Optional[Dict]:
    """
    Tier-2 Fallback: Fetches live COMEX Gold Futures (GC=F) from Yahoo Finance,
    with secondary crypto bullion fallback if offline.
    """
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1m&range=1d"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            d = json.loads(resp.read().decode())
            meta = d["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
            if price > 0:
                return {
                    "price": price,
                    "bid": round(price - 0.25, 2),
                    "ask": round(price + 0.25, 2),
                    "spread": 25,
                    "point": 0.01,
                    "source": "yf_gold_futures",
                }
    except Exception as e:
        log.debug("[PriceEngine] Yahoo GC=F gold fetch note: %s", e)

    try:
        url = "https://api.kraken.com/0/public/Ticker?pair=PAXGUSD"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            d = json.loads(resp.read().decode())
            res = d.get("result", {}).get("PAXGUSD", {})
            if res:
                bid = float(res["b"][0])
                ask = float(res["a"][0])
                mid = round((bid + ask) / 2.0, 2)
                spread_pts = max(1, int(round((ask - bid) / 0.01)))
                return {
                    "price": mid,
                    "bid": bid,
                    "ask": ask,
                    "spread": spread_pts,
                    "point": 0.01,
                    "source": "kraken_spot",
                }
    except Exception as e:
        log.debug("[PriceEngine] Kraken gold fetch note: %s", e)

    try:
        url = "https://api.exchange.coinbase.com/products/PAXG-USD/ticker"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            d = json.loads(resp.read().decode())
            bid = float(d["bid"])
            ask = float(d["ask"])
            mid = round((bid + ask) / 2.0, 2)
            spread_pts = max(1, int(round((ask - bid) / 0.01)))
            return {
                "price": mid,
                "bid": bid,
                "ask": ask,
                "spread": spread_pts,
                "point": 0.01,
                "source": "coinbase_spot",
            }
    except Exception as e:
        log.debug("[PriceEngine] Coinbase gold fetch note: %s", e)

    try:
        url = "https://query1.finance.yahoo.com/v8/finance/chart/PAXG-USD?interval=1m&range=1d"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            d = json.loads(resp.read().decode())
            meta = d["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
            return {
                "price": price,
                "bid": round(price - 0.25, 2),
                "ask": round(price + 0.25, 2),
                "spread": 25,
                "point": 0.01,
                "source": "yf_paxg_spot",
            }
    except Exception as e:
        log.debug("[PriceEngine] Yahoo PAXG-USD fetch note: %s", e)

    return None


def _fetch_forex_spot(pair: str, yf_sym: str) -> Optional[Dict]:
    """Tier-2 Fallback: Fetches live interbank Forex spot price from Yahoo Finance v8 chart."""
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?interval=1m&range=1d"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            d = json.loads(resp.read().decode())
            meta = d["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
            point = POINTS_MAP.get(pair, 0.00001)
            spread_pts = DEFAULT_SPREADS.get(pair, 15)
            half_spread = (spread_pts * point) / 2.0
            digits = 3 if "JPY" in pair else 5
            bid = round(price - half_spread, digits)
            ask = round(price + half_spread, digits)
            return {
                "price": price,
                "bid": bid,
                "ask": ask,
                "spread": spread_pts,
                "point": point,
                "source": "interbank_spot",
            }
    except Exception as e:
        log.debug("[PriceEngine] Forex spot fetch %s note: %s", pair, e)
        return None


class PriceEngine:
    """
    Autonomous Price & Rates Engine.
    Uses Multi-Source Spot Oracle for live ticks and yfinance for historical OHLCV bars.
    """

    def __init__(self, api_key: str = None):
        self.api_key = api_key or getattr(config, "FINNHUB_API_KEY", "")
        self.latest_prices: Dict[str, Dict] = {}
        self.candles_cache: Dict[str, Dict[str, pd.DataFrame]] = {}
        self.last_candle_update: Dict[str, float] = {}
        self._pair_basis_offsets: Dict[str, float] = {}
        self._pair_basis_dates: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.connected = False
        self._xau_basis_offset: Optional[float] = None
        self._xau_basis_offset_date: Optional[str] = None

        # Multi-broker MT5 state
        self.active_broker: Optional[str] = None
        self._mt5_symbol_map: Dict[str, str] = {}
        self._broker_offset_sec: int = 0

        # 1. Connect to Primary MT5 (HFM) or Secondary Failover (VT Markets)
        self._init_mt5_bridge()

        # 2. Pre-seed live spot prices from MT5 or TradingView oracle immediately
        try:
            self.poll_spot_oracle_all()
        except Exception as e:
            log.debug("[PriceEngine] Initial spot poll note: %s", e)

        # 3. Pre-seed initial prices and historical bars
        self._seed_initial_data()

        # Start background threads:
        # 1. Multi-Source Spot Oracle loop (runs every 5s, quota-free)
        self._spot_thread = threading.Thread(target=self._spot_oracle_loop, daemon=True, name="spot-oracle")
        self._spot_thread.start()

        # 2. Finnhub WebSocket stream (optional supplementary)
        if self.api_key:
            self._ws_thread = threading.Thread(target=self._start_ws_loop, daemon=True, name="finnhub-ws")
            self._ws_thread.start()

        # 3. Periodic candle refresher (every 60s)
        self._candle_thread = threading.Thread(target=self._candle_refresh_loop, daemon=True, name="candle-refresher")
        self._candle_thread.start()

    @staticmethod
    def _is_market_open_utc(now_dt: Optional[datetime] = None) -> bool:
        dt = now_dt or datetime.now(timezone.utc)
        wd = dt.weekday()  # Mon=0 .. Sun=6
        if wd == 5:
            return False
        if wd == 4 and dt.hour >= 22:
            return False
        if wd == 6 and dt.hour < 22:
            return False
        return True

    def _count_fresh_mt5_pairs(self, max_age_sec: int = 14400) -> int:
        """Count how many pairs in config.PAIRS have an up-to-date M15 bar on the active MT5 terminal."""
        if mt5 is None or not self._mt5_symbol_map:
            return 0
        now_utc_ts = time.time()
        fresh = 0
        for p, bsym in self._mt5_symbol_map.items():
            try:
                r = mt5.copy_rates_from_pos(bsym, mt5.TIMEFRAME_M15, 0, 1)
                if r is not None and len(r) > 0:
                    bar_utc_ts = float(r[-1]["time"]) - self._broker_offset_sec
                    if (now_utc_ts - bar_utc_ts) <= max_age_sec:
                        fresh += 1
            except Exception:
                continue
        return fresh

    def _init_mt5_bridge(self) -> bool:
        """Connects to Primary MT5 (HFM) or Failover MT5 (VT Markets) with ping + bar-freshness check."""
        if mt5 is None or not getattr(config, "ENABLE_MT5", True):
            return False

        market_open = self._is_market_open_utc()

        # 1. Fast attach to currently running terminal (<500ms)
        try:
            if mt5.initialize(timeout=3000):
                t_info = mt5.terminal_info()
                acc = mt5.account_info()
                ping = getattr(t_info, "ping_last", 0)
                is_conn = getattr(t_info, "connected", False)
                c_name = (getattr(t_info, "name", "") or getattr(acc, "company", "")).upper()
                broker_name = getattr(config, "MT5_SECONDARY_BROKER", "VT_MARKETS") if "VT" in c_name else getattr(config, "MT5_PRIMARY_BROKER", "HFM")

                if is_conn and ping < 1000000:
                    self.active_broker = broker_name
                    self._resolve_all_mt5_symbols()
                    self._compute_broker_offset()
                    fresh_cnt = self._count_fresh_mt5_pairs()
                    # Only stay attached immediately if all pairs are mapped & bars are fresh (or market is closed)
                    if len(self._mt5_symbol_map) >= len(config.PAIRS) and (not market_open or fresh_cnt >= len(config.PAIRS)):
                        log.info("[PriceEngine] Attached to healthy running MT5: %s (Account: %s, Ping: %d us, Fresh: %d/%d)",
                                 self.active_broker, getattr(acc, 'login', '?'), ping, fresh_cnt, len(config.PAIRS))
                        self.connected = True
                        return True
                    log.warning("[PriceEngine] Attached MT5 %s has incomplete/stale bars (mapped=%d/%d, fresh=%d/%d). Checking failover...",
                                broker_name, len(self._mt5_symbol_map), len(config.PAIRS), fresh_cnt, len(config.PAIRS))
                else:
                    log.warning("[PriceEngine] Attached MT5 %s is degraded (connected=%s, ping=%d us). Attempting failover...",
                                broker_name, is_conn, ping)
        except Exception as e:
            log.debug("[PriceEngine] Running MT5 attach note: %s", e)

        # 2. Evaluate Primary first, then Secondary, keeping the healthiest terminal with freshest bars
        brokers = [
            (getattr(config, "MT5_PRIMARY_BROKER", "HFM"), getattr(config, "MT5_PRIMARY_PATH", r"C:\Program Files\HFM Metatrader 5\terminal64.exe")),
            (getattr(config, "MT5_SECONDARY_BROKER", "VT_MARKETS"), getattr(config, "MT5_SECONDARY_PATH", r"C:\Program Files\VT Markets (Pty) MT5 Terminal\terminal64.exe")),
        ]

        best_choice = None  # (score_tuple, name, path)
        for idx, (name, path) in enumerate(brokers):
            try:
                if os.path.isfile(path):
                    mt5.shutdown()
                    ok = mt5.initialize(path=path, timeout=5000)
                    if ok:
                        t_info = mt5.terminal_info()
                        acc = mt5.account_info()
                        ping = getattr(t_info, "ping_last", 0)
                        is_conn = getattr(t_info, "connected", False)
                        if is_conn and ping < 1000000:
                            self.active_broker = name
                            self._resolve_all_mt5_symbols()
                            self._compute_broker_offset()
                            fresh_cnt = self._count_fresh_mt5_pairs() if market_open else len(self._mt5_symbol_map)
                            score = (fresh_cnt, len(self._mt5_symbol_map), -idx, -ping)
                            log.info("[PriceEngine] Evaluated MT5 %s (Account: %s, Ping: %d us, Mapped: %d/%d, Fresh: %d/%d)",
                                     name, getattr(acc, 'login', '?'), ping, len(self._mt5_symbol_map), len(config.PAIRS), fresh_cnt, len(config.PAIRS))
                            if best_choice is None or score > best_choice[0]:
                                best_choice = (score, name, path)
                            # Short-circuit if primary already has all 7 pairs mapped and fresh
                            if fresh_cnt >= len(config.PAIRS) and len(self._mt5_symbol_map) >= len(config.PAIRS):
                                self.connected = True
                                return True
                        else:
                            log.warning("[PriceEngine] MT5 %s connection degraded (ping=%d us). Checking next candidate...", name, ping)
            except Exception as e:
                log.debug("[PriceEngine] MT5 launch error for %s: %s", name, e)

        if best_choice is not None:
            _, best_name, best_path = best_choice
            if self.active_broker != best_name:
                mt5.shutdown()
                mt5.initialize(path=best_path, timeout=5000)
                self.active_broker = best_name
                self._resolve_all_mt5_symbols()
                self._compute_broker_offset()
            self.connected = True
            return True

        self.active_broker = None
        return False

    def _resolve_all_mt5_symbols(self):
        """Resolves broker-specific symbol names for all 7 pairs (prefers freshest bar + live tick)."""
        if mt5 is None or not self.active_broker:
            return
        all_syms = set(s.name for s in (mt5.symbols_get() or []))
        self._mt5_symbol_map = {}
        for p in config.PAIRS:
            candidates = [p + "c", p + "-STDc", p + "-STD", p, p + ".crp", p + ".raw", p + ".pro", p + ".m"]
            valid_syms = [c for c in candidates if c in all_syms]
            best_sym = None
            best_score = None
            for idx, c in enumerate(valid_syms):
                mt5.symbol_select(c, True)
                t = mt5.symbol_info_tick(c)
                has_tick = 1 if (t and (t.bid > 0 or t.ask > 0)) else 0
                r = mt5.copy_rates_from_pos(c, mt5.TIMEFRAME_M15, 0, 1)
                bar_ts = int(r[-1]["time"]) if (r is not None and len(r) > 0) else 0
                score = (1 if bar_ts > 0 else 0, bar_ts, has_tick, -idx)
                if best_score is None or score > best_score:
                    best_score = score
                    best_sym = c
            if best_sym:
                self._mt5_symbol_map[p] = best_sym
                log.info("[PriceEngine] %s mapped to MT5 symbol: %s", p, best_sym)

    def _compute_broker_offset(self):
        """Computes offset between MT5 broker server time and true UTC.
        Standard retail MT5 brokers (HFM, VT Markets) operate on Eastern European Time (EET):
          - Winter (Nov - Mar): UTC+2 (7,200 sec)
          - Summer (Apr - Oct): UTC+3 (10,800 sec)
        """
        if mt5 is None or not self.active_broker:
            return
        # 1. Base standard EET broker offset
        now_dt = datetime.now(timezone.utc)
        is_summer = 4 <= now_dt.month <= 10
        base_offset = 10800 if is_summer else 7200

        # 2. Verify with live active tick if available and recent (< 600s)
        ref = self._mt5_symbol_map.get("XAUUSD") or self._mt5_symbol_map.get("EURUSD")
        if ref:
            t = mt5.symbol_info_tick(ref)
            if t and t.time > 0:
                diff = t.time - now_dt.timestamp()
                if abs(diff - base_offset) < 600:
                    diff_h = round(diff / 3600.0)
                    self._broker_offset_sec = int(diff_h * 3600)
                    log.info("[PriceEngine] Broker server UTC offset verified from live tick: %+.1f hours (%d sec)",
                             diff_h, self._broker_offset_sec)
                    return

        self._broker_offset_sec = base_offset
        log.info("[PriceEngine] Broker server UTC offset set to EET standard: %+.1f hours (%d sec)",
                 base_offset / 3600.0, self._broker_offset_sec)

    @staticmethod
    def _patch_live_bar_if_current(df: pd.DataFrame, tf_key: str, live_p: float):
        """Update the latest bar's close/high/low ONLY if that bar is current (never mutate stale bars)."""
        if df is None or df.empty or live_p <= 0:
            return
        tf_sec = {"M15": 900, "H1": 3600, "H4": 14400, "D1": 86400, "W1": 604800}.get(tf_key, 900)
        try:
            last_idx = df.index[-1]
            last_ts = float(last_idx.timestamp()) if hasattr(last_idx, "timestamp") else 0.0
            if last_ts <= 0 or (time.time() - last_ts) > (2 * tf_sec):
                return
        except Exception:
            return
        df.iloc[-1, df.columns.get_loc("close")] = live_p
        if live_p > df.iloc[-1]["high"]:
            df.iloc[-1, df.columns.get_loc("high")] = live_p
        if live_p < df.iloc[-1]["low"]:
            df.iloc[-1, df.columns.get_loc("low")] = live_p

    def _check_mt5_health(self):
        """Watchdog: verifies MT5 connection & bar freshness, fails over if degraded or stale."""
        if mt5 is None or not getattr(config, "ENABLE_MT5", True):
            return
        try:
            t_info = mt5.terminal_info() if self.active_broker else None
            is_connected = t_info is not None and getattr(t_info, "connected", False)
            ping = getattr(t_info, "ping_last", 10000000)
            stale_mt5 = self._is_market_open_utc() and self._count_fresh_mt5_pairs() < len(config.PAIRS)
            if not is_connected or ping >= 1000000 or stale_mt5:
                log.warning("[PriceEngine] MT5 %s degraded/stale (connected=%s, ping=%d us, stale=%s). Re-evaluating bridge...",
                            self.active_broker, is_connected, ping, stale_mt5)
                self._init_mt5_bridge()
        except Exception as e:
            log.debug("[PriceEngine] MT5 health check note: %s", e)

    def fetch_mt5_candles(self, symbol: str, timeframe: str, count: int = 1000) -> Optional[pd.DataFrame]:
        """Fetches authentic OHLCV bars directly from active MT5 terminal with indicator augmentation."""
        if mt5 is None or not self.active_broker:
            return None
        bsym = self._mt5_symbol_map.get(symbol)
        if not bsym:
            return None
        tf_key = timeframe.upper()
        mt5_tf = MT5_TF_MAP.get(tf_key)
        if mt5_tf is None:
            return None
        try:
            rates = mt5.copy_rates_from_pos(bsym, mt5_tf, 0, count)
            if rates is None or len(rates) == 0:
                return None
            df = pd.DataFrame(rates)
            # Normalize broker time to UTC timestamp
            df["time"] = pd.to_datetime(df["time"] - self._broker_offset_sec, unit="s")
            df.index = df["time"]
            df["volume"] = df["tick_volume"].astype(float)
            df = self._add_indicators(df)
            return df
        except Exception as e:
            log.debug("[PriceEngine] MT5 copy_rates error for %s (%s): %s", symbol, tf_key, e)
            return None

    def poll_spot_oracle_all(self):
        """Queries all 7 symbols prioritizing MT5 broker ticks, with TradingView/Yahoo fallback."""
        now_sec = time.time()
        updates = {}

        # 1. Tier 1: Try Native MT5 directly if active
        if mt5 is not None and self.active_broker:
            try:
                for pair in config.PAIRS:
                    bsym = self._mt5_symbol_map.get(pair)
                    if bsym:
                        tick = mt5.symbol_info_tick(bsym)
                        if tick and (tick.bid > 0 or tick.ask > 0):
                            s_info = mt5.symbol_info(bsym)
                            pt = s_info.point if s_info and s_info.point > 0 else 0.00001
                            digits = s_info.digits if s_info else (2 if "XAU" in pair else (3 if "JPY" in pair else 5))
                            bid = round(float(tick.bid), digits)
                            ask = round(float(tick.ask), digits)
                            mid = round((bid + ask) / 2.0, digits)
                            spread = max(1, int(round((ask - bid) / pt))) if pt > 0 else 15
                            updates[pair] = {
                                "price": mid,
                                "bid": bid,
                                "ask": ask,
                                "spread": spread,
                                "point": pt,
                                "time": now_sec,
                                "symbol": pair,
                                "broker_symbol": bsym,
                                "source": f"mt5_{self.active_broker.lower()}",
                            }
            except Exception as e:
                log.debug("[PriceEngine] MT5 tick poll error: %s", e)

        # 2. Tier 2: Try TradingView public scanner for any missing pairs
        missing = [p for p in config.PAIRS if p not in updates]
        if missing:
            try:
                tv_data = _fetch_tradingview_spot()
                for pair, data in tv_data.items():
                    if pair in missing:
                        data["time"] = now_sec
                        data["symbol"] = pair
                        updates[pair] = data
            except Exception as e:
                log.debug("[PriceEngine] TV scan attempt note: %s", e)

        # 3. Tier 3: Secondary web fallbacks for any still missing
        still_missing = [p for p in config.PAIRS if p not in updates]
        if still_missing:
            with ThreadPoolExecutor(max_workers=len(still_missing)) as executor:
                futures = {}
                for pair in still_missing:
                    if pair == "XAUUSD":
                        futures[executor.submit(_fetch_gold_spot)] = pair
                    else:
                        futures[executor.submit(_fetch_forex_spot, pair, YF_MAP.get(pair, pair + "=X"))] = pair

                for fut in as_completed(futures):
                    pair = futures[fut]
                    try:
                        res = fut.result()
                        if res:
                            res["time"] = now_sec
                            res["symbol"] = pair
                            updates[pair] = res
                    except Exception as ex:
                        log.debug("[PriceEngine] Spot fallback error for %s: %s", pair, ex)

        if updates:
            with self._lock:
                for p, data in updates.items():
                    self.latest_prices[p] = data
                    # Also dynamically update latest candle bar close in memory (only if bar is current)
                    for tf in ("M15", "H1"):
                        cached = self.candles_cache.get(p, {}).get(tf)
                        if cached is not None and not cached.empty:
                            self._patch_live_bar_if_current(cached, tf, data["price"])
                self.connected = True

            mt5_cnt = sum(1 for d in updates.values() if "mt5" in str(d.get("source", "")))
            tv_cnt = sum(1 for d in updates.values() if "tradingview" in str(d.get("source", "")))
            fb_cnt = len(updates) - mt5_cnt - tv_cnt
            lat_ms = (time.time() - now_sec) * 1000.0
            if mt5_cnt > 0:
                emit_flow("up.mt5_bridge", "eng.price_engine",
                          STATE_LIVE if mt5_cnt == len(config.PAIRS) else STATE_FALLBACK,
                          latency_ms=lat_ms, items=mt5_cnt,
                          detail=f"MT5 {self.active_broker} spot tick poll ({mt5_cnt}/{len(config.PAIRS)} pairs)")
            if tv_cnt > 0:
                emit_flow("up.tv_oracle", "eng.price_engine", STATE_LIVE,
                          latency_ms=lat_ms, items=tv_cnt,
                          detail=f"TradingView Spot Oracle updated {tv_cnt} pairs")
            if fb_cnt > 0:
                emit_flow("up.yfinance_bars", "eng.price_engine", STATE_FALLBACK,
                          latency_ms=lat_ms, items=fb_cnt,
                          detail=f"Tier-3 spot fallback used for {fb_cnt} pairs")
        else:
            emit_flow("up.mt5_bridge", "eng.price_engine", STATE_ERROR,
                      latency_ms=(time.time() - now_sec) * 1000.0, items=0,
                      detail="Spot poll returned 0/7 updates across MT5, TradingView, and Tier-3 fallbacks")

    def _spot_oracle_loop(self):
        """Refreshes spot prices every 5 seconds continuously with MT5 health watchdog."""
        try:
            self.poll_spot_oracle_all()
        except Exception as e:
            log.debug("[PriceEngine] Initial spot poll error: %s", e)

        while not self._stop_event.is_set():
            time.sleep(5)
            try:
                self._check_mt5_health()
                self.poll_spot_oracle_all()
            except Exception as e:
                log.debug("[PriceEngine] Spot oracle poll error: %s", e)

    def _load_disk_cache(self) -> bool:
        """Load candles and prices from disk cache for instant startup (<10ms)."""
        try:
            if os.path.isfile(CANDLES_CACHE_FILE):
                with open(CANDLES_CACHE_FILE, "rb") as f:
                    data = pickle.load(f)
                    self.candles_cache = data.get("candles", {})
                    self.latest_prices = data.get("prices", {})
                    if "offsets" in data:
                        self._pair_basis_offsets = data.get("offsets", {})
                    if "offset_dates" in data:
                        self._pair_basis_dates = data.get("offset_dates", {})
                    if self.candles_cache:
                        self.connected = True
                        log.info("[PriceEngine] Instantly loaded %d pairs from disk cache.", len(self.candles_cache))
                        return True
        except Exception as e:
            log.debug("[PriceEngine] Disk cache read note: %s", e)
        return False

    def _save_disk_cache(self):
        """Save current candles to disk cache."""
        try:
            os.makedirs(os.path.dirname(CANDLES_CACHE_FILE), exist_ok=True)
            with open(CANDLES_CACHE_FILE, "wb") as f:
                with self._lock:
                    pickle.dump({
                        "candles": self.candles_cache,
                        "prices": self.latest_prices,
                        "offsets": self._pair_basis_offsets,
                        "offset_dates": self._pair_basis_dates,
                        "timestamp": time.time(),
                    }, f)
        except Exception as e:
            log.debug("[PriceEngine] Disk cache write note: %s", e)

    def _seed_initial_data(self):
        """Load disk cache immediately for instant startup, then refresh in background."""
        has_cache = self._load_disk_cache()
        self.connected = True
        if not has_cache:
            try:
                log.info("[PriceEngine] No disk cache found. Fetching initial candles...")
                self.refresh_all_candles()
            except Exception as e:
                log.warning("[PriceEngine] Initial fetch warning: %s", e)
        else:
            # Refresh in background so startup is 100% instant
            threading.Thread(target=self.refresh_all_candles, daemon=True, name="bg-initial-refresh").start()

    def _start_ws_loop(self):
        """Runs the asyncio websocket event loop with automatic reconnect."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        while not self._stop_event.is_set():
            try:
                loop.run_until_complete(self._finnhub_ws_client())
            except Exception as e:
                log.debug("[PriceEngine] WS connection dropped: %s. Reconnecting in 5s...", e)
                time.sleep(5)

    async def _finnhub_ws_client(self):
        ws_url = f"{FINNHUB_WS_URL}?token={self.api_key}"
        async with websockets.connect(ws_url, ping_interval=20, ping_timeout=10) as ws:
            self.connected = True
            log.info("[PriceEngine] Finnhub WebSocket connected successfully.")

            # Subscribe to all 7 pairs
            for sym in SYMBOLS_MAP.values():
                await ws.send(json.dumps({"type": "subscribe", "symbol": sym}))

            while not self._stop_event.is_set():
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=25.0)
                    data = json.loads(msg)
                    msg_type = data.get("type")

                    if msg_type == "trade":
                        trades = data.get("data", [])
                        now_sec = time.time()
                        for t in trades:
                            fh_sym = t.get("s")
                            pair = REVERSE_MAP.get(fh_sym)
                            if pair == "XAUUSD":
                                continue
                            price = t.get("p")
                            if pair and price:
                                point = POINTS_MAP.get(pair, 0.00001)
                                spread_pts = DEFAULT_SPREADS.get(pair, 15)
                                half_spread = (spread_pts * point) / 2.0
                                bid = round(price - half_spread, 5 if "JPY" not in pair and pair != "XAUUSD" else (3 if pair == "XAUUSD" else 3))
                                ask = round(price + half_spread, 5 if "JPY" not in pair and pair != "XAUUSD" else (3 if pair == "XAUUSD" else 3))

                                with self._lock:
                                    # Keep MT5 authoritative when MT5 ticks are live & fresh (<30s)
                                    prev = self.latest_prices.get(pair)
                                    mt5_live = (
                                        self.active_broker
                                        and pair in self._mt5_symbol_map
                                        and prev
                                        and str(prev.get("source", "")).startswith("mt5_")
                                        and (now_sec - float(prev.get("time", 0))) < 30.0
                                    )
                                    if not mt5_live:
                                        self.latest_prices[pair] = {
                                            "price": price,
                                            "bid": bid,
                                            "ask": ask,
                                            "spread": spread_pts,
                                            "point": point,
                                            "time": now_sec,
                                            "symbol": pair,
                                            "source": "finnhub_ws",
                                        }

                    elif msg_type == "ping":
                        await ws.send(json.dumps({"type": "pong"}))

                except asyncio.TimeoutError:
                    # Keepalive ping
                    await ws.ping()
                except Exception as e:
                    log.debug("[PriceEngine] WS message error: %s", e)
                    break

    # -------------------------------------------------------------
    # Candle Bar Management (yfinance Layer)
    # -------------------------------------------------------------

    def _candle_refresh_loop(self):
        """Refreshes H4, H1, M15 candles in the background every 30 seconds."""
        while not self._stop_event.is_set():
            time.sleep(30)
            try:
                self.refresh_all_candles()
            except Exception as e:
                log.debug("[PriceEngine] Candle refresh error: %s", e)

    def _normalize_bars(self, pair: str, sub: pd.DataFrame) -> pd.DataFrame:
        """Anchor YFinance bars to live spot oracle price using a stable session basis offset.
        The offset is dynamically anchored when discrepancy exceeds threshold, preventing
        arbitrary drift while keeping historical swings and decision zones perfectly aligned.
        Applies across ALL 7 pairs (XAUUSD, EURUSD, GBPUSD, USDJPY, GBPJPY, EURJPY, EURGBP).
        """
        if sub.empty or pair not in self.latest_prices:
            return sub
        
        now_dt = datetime.now(timezone(timedelta(hours=8)))
        current_date = now_dt.strftime("%Y-%m-%d")
        
        spot_p = self.latest_prices[pair].get("price", 0.0)
        if spot_p <= 0:
            return sub
            
        last_c = float(sub["close"].iloc[-1])
        if last_c <= 0:
            return sub

        is_gold = "XAU" in pair
        is_jpy = "JPY" in pair
        digits = 2 if is_gold else (3 if is_jpy else 5)
        min_discrepancy = 0.20 if is_gold else (0.05 if is_jpy else 0.0005)
        drift_reanchor_threshold = 1.50 if is_gold else (0.15 if is_jpy else 0.0015)

        if not hasattr(self, "_pair_basis_offsets"):
            self._pair_basis_offsets = {}
            self._pair_basis_dates = {}

        existing_offset = self._pair_basis_offsets.get(pair, 0.0)
        existing_date = self._pair_basis_dates.get(pair)
        current_discrepancy = abs(spot_p - (last_c + existing_offset))

        # Re-anchor if not set, or new calendar day, or offset is 0 but discrepancy exists,
        # or basis has drifted beyond tolerance
        need_reanchor = (
            pair not in self._pair_basis_offsets
            or existing_date != current_date
            or (existing_offset == 0.0 and abs(spot_p - last_c) > min_discrepancy)
            or current_discrepancy > drift_reanchor_threshold
        )

        if need_reanchor:
            diff = spot_p - last_c
            if abs(diff) > min_discrepancy:
                self._pair_basis_offsets[pair] = round(diff, digits)
            else:
                self._pair_basis_offsets[pair] = 0.0
            self._pair_basis_dates[pair] = current_date
            if abs(self._pair_basis_offsets[pair]) > 0:
                log.info("[PriceEngine] Anchored %s basis offset to %+.5f (spot=%.2f, raw=%.2f)",
                         pair, self._pair_basis_offsets[pair], spot_p, last_c)

        offset = self._pair_basis_offsets.get(pair, 0.0)
        if abs(offset) > 0:
            sub["open"] = (sub["open"] + offset).round(digits)
            sub["high"] = (sub["high"] + offset).round(digits)
            sub["low"] = (sub["low"] + offset).round(digits)
            sub["close"] = (sub["close"] + offset).round(digits)

        return sub

    def _normalize_xau_bars(self, sub: pd.DataFrame) -> pd.DataFrame:
        return self._normalize_bars("XAUUSD", sub)

    def refresh_all_candles(self):
        """Refreshes latest bars for H1, H4, M15, D1, W1 across all 7 pairs."""
        now_ts = time.time()

        # 1. Tier 1: Pull 100% authentic broker candles directly from active MT5
        mt5_updated_pairs = set()
        if mt5 is not None and self.active_broker:
            success_count = 0
            for pair in config.PAIRS:
                with self._lock:
                    if pair not in self.candles_cache:
                        self.candles_cache[pair] = {}
                pair_frames = 0
                for tf_name in ("M15", "H1", "H4", "D1", "W1"):
                    bar_count = {"M15": 1200, "H1": 1000, "H4": 500, "D1": 365, "W1": 150}.get(tf_name, 800)
                    df_bars = self.fetch_mt5_candles(pair, tf_name, count=bar_count)
                    if df_bars is not None and not df_bars.empty:
                        with self._lock:
                            self.candles_cache[pair][tf_name] = df_bars
                            self.last_candle_update[pair] = now_ts
                        success_count += 1
                        pair_frames += 1
                if pair_frames >= 3:
                    mt5_updated_pairs.add(pair)
            if len(mt5_updated_pairs) >= len(config.PAIRS):
                self.connected = True
                emit_flow("up.mt5_bridge", "eng.price_engine",
                          STATE_LIVE if success_count >= 35 else STATE_FALLBACK,
                          latency_ms=(time.time() - now_ts) * 1000.0, items=success_count,
                          detail=f"MT5 {self.active_broker} OHLCV refresh: {success_count}/35 timeframe frames updated")
                self._save_disk_cache()
                return

        # 2. Tier 2: Decoupled yfinance fallback for any pairs not covered by MT5
        missing_yf = {p: y for p, y in YF_MAP.items() if p not in mt5_updated_pairs}
        emit_flow("up.mt5_bridge", "eng.price_engine", STATE_FALLBACK,
                  latency_ms=1.0, items=len(mt5_updated_pairs),
                  detail=f"MT5 missing {list(missing_yf.keys())} -> falling back to Yahoo Finance OHLCV for missing pairs")
        tickers = list(missing_yf.values())

        # 1. Download H1 (used for H1 and resampled to H4) - 60 days provides ~1,400 H1 bars and ~350 H4 bars
        try:
            df_h1_raw = yf.download(tickers, period="60d", interval="1h", progress=False) if tickers else pd.DataFrame()
            now_ts = time.time()
            for pair, yf_sym in missing_yf.items():
                try:
                    if len(tickers) == 1:
                        sub = df_h1_raw.copy()
                    else:
                        sub = pd.DataFrame({
                            "open": df_h1_raw["Open"][yf_sym],
                            "high": df_h1_raw["High"][yf_sym],
                            "low": df_h1_raw["Low"][yf_sym],
                            "close": df_h1_raw["Close"][yf_sym],
                            "volume": df_h1_raw["Volume"][yf_sym] if "Volume" in df_h1_raw else 0,
                        }).dropna()

                    if not sub.empty:
                        # Normalize bars to live TradingView spot oracle price using stable session offset
                        sub = self._normalize_bars(pair, sub)

                        sub.index = pd.to_datetime(sub.index)
                        if sub.index.tz is None:
                            sub.index = sub.index.tz_localize("UTC").tz_convert("Asia/Kuala_Lumpur")
                        else:
                            sub.index = sub.index.tz_convert("Asia/Kuala_Lumpur")
                        sub["time"] = sub.index

                        # Compute H1 with indicators
                        h1_ind = self._add_indicators(sub.copy())

                        # Compute H4 by 4h resampling anchored to 6:00 AM MYT session cycle (06:00, 10:00, 14:00, 18:00, 22:00, 02:00)
                        h4_res = sub.resample("4h", offset="2h").agg({
                            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "time": "first"
                        }).dropna()
                        h4_ind = self._add_indicators(h4_res)

                        # Compute D1 by 1d resampling strictly anchored to 06:00 AM Malaysia Time (Forex NY 5pm rollover)
                        d1_res = sub.resample("1D", offset="6h").agg({
                            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "time": "first"
                        }).dropna()
                        d1_ind = self._add_indicators(d1_res)

                        # Compute W1 by 1W resampling anchored to Monday 06:00 AM Malaysia Time
                        w1_res = sub.resample("W-MON", offset="6h").agg({
                            "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "time": "first"
                        }).dropna()
                        w1_ind = self._add_indicators(w1_res)

                        with self._lock:
                            if pair not in self.candles_cache:
                                self.candles_cache[pair] = {}
                            self.candles_cache[pair]["H1"] = h1_ind
                            self.candles_cache[pair]["H4"] = h4_ind
                            self.candles_cache[pair]["D1"] = d1_ind
                            self.candles_cache[pair]["W1"] = w1_ind
                            self.last_candle_update[pair] = now_ts

                            # If no live tick yet, seed latest_prices with latest close
                            if pair not in self.latest_prices:
                                last_c = float(sub["close"].iloc[-1])
                                pt = POINTS_MAP.get(pair, 0.00001)
                                sp = DEFAULT_SPREADS.get(pair, 15)
                                self.latest_prices[pair] = {
                                    "price": last_c,
                                    "bid": round(last_c - (sp * pt) / 2, 5),
                                    "ask": round(last_c + (sp * pt) / 2, 5),
                                    "spread": sp,
                                    "point": pt,
                                    "time": now_ts,
                                    "symbol": pair,
                                    "source": "yf_seed",
                                }
                except Exception as ex:
                    log.debug("[PriceEngine] Pair %s candle processing error: %s", pair, ex)

        except Exception as e:
            log.warning("[PriceEngine] Batch yfinance download warning: %s", e)

        # 2. Download M15 for M15 bias and intraday charting (~1,300 bars)
        try:
            df_m15_raw = yf.download(tickers, period="14d", interval="15m", progress=False) if tickers else pd.DataFrame()
            for pair, yf_sym in missing_yf.items():
                try:
                    if len(tickers) == 1:
                        sub = df_m15_raw.copy()
                    else:
                        sub = pd.DataFrame({
                            "open": df_m15_raw["Open"][yf_sym],
                            "high": df_m15_raw["High"][yf_sym],
                            "low": df_m15_raw["Low"][yf_sym],
                            "close": df_m15_raw["Close"][yf_sym],
                            "volume": df_m15_raw["Volume"][yf_sym] if "Volume" in df_m15_raw else 0,
                        }).dropna()
                    if not sub.empty:
                        # Normalize bars to live TradingView spot oracle price using stable session offset
                        sub = self._normalize_bars(pair, sub)

                        sub.index = pd.to_datetime(sub.index)
                        if sub.index.tz is None:
                            sub.index = sub.index.tz_localize("UTC").tz_convert("Asia/Kuala_Lumpur")
                        else:
                            sub.index = sub.index.tz_convert("Asia/Kuala_Lumpur")
                        sub["time"] = sub.index
                        m15_ind = self._add_indicators(sub)
                        with self._lock:
                            if pair not in self.candles_cache:
                                self.candles_cache[pair] = {}
                            self.candles_cache[pair]["M15"] = m15_ind
                except Exception as ex:
                    log.debug("[PriceEngine] M15 pair %s error: %s", pair, ex)
        except Exception as e:
            log.warning("[PriceEngine] M15 yfinance download warning: %s", e)

        # 3. Download D1 for long-term daily context (1 year = ~250-365 daily bars)
        try:
            df_d1_raw = yf.download(tickers, period="1y", interval="1d", progress=False) if tickers else pd.DataFrame()
            for pair, yf_sym in missing_yf.items():
                try:
                    if len(tickers) == 1:
                        sub = df_d1_raw.copy()
                    else:
                        sub = pd.DataFrame({
                            "open": df_d1_raw["Open"][yf_sym],
                            "high": df_d1_raw["High"][yf_sym],
                            "low": df_d1_raw["Low"][yf_sym],
                            "close": df_d1_raw["Close"][yf_sym],
                            "volume": df_d1_raw["Volume"][yf_sym] if "Volume" in df_d1_raw else 0,
                        }).dropna()
                    if not sub.empty:
                        sub = self._normalize_bars(pair, sub)

                        sub.index = pd.to_datetime(sub.index)
                        sub["time"] = sub.index
                        d1_ind = self._add_indicators(sub)
                        with self._lock:
                            if pair not in self.candles_cache:
                                self.candles_cache[pair] = {}
                            self.candles_cache[pair]["D1"] = d1_ind
                except Exception as ex:
                    log.debug("[PriceEngine] D1 pair %s error: %s", pair, ex)
        except Exception as e:
            log.warning("[PriceEngine] D1 yfinance download warning: %s", e)

        # Save to disk cache for instantaneous reloads
        self._save_disk_cache()

    @staticmethod
    def _add_indicators(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty or len(df) < 14:
            return df
        close = df["close"]
        high = df["high"]
        low = df["low"]

        # EMAs
        df["EMA20"] = close.ewm(span=20, adjust=False).mean()
        df["EMA50"] = close.ewm(span=50, adjust=False).mean()
        df["EMA21"] = close.ewm(span=21, adjust=False).mean()

        # ATR (14)
        tr = pd.concat([high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
        df["ATR"] = tr.rolling(14).mean().bfill().replace(0, 0.0001)

        # RSI (14)
        delta = close.diff()
        gain = delta.where(delta > 0, 0.0)
        loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
        avg_gain = gain.rolling(14).mean()
        rs = avg_gain / loss.replace(0, np.nan)
        df["RSI"] = (100 - (100 / (1 + rs))).fillna(50)

        # ADX (14)
        up_move = high - high.shift(1)
        down_move = low.shift(1) - low
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
        atr14 = tr.ewm(alpha=1 / 14, adjust=False).mean().replace(0, 0.0001)
        plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr14
        minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr14
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        df["ADX"] = dx.ewm(alpha=1 / 14, adjust=False).mean().fillna(20)

        # Distance from EMA21 in ATR units
        df["dist_ema21_atr"] = ((close - df["EMA21"]).abs() / df["ATR"].replace(0, np.nan)).round(2)
        df["dist_ema21_atr"] = df["dist_ema21_atr"].fillna(0.0)

        return df

    # -------------------------------------------------------------
    # Public API Compatible with MT5Bridge
    # -------------------------------------------------------------

    def get_price(self, symbol: str) -> Optional[Dict]:
        with self._lock:
            if symbol in self.latest_prices:
                return dict(self.latest_prices[symbol])
        return None

    def get_rates(self, symbol: str, timeframe, count: int = 1200) -> pd.DataFrame:
        """
        Returns indicator-augmented DataFrame for symbol & timeframe.
        Accepts MT5 timeframe constants (16388=H4, 16385=H1, 15=M15, 16408=D1, 32769=W1) or strings.
        """
        # Map timeframe to key
        tf_key = "H1"
        tf_str = str(timeframe)
        if tf_str in ("16388", "H4", "TIMEFRAME_H4"):
            tf_key = "H4"
        elif tf_str in ("16385", "H1", "TIMEFRAME_H1"):
            tf_key = "H1"
        elif tf_str in ("15", "M15", "TIMEFRAME_M15"):
            tf_key = "M15"
        elif tf_str in ("16408", "D1", "TIMEFRAME_D1", "1440"):
            tf_key = "D1"
        elif tf_str in ("32769", "W1", "TIMEFRAME_W1", "10080"):
            tf_key = "W1"

        with self._lock:
            cached = self.candles_cache.get(symbol, {}).get(tf_key)
            # If MT5 is active, always prioritize fresh authentic broker candles
            if mt5 is not None and self.active_broker:
                last_up = self.last_candle_update.get(symbol, 0)
                if cached is None or cached.empty or (time.time() - last_up) > 60:
                    fresh = self.fetch_mt5_candles(symbol, tf_key, count=count)
                    if fresh is not None and not fresh.empty:
                        cached = fresh
                        if symbol not in self.candles_cache:
                            self.candles_cache[symbol] = {}
                        self.candles_cache[symbol][tf_key] = cached
                        self.last_candle_update[symbol] = time.time()
            if cached is None or cached.empty:
                # Resilient fallback: use H1 if M15 missing, or D1 if W1 missing
                    if tf_key == "M15":
                        cached = self.candles_cache.get(symbol, {}).get("H1")
                    elif tf_key == "W1":
                        cached = self.candles_cache.get(symbol, {}).get("D1")
                    elif tf_key == "D1":
                        cached = self.candles_cache.get(symbol, {}).get("H4")
            if cached is not None and not cached.empty:
                df = cached.copy()
                # Update latest bar's close with live tick ONLY if bar is current
                if symbol in self.latest_prices:
                    self._patch_live_bar_if_current(df, tf_key, self.latest_prices[symbol]["price"])
                return df.tail(count)

        return pd.DataFrame()

    def get_all_pair_info(self, pairs: List[str]) -> Dict[str, Dict]:
        data = {}
        for p in pairs:
            q = self.get_price(p)
            if q:
                data[p] = {
                    "spread": q.get("spread", 15),
                    "bid": q.get("bid", 0.0),
                    "ask": q.get("ask", 0.0),
                    "point": q.get("point", 0.00001),
                }
        return data

    def get_currencies(self, symbol: str) -> List[str]:
        return CURRENCY_MAP.get(symbol, ["USD"])

    def get_prices_from_ea(self) -> Dict:
        """Compatibility method: returns latest live prices."""
        with self._lock:
            return {k: dict(v) for k, v in self.latest_prices.items()}


    @staticmethod
    def _safe_num(v):
        try:
            f = float(v)
            return 0.0 if math.isnan(f) or math.isinf(f) else f
        except (TypeError, ValueError):
            return 0.0

    def get_market_heatmap(self, scan_results: Dict) -> List[Dict]:
        """Build momentum & alignment heatmap from scan results.
        Calculates pips change, percent change, and daily range from D1 open.
        """
        heatmap = []
        for symbol, data in scan_results.items():
            score = self._safe_num(data.get("score", 0))
            action = data.get("action", "WAIT")
            price = self._safe_num(data.get("price", 0))
            daily_open = self._safe_num(data.get("daily_open", data.get("levels", {}).get("daily_open", price)))
            if daily_open <= 0:
                daily_open = price

            # Pip and % change
            pct_change = 0.0
            pips_change = 0.0
            is_gold = bool("XAU" in symbol.upper() or "GOLD" in symbol.upper())
            if daily_open > 0 and price > 0:
                pct_change = round(((price - daily_open) / daily_open) * 100.0, 2)
                diff = price - daily_open
                if "JPY" in symbol.upper():
                    pips_change = round(diff / 0.01, 1)
                elif is_gold:
                    pips_change = round(diff, 2)
                else:
                    pips_change = round(diff / 0.0001, 1)

            lv = data.get("levels", {})
            today_high = self._safe_num(lv.get("today_high", lv.get("daily_high", price)))
            today_low = self._safe_num(lv.get("today_low", lv.get("daily_low", price)))
            atr = self._safe_num(lv.get("atr", data.get("atr", 0)))

            # H4 trend
            h4_dir = ""
            h4_block = data.get("h4")
            if isinstance(h4_block, dict):
                h4_dir = str(h4_block.get("direction", "")).upper()
            h4_str = "BULL" if h4_dir == "UP" else "BEAR" if h4_dir == "DOWN" else "FLAT"

            # H1 trend
            h1_raw = str(data.get("h1_bias", "")).upper()
            if "BULL" in h1_raw:
                h1_str = "BULL"
            elif "BEAR" in h1_raw:
                h1_str = "BEAR"
            else:
                h1_str = "FLAT"

            # M15 trend
            m15_raw = str(data.get("m15_bias", data.get("M15_bias", ""))).upper()
            if "BULL" in m15_raw:
                m15_str = "BULL"
            elif "BEAR" in m15_raw:
                m15_str = "BEAR"
            else:
                m15_str = "FLAT"

            trends = [h4_str, h1_str, m15_str]
            bull = sum(1 for t in trends if "BULL" in t)
            bear = sum(1 for t in trends if "BEAR" in t)

            if bull == 3:
                align, color = "3/3 BULL", "green"
            elif bear == 3:
                align, color = "3/3 BEAR", "red"
            elif bull == 2:
                align, color = "2/3 BULL", "yellow-green"
            elif bear == 2:
                align, color = "2/3 BEAR", "orange"
            else:
                align, color = "MIXED", "gray"

            dist = self._safe_num(
                data.get("h4", {}).get("dist_ema21_atr", 0)
                if isinstance(data.get("h4"), dict)
                else data.get("dist_ema21_atr", 0)
            )

            heatmap.append({
                "pair": symbol,
                "price": float(price),
                "daily_open": float(daily_open),
                "pct_change": float(pct_change),
                "pips_change": float(pips_change),
                "today_high": float(today_high),
                "today_low": float(today_low),
                "atr": float(atr),
                "is_gold": is_gold,
                "score": float(score),
                "h4": h4_str,
                "h1": h1_str,
                "m15": m15_str,
                "alignment": align,
                "dist": float(dist),
                "action": action,
                "color": color,
                "bull_count": bull,
                "bear_count": bear,
            })

        heatmap.sort(
            key=lambda x: (
                3 if x["alignment"] in ("3/3 BULL", "3/3 BEAR") else
                2 if x["alignment"] in ("2/3 BULL", "2/3 BEAR") else 0,
                x["score"],
            ),
            reverse=True,
        )
        return sanitize_for_json(heatmap)


def safe_float(v, default=0.0) -> float:
    """Safely convert value to float, filtering out None, NaN, and Inf."""
    if v is None:
        return default
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def sanitize_for_json(obj):
    """Recursively sanitize data structures for JSON serialization (clean NaN/Inf)."""
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
        return obj
    elif isinstance(obj, dict):
        clean = {}
        for k, v in obj.items():
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                v = 0.0
            clean[k] = sanitize_for_json(v) if isinstance(v, (dict, list)) else v
        return clean
    elif isinstance(obj, list):
        return [sanitize_for_json(x) for x in obj]
    return obj


def calculate_currency_strength(scan_results: dict) -> dict:
    """Calculate Market Pulse currency strength meters (USD, EUR, GBP, JPY, XAU) from pair scan results."""
    currency_pairs = {
        "USD": [("EURUSD", False), ("GBPUSD", False), ("USDJPY", True), ("XAUUSD", False)],
        "EUR": [("EURUSD", True), ("EURJPY", True), ("EURGBP", True)],
        "GBP": [("GBPUSD", True), ("GBPJPY", True), ("EURGBP", False)],
        "JPY": [("USDJPY", False), ("GBPJPY", False), ("EURJPY", False)],
        "XAU": [("XAUUSD", True)],
    }
    result = {}
    for currency, pairs in currency_pairs.items():
        score = 0.0
        bull_count = 0
        total = len(pairs)
        has_data = False
        for pair_name, direct in pairs:
            scan = scan_results.get(pair_name)
            if not scan:
                continue
            h4 = scan.get("h4", {})
            if not h4:
                continue
            direction = h4.get("direction", "NEUTRAL")
            dist = safe_float(h4.get("dist_ema21_atr"), 0.0)
            has_data = True
            if direction in ("UP", "BULLISH", "BULL"):
                contrib = 1.0 + min(dist, 3.0) * 0.15 if direct else -1.0 - min(dist, 3.0) * 0.15
                score += contrib
                if direct:
                    bull_count += 1
            elif direction in ("DOWN", "BEARISH", "BEAR"):
                contrib = -1.0 - min(dist, 3.0) * 0.15 if direct else 1.0 + min(dist, 3.0) * 0.15
                score += contrib
                if not direct:
                    bull_count += 1
            else:
                score += 0.0

        if not has_data:
            continue

        score = safe_float(round(score, 2), 0.0)
        label = "Strong" if score > 1.0 else "Weak" if score < -1.0 else "Neutral" if abs(score) < 0.5 else ("Mixed" if score > 0 else "Weak")
        direction = "up" if score > 0.5 else "down" if score < -0.5 else "neutral"
        color = "green" if score > 0.5 else "red" if score < -0.5 else "yellow"

        result[currency] = {
            "strength": score,
            "direction": direction,
            "label": label,
            "bull_ratio": f"{bull_count}/{total}",
            "color": color
        }

    # Calculate top gainer and top loser among fiat currencies
    fiat_items = [(c, d["strength"]) for c, d in result.items() if c != "XAU" and isinstance(d, dict) and "strength" in d]
    if fiat_items:
        fiat_items.sort(key=lambda x: x[1], reverse=True)
        top_g = fiat_items[0]
        top_l = fiat_items[-1]
        result["_top_gainer"] = {"currency": top_g[0], "strength": top_g[1]}
        result["_top_loser"] = {"currency": top_l[0], "strength": top_l[1]}

    return sanitize_for_json(result)

