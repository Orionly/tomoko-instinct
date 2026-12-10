"""
FOMCEngine — Autonomous FOMC Statement, SEP Dot-Plot, Press Conference & Minutes Summarizer.

Designed for traders who do NOT run Tomoko 24/7:
- On startup (non-blocking daemon thread) and periodically, checks federalreserve.gov
  (`fomccalendars.htm`) for the most recent completed FOMC meeting.
- If the latest meeting is not yet cached in `logs/fomc_cache.json`, or if new artifacts
  have since been posted (e.g., Press Conference Transcript PDF or FOMC Minutes 3 weeks later,
  or Phase 2 post-presser candles), it automatically synthesizes/upgrades the brief once and
  caches it permanently by meeting date.
- Pairs official Fed primary releases (Statement HTML, SEP/Dot-Plot tables, Presser PDF,
  Minutes HTML, plus previous meeting Statement/SEP for exact diffs) with authoritative
  Phase 1 (2:00-2:30 PM ET) & Phase 2 (2:30 PM ET-Close) price action sliced directly
  from Tomoko's PriceEngine broker candles and yfinance macro benchmarks (DXY, US10Y, SPX, NDX).
"""

import os
import re
import json
import time
import base64
import difflib
import logging
import threading
import urllib.request
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from bs4 import BeautifulSoup

import config

log = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOMC_CACHE_FILE = os.path.join(ROOT, "logs", "fomc_cache.json")

FED_BASE = "https://www.federalreserve.gov"
FED_CALENDAR_URL = f"{FED_BASE}/monetarypolicy/fomccalendars.htm"
NY_TZ = ZoneInfo("America/New_York")

TRACKED_PAIRS = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "GBPJPY", "EURJPY", "EURGBP"]
MACRO_BENCHMARKS = {
    "DXY": "DX-Y.NYB",
    "US10Y": "^TNX",
    "SPX": "^GSPC",
    "NDX": "^NDX",
}

MONTH_MAP = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


