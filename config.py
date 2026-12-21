import os

# Tomoko Brain - Original Brain - Config
PROJECT_NAME = "Tomoko"
VERSION = "V1-Brain-Scanner-Desktop"

# Mode
AUTONOMOUS_MODE = True

# Trading Universe (7 pairs)
PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "GBPJPY", "EURJPY", "EURGBP", "XAUUSD"]


# Finnhub API Key for Decoupled Live WebSocket
FINNHUB_API_KEY = "db8aja9r01qmvbh6ojdgdb8aja9r01qmvbh6oje0"

# Gemini Cloud AI for Automated Pre-Session Institutional Battle-Plans
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
if not GEMINI_API_KEY:
    try:
        from config_local import GEMINI_API_KEY as _LOCAL_KEY
        GEMINI_API_KEY = _LOCAL_KEY
    except ImportError:
        pass
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3-flash-preview").split(",")
    if m.strip()
]
# WorldNewsEngine already supplies zero-quota macro/Fed/FX/metals RSS feeds; keep Google Search Grounding opt-in
BRIEFING_ENABLE_WEB_GROUNDING = os.getenv("BRIEFING_ENABLE_WEB_GROUNDING", "false").lower() in ("1", "true", "yes")

# Web API (uvicorn)
API_HOST = "127.0.0.1"
API_PORT = 8000

# MetaTrader 5 Primary & Failover Broker Configurations
ENABLE_MT5 = True
MT5_PRIMARY_BROKER = "HFM"
MT5_PRIMARY_PATH = r"C:\Program Files\HFM Metatrader 5\terminal64.exe"
MT5_SECONDARY_BROKER = "VT_MARKETS"
MT5_SECONDARY_PATH = r"C:\Program Files\VT Markets (Pty) MT5 Terminal\terminal64.exe"

# RiskManager micro-hardened
RISK_CONFIG = {
    "XAU": {"sl_atr_mult": 1.8, "tp_atr_mult": 3.6, "sl_min_usd": 3.0, "lot": 0.01},
    "FX": {"sl_atr_mult": 1.2, "tp_atr_mult": 2.4, "lot": 0.01},
}

# TrendFollowing V2 rules (for info display, not auto)
TREND_CONFIG = {
    "adx_min": 22,
    "atr_ratio_min": 0.8,
    "pullback_max_atr": 0.5,
}

# Context Strip symbols for yfinance fallback
CONTEXT_SYMBOLS = {
    "DXY": "DX-Y.NYB",
    "US10Y": "^TNX",
    "VIX": "^VIX",
    "SPX": "^GSPC",
    "OIL": "CL=F",
    "GOLD": "GC=F",
    "NIKKEI": "^N225"
}

# Intermarket Drivers
INTERMARKET_MAP = {
    "EURUSD": ["DXY", "US10Y", "EURUSD"],
    "GBPUSD": ["DXY", "US10Y", "GBPUSD"],
    "USDJPY": ["DXY", "US10Y", "NIKKEI", "US10Y-JP10Y"],
    "GBPJPY": ["GBPUSD", "USDJPY", "NIKKEI", "DXY"],
    "EURJPY": ["EURUSD", "USDJPY", "NIKKEI"],
    "EURGBP": ["EURUSD", "GBPUSD", "UK10Y-EU10Y"],
    "XAUUSD": ["DXY", "US10Y", "VIX", "GOLD", "SPX"]  # Gold drivers: DXY inverse, real yields, risk-off, VIX
}

# Gold (XAUUSD) specific ATR/risk handling
XAU_CONFIG = {"sl_atr_mult": 1.8, "tp_atr_mult": 3.6, "sl_min_usd": 3.0, "lot": 0.01}

# Journal - Manual Trade Logger (Brain is information only, no auto-trade)
JOURNAL_PATH = "journal/trades.json"
JOURNAL_CSV = "journal/trades.csv"
MAX_DAILY_TRADES = 3
MAX_OPEN_POSITIONS = 1  # balance < 1000
JOURNAL_STALE_HOURS = 24  # OPEN trades older than this are auto-marked STALE

# News Feed config
NEWS_CONFIG = {"show_actual": True, "block_minutes_before": 60, "high_impact_only": False}

# Liquidity Limit Rule (H4 OPEN + ADX>40 + Dist>1.2 ATR)
LIQ_RULE_CONFIG = {"adx_threshold": 40, "dist_threshold_atr": 1.2, "liq_offset_atr": 0.3, "enabled": True}