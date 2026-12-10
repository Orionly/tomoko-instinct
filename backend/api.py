# Tomoko Brain Scanner - Web API (FastAPI)
# Run: uvicorn backend.api:app --reload
# Then open http://localhost:8000/

import os
import sys
import csv
import json
import time
import asyncio
import threading
import logging
import pandas as pd

log = logging.getLogger(__name__)

# Ensure project root (parent of backend/) is importable
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from typing import List, Optional
from datetime import datetime, timezone

from core.price_engine import PriceEngine, calculate_currency_strength, sanitize_for_json, safe_float
from core.regime_engine import RegimeEngine
from core.levels_engine import LevelsEngine
from core.brain_score import (calculate_brain_score, get_manual_action,
                             score_structure, score_volatility, score_levels,
                             build_score_details)
from core.fundamental_engine import FundamentalEngine
from core.watchout_zones import calculate_watchout_zones
from core.decision_zones import calculate_all_decision_zones
from core.intermarket_engine import IntermarketEngine
from core.performance_tracker import PerformanceTracker
from core.context_feed import ContextFeed
from core.macro_intelligence_engine import MacroIntelligenceEngine
from core.news_engine import NewsEngine, WAITING_SOURCE, _parse_event_time
from core.world_news_engine import get_world_news_engine
from core.macro_scenario_engine import MacroScenarioEngine
from core.trap_radar_engine import TrapRadarEngine
from core.session_briefing_engine import SessionBriefingEngine
from core.battle_record_engine import BattleRecordEngine
from core.telemetry_bus import (
    get_telemetry_bus, emit_flow, run_comprehensive_probe,
    STATE_LIVE, STATE_CACHED, STATE_STALE, STATE_FALLBACK, STATE_ERROR
)
import config

tracker = PerformanceTracker()

# --- Decoupled PriceEngine singleton --------------------------------------- #
_price_engine = None


def get_price_engine():
    global _price_engine
    if _price_engine is None:
        _price_engine = PriceEngine()
    return _price_engine


def _ensure_data_feed():
    """Return True if decoupled PriceEngine data feed is available."""
    pe = get_price_engine()
    return pe.connected or len(pe.latest_prices) > 0


_ctx_feed = None


def get_ctx_feed():
    global _ctx_feed
    if _ctx_feed is None:
        _ctx_feed = ContextFeed(get_price_engine())
    return _ctx_feed



_news_engine = None


def get_news_engine():
    """Single news gate for web + desktop: decoupled calendar only, no external feeds."""
    global _news_engine
    if _news_engine is None:
        _news_engine = NewsEngine(get_price_engine())
    return _news_engine


_macro_engine = None


def get_macro_engine():
    global _macro_engine
    if _macro_engine is None:
        _macro_engine = MacroIntelligenceEngine()
    return _macro_engine


_levels_engine = None


def get_levels_engine():
    global _levels_engine
    if _levels_engine is None:
        _levels_engine = LevelsEngine()
    return _levels_engine


_macro_scenario_engine = None


def get_macro_scenario_engine():
    global _macro_scenario_engine
    if _macro_scenario_engine is None:
        _macro_scenario_engine = MacroScenarioEngine(
            news_engine=get_news_engine(),
            macro_engine=get_macro_engine(),
            price_engine=get_price_engine(),
        )
    return _macro_scenario_engine


_trap_radar_engine = None


def get_trap_radar_engine():
    global _trap_radar_engine
    if _trap_radar_engine is None:
        _trap_radar_engine = TrapRadarEngine(
            price_engine=get_price_engine(),
            levels_engine=get_levels_engine(),
        )
    return _trap_radar_engine


_battle_record_engine = None


def get_battle_record_engine():
    global _battle_record_engine
    if _battle_record_engine is None:
        _battle_record_engine = BattleRecordEngine(
            price_engine=get_price_engine(),
        )
    return _battle_record_engine


_session_briefing_engine = None


def get_session_briefing_engine():
    global _session_briefing_engine
    if _session_briefing_engine is None:
        _session_briefing_engine = SessionBriefingEngine(
            price_engine=get_price_engine(),
            levels_engine=get_levels_engine(),
            news_engine=get_news_engine(),
            macro_engine=get_macro_engine(),
            macro_scenario_engine=get_macro_scenario_engine(),
            trap_radar_engine=get_trap_radar_engine(),
            battle_record_engine=get_battle_record_engine(),
            world_news_engine=get_world_news_engine(),
        )
    return _session_briefing_engine


_us_catalyst_predictor = None


def get_us_catalyst_predictor():
    global _us_catalyst_predictor
    if _us_catalyst_predictor is None:
        from core.us_catalyst_predictor import USCatalystPredictor
        _us_catalyst_predictor = USCatalystPredictor(
            news_engine=get_news_engine(),
            world_news_engine=get_world_news_engine(),
            price_engine=get_price_engine(),
            macro_engine=get_macro_engine(),
        )
    return _us_catalyst_predictor


def get_fomc_intel_engine():
    from core.fomc_engine import get_fomc_engine
    return get_fomc_engine(
        price_engine=get_price_engine(),
        macro_engine=get_macro_engine(),
    )

# Calendar module globals - ensure same module instances, not new instances


# --- Calendar source of truth: THE EA DUMP via MT5Bridge only (no mt5.calendar_events) ---
_cal_log_state = {"source": None}


def _report_calendar_once(source, count):
    """Log calendar source once at startup + on state change only. No per-scan spam."""
    if _cal_log_state["source"] == source:
        return
    _cal_log_state["source"] = source
    if source == "calendar_unavailable":
        print(f"Calendar unavailable ({source}) - news will not block.")
    else:
        print(f"Macro Calendar: {source} {count} events")


def _get_ea_calendar():
    """Read decoupled calendar (nfs.faireconomy.media + Tradays actuals). Single source of truth."""
    cal = get_news_engine().get_global_events()
    source = cal.get('source', 'decoupled_faireconomy_tradays')
    events = cal.get('events', [])
    _report_calendar_once(source, len(events))
    return {
        "source": source,
        "last_update": cal.get('last_update', ''),
        "calendar": events,
        "count": len(events),
    }


def _build_news_bar_text(blocking_events, cal):
    """Global news radar message from blocking HIGH events (60min before / 30min after)."""
    parts, seen = [], set()
    for ev in blocking_events:
        key = (ev.get("time"), ev.get("event"), ev.get("currency"))
        if key in seen:
            continue
        seen.add(key)
        try:
            ev_dt = _parse_event_time(ev.get("time", ""))
            t = ev_dt.strftime("%H:%M") if ev_dt else str(ev.get("time", ""))[-5:]
        except Exception:
            t = ev.get("time", "")
        parts.append(f"{t} {ev.get('event', '')} [HIGH] AVOID {ev.get('currency', '')}")
    if parts:
        return "🔴 HIGH NEWS IMPACT: " + " • ".join(parts)
    return "🟢 NEWS RADAR: Clear • No high-impact releases scheduled in next 60m"


def _clamp(v, lo=0, hi=100):
    return int(max(lo, min(hi, v)))

