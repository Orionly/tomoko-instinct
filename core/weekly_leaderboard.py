"""
core/weekly_leaderboard.py
=============================================================================
Tomoko Instinct — Overall Weekly Performance Leaderboard
=============================================================================
Compares weekly & all-time trading performance head-to-head across:
  1. LongBerg (XAU)          — telegram:LongBergKakiSembatGold
  2. BroQal (XAU)            — telegram:BroQalFX
  3. Al Hatta (XAU)          — telegram:Alhattaa
  4. Tomoko (XAUUSD)         — BattleRecord XAUUSD setups (apples-to-apples Gold)
  5. Tomoko (All 7 Pairs)    — BattleRecord full 7-pair portfolio
  6. TG + Tomoko Confluent   — Telegram signals overlapping Tomoko zones

Accounting Rules:
  - Tomoko `ACTIVE_EXPIRED` (48h sideways timeouts) are EXCLUDED completely.
  - All `BREAKEVEN` outcomes are INCLUDED (`0.0R` realized R):
      * `WIN%` (ex-BE)      = W / (W + L)
      * `NON-LOSS%`         = (W + BE) / (W + BE + L)
      * `AVG R`             = Net R / (W + BE + L)
      * `NET R`             = Sum of realized R across W, BE, L
  - Persists structured weekly & historical summary to `data/weekly_leaderboard.json`.
"""

import os
import json
from datetime import datetime, date, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEADERBOARD_JSON_PATH = os.path.join(ROOT, "data", "weekly_leaderboard.json")

MYT = timezone(timedelta(hours=8))

TELEGRAM_CHANNELS = [
    ("longberg", "LongBerg (XAU)", "telegram:LongBergKakiSembatGold"),
    ("broqal", "BroQal (XAU)", "telegram:BroQalFX"),
    ("al_hatta", "Al Hatta (XAU)", "telegram:Alhattaa"),
]
SOURCE_TO_CHANNEL_KEY = {src: key for key, _, src in TELEGRAM_CHANNELS}

ENTITY_ORDER = [
    ("longberg", "LongBerg (XAU)"),
    ("broqal", "BroQal (XAU)"),
    ("al_hatta", "Al Hatta (XAU)"),
    ("tomoko_xauusd", "Tomoko (XAUUSD)"),
    ("tomoko_all", "Tomoko (All 7 Pairs)"),
    ("tg_tomoko_confluent", "TG + Tomoko Confluent"),
]


def _parse_myt_datetime(ts_str: Optional[str], fallback_date: Optional[str] = None) -> Optional[datetime]:
    """Parse either a MYT string, UTC string, or YYYY-MM-DD date into a timezone-aware MYT datetime."""
    if ts_str:
        s = str(ts_str).strip()
        try:
            if s.endswith(" UTC"):
                dt = datetime.strptime(s[:-4].strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                return dt.astimezone(MYT)
            if s.endswith(" MYT"):
                dt = datetime.strptime(s[:-4].strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=MYT)
                return dt
            if "T" in s:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=MYT)
                return dt.astimezone(MYT)
            if len(s) >= 19:
                return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=MYT)
            if len(s) >= 10:
                return datetime.strptime(s[:10], "%Y-%m-%d").replace(hour=12, tzinfo=MYT)
        except Exception:
            pass
    if fallback_date:
        try:
            return datetime.strptime(str(fallback_date)[:10], "%Y-%m-%d").replace(hour=12, tzinfo=MYT)
        except Exception:
            pass
    return None


def _iso_week_key(dt_myt: datetime) -> str:
    iso = dt_myt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_date_range_label(week_key: str) -> str:
    """Convert 'YYYY-Www' into 'Mon DD – Fri DD' label (e.g. 'Nov 30 – Dec 04')."""
    try:
        year_s, wk_s = week_key.split("-W")
        mon = date.fromisocalendar(int(year_s), int(wk_s), 1)
        fri = mon + timedelta(days=4)
        return f"{mon.strftime('%b %d')} - {fri.strftime('%b %d')}"
    except Exception:
        return week_key


def _session_from_myt_hour(hour: int) -> str:
    if 6 <= hour < 15:
        return "ASIA"
    if 15 <= hour < 21:
        return "LONDON"
    return "NY"


def _session_from_battle(battle: Dict[str, Any], dt_myt: Optional[datetime]) -> str:
    raw = str(battle.get("session") or "").upper()
    if "TOKYO" in raw or "ASIAN" in raw or "ASIA" in raw:
        return "ASIA"
    if "LONDON" in raw or "EURO" in raw:
        return "LONDON"
    if "NEW YORK" in raw or "US" in raw or "NY" in raw:
        return "NY"
    return _session_from_myt_hour(dt_myt.hour) if dt_myt else "OTHER"