def _http_get_bytes(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Tomoko-FOMCEngine/1.0 (+https://localhost)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_text(url: str, timeout: float = 15.0) -> str:
    return _http_get_bytes(url, timeout=timeout).decode("utf-8", errors="ignore")


def _clean_text(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()


def _split_sentences(text: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+", _clean_text(text))
    return [p.strip() for p in parts if len(p.strip()) >= 20]


def _compute_statement_diff(prev_text: str, curr_text: str, max_items: int = 6) -> List[str]:
    """Compute concise sentence-level additions/removals between prior and current FOMC statements."""
    if not prev_text or not curr_text:
        return []
    prev_sents = _split_sentences(prev_text)
    curr_sents = _split_sentences(curr_text)
    sm = difflib.SequenceMatcher(None, prev_sents, curr_sents)
    changes: List[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag in ("replace", "insert"):
            for s in curr_sents[j1:j2]:
                changes.append(f"ADDED/UPDATED: {s[:220]}")
        if tag in ("replace", "delete"):
            for s in prev_sents[i1:i2]:
                changes.append(f"REMOVED: {s[:220]}")
        if len(changes) >= max_items:
            break
    return changes[:max_items]


def _extract_fed_article_text(html_str: str, max_chars: int = 24000) -> str:
    """Extract clean main prose/table text from a federalreserve.gov HTML page."""
    soup = BeautifulSoup(html_str, "html.parser")
    for tag in soup.select("script, style, nav, header, footer, .breadcrumb, .share, .sr-only"):
        tag.decompose()
    root = soup.select_one("#article") or soup.select_one("#content") or soup
    lines: List[str] = []
    for el in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "tr"]):
        if el.name == "tr":
            cells = [_clean_text(c.get_text(" ", strip=True)) for c in el.find_all(["th", "td"])]
            cells = [c for c in cells if c]
            if cells:
                lines.append(" | ".join(cells))
        else:
            # Skip paragraphs nested inside tables already captured via tr
            if el.find_parent("tr") is not None:
                continue
            txt = _clean_text(el.get_text(" ", strip=True))
            if txt and len(txt) > 3:
                lines.append(txt)
    joined = "\n".join(lines)
    if not joined:
        joined = _clean_text(root.get_text(" ", strip=True))
    return joined[:max_chars]


def _parse_meeting_end_date(year: int, month_text: str, day_text: str) -> Optional[str]:
    """Parse month ('December' or 'April/May') and day ('8-9*' or '30-1') into YYYY-MM-DD end date."""
    m_clean = re.sub(r"[^a-zA-Z/ ]", "", month_text or "").strip().lower()
    m_parts = [p.strip() for p in m_clean.split("/") if p.strip()]
    if not m_parts:
        return None
    end_month = MONTH_MAP.get(m_parts[-1])
    if not end_month:
        return None
    nums = re.findall(r"\d+", day_text or "")
    if not nums:
        return None
    end_day = int(nums[-1])
    try:
        return datetime(year, end_month, end_day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _meeting_decision_utc(meeting_date: str) -> datetime:
    """Return exact 2:00 PM America/New_York release timestamp converted to UTC."""
    dt_naive = datetime.strptime(meeting_date, "%Y-%m-%d").replace(hour=14, minute=0, second=0)
    dt_ny = dt_naive.replace(tzinfo=NY_TZ)
    return dt_ny.astimezone(timezone.utc)


def _pair_digits(symbol: str) -> int:
    if symbol in ("XAUUSD", "SPX", "NDX", "DXY", "US10Y"):
        return 2
    if "JPY" in symbol:
        return 3
    return 5


class FOMCEngine:
    """
    Autonomous FOMC Intelligence Engine.
    Catches up automatically whenever Tomoko runs after an FOMC meeting or Minutes release.
    """

    def __init__(self, price_engine=None, macro_engine=None, start_background: bool = True):
        self.price_engine = price_engine
        self.macro_engine = macro_engine
        self.api_key = getattr(config, "GEMINI_API_KEY", "")
        self.model = getattr(config, "GEMINI_MODEL", "gemini-2.5-flash")
        self.enable_web_grounding = bool(getattr(config, "BRIEFING_ENABLE_WEB_GROUNDING", True))

        self._lock = threading.Lock()
        self._gen_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._is_generating = False
        self._last_error: Optional[str] = None
        self._last_checked_utc: Optional[str] = None
        self._meetings: List[Dict[str, Any]] = []
        self._custom_summaries: List[Dict[str, Any]] = []

        self._load_cache()

        if start_background:
            self._bg_thread = threading.Thread(
                target=self._background_sync_loop,
                daemon=True,
                name="fomc-catchup-sync",
            )
            self._bg_thread.start()

    # -------------------------------------------------------------------------
    # Persistence
    # -------------------------------------------------------------------------

    def _load_cache(self) -> None:
        if not os.path.isfile(FOMC_CACHE_FILE):
            return
        try:
            with open(FOMC_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            with self._lock:
                self._meetings = list(data.get("meetings") or [])
                self._custom_summaries = list(data.get("custom_summaries") or [])
                self._last_checked_utc = data.get("last_checked_utc")
            log.info("[FOMCEngine] Loaded %d cached FOMC meeting briefs.", len(self._meetings))
        except Exception as e:
            log.warning("[FOMCEngine] Failed loading cache: %s", e)

    def _save_cache(self) -> None:
        try:
            os.makedirs(os.path.dirname(FOMC_CACHE_FILE), exist_ok=True)
            with self._lock:
                payload = {
                    "last_checked_utc": self._last_checked_utc,
                    "meetings": sorted(
                        self._meetings,
                        key=lambda m: str(m.get("meeting_date") or ""),
                        reverse=True,
                    )[:8],
                    "custom_summaries": self._custom_summaries[:5],
                }
            with open(FOMC_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except Exception as e:
            log.warning("[FOMCEngine] Failed saving cache: %s", e)

    # -------------------------------------------------------------------------
    # Official Fed Calendar & Document Discovery
    # -------------------------------------------------------------------------

    def fetch_fomc_calendar_index(self) -> List[Dict[str, Any]]:
        """Scrape federalreserve.gov FOMC calendar for completed/scheduled meetings and links."""
        html_str = _http_get_text(FED_CALENDAR_URL, timeout=15.0)
        soup = BeautifulSoup(html_str, "html.parser")
        meetings: List[Dict[str, Any]] = []

        for panel in soup.select(".panel.panel-default"):
            heading = panel.select_one(".panel-heading")
            heading_txt = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
            year_match = re.search(r"(20\d{2})", heading_txt)
            if not year_match:
                continue
            year = int(year_match.group(1))

            for row in panel.select(".fomc-meeting"):
                month_el = row.select_one(".fomc-meeting__month")
                date_el = row.select_one(".fomc-meeting__date")
                month_txt = _clean_text(month_el.get_text(" ", strip=True)) if month_el else ""
                date_txt = _clean_text(date_el.get_text(" ", strip=True)) if date_el else ""
                if not month_txt or not date_txt:
                    continue
                if "unscheduled" in row.get_text(" ", strip=True).lower() and not row.select("a"):
                    continue

                meeting_date = _parse_meeting_end_date(year, month_txt, date_txt)
                if not meeting_date:
                    continue

                links: Dict[str, str] = {}
                for a in row.select("a"):
                    href = str(a.get("href") or "").strip()
                    if not href:
                        continue
                    full_url = href if href.startswith("http") else f"{FED_BASE}{href}"
                    lower_href = href.lower()
                    link_txt = _clean_text(a.get_text(" ", strip=True)).lower()
                    if "pressreleases/monetary" in lower_href and lower_href.endswith(".htm") and "a1.htm" not in lower_href:
                        links["statement_url"] = full_url
                    elif "fomcpresconf" in lower_href:
                        links["presconf_page_url"] = full_url
                    elif "fomcprojtabl" in lower_href and lower_href.endswith(".htm"):
                        links["sep_url"] = full_url
                    elif "fomcminutes" in lower_href and lower_href.endswith(".htm"):
                        links["minutes_url"] = full_url
                    elif "statement" in link_txt and lower_href.endswith(".pdf") and "statement_pdf_url" not in links:
                        links["statement_pdf_url"] = full_url

                is_sep = ("*" in date_txt) or ("sep_url" in links)
                meetings.append({
                    "meeting_date": meeting_date,
                    "meeting_label": f"{month_txt} {date_txt.replace('*', '').strip()}, {year}",
                    "year": year,
                    "is_sep": is_sep,
                    "statement_url": links.get("statement_url"),
                    "presconf_page_url": links.get("presconf_page_url"),
                    "sep_url": links.get("sep_url"),
                    "minutes_url": links.get("minutes_url"),
                })

        # Deduplicate by meeting_date keeping the richest link set
        by_date: Dict[str, Dict[str, Any]] = {}
        for m in meetings:
            md = m["meeting_date"]
            if md not in by_date or sum(bool(m.get(k)) for k in ("statement_url", "presconf_page_url", "sep_url", "minutes_url")) > sum(bool(by_date[md].get(k)) for k in ("statement_url", "presconf_page_url", "sep_url", "minutes_url")):
                by_date[md] = m

        return sorted(by_date.values(), key=lambda x: x["meeting_date"], reverse=True)

    @staticmethod
    def _is_meeting_released(meeting: Dict[str, Any], now_utc: Optional[datetime] = None) -> bool:
        """True if meeting has completed (>= 14:05 ET on decision day) or statement link is live."""
        if meeting.get("statement_url"):
            return True
        now = now_utc or datetime.now(timezone.utc)
        release_utc = _meeting_decision_utc(meeting["meeting_date"]) + timedelta(minutes=5)
        return now >= release_utc

    @staticmethod
    def _find_presconf_pdf_url(presconf_page_url: Optional[str]) -> Optional[str]:
        if not presconf_page_url:
            return None
        try:
            html_str = _http_get_text(presconf_page_url, timeout=12.0)
            soup = BeautifulSoup(html_str, "html.parser")
            for a in soup.select("a"):
                href = str(a.get("href") or "").strip()
                txt = _clean_text(a.get_text(" ", strip=True)).lower()
                if href.lower().endswith(".pdf") and ("presconf" in href.lower() or "transcript" in txt):
                    return href if href.startswith("http") else f"{FED_BASE}{href}"
        except Exception as e:
            log.debug("[FOMCEngine] Presconf PDF lookup note: %s", e)
        return None

    # -------------------------------------------------------------------------
    # Exact Broker & Macro Candle Reaction Slicing (Zero Hallucinated Prices)
    # -------------------------------------------------------------------------

    @staticmethod
    def _slice_df_reaction(df: pd.DataFrame, ts_col: Optional[str], decision_utc: datetime, digits: int) -> Optional[Dict[str, Any]]:
        if df is None or df.empty:
            return None
        work = df.copy()
        if ts_col and ts_col in work.columns:
            ts = pd.to_datetime(work[ts_col], errors="coerce", utc=True)
        else:
            ts = pd.to_datetime(work.index, errors="coerce", utc=True)
        work["_utc"] = ts
        work = work.dropna(subset=["_utc"]).sort_values("_utc")
        if work.empty:
            return None

        col_open = "open" if "open" in work.columns else "Open"
        col_high = "high" if "high" in work.columns else "High"
        col_low = "low" if "low" in work.columns else "Low"
        col_close = "close" if "close" in work.columns else "Close"

        # Pre-decision: last bar strictly before decision_utc (up to 6h prior)
        pre_df = work[(work["_utc"] < decision_utc) & (work["_utc"] >= decision_utc - timedelta(hours=6))]
        if pre_df.empty:
            return None
        pre_price = round(float(pre_df[col_close].iloc[-1]), digits)

        # Phase 1: Statement + SEP [14:00 ET, 14:30 ET) -> [decision_utc, decision_utc + 30m)
        p1_end = decision_utc + timedelta(minutes=30)
        p1_df = work[(work["_utc"] >= decision_utc) & (work["_utc"] < p1_end)]
        # Fallback if using 1h bars where the 19:00 bar covers 19:00-20:00
        if p1_df.empty:
            p1_df = work[(work["_utc"] >= decision_utc) & (work["_utc"] < decision_utc + timedelta(minutes=60))]

        # Phase 2: Presser + Follow-through [14:30 ET, 17:00 ET]
        p2_start = decision_utc + timedelta(minutes=30)
        p2_end = decision_utc + timedelta(hours=3)
        p2_df = work[(work["_utc"] >= p2_start) & (work["_utc"] <= p2_end)]

        # Full FOMC window [decision_utc, decision_utc + 4h]
        sess_df = work[(work["_utc"] >= decision_utc) & (work["_utc"] <= decision_utc + timedelta(hours=4))]
        if sess_df.empty:
            return None

        sess_high = round(float(sess_df[col_high].max()), digits)
        sess_low = round(float(sess_df[col_low].min()), digits)

        p1_high = round(float(p1_df[col_high].max()), digits) if not p1_df.empty else None
        p1_low = round(float(p1_df[col_low].min()), digits) if not p1_df.empty else None
        p1_close = round(float(p1_df[col_close].iloc[-1]), digits) if not p1_df.empty else None

        p2_high = round(float(p2_df[col_high].max()), digits) if not p2_df.empty else None
        p2_low = round(float(p2_df[col_low].min()), digits) if not p2_df.empty else None
        p2_close = round(float(p2_df[col_close].iloc[-1]), digits) if not p2_df.empty else None

        # Post-FOMC Asia/next-session follow-through [decision_utc + 4h, decision_utc + 18h]
        asia_df = work[(work["_utc"] > decision_utc + timedelta(hours=4)) & (work["_utc"] <= decision_utc + timedelta(hours=18))]
        asia_close = round(float(asia_df[col_close].iloc[-1]), digits) if not asia_df.empty else None

        p1_chg_pct = round(((p1_close - pre_price) / pre_price) * 100.0, 2) if (p1_close and pre_price) else None
        p2_chg_pct = round(((p2_close - p1_close) / p1_close) * 100.0, 2) if (p2_close and p1_close) else None
        net_chg_pct = round(((p2_close - pre_price) / pre_price) * 100.0, 2) if (p2_close and pre_price) else None

        pattern = "CONTAINED"
        if p1_chg_pct is not None and p2_chg_pct is not None:
            if (p1_chg_pct > 0.12 and p2_chg_pct < -0.12) or (p1_chg_pct < -0.12 and p2_chg_pct > 0.12):
                pattern = "WHIPSAW_REVERSAL"
            elif p1_chg_pct > 0.12 and p2_chg_pct >= 0:
                pattern = "BULLISH_CONTINUATION"
            elif p1_chg_pct < -0.12 and p2_chg_pct <= 0:
                pattern = "BEARISH_CONTINUATION"

        return {
            "pre_price": pre_price,
            "phase1_high": p1_high,
            "phase1_low": p1_low,
            "phase1_close": p1_close,
            "phase1_chg_pct": p1_chg_pct,
            "phase2_high": p2_high,
            "phase2_low": p2_low,
            "phase2_close": p2_close,
            "phase2_chg_pct": p2_chg_pct,
            "net_chg_pct": net_chg_pct,
            "battleground_low": sess_low,
            "battleground_high": sess_high,
            "battleground_range": f"{sess_low} - {sess_high}",
            "asia_latest": asia_close,
            "pattern": pattern,
        }

    def _compute_market_reaction_snapshot(self, meeting_date: str) -> Dict[str, Any]:
        """Compute exact Phase 1 & Phase 2 reaction numbers from MT5 broker candles + yfinance."""
        decision_utc = _meeting_decision_utc(meeting_date)
        now_utc = datetime.now(timezone.utc)
        age_hours = (now_utc - decision_utc).total_seconds() / 3600.0

        pairs_rx: Dict[str, Any] = {}
        if self.price_engine is not None:
            for sym in TRACKED_PAIRS:
                digits = _pair_digits(sym)
                sliced = None
                for tf, cnt in (("M15", 600), ("H1", 500)):
                    try:
                        df = self.price_engine.get_rates(sym, tf, count=cnt)
                        sliced = self._slice_df_reaction(df, "time", decision_utc, digits)
                        if sliced:
                            sliced["source_tf"] = tf
                            break
                    except Exception:
                        continue
                if sliced:
                    pairs_rx[sym] = sliced

        macro_rx: Dict[str, Any] = {}
        # Use 15m yfinance if meeting was within last 50 days, otherwise 1h
        interval = "15m" if age_hours <= 50 * 24 else "1h"
        period = "5d" if age_hours <= 4 * 24 else "1mo"
        if age_hours <= 55 * 24:
            for key, tk in MACRO_BENCHMARKS.items():
                try:
                    df = yf.Ticker(tk).history(period=period, interval=interval)
                    sliced = self._slice_df_reaction(df, None, decision_utc, 2)
                    if sliced:
                        sliced["source_tf"] = f"yf_{interval}"
                        macro_rx[key] = sliced
                except Exception as e:
                    log.debug("[FOMCEngine] yfinance slice failed for %s: %s", tk, e)

        return {
            "decision_utc": decision_utc.isoformat(),
            "phase2_complete": age_hours >= 3.0,
            "pairs": pairs_rx,
            "macro": macro_rx,
        }

    # -------------------------------------------------------------------------
    # Gemini & Deterministic Synthesis
    # -------------------------------------------------------------------------

    def _fetch_grounded_presser_context(self, meeting: Dict[str, Any]) -> str:
        """
        Lightweight Google Search Grounding step used when Press Conference PDF is not yet
        posted on federalreserve.gov OR to capture immediate equity/Asia follow-through color.
        """
        if not self.api_key or not self.enable_web_grounding:
            return ""
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        prompt = (
            f"Search financial news coverage for the Federal Reserve FOMC meeting on {meeting['meeting_label']} "
            f"(decision date {meeting['meeting_date']}). Summarize concisely (max 220 words):\n"
            "1. Who the Fed Chair is and any key Q&A remarks / press conference tone shift (hawkish vs dovish pushback vs dots).\n"
            "2. Notable equity reaction (S&P 500, Nasdaq, Dow) and US Treasury yield moves during the statement vs press conference.\n"
            "3. Asia / next-session market follow-through if already open.\n"
            "Only report verified facts; do not invent numbers."
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
        }).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=25.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                parts = raw.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                return "\n".join(str(p.get("text", "")).strip() for p in parts if p.get("text")).strip()
        except Exception as e:
            log.debug("[FOMCEngine] Grounded presser search skipped: %s", e)
            return ""

    def _call_gemini_fomc_synthesis(
        self,
        meeting: Dict[str, Any],
        statement_text: str,
        prev_statement_text: str,
        statement_diff: List[str],
        sep_text: str,
        prev_sep_text: str,
        minutes_text: str,
        presconf_pdf_bytes: Optional[bytes],
        grounded_context: str,
        market_reaction: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not self.api_key:
            return None

        system_prompt = (
            "You are an institutional FICC Macro & FX Strategist writing a crisp Post-FOMC Tactical Playbook "
            "for a discretionary trader trading XAUUSD, EURUSD, GBPUSD, USDJPY, GBPJPY, EURJPY, and EURGBP.\n"
            "RULES:\n"
            "1. Be ultra-scannable, factual, and zero fluff (the trader refuses to read a 25-page transcript).\n"
            "2. Identify the TRUE surprise (whether it was the rate decision, Statement wording change, SEP dot plot shift, "
            "or Chair press conference tone vs. the dots).\n"
            "3. For all prices across XAUUSD, FX pairs, DXY, US10Y, SPX, NDX: use ONLY the exact verified numbers in "
            "`AUTHORITATIVE_MARKET_REACTION_JSON` when quoting levels or ranges. NEVER hallucinate or override broker levels.\n"
            "4. Distinguish Phase 1 (2:00 PM ET Statement + SEP spike) vs. Phase 2 (2:30 PM ET Press Conference reaction/whipsaw).\n"
            "5. Respond ONLY with valid JSON matching the exact schema."
        )

        # Compact market reaction for prompt
        compact_rx = {
            "pairs": market_reaction.get("pairs", {}),
            "macro": market_reaction.get("macro", {}),
            "phase2_complete": market_reaction.get("phase2_complete", False),
        }

        text_prompt = f"""Synthesize the FOMC meeting for {meeting['meeting_label']} (Decision Date: {meeting['meeting_date']}).

AUTHORITATIVE_MARKET_REACTION_JSON (100% authoritative for Phase 1 [14:00-14:30 ET], Phase 2 [14:30-17:00 ET], and Battleground High-Low ranges):
{json.dumps(compact_rx, separators=(",", ":"))}

CURRENT FOMC STATEMENT:
{statement_text[:9000] if statement_text else "Not available"}

AUTOMATED STATEMENT DIFF VS PRIOR MEETING:
{json.dumps(statement_diff, ensure_ascii=False) if statement_diff else "No diff available"}

PRIOR FOMC STATEMENT (FOR COMPARISON):
{prev_statement_text[:4000] if prev_statement_text else "Not available"}

CURRENT SEP / DOT PLOT TABLES (IF SEP MEETING):
{sep_text[:10000] if sep_text else "Not an SEP meeting"}

PRIOR SEP / DOT PLOT TABLES (FOR COMPARISON):
{prev_sep_text[:6000] if prev_sep_text else "Not available"}

FOMC MINUTES (IF RELEASED):
{minutes_text[:12000] if minutes_text else "Not yet released"}

PRESS CONFERENCE & FOLLOW-THROUGH SEARCH CONTEXT:
{grounded_context[:3000] if grounded_context else "See attached Press Conference PDF if present."}

Respond ONLY with valid JSON matching this exact structure:
{{
  "meeting_date": "{meeting['meeting_date']}",
  "meeting_label": "{meeting['meeting_label']}",
  "chair": "Full name of Fed Chair",
  "stance": "HAWKISH | DOVISH | NEUTRAL_HOLD | MIXED_WHIPSAW",
  "rate_action": "e.g. +25 bps Hike / Hold / -25 bps Cut",
  "target_range": "e.g. 4.00% - 4.25%",
  "vote_split": "e.g. 12-0 Unanimous",
  "headline_takeaway": "1 crisp sentence stating what actually surprised markets (e.g. dots vs hike vs presser tone).",
  "decision_bullets": [
    "3-5 crisp bullets covering bps move, vote split, Chair, firm/soft statement language, and exact key quote."
  ],
  "statement_changes": [
    "2-4 concise bullets on what changed in wording vs prior meeting (or 'Statement language largely unchanged' if minimal)."
  ],
  "surprise_section": {{
    "title": "Short title e.g. 'Why markets reacted to the dots, not the hike' or 'Presser pushback vs statement'",
    "bullets": [
      "4-6 crisp bullets with exact numbers from SEP/dots/projections/presser (e.g. 2027 median dot X% vs Y% prior, GDP/PCE revisions, dot distribution, Chair's stance)."
    ],
    "in_short": "1-sentence takeaway starting with 'In short:'"
  }},
  "minutes_highlights": [
    "If FOMC Minutes text is provided above, 3-5 crisp bullets on internal hawk/dove split, QT/balance sheet, and risk balance; otherwise empty array []."
  ],
  "market_reaction": {{
    "phase1_title": "First reaction (2:00 PM ET Statement + SEP) — e.g. Risk-off / Hawkish spike",
    "phase1_bullets": [
      "3-4 bullets citing exact DXY, US10Y, SPX/NDX, and Gold/FX moves from AUTHORITATIVE_MARKET_REACTION_JSON."
    ],
    "phase2_title": "Second reaction (2:30 PM ET Press Conference) — e.g. Partial reversal / Continuation",
    "phase2_bullets": [
      "3-4 bullets explaining Chair's Q&A tone and exact reversal/follow-through levels."
    ],
    "asia_follow_through": "1 sentence on next-session / Asia follow-through if available, else empty string."
  }},
  "pair_read_through": {{
    "XAUUSD": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences with battleground levels."}},
    "EURUSD": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "GBPUSD": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "USDJPY": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "GBPJPY": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "EURJPY": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "EURGBP": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "DXY": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}},
    "EQUITIES": {{"bias": "BEARISH|BULLISH|MIXED|RANGE", "battleground_range": "from JSON", "summary": "1-2 tactical sentences."}}
  }},
  "bottom_line": "1-2 sentences synthesizing the decision, the real surprise, Phase 1 vs Phase 2 reaction, and tactical stance."
}}"""

        parts: List[Dict[str, Any]] = [{"text": f"{system_prompt}\n\n{text_prompt}"}]
        if presconf_pdf_bytes and len(presconf_pdf_bytes) <= 8 * 1024 * 1024:
            parts.append({
                "inline_data": {
                    "mime_type": "application/pdf",
                    "data": base64.b64encode(presconf_pdf_bytes).decode("ascii"),
                }
            })

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        gen_cfg: Dict[str, Any] = {
            "responseMimeType": "application/json",
            "maxOutputTokens": 12288,
        }
        if "2.5" in str(self.model):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

        body = json.dumps({
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")

        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90.0) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
            txt = raw["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(txt)
            if isinstance(parsed, list) and parsed:
                parsed = parsed[0]
            return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _build_rule_based_summary(
        meeting: Dict[str, Any],
        statement_text: str,
        statement_diff: List[str],
        market_reaction: Dict[str, Any],
        reason: str = "",
    ) -> Dict[str, Any]:
        """Deterministic fallback brief using official Statement text + exact broker candle reaction."""
        st_lower = (statement_text or "").lower()
        rate_action = "Rate Hold"
        stance = "NEUTRAL_HOLD"
        if "raise the target range" in st_lower:
            rate_action = "Rate Hike (+25 bps)" if "1/4 percentage point" in st_lower else "Rate Hike"
            stance = "HAWKISH"
        elif "lower the target range" in st_lower:
            rate_action = "Rate Cut (-25 bps)" if "1/4 percentage point" in st_lower else "Rate Cut"
            stance = "DOVISH"

        m_range = re.search(r"to\s+([0-9\-/]+\s+to\s+[0-9\-/]+\s+percent)", statement_text or "", re.IGNORECASE)
        target_range = m_range.group(1) if m_range else "See Official Statement"
        m_vote = re.search(r"(\d+\s*[-–]\s*\d+\s*vote|\d+\s+to\s+\d+)", statement_text or "", re.IGNORECASE)
        vote_split = m_vote.group(1) if m_vote else "FOMC Committee Vote"

        sents = _split_sentences(statement_text)[:4]
        xau = (market_reaction.get("pairs") or {}).get("XAUUSD", {})
        eur = (market_reaction.get("pairs") or {}).get("EURUSD", {})
        jpy = (market_reaction.get("pairs") or {}).get("USDJPY", {})
        dxy = (market_reaction.get("macro") or {}).get("DXY", {})

        if xau.get("pattern") == "WHIPSAW_REVERSAL":
            stance = "MIXED_WHIPSAW"

        p1_bullets = []
        p2_bullets = []
        for lbl, rx in (("DXY", dxy), ("XAUUSD", xau), ("EURUSD", eur), ("USDJPY", jpy)):
            if rx:
                p1_bullets.append(
                    f"{lbl}: Pre {rx.get('pre_price')} -> Phase 1 (2:00 PM ET) range {rx.get('phase1_low')} - {rx.get('phase1_high')}, close {rx.get('phase1_close')} ({rx.get('phase1_chg_pct', 0):+}%)"
                )
                if rx.get("phase2_close") is not None:
                    p2_bullets.append(
                        f"{lbl}: Phase 2 (2:30 PM+ ET) range {rx.get('phase2_low')} - {rx.get('phase2_high')}, close {rx.get('phase2_close')} ({rx.get('phase2_chg_pct', 0):+}% vs P1)"
                    )

        pair_rt: Dict[str, Dict[str, str]] = {}
        for sym in TRACKED_PAIRS:
            rx = (market_reaction.get("pairs") or {}).get(sym, {})
            net = rx.get("net_chg_pct")
            bias = "BULLISH" if (net is not None and net > 0.15) else ("BEARISH" if (net is not None and net < -0.15) else "MIXED")
            pair_rt[sym] = {
                "bias": bias,
                "battleground_range": rx.get("battleground_range", "N/A"),
                "summary": (
                    f"Pre-FOMC {rx.get('pre_price')} -> Battleground {rx.get('battleground_range')} "
                    f"(net {net:+}%, pattern {rx.get('pattern', 'N/A')})."
                    if rx else "Awaiting FOMC candle slice."
                ),
            }
        pair_rt["DXY"] = {
            "bias": "MIXED",
            "battleground_range": dxy.get("battleground_range", "N/A"),
            "summary": f"DXY traded {dxy.get('battleground_range', 'N/A')} around FOMC." if dxy else "See DXY live strip.",
        }
        pair_rt["EQUITIES"] = {
            "bias": "MIXED",
            "battleground_range": ((market_reaction.get("macro") or {}).get("SPX") or {}).get("battleground_range", "N/A"),
            "summary": "S&P 500 FOMC window sliced directly from market feed.",
        }

        return {
            "meeting_date": meeting["meeting_date"],
            "meeting_label": meeting["meeting_label"],
            "chair": "Federal Reserve Chair",
            "stance": stance,
            "rate_action": rate_action,
            "target_range": target_range,
            "vote_split": vote_split,
            "headline_takeaway": f"Official FOMC release ({rate_action}, {target_range})." + (f" [Rule-based fallback: {reason}]" if reason else ""),
            "decision_bullets": sents or ["Official FOMC statement parsed."],
            "statement_changes": statement_diff or ["Statement wording diff computed when prior statement is available."],
            "surprise_section": {
                "title": "FOMC Policy & Candle Reaction Summary",
                "bullets": p1_bullets[:3] or ["Statement parsed directly from federalreserve.gov."],
                "in_short": f"In short: {rate_action} ({target_range}); broker candles show {xau.get('pattern', 'FOMC volatility')} on Gold.",
            },
            "minutes_highlights": [],
            "market_reaction": {
                "phase1_title": "First reaction (2:00 PM ET Statement + SEP)",
                "phase1_bullets": p1_bullets or ["No intraday Phase 1 candle window cached."],
                "phase2_title": "Second reaction (2:30 PM ET Press Conference)",
                "phase2_bullets": p2_bullets or ["Awaiting Phase 2 presser candle window."],
                "asia_follow_through": "",
            },
            "pair_read_through": pair_rt,
            "bottom_line": f"FOMC delivered {rate_action} ({target_range}). Key broker battleground on XAUUSD: {xau.get('battleground_range', 'N/A')}.",
        }

    # -------------------------------------------------------------------------
    # Core Catch-Up & Synthesis Pipeline
    # -------------------------------------------------------------------------

    def _summarize_meeting(
        self,
        meeting: Dict[str, Any],
        prev_statement_meeting: Optional[Dict[str, Any]] = None,
        prev_sep_meeting: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        md = meeting["meeting_date"]
        log.info("[FOMCEngine] Synthesizing FOMC brief for %s (%s)...", meeting["meeting_label"], md)

        statement_text = ""
        if meeting.get("statement_url"):
            try:
                statement_text = _extract_fed_article_text(_http_get_text(meeting["statement_url"]))
            except Exception as e:
                log.warning("[FOMCEngine] Statement fetch failed for %s: %s", md, e)

        prev_statement_text = ""
        if prev_statement_meeting and prev_statement_meeting.get("statement_url"):
            try:
                prev_statement_text = _extract_fed_article_text(_http_get_text(prev_statement_meeting["statement_url"]))
            except Exception:
                pass

        statement_diff = _compute_statement_diff(prev_statement_text, statement_text)

        sep_text = ""
        if meeting.get("sep_url"):
            try:
                sep_text = _extract_fed_article_text(_http_get_text(meeting["sep_url"]), max_chars=18000)
            except Exception as e:
                log.warning("[FOMCEngine] SEP fetch failed for %s: %s", md, e)

        prev_sep_text = ""
        if prev_sep_meeting and prev_sep_meeting.get("sep_url"):
            try:
                prev_sep_text = _extract_fed_article_text(_http_get_text(prev_sep_meeting["sep_url"]), max_chars=12000)
            except Exception:
                pass

        minutes_text = ""
        if meeting.get("minutes_url"):
            try:
                minutes_text = _extract_fed_article_text(_http_get_text(meeting["minutes_url"]), max_chars=24000)
            except Exception as e:
                log.warning("[FOMCEngine] Minutes fetch failed for %s: %s", md, e)

        presconf_pdf_url = self._find_presconf_pdf_url(meeting.get("presconf_page_url"))
        presconf_pdf_bytes: Optional[bytes] = None
        if presconf_pdf_url:
            try:
                presconf_pdf_bytes = _http_get_bytes(presconf_pdf_url, timeout=20.0)
            except Exception as e:
                log.warning("[FOMCEngine] Presconf PDF download failed: %s", e)

        market_reaction = self._compute_market_reaction_snapshot(md)

        # Run grounded search if presser PDF isn't up yet OR to capture equity/Asia follow-through
        grounded_context = self._fetch_grounded_presser_context(meeting)

        engine_mode = "GEMINI_FOMC_AI"
        fallback_reason = None
        summary = None
        try:
            summary = self._call_gemini_fomc_synthesis(
                meeting=meeting,
                statement_text=statement_text,
                prev_statement_text=prev_statement_text,
                statement_diff=statement_diff,
                sep_text=sep_text,
                prev_sep_text=prev_sep_text,
                minutes_text=minutes_text,
                presconf_pdf_bytes=presconf_pdf_bytes,
                grounded_context=grounded_context,
                market_reaction=market_reaction,
            )
        except Exception as e:
            fallback_reason = f"{type(e).__name__}: {e}"
            log.warning("[FOMCEngine] Gemini synthesis failed (%s). Falling back to rule-based.", fallback_reason)

        if not summary:
            engine_mode = "RULE_BASED_FALLBACK"
            if not fallback_reason and not self.api_key:
                fallback_reason = "GEMINI_API_KEY not configured"
            summary = self._build_rule_based_summary(
                meeting=meeting,
                statement_text=statement_text,
                statement_diff=statement_diff,
                market_reaction=market_reaction,
                reason=fallback_reason or "",
            )

        # Attach metadata & exact authoritative candle snapshot for UI & upgrade tracking
        summary["meeting_date"] = md
        summary["meeting_label"] = summary.get("meeting_label") or meeting["meeting_label"]
        summary["is_sep"] = bool(meeting.get("is_sep"))
        summary["engine_mode"] = engine_mode
        summary["fallback_reason"] = fallback_reason
        summary["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
        summary["market_reaction_data"] = market_reaction
        summary["sources"] = {
            "statement_url": meeting.get("statement_url"),
            "sep_url": meeting.get("sep_url"),
            "presconf_page_url": meeting.get("presconf_page_url"),
            "presconf_pdf_url": presconf_pdf_url,
            "minutes_url": meeting.get("minutes_url"),
            "has_statement": bool(statement_text),
            "has_sep": bool(sep_text),
            "has_presconf_pdf": bool(presconf_pdf_bytes),
            "has_minutes": bool(minutes_text),
            "has_phase2_candles": bool(market_reaction.get("phase2_complete")),
        }
        return summary

    def _needs_upgrade(self, cached: Optional[Dict[str, Any]], meeting: Dict[str, Any], presconf_pdf_url: Optional[str]) -> bool:
        """Determine if cached meeting is missing or has newly released Fed/market artifacts."""
        if not cached:
            return True
        src = cached.get("sources") or {}
        # Upgrade if previously rule-based and API key is now available
        if cached.get("engine_mode") == "RULE_BASED_FALLBACK" and self.api_key:
            return True
        if meeting.get("statement_url") and not src.get("has_statement"):
            return True
        if meeting.get("sep_url") and not src.get("has_sep"):
            return True
        if presconf_pdf_url and not src.get("has_presconf_pdf"):
            return True
        if meeting.get("minutes_url") and not src.get("has_minutes"):
            return True
        # Upgrade once Phase 2 presser window (17:00 ET) has completed if generated mid-meeting
        release_utc = _meeting_decision_utc(meeting["meeting_date"])
        if datetime.now(timezone.utc) >= release_utc + timedelta(hours=3) and not src.get("has_phase2_candles"):
            return True
        return False

    def sync_latest(self, force: bool = False, meeting_date: Optional[str] = None) -> Dict[str, Any]:
        """
        Check federalreserve.gov for the latest completed FOMC meeting(s) and catch up
        automatically if not cached or if newly released artifacts (PDF / Minutes) exist.
        """
        with self._gen_lock:
            self._is_generating = True
            self._last_error = None
            try:
                index = self.fetch_fomc_calendar_index()
                now_utc = datetime.now(timezone.utc)
                with self._lock:
                    self._last_checked_utc = now_utc.isoformat()

                released = [m for m in index if self._is_meeting_released(m, now_utc)]
                if not released:
                    self._save_cache()
                    return self.get_latest_payload()

                target_list = [m for m in released if m["meeting_date"] == meeting_date] if meeting_date else released[:1]
                if not target_list:
                    target_list = released[:1]

                # Also seed up to 1 prior meeting if cache is completely empty so user has history
                if not self._meetings and not meeting_date and len(released) > 1:
                    target_list = released[:2]

                changed = False
                for target in target_list:
                    md = target["meeting_date"]
                    with self._lock:
                        existing = next((x for x in self._meetings if x.get("meeting_date") == md), None)
                    presconf_pdf_url = self._find_presconf_pdf_url(target.get("presconf_page_url"))
                    if not force and not self._needs_upgrade(existing, target, presconf_pdf_url):
                        continue

                    idx_pos = next((i for i, x in enumerate(released) if x["meeting_date"] == md), -1)
                    prev_stmt = released[idx_pos + 1] if (idx_pos >= 0 and idx_pos + 1 < len(released)) else None
                    prev_sep = next((x for x in released[idx_pos + 1:] if x.get("sep_url")), None) if idx_pos >= 0 else None

                    summary = self._summarize_meeting(target, prev_stmt, prev_sep)
                    with self._lock:
                        self._meetings = [x for x in self._meetings if x.get("meeting_date") != md]
                        self._meetings.insert(0, summary)
                        self._meetings.sort(key=lambda x: str(x.get("meeting_date") or ""), reverse=True)
                    changed = True

                if changed or not os.path.isfile(FOMC_CACHE_FILE):
                    self._save_cache()
                return self.get_latest_payload()
            except Exception as e:
                self._last_error = f"{type(e).__name__}: {e}"
                log.warning("[FOMCEngine] sync_latest error: %s", self._last_error)
                return self.get_latest_payload()
            finally:
                self._is_generating = False

    def summarize_custom_text(self, raw_text: str, title: str = "Custom FOMC Transcript / Text") -> Dict[str, Any]:
        """On-demand summarizer when user pastes a live FOMC transcript, article, or speech."""
        cleaned = (raw_text or "").strip()
        if len(cleaned) < 60:
            raise ValueError("Please paste at least 60 characters of FOMC transcript or text to summarize.")

        if not self.api_key:
            sents = _split_sentences(cleaned)[:6]
            res = {
                "meeting_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "meeting_label": title,
                "chair": "Federal Reserve",
                "stance": "CUSTOM_PASTE",
                "rate_action": "Custom Transcript",
                "target_range": "—",
                "vote_split": "—",
                "headline_takeaway": sents[0] if sents else cleaned[:220],
                "decision_bullets": sents or [cleaned[:280]],
                "statement_changes": [],
                "surprise_section": {"title": "Extracted Highlights (Rule-Based)", "bullets": sents, "in_short": "Configure GEMINI_API_KEY for full institutional synthesis."},
                "minutes_highlights": [],
                "market_reaction": {"phase1_title": "Custom Transcript", "phase1_bullets": [], "phase2_title": "Key Points", "phase2_bullets": sents, "asia_follow_through": ""},
                "pair_read_through": {},
                "bottom_line": sents[0] if sents else cleaned[:220],
                "engine_mode": "RULE_BASED_FALLBACK",
                "is_custom": True,
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            return res

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        gen_cfg: Dict[str, Any] = {"responseMimeType": "application/json", "maxOutputTokens": 8192}
        if "2.5" in str(self.model):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

        prompt = (
            f"Summarize the following FOMC / Federal Reserve transcript or article ('{title}') into a concise, "
            "trader-first institutional brief so the user does not have to read the full transcript.\n\n"
            f"TEXT:\n{cleaned[:36000]}\n\n"
            "Respond ONLY with valid JSON with keys: "
            "meeting_label, chair, stance (HAWKISH|DOVISH|NEUTRAL_HOLD|MIXED_WHIPSAW), rate_action, target_range, vote_split, "
            "headline_takeaway, decision_bullets (3-5), surprise_section ({title, bullets, in_short}), "
            "market_reaction ({phase1_title, phase1_bullets, phase2_title, phase2_bullets, asia_follow_through}), "
            "pair_read_through ({XAUUSD, EURUSD, GBPUSD, USDJPY, GBPJPY, EURJPY, EURGBP, DXY, EQUITIES} each with {bias, battleground_range, summary}), "
            "bottom_line."
        )
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_cfg}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(raw["candidates"][0]["content"]["parts"][0]["text"])
            if isinstance(parsed, list) and parsed:
                parsed = parsed[0]
            parsed["is_custom"] = True
            parsed["engine_mode"] = "GEMINI_FOMC_AI"
            parsed["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._custom_summaries.insert(0, parsed)
                self._custom_summaries = self._custom_summaries[:5]
            self._save_cache()
            return parsed

    def _background_sync_loop(self) -> None:
        # Short initial yield so FastAPI binds port immediately without delay
        time.sleep(2.0)
        while not self._stop_event.is_set():
            try:
                self.sync_latest(force=False)
            except Exception as e:
                log.debug("[FOMCEngine] Background sync note: %s", e)
            # Recheck every 30 minutes for newly posted presser PDF or FOMC Minutes
            self._stop_event.wait(1800.0)

    # -------------------------------------------------------------------------
    # Public Query & Battle-Plan Integration Helpers
    # -------------------------------------------------------------------------

    def get_latest_payload(self, symbol: Optional[str] = None, meeting_date: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            meetings = list(self._meetings)
            customs = list(self._custom_summaries)
            last_checked = self._last_checked_utc
        selected = None
        if meeting_date:
            selected = next((m for m in meetings if m.get("meeting_date") == meeting_date), None)
        if not selected and meetings:
            selected = meetings[0]

        pair_focus = None
        if selected and symbol:
            sym = symbol.upper()
            pair_focus = {
                "symbol": sym,
                "read_through": (selected.get("pair_read_through") or {}).get(sym),
                "reaction_candles": ((selected.get("market_reaction_data") or {}).get("pairs") or {}).get(sym),
            }

        return {
            "latest": selected,
            "meetings": [
                {
                    "meeting_date": m.get("meeting_date"),
                    "meeting_label": m.get("meeting_label"),
                    "stance": m.get("stance"),
                    "rate_action": m.get("rate_action"),
                    "target_range": m.get("target_range"),
                    "is_sep": m.get("is_sep", False),
                    "engine_mode": m.get("engine_mode"),
                }
                for m in meetings
            ],
            "all_meetings": meetings,
            "custom_summaries": customs,
            "pair_focus": pair_focus,
            "is_generating": self._is_generating,
            "last_checked_utc": last_checked,
            "last_error": self._last_error,
        }

    def get_pair_deepdive_summary(self, symbol: str) -> Dict[str, Any]:
        """Compact payload embedded directly into /api/pair/{symbol}/deep_dive."""
        payload = self.get_latest_payload(symbol=symbol)
        latest = payload.get("latest")
        return {
            "available": bool(latest),
            "is_generating": payload.get("is_generating", False),
            "latest": latest,
            "pair_focus": payload.get("pair_focus"),
            "meetings": payload.get("meetings", []),
        }

    def get_prompt_context(self, max_age_days: int = 21) -> str:
        """Compact FOMC context string injected into SessionBriefingEngine when recent."""
        with self._lock:
            latest = self._meetings[0] if self._meetings else None
        if not latest:
            return ""
        try:
            dt = datetime.strptime(str(latest.get("meeting_date")), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - dt).days > max_age_days:
                return ""
        except Exception:
            return ""

        xau_bg = ((latest.get("pair_read_through") or {}).get("XAUUSD") or {}).get("battleground_range", "N/A")
        eur_bg = ((latest.get("pair_read_through") or {}).get("EURUSD") or {}).get("battleground_range", "N/A")
        surprise = (latest.get("surprise_section") or {}).get("in_short", "")
        return (
            f"LATEST OFFICIAL FOMC ({latest.get('meeting_label')} | {latest.get('stance')} | "
            f"{latest.get('rate_action')} to {latest.get('target_range')} | Vote {latest.get('vote_split')}): "
            f"{latest.get('headline_takeaway', '')} {surprise} "
            f"FOMC Battleground Ranges: XAUUSD [{xau_bg}], EURUSD [{eur_bg}]. "
            f"Bottom line: {latest.get('bottom_line', '')}"
        ).strip()


_fomc_engine_singleton: Optional[FOMCEngine] = None
_fomc_singleton_lock = threading.Lock()


def get_fomc_engine(price_engine=None, macro_engine=None) -> FOMCEngine:
    global _fomc_engine_singleton
    with _fomc_singleton_lock:
        if _fomc_engine_singleton is None:
            _fomc_engine_singleton = FOMCEngine(price_engine=price_engine, macro_engine=macro_engine)
        else:
            if price_engine is not None and _fomc_engine_singleton.price_engine is None:
                _fomc_engine_singleton.price_engine = price_engine
            if macro_engine is not None and _fomc_engine_singleton.macro_engine is None:
                _fomc_engine_singleton.macro_engine = macro_engine
        return _fomc_engine_singleton