TIMEFRAME_H4 = 16388
TIMEFRAME_H1 = 16385
TIMEFRAME_M15 = 15
TIMEFRAME_D1 = 16408
TIMEFRAME_W1 = 32769

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Log calendar source and initialize scheduled briefing & battle record engines at startup."""
    _get_ea_calendar()
    get_battle_record_engine()
    get_session_briefing_engine()
    try:
        get_fomc_intel_engine()
    except Exception as e:
        log.warning("FOMCEngine startup init note: %s", e)
    yield


app = FastAPI(title="Tomoko Brain API", version="2.0", lifespan=lifespan)

# Intermarket snapshot failure logged once, not per-scan
_im_logged = {"done": False}

# Simple time-based cache for expensive endpoints (scan_all runs 7x _scan serially = 2-5s)
_scan_cache = {"ts": 0.0, "result": None}
_HEATMAP_CACHE_TTL = 5.0  # seconds
_scan_all_cache = {"ts": 0.0, "result": None}
_SCAN_ALL_TTL = 3.0  # seconds


def _intermarket_snapshot():
    """Get DXY/US10Y/VIX snapshot; never prints per-scan, returns neutral fallback."""
    t0 = time.time()
    try:
        snap = IntermarketEngine(get_price_engine()).get_snapshot()
        dxy_change = safe_float((snap.get("DXY") or {}).get("chg", 0.0))
        us10y_change = safe_float((snap.get("US10Y") or {}).get("chg", 0.0))
        vix_dir = (snap.get("VIX") or {}).get("dir", "FLAT")
        risk_sentiment = "RISK-OFF" if vix_dir == "UP" else "RISK-ON" if vix_dir == "DOWN" else "NEUTRAL"
        emit_flow("eng.price_engine", "eng.intermarket_engine", STATE_LIVE,
                  latency_ms=(time.time() - t0) * 1000.0, items=3,
                  detail=f"DXY {dxy_change:+.2f}%, US10Y {us10y_change:+.2f}%, Risk={risk_sentiment}")
        return dxy_change, us10y_change, risk_sentiment
    except Exception as e:
        if not _im_logged["done"]:
            _im_logged["done"] = True
            print("intermarket snapshot failed:", e)
        emit_flow("eng.price_engine", "eng.intermarket_engine", STATE_FALLBACK,
                  latency_ms=(time.time() - t0) * 1000.0, items=0,
                  detail=f"Intermarket snapshot failed ({type(e).__name__}: {e}) -> neutral fallback")
        return 0.0, 0.0, "NEUTRAL"


def _news_why(news, news_score):
    """Explain the news component for the hover tooltip."""
    if news_score >= 100:
        mins = config.NEWS_CONFIG.get("block_minutes_before", 60)
        return f"No HIGH news in {mins}min = news 100"
    blocking = news.get("blocking") or []
    if not blocking:
        return f"News gate closed = news {news_score}"
    ev = blocking[0]
    rel = ""
    try:
        ev_time = _parse_event_time(ev.get("time", ""))
        if ev_time:
            now_utc = datetime.now(timezone.utc)
            mins_diff = int((ev_time - now_utc).total_seconds() / 60)
            rel = f" in {mins_diff}min" if mins_diff >= 0 else f" {abs(mins_diff)}min ago"
    except Exception:
        rel = ""
    return f"BLOCKED: {ev.get('currency')} {ev.get('event')}{rel} = news {news_score}"


def _zone_label(watchout_zones):
    """DISCOUNT / PREMIUM / EQUILIBRIUM from the watchout zones (or '' if absent)."""
    pd = (watchout_zones or {}).get("premium_discount") or {}
    cp = pd.get("current_pct")
    if cp is None:
        return ""
    try:
        cp = float(cp)
    except (TypeError, ValueError):
        return ""
    if cp < 50:
        return "DISCOUNT"
    if cp > 50:
        return "PREMIUM"
    return "EQUILIBRIUM"


def _safe_rates(symbol, timeframe, count):
    """Fetch rates, returning None on any failure / empty frame (never raises)."""
    try:
        df = get_price_engine().get_rates(symbol, timeframe, count)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    return df


def _no_data_scan(symbol, reason="NO_DATA"):
    """Degraded scan payload so dashboards never blank or crash on missing data."""
    return {
        "symbol": symbol,
        "price": 0,
        "score": 0,
        "score_breakdown": {"structural": 0, "volatility": 0, "levels": 0, "intermarket": 0, "news": 0},
        "score_tooltips": {"structural": "", "volatility": "", "levels": "",
                            "intermarket": "", "news": reason},
        "score_details": None,
        "action": "WAIT",
        "real_action": "WAIT",
        "reason": reason,
        "h4": {"gate": "INSIDE", "direction": "FLAT", "adx": 0, "atr_ratio": 0,
               "dist_ema21_atr": 0, "ema20": 0, "ema50": 0, "ema21": 0, "atr": 0, "close": 0},
        "h1": {"dist_ema21_atr": 0, "is_pullback": False, "rsi": 50,
               "close_vs_ema": "NEUTRAL", "bias": "Neutral", "close": 0},
        "h1_bias": "Neutral",
        "h4_bias": "Neutral",
        "m15_bias": "Neutral",
        "levels": {"daily_high": 0, "daily_low": 0, "weekly_open": 0,
                   "liq_high": 0, "liq_low": 0, "atr": 0, "close": 0},
        "weekly_open": 0,
        "fundamental": {"structural": 0, "intermarket": 0, "bias": "No data",
                        "rates": {}},
        "news": {"is_clean": True, "blocking": [], "upcoming_events": [],
                 "source": WAITING_SOURCE, "status": WAITING_SOURCE, "count": 0,
                 "total_events": 0, "risk": "RISK-ON"},
        "watchout_zones": None,
        "decision_zones": None,
        "atr": 0,
        "ema21": 0,
    }


def _scan(symbol: str, cal=None):
    t_scan0 = time.time()
    if not _ensure_data_feed():
        emit_flow("eng.price_engine", "hub.tomoko_core", STATE_ERROR,
                  items=0, detail=f"[{symbol}] PriceEngine data feed not connected")
        return _no_data_scan(symbol, reason="CONNECTING")

    if cal is None:
        cal = _get_ea_calendar()
    cal_source = cal.get("source", "calendar_unavailable")
    cal_count = cal.get("count", 0)
    cal_total = len(cal.get("calendar", []))

    frames = {}
    for key, tf, n in (("h4", TIMEFRAME_H4, 200), ("h1", TIMEFRAME_H1, 200),
                       ("m15", TIMEFRAME_M15, 500), ("d1", TIMEFRAME_D1, 50),
                       ("w1", TIMEFRAME_W1, 20)):
        frames[key] = _safe_rates(symbol, tf, n)
    if frames.get("h4") is None or frames.get("h1") is None:
        emit_flow("eng.price_engine", "hub.tomoko_core", STATE_ERROR,
                  latency_ms=(time.time() - t_scan0) * 1000.0, items=0,
                  detail=f"[{symbol}] Missing critical H4/H1 candle frames -> degraded CONNECTING scan")
        degraded = _no_data_scan(symbol, reason="CONNECTING")
        degraded["news"] = get_news_engine().get_news_for_symbol(symbol)
        return degraded

    tf_fallbacks = []
    if frames.get("m15") is None:
        log.warning("[Scanner] M15 candles missing for %s; using H1 as fallback", symbol)
        frames["m15"] = frames["h1"]
        tf_fallbacks.append("M15->H1")
    if frames.get("d1") is None:
        frames["d1"] = frames["h4"]
        tf_fallbacks.append("D1->H4")
    if frames.get("w1") is None:
        frames["w1"] = frames["d1"]
        tf_fallbacks.append("W1->D1")
    df_h4 = frames["h4"]
    df_h1 = frames["h1"]
    df_m15 = frames["m15"]
    df_d1 = frames["d1"]
    df_w1 = frames["w1"]

    t_reg = time.time()
    regime = RegimeEngine(config).evaluate_mtf_trend(df_h4, df_h1, df_m15)
    emit_flow("eng.price_engine", "eng.regime_engine",
              STATE_FALLBACK if tf_fallbacks else STATE_LIVE,
              latency_ms=(time.time() - t_reg) * 1000.0, items=3,
              detail=f"[{symbol}] H4={regime.get('H4_bias')} H1={regime.get('H1_bias')} M15={regime.get('M15_bias')}"
                     + (f" (TF fallback: {','.join(tf_fallbacks)})" if tf_fallbacks else ""))

    t_lvl = time.time()
    levels = LevelsEngine().get_key_levels(df_d1, df_w1, df_h1)
    emit_flow("eng.price_engine", "eng.levels_engine", STATE_LIVE,
              latency_ms=(time.time() - t_lvl) * 1000.0, items=5,
              detail=f"[{symbol}] PDH={levels.get('daily_high')} PDL={levels.get('daily_low')} WOpen={levels.get('weekly_open')}")
    daily_open = safe_float(df_d1["open"].iloc[-1]) if (df_d1 is not None and len(df_d1) > 0) else 0.0
    price = safe_float(df_h1["close"].iloc[-1])
    if daily_open <= 0.0:
        daily_open = price
    levels["daily_open"] = daily_open
    h4 = regime["H4"]
    adx = safe_float(h4.get("adx", 0))
    atr_ratio = safe_float(h4.get("atr_ratio", 0))

    # --- Intermarket snapshot (DXY / US10Y / VIX) ---
    dxy_change, us10y_change, risk_sentiment = _intermarket_snapshot()

    # --- News: Autonomous Macro Calendar (NewsEngine) ---
    news = get_news_engine().get_news_for_symbol(symbol, hours_ahead=168)
    is_clean = news.get("is_clean", True)

    # --- Fundamental engine: structural / intermarket / bias (dynamic rates) ---
    # dxy_change / us10y_change wired from intermarket snapshot (spec TODO, done here)
    t_fnd = time.time()
    fund = FundamentalEngine().get_fundamental(symbol, dxy_change=dxy_change, us10y_change=us10y_change)
    emit_flow("eng.intermarket_engine", "eng.fundamental_engine", STATE_LIVE,
              latency_ms=(time.time() - t_fnd) * 1000.0, items=1,
              detail=f"[{symbol}] {fund.get('bias')} (intermarket={fund.get('intermarket')})")

    # --- Watchout zones (watch areas, not signals) ---
    t_wz = time.time()
    try:
        _ema21 = safe_float(df_h1["EMA21"].iloc[-1])
        _atr = safe_float(df_h1["ATR"].iloc[-1])
        watchout_zones = calculate_watchout_zones(
            df_h4, df_h1, price,
            levels["daily_low"], levels["daily_high"], levels["weekly_open"],
            levels["liq_high"], levels["liq_low"], _ema21, _atr,
            symbol=symbol, h4_dir=h4.get("direction", "UP"),
        )
        emit_flow("eng.price_engine", "eng.watchout_zones", STATE_LIVE,
                  latency_ms=(time.time() - t_wz) * 1000.0, items=1,
                  detail=f"[{symbol}] WatchoutZones computed ({_zone_label(watchout_zones)})")
        emit_flow("eng.levels_engine", "eng.watchout_zones", STATE_LIVE,
                  latency_ms=(time.time() - t_wz) * 1000.0, items=1,
                  detail=f"[{symbol}] Levels -> WatchoutZones")
    except Exception as e:
        print("watchout zones failed:", e)
        _atr = 0.0
        watchout_zones = None
        emit_flow("eng.price_engine", "eng.watchout_zones", STATE_ERROR,
                  latency_ms=(time.time() - t_wz) * 1000.0, items=0,
                  detail=f"[{symbol}] WatchoutZones failed: {type(e).__name__}: {e}")

    # --- Multi-timeframe Decision Zones (floating relative to current price) ---
    t_dz = time.time()
    try:
        h1_bias = regime.get("H1_bias", "Neutral")
        htf_dir = "UP" if h1_bias == "Bullish" else ("DOWN" if h1_bias == "Bearish" else h4.get("direction", "UP"))
        decision_zones = calculate_all_decision_zones(
            df_m15, df_h1, df_h4, price, levels, symbol=symbol, htf_direction=htf_dir
        )
        emit_flow("eng.price_engine", "eng.decision_zones", STATE_LIVE,
                  latency_ms=(time.time() - t_dz) * 1000.0, items=3,
                  detail=f"[{symbol}] M15/H1/H4 DecisionZones (50% CE) calculated")
        emit_flow("eng.levels_engine", "eng.decision_zones", STATE_LIVE,
                  latency_ms=(time.time() - t_dz) * 1000.0, items=3,
                  detail=f"[{symbol}] Levels -> DecisionZones")
    except Exception as e:
        print("decision zones calculation failed:", e)
        decision_zones = None
        emit_flow("eng.price_engine", "eng.decision_zones", STATE_ERROR,
                  latency_ms=(time.time() - t_dz) * 1000.0, items=0,
                  detail=f"[{symbol}] DecisionZones failed: {type(e).__name__}: {e}")

    # --- Real brain score ---
    # structural comes from H4/H1/M15 technical regime; intermarket / news come from
    # macro/calendar engines; volatility and levels from live H4/price data.
    structural, struct_why, struct_detail = score_structure(regime, fund)
    intermarket = fund["intermarket"]
    news_score = 0 if not is_clean else 100

    atr_ratio_h4 = safe_float(h4.get("atr_ratio", 0))
    dist_h4 = safe_float(h4.get("dist_ema21_atr", 0))
    volatility, vol_why = score_volatility(atr_ratio_h4, dist_h4)

    z_label = _zone_label(watchout_zones)
    levels_score, levels_why = score_levels(
        price, levels["daily_low"], levels["daily_high"],
        zone_label=z_label,
    )

    score = calculate_brain_score(structural, volatility, levels_score, intermarket, news_score)
    news_why_str = _news_why(news, news_score)

    score_tooltips = {
        "structural": struct_why,
        "volatility": vol_why,
        "levels": levels_why,
        "intermarket": f"{fund['bias']} = intermarket {intermarket}",
        "news": news_why_str,
    }

    score_details = build_score_details(
        structural_score=structural,
        structural_detail=struct_detail,
        volatility_score=volatility,
        atr_ratio=atr_ratio_h4,
        dist_atr=dist_h4,
        levels_score=levels_score,
        price=price,
        daily_low=levels["daily_low"],
        daily_high=levels["daily_high"],
        zone_label=z_label,
        intermarket_score=intermarket,
        fund=fund,
        dxy_change=dxy_change,
        us10y_change=us10y_change,
        symbol=symbol,
        news_score=news_score,
        news=news,
        news_why_str=news_why_str,
        total_score=score,
    )

    # --- Manual action (news cleanliness gates everything) ---
    action, reason = get_manual_action(
        score,
        gate=h4,
        pullback=regime["H1"].get("is_pullback", False),
        news_clean=news["is_clean"],
        risk_sentiment=fund["bias"],  # per spec
        symbol=symbol,
        dist_atr=h4.get("dist_ema21_atr", 0),
        adx=adx,
        liq_high=levels["liq_high"],
        liq_low=levels["liq_low"],
        price=price,
        levels=levels,
    )

    # --- XAU fundamental conflict guard ---
    if "XAU" in symbol:
        if action.startswith("LIMIT AT LIQ HIGH") and (
            "DXY up" in fund["bias"] or "short pressure" in fund["bias"]
        ):
            reason = reason + f" [Fundamental Conflict] {fund['bias']}, reduce lot or wait."
        elif action.startswith("LIMIT AT LIQ LOW") and ("long favored" in fund["bias"]):
            reason = reason + f" [Fundamental Conflict] {fund['bias']}, reduce lot or wait."

    full_data = {
        "symbol": symbol,
        "price": price,
        "score": score,
        "score_breakdown": {
            "structural": structural,
            "volatility": volatility,
            "levels": levels_score,
            "intermarket": intermarket,
            "news": news_score,
        },
        "score_tooltips": score_tooltips,
        "score_details": score_details,
        "action": action,
        "real_action": action,
        "reason": reason,
        "h4": regime["H4"],
        "h1": regime["H1"],
        "h1_bias": regime["H1_bias"],
        "h4_bias": regime["H4_bias"],
        "m15_bias": regime["M15_bias"],
        "levels": levels,  # includes weekly_open, daily_high, liq_high, liq_low
        "daily_open": daily_open,
        "weekly_open": levels["weekly_open"],
        "fundamental": fund,
        "news": news,
        "watchout_zones": watchout_zones,
        "decision_zones": decision_zones,
        "atr": _atr,
        "ema21": _ema21,
    }

    tracker.log(full_data)
    scan_lat = (time.time() - t_scan0) * 1000.0
    emit_flow("eng.regime_engine", "eng.brain_score", STATE_LIVE, latency_ms=scan_lat, items=1,
              detail=f"[{symbol}] Structural={structural}")
    emit_flow("eng.fundamental_engine", "eng.brain_score", STATE_LIVE, latency_ms=scan_lat, items=1,
              detail=f"[{symbol}] Intermarket={intermarket}")
    emit_flow("eng.watchout_zones", "eng.brain_score",
              STATE_LIVE if watchout_zones is not None else STATE_ERROR,
              latency_ms=scan_lat, items=1, detail=f"[{symbol}] Zone={z_label or 'NONE'}")
    emit_flow("eng.levels_engine", "eng.brain_score", STATE_LIVE, latency_ms=scan_lat, items=1,
              detail=f"[{symbol}] LevelsScore={levels_score}")
    emit_flow("eng.news_engine", "eng.brain_score",
              STATE_LIVE if cal_count > 0 else STATE_FALLBACK,
              latency_ms=scan_lat, items=cal_count, detail=f"[{symbol}] NewsScore={news_score} ({news_why_str})")
    emit_flow("eng.brain_score", "hub.tomoko_core", STATE_LIVE, latency_ms=scan_lat, items=1,
              detail=f"[{symbol}] Score={score} Action={action}")
    emit_flow("eng.decision_zones", "hub.tomoko_core",
              STATE_LIVE if decision_zones is not None else STATE_ERROR,
              latency_ms=scan_lat, items=1, detail=f"[{symbol}] DecisionZones -> Cortex")
    emit_flow("eng.brain_score", "vault.perf_tracker", STATE_LIVE, latency_ms=1.0, items=1,
              detail=f"[{symbol}] Logged scan row (score={score})")
    return full_data


@app.get("/api/context")
def get_context():
    try:
        ctx = get_ctx_feed().get_context()
        risk = get_ctx_feed().get_risk_sentiment(ctx)
        session, _active = get_ctx_feed().get_session()
        cal = _get_ea_calendar()
        return sanitize_for_json({
            "context": ctx, "risk": risk, "session": session,
            "calendar_source": cal.get("source", "calendar_unavailable"),
            "calendar_last_update": cal.get("last_update", ""),
            "calendar_events": cal.get("calendar", [])[:30],
            "count": cal.get("count", 0),
        })
    except Exception as e:
        now_dt = datetime.now(timezone.utc)
        wday = now_dt.weekday()
        c_min = now_dt.hour * 60 + now_dt.minute
        is_wk = (wday == 5) or (wday == 4 and c_min >= 1260) or (wday == 6 and c_min < 1260)
        fallback_session = "WEEKEND CLOSED" if is_wk else "LONDON"
        return {"context": {}, "risk": "NEUTRAL", "session": fallback_session, "error": str(e)}


@app.get("/api/prices")
def get_prices():
    """Live prices from autonomous PriceEngine."""
    if not _ensure_data_feed():
        raise HTTPException(status_code=503, detail="Data feed unavailable")
    result = {}
    for s in config.PAIRS:
        p = get_price_engine().get_price(s)
        if p:
            result[s] = p
    # EA fallback for any missing
    ea_prices = get_price_engine().get_prices_from_ea()
    for s in config.PAIRS:
        if s not in result or result[s] is None:
            if s in ea_prices:
                result[s] = {"bid": ea_prices[s].get("bid"), "ask": ea_prices[s].get("ask"), "time": ea_prices[s].get("time", 0), "symbol": s, "source": "ea"}
    return {"prices": result, "ea_prices": ea_prices, "timestamp": datetime.now().isoformat()}


@app.get("/api/scan_all")
def scan_all():
    if not _ensure_data_feed():
        raise HTTPException(status_code=503, detail="Data feed unavailable")
    now = time.time()
    if _scan_all_cache["result"] is not None and (now - _scan_all_cache["ts"]) < _SCAN_ALL_TTL:
        return _scan_all_cache["result"]

    cal = _get_ea_calendar()
    scans = [_scan(s, cal) for s in config.PAIRS]
    blocking_news = []
    for sc in scans:
        blocking_news.extend(sc["news"].get("blocking", []))
    scan_results = {s["symbol"]: s for s in scans}
    market_pulse = calculate_currency_strength(scan_results)
    market_pulse["timestamp"] = datetime.now().strftime("%Y.%m.%d %H:%M")
    market_pulse["method"] = "H4 trend aggregation"
    market_heatmap = get_price_engine().get_market_heatmap(scan_results)
    cal_info = get_news_engine().get_global_events()
    response = sanitize_for_json({
        "scans": scans,
        "calendar_source": cal_info.get("source", "decoupled_faireconomy_tradays"),
        "calendar_last_update": cal_info.get("last_update", ""),
        "calendar_events": cal_info.get("events", [])[:30],
        "count": cal_info.get("count", 0),
        "news_bar_text": _build_news_bar_text(blocking_news, cal_info),
        "blocking_news": blocking_news,
        "scan_timestamp": datetime.now().isoformat(),
        "market_pulse": market_pulse,
        "global_calendar": cal_info.get("events", []),
        "market_heatmap": market_heatmap,
    })
    _scan_all_cache["ts"] = now
    _scan_all_cache["result"] = response
    return response


@app.get("/api/market_heatmap")
def market_heatmap():
    if not _ensure_data_feed():
        raise HTTPException(status_code=503, detail="Data feed unavailable")
    now = time.time()
    # Return cached result if fresh enough (avoids re-running 7x _scan = 1.8s)
    if _scan_cache["result"] is not None and (now - _scan_cache["ts"]) < _HEATMAP_CACHE_TTL:
        cached = _scan_cache["result"]
        return sanitize_for_json({
            "heatmap": cached,
            "generated": datetime.now().isoformat(),
            "top_pick": cached[0] if cached else None,
            "cached": True,
        })
    cal = _get_ea_calendar()
    scans = [_scan(s, cal) for s in config.PAIRS]
    scan_results = {s["symbol"]: s for s in scans}
    hm = get_price_engine().get_market_heatmap(scan_results)
    _scan_cache["ts"] = now
    _scan_cache["result"] = hm
    return sanitize_for_json({
        "heatmap": hm,
        "generated": datetime.now().isoformat(),
        "top_pick": hm[0] if hm else None,
        "cached": False,
    })


@app.get("/api/global_calendar")
def global_calendar(hours: int = 168, hours_back: int = 720):
    """Global calendar from decoupled news engine with 30-day archive support."""
    try:
        cal = get_news_engine().get_global_events(hours_ahead=hours, hours_back=hours_back)
    except Exception as exc:
        print(f"global calendar failed: {exc}")
        cal = {"events": [], "count": 0, "source": WAITING_SOURCE,
               "status": WAITING_SOURCE, "last_update": ""}
    return sanitize_for_json({
        "events": cal.get("events", []),
        "count": cal.get("count", 0),
        "source": cal.get("source", WAITING_SOURCE),
        "status": cal.get("status", WAITING_SOURCE),
        "last_update": cal.get("last_update", ""),
        "window": f"{hours}h",
        "generated": datetime.now().isoformat(),
    })


@app.get("/api/logs")
def get_logs():
    try:
        rows = tracker.get_recent_logs(100)
        return {"count": len(rows), "rows": rows}
    except Exception:
        return {"count": 0, "rows": []}


@app.get("/pair/{symbol}")
def serve_pair(symbol: str):
    # ui/ is the single source of truth for HTML - never backend/static/
    html_path = os.path.join(ROOT, "ui", "pair.html")
    return FileResponse(html_path, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
    })


@app.get("/ui/lightweight-charts.standalone.production.js")
def serve_lightweight_charts_js():
    js_path = os.path.join(ROOT, "ui", "lightweight-charts.standalone.production.js")
    if os.path.exists(js_path):
        return FileResponse(js_path, media_type="application/javascript", headers={
            "Cache-Control": "public, max-age=86400",
        })
    raise HTTPException(status_code=404, detail="Library not found")


@app.get("/api/pair/{symbol}/candles")
def get_pair_candles(symbol: str, tf: str = "H1", limit: int = 1000):
    """
    Returns sanitized OHLC candlestick data formatted for TradingView Lightweight Charts,
    along with active autonomous decision zones.
    """
    symbol = symbol.upper()
    tf_upper = tf.upper()
    pe = get_price_engine()
    df = pe.get_rates(symbol, tf_upper, count=limit)
    
    candles = []
    seen_times = set()
    dec = 2 if "XAU" in symbol else (3 if "JPY" in symbol else 5)
    
    if df is not None and not df.empty:
        for idx, row in df.iterrows():
            t_val = row.get("time", idx)
            ts = None
            if hasattr(t_val, "timestamp"):
                ts = int(t_val.timestamp())
            elif isinstance(idx, (pd.Timestamp, datetime)):
                ts = int(idx.timestamp())
            else:
                try:
                    ts = int(pd.to_datetime(t_val).timestamp())
                except Exception:
                    continue
            if ts is None or ts in seen_times:
                continue
            seen_times.add(ts)
            candles.append({
                "time": ts,
                "open": round(safe_float(row["open"]), dec),
                "high": round(safe_float(row["high"]), dec),
                "low": round(safe_float(row["low"]), dec),
                "close": round(safe_float(row["close"]), dec),
                "volume": round(safe_float(row.get("volume", 0)), 1),
            })
            
    candles.sort(key=lambda x: x["time"])
    
    cur_p = (pe.latest_prices.get(symbol) or {}).get("price", candles[-1]["close"] if candles else 0.0)

    # Compute Tomoko algorithmic decision zones for this timeframe (100% autonomous)
    decision_zones = {}
    try:
        scan_res = _scan(symbol)
        dz_all = scan_res.get("decision_zones", {})
        decision_zones = dz_all.get(tf_upper.lower(), {})
    except Exception as ex:
        log.debug("Error computing algorithmic decision zones for candles: %s", ex)
    
    return sanitize_for_json({
        "symbol": symbol,
        "timeframe": tf_upper,
        "candles": candles,
        "current_price": cur_p,
        "decision_zones": decision_zones,
    })


@app.get("/api/benchmarks/weekend_comparison")
def get_weekend_comparison():
    """
    Returns trader ingested markups from trader_dna/data/trader_dna_profile.json (isolated benchmark data)
    for weekend comparison, model validation, and algorithm fine-tuning.
    """
    try:
        from core.trader_dna_engine import load_trader_dna_profile
        prof = load_trader_dna_profile()
        return sanitize_for_json({
            "trader_style": prof.get("trader_style", {}),
            "active_session": prof.get("active_session", {}),
            "history_count": len(prof.get("history", [])),
            "history": prof.get("history", []),
        })
    except Exception as e:
        return {"error": str(e), "history": []}


@app.get("/api/pair/{symbol}/deep_dive")
def get_pair_deep(symbol: str):
    """Per-pair deep dive: full scan for the symbol, its heatmap row, and its filtered calendar."""
    symbol = symbol.upper()
    if not _ensure_data_feed():
        raise HTTPException(status_code=503, detail="Data feed unavailable")
    scan = _scan(symbol)  # reuses existing scan pipeline; degraded scan if no data
    heatmap = get_price_engine().get_market_heatmap({symbol: scan})
    heatmap_row = heatmap[0] if heatmap else None
    upcoming = get_news_engine().get_upcoming_events(symbol, hours_ahead=168)
    currencies = get_price_engine().get_currencies(symbol)
    briefing = get_session_briefing_engine().get_briefing(symbol)
    traps = get_trap_radar_engine().scan_pair_liquidity_traps(symbol)
    scenarios = get_macro_scenario_engine().get_pair_catalyst_briefing(symbol)
    try:
        catalyst_pred = get_us_catalyst_predictor().get_pair_catalyst_prediction(
            symbol=symbol,
            current_price=scan.get("current_price"),
            decision_zones=scan.get("decision_zones")
        )
    except Exception as e:
        catalyst_pred = {"status": "ERROR", "symbol": symbol, "error": str(e)}
    try:
        fomc_summary = get_fomc_intel_engine().get_pair_deepdive_summary(symbol)
    except Exception as e:
        fomc_summary = {"available": False, "error": str(e)}
    return sanitize_for_json({
        "symbol": symbol,
        "currencies": currencies,
        "scan": scan,
        "ai_battle_plan": briefing.get("plan", {}),
        "ai_session_info": {
            "session": briefing.get("session"),
            "generated_at_utc": briefing.get("generated_at_utc"),
            "global_macro_executive_thesis": briefing.get("global_macro_executive_thesis"),
            "macro_narrative_summary": briefing.get("macro_narrative_summary", []),
            "macro_regime": briefing.get("macro_regime"),
            "current_session": briefing.get("current_session"),
            "current_time_utc": briefing.get("current_time_utc"),
            "is_weekend": briefing.get("is_weekend", False),
            "is_stale": briefing.get("is_stale", False),
            "is_updating": briefing.get("is_updating", False),
            "engine_mode": briefing.get("engine_mode"),
            "fallback_reason": briefing.get("fallback_reason"),
        },
        "trap_radar": traps,
        "macro_scenarios": scenarios,
        "catalyst_prediction": catalyst_pred,
        "fomc_summary": fomc_summary,
        "heatmap": heatmap_row,
        "calendar": upcoming,
        "calendar_count": len(upcoming),
        "global_calendar": get_news_engine().get_global_events().get("events", []),
        "calendar_source": (scan.get("news") or {}).get("source", "decoupled_faireconomy_tradays"),
        "generated": datetime.now().isoformat(),
    })


@app.get("/api/session_briefing")
def get_session_briefing_api(symbol: Optional[str] = None):
    """Returns the latest scheduled institutional Pre-Session AI Trade Battle-Plan."""
    return sanitize_for_json(get_session_briefing_engine().get_briefing(symbol))


@app.get("/api/macro_intel")
def get_macro_intel():
    """Returns the full 6-pillar macro matrix, hybrid TIPS, and synthesized insight."""
    try:
        return get_macro_engine().get_full_intelligence()
    except Exception as e:
        return {"error": str(e), "matrix": {}, "insight": {}, "sessions": {}}


@app.get("/api/pair/{symbol}/macro_confluence")
def get_pair_macro_confluence(symbol: str):
    """Per-pair macro confluence and driver attribution."""
    try:
        engine = get_macro_engine()
        matrix = engine.get_macro_matrix()
        insight = engine.synthesize_macro_insight(matrix)
        conf = engine.get_pair_macro_confluence(symbol, matrix, insight)
        return sanitize_for_json({"confluence": conf, "matrix": matrix})
    except Exception as e:
        return {"error": str(e), "confluence": {"symbol": symbol, "status": "NEUTRAL", "class": "neut", "rationale": "Offline"}}


@app.get("/api/world_news")
def get_world_news(pair: Optional[str] = None, category: Optional[str] = None, severity: Optional[str] = None, limit: int = 150):
    """Retrieve categorized world news and geopolitical headlines with pair attribution (30-day rolling archive)."""
    try:
        engine = get_world_news_engine()
        items = engine.get_news(pair=pair, category=category, severity=severity, limit=limit)
        return sanitize_for_json({
            "count": len(items),
            "items": items,
            "last_update": engine.last_fetch_time.isoformat() if engine.last_fetch_time else None,
        })
    except Exception as e:
        return {"count": 0, "items": [], "error": str(e)}


@app.get("/api/speeches")
def get_speeches(limit: int = 25):
    """Retrieve executive speech briefs (Powell, Trump, Ueda, Lagarde, Bailey, etc.)."""
    try:
        engine = get_world_news_engine()
        speeches = engine.get_speeches(limit=limit)
        return sanitize_for_json({
            "count": len(speeches),
            "speeches": speeches,
        })
    except Exception as e:
        return {"count": 0, "speeches": [], "error": str(e)}


@app.get("/api/geopolitical_shocks")
def get_geopolitical_shocks(max_age_minutes: int = 60):
    """Retrieve active critical/high severity geopolitical shocks for sticky floating alert banner."""
    try:
        engine = get_world_news_engine()
        shocks = engine.get_active_shocks(max_age_minutes=max_age_minutes)
        return sanitize_for_json({
            "active": len(shocks) > 0,
            "count": len(shocks),
            "shocks": shocks,
        })
    except Exception as e:
        return {"active": False, "count": 0, "shocks": [], "error": str(e)}


# --- FOMC Statement, Dot-Plot, Presser & Minutes Summarizer Routes ---------- #
class FOMCSummarizePayload(BaseModel):
    force: bool = True
    meeting_date: Optional[str] = None
    custom_text: Optional[str] = None
    title: Optional[str] = None


@app.get("/api/fomc/latest")
def get_fomc_latest(symbol: Optional[str] = None, meeting_date: Optional[str] = None):
    """Retrieve cached FOMC decision, surprise, 2-phase market reaction, and pair read-through."""
    try:
        engine = get_fomc_intel_engine()
        return sanitize_for_json(engine.get_latest_payload(symbol=symbol, meeting_date=meeting_date))
    except Exception as e:
        return {"latest": None, "meetings": [], "error": str(e)}


@app.post("/api/fomc/summarize")
def trigger_fomc_summarize(payload: Optional[FOMCSummarizePayload] = None):
    """Catch up / refresh latest FOMC summary from Fed sources, or summarize pasted transcript text."""
    try:
        engine = get_fomc_intel_engine()
        if payload and payload.custom_text and payload.custom_text.strip():
            custom = engine.summarize_custom_text(
                raw_text=payload.custom_text,
                title=(payload.title or "Custom FOMC Transcript / Text").strip(),
            )
            return sanitize_for_json({"success": True, "custom_summary": custom, **engine.get_latest_payload()})
        res = engine.sync_latest(
            force=(payload.force if payload else True),
            meeting_date=(payload.meeting_date if payload else None),
        )
        return sanitize_for_json({"success": True, **res})
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- Pre-Session Battle-Plan & Macro Scenario Routes ------------------------ #
@app.get("/api/briefing")
def get_session_briefing():
    """Retrieve latest institutional Pre-Session Battle-Plan across all pairs."""
    try:
        engine = get_session_briefing_engine()
        briefing = engine.get_briefing()
        if not briefing:
            briefing = engine.generate_briefing()
        return sanitize_for_json(briefing)
    except Exception as e:
        return {"error": str(e), "pairs": {}}


@app.get("/api/briefing/{symbol}")
def get_pair_briefing(symbol: str):
    """Retrieve tactical Pre-Session Battle-Plan for a specific pair."""
    try:
        engine = get_session_briefing_engine()
        briefing = engine.get_briefing(symbol=symbol)
        if not briefing or not briefing.get("plan"):
            full = engine.generate_briefing()
            briefing = engine.get_briefing(symbol=symbol)
        return sanitize_for_json(briefing)
    except Exception as e:
        return {"error": str(e), "symbol": symbol}


@app.post("/api/briefing/generate")
def force_generate_briefing():
    """Trigger on-demand pre-session briefing generation across all pairs."""
    try:
        engine = get_session_briefing_engine()
        res = engine.generate_briefing(force=True)
        return sanitize_for_json({"success": True, "briefing": res})
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- BattleRecord Ledger & Monitoring Routes -------------------------------- #
class BattleVerdictPayload(BaseModel):
    verdict_tags: Optional[List[str]] = None
    trader_note: Optional[str] = None


@app.get("/api/battle-record")
def get_battle_record(
    symbol: Optional[str] = None,
    status: Optional[str] = None,
    session: Optional[str] = None,
    limit: int = 100,
    evaluate: bool = False,
):
    """Retrieve monitored BattleRecord entry plans, live outcomes, and performance stats."""
    try:
        engine = get_battle_record_engine()
        # Ensure briefing engine is initialized so cached briefing is seeded if ledger is empty
        get_session_briefing_engine()
        if evaluate:
            engine.evaluate_all()
        return sanitize_for_json(
            engine.get_records(symbol=symbol, status=status, session=session, limit=limit)
        )
    except Exception as e:
        return {"count": 0, "battles": [], "stats": {}, "error": str(e)}


@app.post("/api/battle-record/evaluate")
def evaluate_battle_record():
    """Force immediate M15 candle evaluation across all open BattleRecord entries."""
    try:
        engine = get_battle_record_engine()
        updated = engine.evaluate_all()
        return sanitize_for_json({"success": True, "updated": updated})
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/battle-record/{battle_id}")
def get_battle_record_item(battle_id: str):
    """Fetch a single BattleRecord entry (live ledger or monthly permanent archive) for Chart Overlay."""
    try:
        engine = get_battle_record_engine()
        battle = engine.get_battle_by_id(battle_id)
        if battle is None:
            raise HTTPException(status_code=404, detail=f"Battle {battle_id} not found")
        return sanitize_for_json({"success": True, "battle": battle})
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/battle-record/{battle_id}/verdict")
def update_battle_verdict(battle_id: str, payload: BattleVerdictPayload):
    """Save 1-Click Trader Verdict tags and optional note for a battle (syncs to archive)."""
    try:
        engine = get_battle_record_engine()
        updated = engine.update_verdict(
            battle_id=battle_id,
            verdict_tags=payload.verdict_tags,
            trader_note=payload.trader_note,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Battle {battle_id} not found")
        return sanitize_for_json({"success": True, "battle": updated})
    except HTTPException:
        raise
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.get("/api/scenarios")
def get_macro_scenarios(hours_ahead: int = 48, min_priority: int = 2):
    """Retrieve all catalyst-to-pair If-Then scenario trees for upcoming high/medium releases."""
    try:
        engine = get_macro_scenario_engine()
        trees = engine.get_upcoming_scenarios(hours_ahead=hours_ahead, min_priority=min_priority)
        return sanitize_for_json({
            "count": len(trees),
            "scenarios": trees,
        })
    except Exception as e:
        return {"count": 0, "scenarios": [], "error": str(e)}


@app.get("/api/pair/{symbol}/scenarios")
def get_pair_macro_scenarios(symbol: str):
    """Retrieve pair-centric catalyst synthesis, intermarket posture, and If-Then scenario trees."""
    try:
        engine = get_macro_scenario_engine()
        briefing = engine.get_pair_catalyst_briefing(symbol=symbol)
        return sanitize_for_json(briefing)
    except Exception as e:
        return {"symbol": symbol, "error": str(e), "catalysts": []}


@app.get("/api/pair/{symbol}/catalyst_prediction")
def get_pair_catalyst_prediction_api(symbol: str):
    """Pair-specific institutional T-30m catalyst prediction, bank matrix, and crowd-trap warning."""
    try:
        symbol = symbol.upper()
        scan = _scan(symbol)
        pred = get_us_catalyst_predictor().get_pair_catalyst_prediction(
            symbol=symbol,
            current_price=scan.get("current_price"),
            decision_zones=scan.get("decision_zones")
        )
        return sanitize_for_json(pred)
    except Exception as e:
        return {"error": str(e), "symbol": symbol, "status": "ERROR"}


# --- Crowd Trap & Liquidity Sweep Radar Routes ------------------------------ #
@app.get("/api/traps")
def get_all_liquidity_traps():
    """Scan all 7 pairs for active Buy-Side / Sell-Side liquidity purges and crowd traps."""
    try:
        radar = get_trap_radar_engine()
        results = radar.scan_all_pairs()
        return sanitize_for_json(results)
    except Exception as e:
        return {"scanned_count": 0, "active_traps_count": 0, "active_traps": [], "error": str(e)}


@app.get("/api/pair/{symbol}/traps")
def get_pair_liquidity_traps(symbol: str):
    """Retrieve deep liquidity pool diagnosis (BSL/SSL), sweep state, and crowd positioning skew."""
    try:
        radar = get_trap_radar_engine()
        res = radar.scan_pair_liquidity_traps(symbol=symbol)
        return sanitize_for_json(res)
    except Exception as e:
        return {"symbol": symbol, "error": str(e), "trap_state": "ERROR"}


# --- Local Private Extensions (Auto-loaded if present, git-ignored) --------- #
try:
    from backend.private_routes import register_private_routes
    register_private_routes(app)
except Exception:
    pass


@app.get("/", response_class=HTMLResponse)
def root():
    html_path = os.path.join(os.path.dirname(__file__), "..", "ui", "web_dashboard.html")
    html_path = os.path.abspath(html_path)
    with open(html_path, "r", encoding="utf-8") as f:
        content = f.read()
    # Force version
    content = content.replace("V4.4 Block 1", "V5.0").replace("V4.4 Block 2", "V5.0").replace("V4.4 Block 3", "V5.0")
    return HTMLResponse(content=content, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Tomoko-Version": "V5.0"
    })


# ============================================================================
# NEURAL CORTEX DATA-FLOW & HEALTH MONITOR ROUTES + AUTOMATIC HTTP MIDDLEWARE
# ============================================================================
def _build_probe_ctx():
    return {
        "price_engine": get_price_engine(),
        "news_engine": get_news_engine(),
        "world_news_engine": get_world_news_engine(),
        "macro_engine": get_macro_engine(),
        "session_briefing_engine": get_session_briefing_engine(),
        "battle_record_engine": get_battle_record_engine(),
        "trap_radar_engine": get_trap_radar_engine(),
        "macro_scenario_engine": get_macro_scenario_engine(),
        "scan_all_cache": _scan_all_cache,
    }


def _map_path_to_telemetry_edge(path: str):
    """Maps an incoming FastAPI path to its (src_node, api_node) edge in the Neural HUD topology."""
    if path in ("/api/scan_all", "/api/market_heatmap"):
        return ("cache.scan_all", "api.scan_all")
    if path in ("/api/prices", "/api/context"):
        return ("eng.price_engine", "api.prices_context")
    if path.startswith("/api/pair/") and ("/deep_dive" in path or "/candles" in path):
        return ("hub.tomoko_core", "api.pair_deep_dive")
    if path == "/api/macro_intel" or path.endswith("/macro_confluence"):
        return ("eng.macro_intel", "api.macro_intel")
    if path in ("/api/global_calendar", "/api/world_news", "/api/speeches", "/api/geopolitical_shocks"):
        src = "eng.news_engine" if path == "/api/global_calendar" else "eng.world_news_engine"
        return (src, "api.news_world")
    if path.startswith("/api/briefing") or path == "/api/session_briefing":
        return ("eng.session_briefing", "api.briefing")
    if path.startswith("/api/traps") or (path.startswith("/api/pair/") and path.endswith("/traps")):
        return ("eng.trap_radar", "api.traps_scenarios")
    if path.startswith("/api/scenarios") or (path.startswith("/api/pair/") and path.endswith("/scenarios")):
        return ("eng.macro_scenario", "api.traps_scenarios")
    if path.endswith("/catalyst_prediction"):
        return ("eng.us_catalyst", "api.traps_scenarios")
    if path.startswith("/api/battle-record"):
        return ("eng.battle_record", "api.battle_dna")
    if path.startswith("/api/benchmarks/weekend_comparison"):
        return ("vault.trader_dna_profile", "api.battle_dna")
    return None


@app.middleware("http")
async def telemetry_http_middleware(request: Request, call_next):
    path = request.url.path
    # Skip telemetry's own endpoints and static JS from recursive movement emission
    if path.startswith("/api/telemetry") or path.startswith("/ui/"):
        return await call_next(request)

    t0 = time.time()
    edge_pair = _map_path_to_telemetry_edge(path)
    try:
        response = await call_next(request)
        lat_ms = (time.time() - t0) * 1000.0
        if edge_pair:
            src, dst = edge_pair
            st = STATE_LIVE if response.status_code < 400 else STATE_ERROR
            emit_flow(
                src, dst, st,
                latency_ms=lat_ms, items=1,
                detail=f"{request.method} {path} -> HTTP {response.status_code} ({round(lat_ms, 1)}ms)",
            )
        return response
    except Exception as exc:
        lat_ms = (time.time() - t0) * 1000.0
        if edge_pair:
            src, dst = edge_pair
            emit_flow(
                src, dst, STATE_ERROR,
                latency_ms=lat_ms, items=0,
                detail=f"{request.method} {path} -> EXCEPTION {type(exc).__name__}: {exc}",
            )
        raise


@app.get("/neural", response_class=HTMLResponse)
@app.get("/health-hud", response_class=HTMLResponse)
def serve_neural_hud():
    """Serves the 2nd-Monitor Landscape Neural Data-Flow & System Health HUD."""
    html_path = os.path.join(ROOT, "ui", "neural_hud.html")
    if not os.path.isfile(html_path):
        raise HTTPException(status_code=404, detail="ui/neural_hud.html not found")
    return FileResponse(html_path, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })


_last_probe_ts = {"ts": 0.0}


@app.get("/api/telemetry/snapshot")
def get_telemetry_snapshot(probe: bool = True):
    """Returns full 44-node, 60-edge topology snapshot, live movements, and fault quarantine."""
    now = time.time()
    if probe and (now - _last_probe_ts["ts"]) > 2.0:
        _last_probe_ts["ts"] = now
        snap = run_comprehensive_probe(_build_probe_ctx())
    else:
        snap = get_telemetry_bus().get_snapshot()
    return sanitize_for_json(snap)


@app.post("/api/telemetry/probe")
def force_telemetry_probe():
    """
    Executes an active end-to-end diagnostic sweep across all upstreams, core engines,
    caches, and disk vaults so every pipe in the system is verified immediately.
    """
    t0 = time.time()
    # 1. Run passive + cache/vault deep probes
    run_comprehensive_probe(_build_probe_ctx())

    # 2. Actively exercise core compute engines on XAUUSD to verify live data movement
    try:
        _scan("XAUUSD")
        emit_flow("hub.tomoko_core", "cache.scan_all", STATE_LIVE,
                  latency_ms=(time.time() - t0) * 1000.0, items=1,
                  detail="Active diagnostic scan sweep verified on XAUUSD")
    except Exception as e:
        emit_flow("hub.tomoko_core", "cache.scan_all", STATE_ERROR,
                  detail=f"Diagnostic _scan('XAUUSD') failed: {e}")

    try:
        t_tr = time.time()
        tr = get_trap_radar_engine().scan_pair_liquidity_traps("XAUUSD")
        emit_flow("eng.price_engine", "eng.trap_radar", STATE_LIVE,
                  latency_ms=(time.time() - t_tr) * 1000.0, items=1,
                  detail=f"TrapRadar XAUUSD verified (state={tr.get('trap_state', 'NONE')})")
        emit_flow("eng.levels_engine", "eng.trap_radar", STATE_LIVE,
                  latency_ms=(time.time() - t_tr) * 1000.0, items=1,
                  detail="LevelsEngine -> TrapRadar verified")
    except Exception as e:
        emit_flow("eng.price_engine", "eng.trap_radar", STATE_ERROR, detail=f"TrapRadar error: {e}")

    try:
        t_sc = time.time()
        sc = get_macro_scenario_engine().get_pair_catalyst_briefing("XAUUSD")
        cats = len(sc.get("catalysts", []) or [])
        emit_flow("eng.news_engine", "eng.macro_scenario", STATE_LIVE,
                  latency_ms=(time.time() - t_sc) * 1000.0, items=cats,
                  detail=f"MacroScenarioEngine XAUUSD verified ({cats} catalyst trees)")
        emit_flow("eng.macro_intel", "eng.macro_scenario", STATE_LIVE,
                  latency_ms=(time.time() - t_sc) * 1000.0, items=1,
                  detail="MacroIntel -> MacroScenario verified")
    except Exception as e:
        emit_flow("eng.news_engine", "eng.macro_scenario", STATE_ERROR, detail=f"MacroScenario error: {e}")

    try:
        t_cp = time.time()
        cp = get_us_catalyst_predictor().get_pair_catalyst_prediction("XAUUSD")
        st_cp = STATE_ERROR if cp.get("status") == "ERROR" else STATE_LIVE
        emit_flow("eng.news_engine", "eng.us_catalyst", st_cp,
                  latency_ms=(time.time() - t_cp) * 1000.0, items=1,
                  detail=f"USCatalystPredictor XAUUSD verified (status={cp.get('status', 'OK')})")
        emit_flow("eng.world_news_engine", "eng.us_catalyst", st_cp,
                  latency_ms=(time.time() - t_cp) * 1000.0, items=1,
                  detail="WorldNews -> USCatalyst verified")
        emit_flow("eng.macro_intel", "eng.us_catalyst", st_cp,
                  latency_ms=(time.time() - t_cp) * 1000.0, items=1,
                  detail="MacroIntel -> USCatalyst verified")
    except Exception as e:
        emit_flow("eng.news_engine", "eng.us_catalyst", STATE_ERROR, detail=f"USCatalyst error: {e}")

    _last_probe_ts["ts"] = time.time()
    return sanitize_for_json(get_telemetry_bus().get_snapshot())


@app.get("/api/telemetry/stream")
async def stream_telemetry(request: Request):
    """Server-Sent Events (SSE) push stream of every live data movement packet."""
    bus = get_telemetry_bus()
    q = bus.subscribe()

    async def event_generator():
        try:
            # Send initial connection handshake event
            init_payload = json.dumps({"type": "connected", "ts": time.time()})
            yield f"data: {init_payload}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                drained = []
                while True:
                    try:
                        pkt = q.get_nowait()
                        drained.append(pkt)
                    except Exception:
                        break
                if drained:
                    for pkt in drained:
                        yield f"data: {json.dumps(pkt)}\n\n"
                else:
                    # Heartbeat ping every ~1s
                    await asyncio.sleep(0.35)
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