def _normalize_telegram_trades(executed_trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for t in executed_trades:
        src = t.get("source")
        ch_key = SOURCE_TO_CHANNEL_KEY.get(src)
        if not ch_key:
            continue

        dt_myt = _parse_myt_datetime(t.get("file_timestamp"), t.get("chart_date"))
        if dt_myt is None:
            continue

        outcome = str(t.get("eod_outcome") or "").upper()
        rr_val = t.get("risk_reward")
        try:
            rr = float(rr_val) if rr_val is not None else None
        except Exception:
            rr = None
        if rr is None or rr <= 0:
            try:
                risk = float(t.get("risk_pts") or 0.0)
                rew = float(t.get("reward_pts") or 0.0)
                rr = (rew / risk) if (risk > 0 and rew > 0) else 1.0
            except Exception:
                rr = 1.0

        status = "OPEN"
        realized_r: Optional[float] = None
        if outcome == "TP_HIT":
            status = "WIN"
            realized_r = round(rr, 3)
        elif outcome == "BREAKEVEN":
            status = "BE"
            realized_r = 0.0
        elif outcome == "SL_HIT":
            status = "LOSS"
            realized_r = -1.0
        elif outcome == "NO_FILL":
            status = "MISSED"

        rows.append({
            "entity": ch_key,
            "symbol": str(t.get("symbol") or "XAUUSD").upper(),
            "direction": str(t.get("direction") or "").upper(),
            "dt_myt": dt_myt,
            "week": _iso_week_key(dt_myt),
            "session": _session_from_myt_hour(dt_myt.hour),
            "status": status,
            "realized_r": realized_r,
            "planned_rr": round(rr, 2),
            "tomoko_confluent": bool(t.get("tomoko_zone_confluent")),
            "missed_tp": False,
        })
    return rows


def _normalize_tomoko_battles(battles: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """
    Normalize Tomoko BattleRecord entries across all pairs.
    Strictly removes `ACTIVE_EXPIRED` per user specification.
    Returns (normalized_rows, excluded_active_expired_count).
    """
    rows: List[Dict[str, Any]] = []
    excluded_active_expired = 0

    for b in battles:
        raw_status = str(b.get("status") or "").upper()
        if raw_status == "ACTIVE_EXPIRED":
            excluded_active_expired += 1
            continue

        dt_myt = _parse_myt_datetime(b.get("created_at_utc"))
        if dt_myt is None:
            continue

        status = "OPEN"
        realized_r: Optional[float] = None
        missed_tp = False

        if b.get("is_win") is True:
            status = "WIN"
            r_val = b.get("realized_r")
            realized_r = float(r_val) if r_val is not None else float(b.get("rr_to_tp1") or 1.0)
        elif raw_status == "BREAKEVEN":
            status = "BE"
            r_val = b.get("realized_r")
            realized_r = float(r_val) if r_val is not None else 0.0
        elif raw_status == "STOPPED_OUT":
            status = "LOSS"
            r_val = b.get("realized_r")
            realized_r = float(r_val) if r_val is not None else -1.0
        elif raw_status in ("MISSED_TP", "EXPIRED", "INVALIDATED"):
            status = "MISSED"
            missed_tp = (raw_status == "MISSED_TP")

        rows.append({
            "entity": "tomoko",
            "symbol": str(b.get("symbol") or "UNKNOWN").upper(),
            "direction": str(b.get("bias") or "").upper(),
            "dt_myt": dt_myt,
            "week": _iso_week_key(dt_myt),
            "session": _session_from_battle(b, dt_myt),
            "status": status,
            "realized_r": round(realized_r, 3) if realized_r is not None else None,
            "planned_rr": round(float(b["rr_to_tp1"]), 2) if b.get("rr_to_tp1") is not None else None,
            "tomoko_confluent": True,
            "missed_tp": missed_tp,
            "tp2_plus": raw_status in ("WIN_TP2", "WIN_TP3"),
        })

    return rows, excluded_active_expired


def _aggregate_rows(rows: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
    wins = [r for r in rows if r["status"] == "WIN"]
    bes = [r for r in rows if r["status"] == "BE"]
    losses = [r for r in rows if r["status"] == "LOSS"]
    missed = [r for r in rows if r["status"] == "MISSED"]
    opens = [r for r in rows if r["status"] == "OPEN"]

    w_n = len(wins)
    be_n = len(bes)
    l_n = len(losses)
    decided_ex_be = w_n + l_n
    resolved_inc_be = w_n + be_n + l_n

    r_vals = [float(r["realized_r"]) for r in (wins + bes + losses) if r.get("realized_r") is not None]
    net_r = round(sum(r_vals), 2) if r_vals else 0.0
    avg_r = round(net_r / resolved_inc_be, 2) if resolved_inc_be > 0 else None

    win_rate_ex_be = round((w_n / decided_ex_be) * 100.0, 1) if decided_ex_be > 0 else None
    non_loss_rate = round(((w_n + be_n) / resolved_inc_be) * 100.0, 1) if resolved_inc_be > 0 else None

    tp2_plus = sum(1 for r in wins if r.get("tp2_plus"))
    missed_tp = sum(1 for r in missed if r.get("missed_tp"))

    return {
        "label": label,
        "total": len(rows),
        "resolved": resolved_inc_be,
        "wins": w_n,
        "breakeven": be_n,
        "losses": l_n,
        "missed_nofill": len(missed),
        "missed_tp": missed_tp,
        "open_pending": len(opens),
        "tp2_plus": tp2_plus,
        "win_rate_ex_be": win_rate_ex_be,
        "non_loss_rate": non_loss_rate,
        "avg_r": avg_r,
        "net_r": net_r,
    }


def _slice_entities(
    tg_rows: List[Dict[str, Any]],
    tm_rows: List[Dict[str, Any]],
    week_filter: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    tgr = [r for r in tg_rows if (week_filter is None or r["week"] == week_filter)]
    tmr = [r for r in tm_rows if (week_filter is None or r["week"] == week_filter)]

    buckets = {
        "longberg": [r for r in tgr if r["entity"] == "longberg"],
        "broqal": [r for r in tgr if r["entity"] == "broqal"],
        "al_hatta": [r for r in tgr if r["entity"] == "al_hatta"],
        "tomoko_xauusd": [r for r in tmr if r["symbol"] == "XAUUSD"],
        "tomoko_all": tmr,
        "tg_tomoko_confluent": [r for r in tgr if r["tomoko_confluent"]],
    }
    return {key: _aggregate_rows(buckets[key], label) for key, label in ENTITY_ORDER}


def _breakdown_by_key(
    tg_rows: List[Dict[str, Any]],
    tm_rows: List[Dict[str, Any]],
    field: str,
    allowed_values: List[str],
    week_filter: Optional[str] = None,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    tgr = [r for r in tg_rows if (week_filter is None or r["week"] == week_filter)]
    tmr = [r for r in tm_rows if (week_filter is None or r["week"] == week_filter)]

    groups = {
        "telegram_all": ("Telegram (3 Ch)", tgr),
        "tomoko_xauusd": ("Tomoko (XAUUSD)", [r for r in tmr if r["symbol"] == "XAUUSD"]),
        "tomoko_all": ("Tomoko (All 7)", tmr),
    }
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for g_key, (_, g_rows) in groups.items():
        out[g_key] = {}
        for val in allowed_values:
            sub = [r for r in g_rows if r.get(field) == val]
            out[g_key][val] = _aggregate_rows(sub, val)
    return out


def compute_weekly_leaderboard(
    target_week: Optional[str] = None,
    save_json: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Compute the overall weekly & cumulative leaderboard for LongBerg, BroQal, Al Hatta,
    Tomoko (XAUUSD), Tomoko (All 7 Pairs), and TG + Tomoko Confluent.
    """
    from core.trader_dna_engine import load_trader_dna_profile
    from core.battle_record_engine import load_all_battles

    profile = load_trader_dna_profile()
    tg_rows = _normalize_telegram_trades(profile.get("executed_trades", []))
    tm_rows, excluded_ae = _normalize_tomoko_battles(load_all_battles(symbol="ALL"))

    all_weeks = sorted({r["week"] for r in tg_rows} | {r["week"] for r in tm_rows})
    now_myt = datetime.now(MYT)
    current_iso_week = _iso_week_key(now_myt)

    if target_week:
        resolved_week = target_week.upper()
    elif current_iso_week in all_weeks:
        resolved_week = current_iso_week
    elif all_weeks:
        resolved_week = all_weeks[-1]
    else:
        resolved_week = current_iso_week

    current_week_stats = _slice_entities(tg_rows, tm_rows, week_filter=resolved_week)
    all_time_stats = _slice_entities(tg_rows, tm_rows, week_filter=None)

    # Week-over-week trend (last 6 weeks with activity)
    trend_weeks = all_weeks[-6:]
    weekly_trend: Dict[str, Dict[str, Any]] = {}
    for wk in trend_weeks:
        wk_slice = _slice_entities(tg_rows, tm_rows, week_filter=wk)
        weekly_trend[wk] = {
            "date_range": _week_date_range_label(wk),
            "entities": {
                k: {
                    "resolved": v["resolved"],
                    "wins": v["wins"],
                    "breakeven": v["breakeven"],
                    "losses": v["losses"],
                    "net_r": v["net_r"],
                    "win_rate_ex_be": v["win_rate_ex_be"],
                }
                for k, v in wk_slice.items()
            },
        }

    # Per-channel Tomoko confluence edge (all-time)
    channel_confluence_edge: Dict[str, Dict[str, Any]] = {}
    for ch_key, ch_label, _ in TELEGRAM_CHANNELS:
        ch_rows = [r for r in tg_rows if r["entity"] == ch_key]
        conf_yes = [r for r in ch_rows if r["tomoko_confluent"]]
        conf_no = [r for r in ch_rows if not r["tomoko_confluent"]]
        channel_confluence_edge[ch_key] = {
            "label": ch_label,
            "confluent": _aggregate_rows(conf_yes, f"{ch_label} [Confluent]"),
            "non_confluent": _aggregate_rows(conf_no, f"{ch_label} [Non-Confluent]"),
        }

    report = {
        "generated_at_myt": now_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
        "target_week": resolved_week,
        "target_week_range": _week_date_range_label(resolved_week),
        "rules": {
            "active_expired_included": False,
            "breakeven_included": True,
            "breakeven_r_value": 0.0,
            "excluded_active_expired_count": excluded_ae,
        },
        "current_week": current_week_stats,
        "all_time": all_time_stats,
        "trend_weeks": trend_weeks,
        "weekly_trend": weekly_trend,
        "week_by_session": _breakdown_by_key(tg_rows, tm_rows, "session", ["ASIA", "LONDON", "NY"], week_filter=resolved_week),
        "week_by_direction": _breakdown_by_key(tg_rows, tm_rows, "direction", ["LONG", "SHORT"], week_filter=resolved_week),
        "channel_confluence_edge": channel_confluence_edge,
    }

    if save_json and not dry_run:
        os.makedirs(os.path.dirname(LEADERBOARD_JSON_PATH), exist_ok=True)
        tmp_path = LEADERBOARD_JSON_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        os.replace(tmp_path, LEADERBOARD_JSON_PATH)

    return report


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val:5.1f}%" if val is not None else "   N/A"


def _fmt_r(val: Optional[float], signed: bool = True) -> str:
    if val is None:
        return "   N/A"
    return f"{val:+6.2f}R" if signed else f"{val:6.2f}R"


def print_weekly_leaderboard(report: Dict[str, Any], saved: bool = False):
    """Render a clean CLI leaderboard comparing LongBerg, BroQal, Al Hatta, and Tomoko."""
    wk = report["target_week"]
    wk_rng = report["target_week_range"]
    excl_ae = report["rules"]["excluded_active_expired_count"]

    print("\n" + "=" * 88)
    print(f"  OVERALL WEEKLY PERFORMANCE LEADERBOARD  [{wk} | {wk_rng} MYT]")
    print("  Entities: LongBerg | BroQal | Al Hatta | Tomoko (XAUUSD & All 7 Pairs)")
    print(f"  Rules   : BREAKEVEN included (0.0R) | Tomoko ACTIVE_EXPIRED excluded ({excl_ae} removed)")
    print("=" * 88)

    def _print_entity_table(title: str, stats_map: Dict[str, Dict[str, Any]]):
        print(f"\n  [{title}]")
        header = (
            f"  {'ENTITY':<22} {'FILL':>4} {'W/BE/L':>9} {'WIN%':>7} "
            f"{'NON-L%':>7} {'AVG R':>7} {'NET R':>8} {'MISS/NF':>8} {'OPEN':>5}"
        )
        print(header)
        print("  " + "-" * 84)
        for idx, (key, _) in enumerate(ENTITY_ORDER):
            if key == "tg_tomoko_confluent":
                print("  " + "-" * 84)
            row = stats_map.get(key) or {}
            wbl = f"{row.get('wins', 0)}/{row.get('breakeven', 0)}/{row.get('losses', 0)}"
            net_r_str = _fmt_r(row.get("net_r", 0.0)) if row.get("resolved", 0) > 0 else "  +0.00R"
            miss_n = row.get("missed_nofill", 0)
            miss_tp = row.get("missed_tp", 0)
            miss_str = f"{miss_n}({miss_tp}T)" if miss_tp > 0 else f"{miss_n}"
            print(
                f"  {row.get('label', key):<22} {row.get('resolved', 0):>4} {wbl:>9} "
                f"{_fmt_pct(row.get('win_rate_ex_be')):>7} {_fmt_pct(row.get('non_loss_rate')):>7} "
                f"{_fmt_r(row.get('avg_r')):>7} {net_r_str:>8} {miss_str:>8} {row.get('open_pending', 0):>5}"
            )

    _print_entity_table(f"THIS WEEK ({wk}: {wk_rng})", report["current_week"])
    _print_entity_table("ALL-TIME CUMULATIVE", report["all_time"])

    # Week-over-Week Net R Trend
    trend_weeks = report.get("trend_weeks") or []
    if trend_weeks:
        print("\n  [WEEK-OVER-WEEK NET R TREND]")
        wk_cols = " ".join(f"{w:>9}" for w in trend_weeks)
        print(f"  {'ENTITY':<22} {wk_cols}")
        print("  " + "-" * (23 + 10 * len(trend_weeks)))
        for key, label in ENTITY_ORDER:
            if key == "tg_tomoko_confluent":
                print("  " + "-" * (23 + 10 * len(trend_weeks)))
            cells = []
            for w in trend_weeks:
                e = (report["weekly_trend"].get(w, {}).get("entities", {}) or {}).get(key, {})
                if e.get("resolved", 0) > 0:
                    cells.append(f"{e['net_r']:+8.2f}R")
                else:
                    cells.append(f"{'--':>9}")
            print(f"  {label:<22} {' '.join(cells)}")

    # Session & Direction Snapshot for This Week
    w_sess = report.get("week_by_session") or {}
    w_dir = report.get("week_by_direction") or {}
    print(f"\n  [THIS WEEK EDGE SNAPSHOT ({wk}) — SESSION & DIRECTION]")
    for g_key, g_label in [
        ("telegram_all", "Telegram (3 Ch)"),
        ("tomoko_xauusd", "Tomoko (XAUUSD)"),
        ("tomoko_all", "Tomoko (All 7)"),
    ]:
        s_parts = []
        for s_name in ("ASIA", "LONDON", "NY"):
            sr = (w_sess.get(g_key) or {}).get(s_name) or {}
            if sr.get("resolved", 0) > 0:
                s_parts.append(f"{s_name} {sr['wins']}W/{sr['breakeven']}BE/{sr['losses']}L ({sr['net_r']:+.2f}R)")
            else:
                s_parts.append(f"{s_name} --")
        d_parts = []
        for d_name in ("LONG", "SHORT"):
            dr = (w_dir.get(g_key) or {}).get(d_name) or {}
            if dr.get("resolved", 0) > 0:
                d_parts.append(f"{d_name} {dr['wins']}W/{dr['breakeven']}BE/{dr['losses']}L ({dr['net_r']:+.2f}R)")
            else:
                d_parts.append(f"{d_name} --")
        print(f"    * {g_label:<16} | Sessions: {' | '.join(s_parts)}")
        print(f"      {'':<16} | Bias    : {' | '.join(d_parts)}")

    # Per-channel Tomoko confluence edge (all-time)
    ce = report.get("channel_confluence_edge") or {}
    if ce:
        print("\n  [TOMOKO ZONE CONFLUENCE EDGE BY CHANNEL (ALL-TIME)]")
        for ch_key, ch_label, _ in TELEGRAM_CHANNELS:
            rec = ce.get(ch_key) or {}
            cy = rec.get("confluent") or {}
            cn = rec.get("non_confluent") or {}
            cy_s = f"{cy.get('wins',0)}W/{cy.get('breakeven',0)}BE/{cy.get('losses',0)}L (WR {_fmt_pct(cy.get('win_rate_ex_be')).strip()}, {cy.get('net_r',0.0):+.2f}R)"
            cn_s = f"{cn.get('wins',0)}W/{cn.get('breakeven',0)}BE/{cn.get('losses',0)}L (WR {_fmt_pct(cn.get('win_rate_ex_be')).strip()}, {cn.get('net_r',0.0):+.2f}R)"
            print(f"    * {ch_label:<16} | Confluent: {cy_s:<36} | Non-Conf: {cn_s}")

    if saved:
        print(f"\n  [SAVED] Weekly performance leaderboard persisted to `{LEADERBOARD_JSON_PATH}`.")
