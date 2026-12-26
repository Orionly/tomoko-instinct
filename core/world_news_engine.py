# Autonomous Decoupled World News & Geopolitical Intelligence Engine
#
# Dedicated to unscheduled macro narrative drivers:
# - Geopolitics, military actions, sanctions, wars, maritime chokepoints
# - Government policy changes, tariffs, trade restrictions
# - Central bank & political speech intelligence / executive briefs
# - Severity classification & direct correlation to Tomoko's 7 pairs
# - 100% open RSS / Google News syndication (Zero Finnhub calls)

import os
import re
import json
import time
import html
import logging
import threading
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Any

log = logging.getLogger(__name__)
from core.telemetry_bus import emit_flow, STATE_LIVE, STATE_CACHED, STATE_FALLBACK, STATE_ERROR

# Safe import of FinBERT ONNX news classifier
try:
    from core.news_classifier import analyze_news_item
except Exception as _nc_err:
    analyze_news_item = None
    log.warning("[WorldNewsEngine] FinBERT AI News Classifier unavailable: %s", _nc_err)

CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "logs",
    "world_news_cache.json"
)

# Open syndicated feeds (100% free, no API keys, no quotas)
RSS_FEEDS = [
    {
        "name": "Reuters / AP Macro (Google News)",
        "category": "geopolitics",
        "url": "https://news.google.com/rss/search?q=geopolitics+OR+war+OR+missile+OR+sanctions+OR+military+OR+airstrike&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Trade, Tariffs & Energy (Google News)",
        "category": "policy",
        "url": "https://news.google.com/rss/search?q=tariff+OR+%22trade+war%22+OR+OPEC+OR+%22crude+oil%22+OR+sanctions+OR+%22oil+pipeline%22+OR+%22gas+pipeline%22&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Central Bank & Leader Speeches (Google News)",
        "category": "speeches",
        "url": "https://news.google.com/rss/search?q=(speech+OR+remarks+OR+%22press+conference%22)+AND+(Warsh+OR+Powell+OR+FOMC+OR+Trump+OR+Bessent+OR+Ueda+OR+Lagarde+OR+%22Bank+of+Japan%22+OR+%22Bank+of+England%22)&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "BBC World News",
        "category": "geopolitics",
        "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
    },
    {
        "name": "BBC Business & Trade",
        "category": "policy",
        "url": "https://feeds.bbci.co.uk/news/business/rss.xml",
    },
    {
        "name": "Al Jazeera English (Middle East / Chokepoints)",
        "category": "geopolitics",
        "url": "https://www.aljazeera.com/xml/rss/all.xml",
    },
    {
        "name": "Truth Social Wire (Google News)",
        "category": "policy",
        "url": "https://news.google.com/rss/search?q=%22Truth+Social%22+AND+Trump+AND+(tariff+OR+tariffs+OR+sanctions+OR+dollar+OR+Fed+OR+Warsh+OR+Powell+OR+China+OR+Iran+OR+oil+OR+gold+OR+trade+OR+yield)&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Fed, FOMC & Treasury Yields (Google News)",
        "category": "macro_rates",
        "url": "https://news.google.com/rss/search?q=(FOMC+OR+%22Federal+Reserve%22+OR+%22rate+hike%22+OR+%22rate+cut%22+OR+%22Treasury+yield%22+OR+%2210-year+yield%22)+-%22water+rate%22+-%22utility+rate%22+-%22electricity+rate%22+when:2d&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Gold, Metals & Dollar Index (Google News)",
        "category": "metals_fx",
        "url": "https://news.google.com/rss/search?q=(%22gold+price%22+OR+%22spot+gold%22+OR+XAUUSD+OR+%22dollar+index%22+OR+DXY)+-%22Gold+Rate+Today%22+-%22per+tola%22+-22K+-24K+-18K+-Kotak+when:2d&hl=en-US&gl=US&ceid=US:en",
    },
    {
        "name": "Major FX & Central Banks (Google News)",
        "category": "metals_fx",
        "url": "https://news.google.com/rss/search?q=(EURUSD+OR+USDJPY+OR+GBPUSD+OR+%22ECB+rate%22+OR+%22Bank+of+Japan%22+OR+%22Bank+of+England%22)+when:2d&hl=en-US&gl=US&ceid=US:en",
    },
]

# Tracked pair universe
TRACKED_PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "GBPJPY", "EURJPY", "EURGBP", "XAUUSD"]

# Noise / Fluff exclusion filter
EXCLUDED_KEYWORDS = [
    "wnba", "nba", "nfl", "nhl", "mlb", "fifa", "premier league", "champions league",
    "football", "soccer", "baseball", "cricket", "tennis", "marathon", "olympics",
    "olympian", "sprinter", "200m record", "box office", "hollywood", "celebrity",
    "red carpet", "dating", "grammy", "oscar", "pop star", "fashion week",
    "culture war", "gang war", "soap opera", "quarterback", "touchdown",
    "patriots", "packers", "chiefs", "arsenal", "chelsea", "liverpool",
    "manchester", "barcelona", "real madrid", "ufc", "wwe", "boxing",
    "harry potter", "tv show", "car boot", "influencers", "retirement home",
    "landslide", "landslides", "ebola", "mpox", "monkeypox", "dengue", "measles",
    "ski resort", "subway crime", "merry christmas", "happy new year",
    "martina navratilova", "clint eastwood", "melania trump", "white supremacist",
    "confederate", "monuments", "terminal cancer", "graveyard",
    "fact check", "ai video fabricates", "ice deportations"
]

# Hard-blocked retail bullion SEO, tabloid, gossip, and local radio/TV syndication publishers
BLOCKED_PUBLISHERS = {
    "kotak neo", "goodreturns", "bankbazaar", "paisabazaar", "cleartax",
    "5paisa", "angel one", "groww", "upstox", "tennews.in", "tennews",
    "ommcom news", "mathrubhumi", "mathrubhumi english", "investify",
    "tmz", "imdb", "tv insider", "alternet", "the daily beast", "daily beast",
    "yahoo sports", "the cool down", "action news now", "civil war memory",
    "nice-matin", "krem", "wusa9", "newsradio 740 ktrh", "news radio 1200 woai",
    "east idaho news", "the tennessean", "hdfc sky", "valley news",
    "davis vanguard", "fighting gobbler", "inside climate news"
}

TIER1_PUBLISHERS = {
    "reuters", "bloomberg", "bloomberg.com", "associated press", "ap news", "ap", "the wall street journal",
    "wall street journal", "wsj", "financial times", "ft", "federal reserve",
    "european central bank", "ecb", "bank of japan", "bank of england",
    "truth social (@realdonaldtrump)"
}

TIER2_PUBLISHERS = {
    "cnbc", "nikkei asia", "nikkei", "marketwatch", "fxstreet", "forexlive",
    "bbc", "bbc news", "bbc world news", "bbc business", "al jazeera",
    "the guardian", "euronews", "euronews.com", "yahoo finance", "investing.com",
    "barron's", "fox business", "financial post", "kyiv post", "asharq al-awsat",
    "asharq al-awsat english", "the japan times", "south china morning post",
    "business recorder", "the hill", "nbc news", "fox news"
}

TRUTH_SOCIAL_MARKET_ANCHORS = (
    "tariff", "tariffs", "trade", "sanction", "dollar", "fed", "fomc", "warsh",
    "powell", "bessent", "rate", "rates", "inflation", "cpi", "yield", "bond",
    "treasury", "gold", "oil", "opec", "crude", "china", "russia", "ukraine",
    "iran", "israel", "cuba", "taiwan", "japan", "europe", "eu", "uk",
    "economy", "recession", "deficit", "debt", "market", "stocks", "currency"
)

TIER1_GEO_THEATRES = (
    "us", "u.s.", "america", "american", "united states", "china", "chinese", "beijing",
    "russia", "russian", "moscow", "ukraine", "ukrainian", "kyiv", "iran", "iranian", "tehran",
    "israel", "israeli", "gaza", "lebanon", "syria", "yemen", "saudi", "qatar", "uae",
    "red sea", "hormuz", "suez", "taiwan", "korea", "nato", "europe", "european", "eu",
    "uk", "britain", "british", "opec", "g7", "g20", "trump", "bessent",
    "sanction", "sanctions", "cuba", "tariff", "tariffs"
)

MACRO_TRANSMISSION_ANCHORS = (
    "opec", "crude", "brent", "wti", "oil price", "oil prices", "oil supply",
    "hormuz", "red sea", "suez", "sovereign default", "bank run", "central bank",
    "treasury", "bond yield", "10-year yield", "inflation", "cpi", "ppi", "gdp",
    "imf", "world bank", "g7", "g20", "pboc", "reserve requirement",
    "rate hike", "rate cut", "fomc", "federal reserve", "ecb", "boj", "boe",
    "tariff", "trade war", "sanction", "currency intervention"
)

STOPWORDS = {
    "the", "and", "for", "with", "after", "amid", "says", "said", "over", "into",
    "from", "that", "this", "what", "why", "how", "are", "new", "has", "have",
    "its", "could", "may", "will", "about", "ahead", "near", "more", "than",
    "under", "while", "during", "report", "reports", "know", "far"
}

RETAIL_GOLD_PATTERN = re.compile(
    r"\b(gold\s+rate\s+today|silver\s+rate\s+today|gold\s+rates?\s+in|check\s+rates?\s+across|"
    r"per\s+tola|per\s+10\s*gram|per\s+gram|18k|22k|24k|hallmark|jewel(?:lers?|ry)|"
    r"mcx\s+gold|mcx\s+silver|bullion\s+market\s+in\s+(?:india|pakistan)|qatari\s+market)\b|(?:₹|\brs\.?\s*\d|\bpkr\s*\d|\binr\s*\d)",
    re.IGNORECASE,
)
UTILITY_RATE_PATTERN = re.compile(
    r"\b(water|utility|utilities|electricity|power|sewer|trash|garbage|parking|insurance|"
    r"postal|bus|transit|tuition|rent|property\s+tax|dam\s+repair)\s+rate\s+(hike|hikes|increase|cut|cuts)\b"
    r"|\bproposed\s+.*\s+water\s+rate\b",
    re.IGNORECASE,
)
UTILITY_TARIFF_PATTERN = re.compile(
    r"\b(energy|electricity|solar|feed-in|grid|battery|batteries|broadband|mobile|roaming|rail|bus|utility)\s+tariff"
    r"|\bhouseholds\s+earn.*\btariff\b",
    re.IGNORECASE,
)
HISTORICAL_WAR_PATTERN = re.compile(
    r"\b(civil\s+war|confederate|world\s+war\s+[i12]|wwi|wwii|cold\s+war\s+era)\b",
    re.IGNORECASE,
)
PRICE_RECAP_PATTERN = re.compile(
    r"\b(on\s+weekly\s+basis|weekly\s+basis|price\s+forecast|prices?\s+(?:steady|little\s+changed|flat|"
    r"edges?\s+(?:up|down|higher|lower)|holds?\s+gains|ticks?\s+(?:up|down)|slips?|dips?)|"
    r"moves?\s+to\s+extend|levels?\s+to\s+watch|fundamental\s+analysis\s+#\d+|what\s+comes\s+next\s+for)\b"
    r"|\s+\d{6,}$",
    re.IGNORECASE,
)
CEASEFIRE_VIOLATED_PATTERN = re.compile(
    r"(?:after|breaks?|broken|violates?|violated|ends?|ended|ending|collapses?|collapsed|"
    r"undermines?|shatters?|breach(?:es|ed)?|resumes?\s+(?:strikes?|attacks?|fighting))\b.{0,30}\b(?:ceasefire|truce)\b"
    r"|\b(?:ceasefire|truce)\b.{0,25}\b(?:ends?|ended|collapses?|collapsed|shatters?|broken|violated|expires?|expired)",
    re.IGNORECASE,
)

# Keyword definitions for Severity
CRITICAL_KEYWORDS = [
    "declares war", "missile strike", "airstrike", "invasion", "military attack",
    "strait of hormuz", "red sea attack", "drone strike", "nuclear alert",
    "currency intervention", "emergency rate hike", "sovereign default",
    "martial law", "hostage", "blockade", "bank run", "black swan", "all-out war"
]

HIGH_KEYWORDS = [
    "tariff", "tariffs", "trade war", "sanction", "sanctions", "opec cut",
    "oil pipeline", "gas pipeline", "pipeline sabotage", "debt ceiling", "emergency meeting", "embargo",
    "export ban", "mobilization", "retaliatory", "unilateral",
    "warning on yen", "market intervention", "taiwan strait", "south china sea",
    "retaliatory tariff",
    "fomc minutes", "rate hike", "rate increase", "hawkish", "gold plunges", "gold tumbles",
    "gold falls", "gold drops", "gold crashes", "gold slides", "gold surges", "dollar surges",
    "dollar rallies", "10-year yield", "treasury yield", "yields surge", "yields spike"
]

MEDIUM_KEYWORDS = [
    "central bank", "interest rate", "fed chair", "warsh", "powell", "bessent", "lagarde", "ueda",
    "goolsbee", "waller", "williams", "fomc", "federal reserve", "spot gold", "gold price", "xauusd",
    "dollar index", "dxy", "rate cut", "eurusd", "usdjpy", "gbpusd",
    "summit", "bilateral talks", "g7", "g20", "treaty", "legislation",
    "fiscal deficit", "bond yields", "inflation report", "treasury", "budget deficit",
    "presidential race", "white house policy"
]

# Directional action / sentiment modifiers
DE_ESCALATION_PHRASES = [
    "waive", "waives", "waiving", "waived", "waiver",
    "lift sanction", "lifts sanction", "lifting sanction", "lifted sanction", "lift sanctions", "lifts sanctions", "lifting sanctions", "lifted sanctions",
    "suspend", "suspends", "suspending", "suspended", "suspension",
    "ease sanction", "eases sanction", "easing sanction", "eased sanction", "ease sanctions", "eases sanctions", "easing sanctions",
    "delay tariff", "delays tariff", "delaying tariff",
    "pause", "pauses", "pausing", "paused",
    "freeze", "freezes", "shelve", "shelves",
    "exempt", "exemption",
    "on hold", "puts on hold", "put on hold", "halts", "halting",
    "ceasefire", "peace deal", "peace talk", "peace talks", "truce", "thaw", "thaws",
    "lessen strain", "lessens strain", "de-escalat", "end war", "ends war", "sanctions relief",
    "normalize ties", "normalizing ties", "diplomatic breakthrough", "aid deal"
]

ESCALATION_PHRASES = [
    "impose sanction", "imposes sanction", "imposing sanction", "imposed sanction",
    "impose sanctions", "imposes sanctions", "imposing sanctions", "imposed sanctions",
    "fresh sanction", "new sanction", "tighten sanction", "tightens sanction",
    "airstrike", "missile strike", "drone strike", "invasion", "invade", "military attack",
    "slaps tariff", "slap tariff", "impose tariff", "imposes tariff", "tariff threat",
    "retaliatory tariff", "blockade", "nuclear threat", "war declaration", "mobilization"
]

# Speaker identification dictionary
KNOWN_SPEAKERS = {
    "kevin warsh": {"name": "Kevin Warsh", "title": "Federal Reserve Chair", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "warsh": {"name": "Kevin Warsh", "title": "Federal Reserve Chair", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "scott bessent": {"name": "Scott Bessent", "title": "US Treasury Secretary", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "bessent": {"name": "Scott Bessent", "title": "US Treasury Secretary", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "donald trump": {"name": "Donald Trump", "title": "US President", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "trump": {"name": "Donald Trump", "title": "US President", "currency": "USD", "is_former": False, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "jerome powell": {"name": "Jerome Powell", "title": "Former Fed Chair / Fed Governor", "currency": "USD", "is_former": True, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "powell": {"name": "Jerome Powell", "title": "Former Fed Chair / Fed Governor", "currency": "USD", "is_former": True, "pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]},
    "kazuo ueda": {"name": "Kazuo Ueda", "title": "Governor, Bank of Japan", "currency": "JPY", "is_former": False, "pairs": ["USDJPY", "GBPJPY", "EURJPY"]},
    "ueda": {"name": "Kazuo Ueda", "title": "Governor, Bank of Japan", "currency": "JPY", "is_former": False, "pairs": ["USDJPY", "GBPJPY", "EURJPY"]},
    "christine lagarde": {"name": "Christine Lagarde", "title": "President, European Central Bank", "currency": "EUR", "is_former": False, "pairs": ["EURUSD", "EURJPY", "EURGBP"]},
    "lagarde": {"name": "Christine Lagarde", "title": "President, European Central Bank", "currency": "EUR", "is_former": False, "pairs": ["EURUSD", "EURJPY", "EURGBP"]},
    "andrew bailey": {"name": "Andrew Bailey", "title": "Governor, Bank of England", "currency": "GBP", "is_former": False, "pairs": ["GBPUSD", "GBPJPY", "EURGBP"]},
    "bailey": {"name": "Andrew Bailey", "title": "Governor, Bank of England", "currency": "GBP", "is_former": False, "pairs": ["GBPUSD", "GBPJPY", "EURGBP"]},
}


def split_title_and_publisher(raw_title: str, explicit_publisher: str = "") -> tuple:
    """Separate Google News trailing ' - Publisher' suffix (including hyphenated outlet names)."""
    title = (raw_title or "").strip()
    pub = (explicit_publisher or "").strip()
    if not title:
        return "", pub

    if pub:
        suffix = f" - {pub}"
        if title.lower().endswith(suffix.lower()) and len(title) - len(suffix) >= 15:
            return title[: -len(suffix)].strip(), pub

    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        head = head.strip()
        tail = tail.strip()
        if len(head) >= 18 and 2 <= len(tail) <= 60 and not re.match(r"^\d[\d\s.,%+-]*$", tail):
            return head, pub or tail
    return title, pub


def clean_google_summary(raw_summary: str, clean_title: str, publisher: str) -> str:
    """Prevent Google News description wrappers from duplicating headline + publisher noise."""
    summary = (raw_summary or "").strip()
    if not summary:
        return clean_title
    if publisher:
        for tail in (f" - {publisher}", f" {publisher}"):
            if summary.lower().endswith(tail.lower()) and len(summary) - len(tail) >= 15:
                summary = summary[: -len(tail)].strip()
    return summary or clean_title


def infer_default_publisher(source_name: str) -> str:
    s = (source_name or "").lower()
    if "bbc" in s:
        return "BBC"
    if "al jazeera" in s:
        return "Al Jazeera"
    if "truth social (@realdonaldtrump)" in s:
        return "Truth Social (@realDonaldTrump)"
    return ""


def get_publisher_tier(publisher: str, source_name: str = "") -> int:
    """Return authority tier: 3=Tier-1 wire, 2=Tier-2 major outlet, 1=General."""
    p = (publisher or "").strip().lower()
    s = (source_name or "").strip().lower()
    for candidate in (p, s):
        if not candidate:
            continue
        if candidate in TIER1_PUBLISHERS or any(t in candidate for t in ("reuters", "bloomberg", "wall street journal", "financial times", "associated press")):
            return 3
        if candidate in TIER2_PUBLISHERS or any(t in candidate for t in ("cnbc", "bbc", "al jazeera", "nikkei", "marketwatch", "fxstreet", "yahoo finance", "investing.com", "guardian", "euronews")):
            return 2
    return 1


def is_blocked_publisher(publisher: str, clean_title: str) -> bool:
    p = (publisher or "").strip().lower()
    t = (clean_title or "").strip().lower()
    if p:
        if p in BLOCKED_PUBLISHERS or any(bp in p for bp in BLOCKED_PUBLISHERS):
            return True
        if "tradingview" in p and re.search(r"\bby\s+[a-z0-9_]+\b|fundamental\s+analysis\s+#\d+|for\s+fx_idc:", t):
            return True
    return False


def is_price_recap_headline(clean_title: str) -> bool:
    return bool(PRICE_RECAP_PATTERN.search(clean_title or ""))


def is_noise_or_collision(clean_title: str, summary: str, publisher: str, source_name: str) -> bool:
    """Gate 1+2: Reject retail bullion SEO, sports/lifestyle fluff, colliding utilities, and non-market Truth Social posts."""
    if is_blocked_publisher(publisher, clean_title):
        return True

    title_lower = (clean_title or "").lower()
    text_lower = f"{clean_title} {summary}".lower()

    if RETAIL_GOLD_PATTERN.search(text_lower):
        return True

    for w in EXCLUDED_KEYWORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", text_lower):
            return True

    if UTILITY_RATE_PATTERN.search(text_lower):
        return True

    if UTILITY_TARIFF_PATTERN.search(text_lower) and not any(
        k in text_lower for k in ("trade war", "import tariff", "export tariff", "retaliatory tariff", "trump", "china", "eu")
    ):
        return True

    if HISTORICAL_WAR_PATTERN.search(text_lower):
        return True

    # Local criminal/court stories (e.g. "New London man faces sentencing after admitting to tariff fraud")
    if re.search(r"\b(faces\s+sentencing|pleads\s+guilty|admitting\s+to\s+.*\bfraud|sentenced\s+to\s+\d+|new\s+london\s+(?:man|woman))\b", text_lower):
        return True

    # Truth Social must carry at least one macro/market/geopolitical anchor
    is_truth = "truth social" in (source_name or "").lower() or "truth social" in (publisher or "").lower()
    if is_truth:
        if not any(re.search(r"\b" + re.escape(k) + r"\b", text_lower) for k in TRUTH_SOCIAL_MARKET_ANCHORS):
            return True

    # Drop low-value retail bot/SEO price wraps
    if is_price_recap_headline(title_lower):
        if re.search(r"\s+\d{6,}$", title_lower) or "fundamental analysis #" in title_lower:
            return True
        if get_publisher_tier(publisher, source_name) == 1:
            return True

    return False


def _stem_token(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith("es") and not tok.endswith(("ses", "xes", "zes")):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


_TOKEN_SYNONYMS = {
    "truce": "ceasefire",
    "kyiv": "ukraine",
    "moscow": "russia",
    "tehran": "iran",
    "beijing": "china",
    "attack": "strike",
    "hit": "strike",
    "launch": "strike",
    "resume": "strike",
    "drone": "missile",
    "remark": "speech",
    "address": "speech",
    "comment": "speech",
    "crude": "oil",
    "brent": "oil",
    "wti": "oil",
    "slump": "drop",
    "fall": "drop",
    "slip": "drop",
    "tumble": "drop",
    "plunge": "drop",
    "retreat": "drop",
}


def build_story_signature(clean_title: str) -> tuple:
    """Build canonical key, normalized content tokens, and bigrams for fast fuzzy story clustering."""
    t = re.sub(
        r"^(?:breaking|update\s*\d*|live|exclusive|watch|opinion|analysis|wrapup)\s*[:\-]\s*",
        "",
        (clean_title or "").strip(),
        flags=re.IGNORECASE,
    )
    canon_key = re.sub(r"[^a-z0-9]", "", t.lower())[:72]
    raw_words = re.findall(r"[a-z0-9]{3,}", t.lower())
    tokens = []
    for w in raw_words:
        if w in STOPWORDS:
            continue
        st = _stem_token(w)
        tokens.append(_TOKEN_SYNONYMS.get(st, st))
    tok_set = set(tokens)
    bigrams = {(tokens[i], tokens[i + 1]) for i in range(len(tokens) - 1)}
    return canon_key, tok_set, bigrams


def stories_are_similar(sig_a: tuple, sig_b: tuple) -> bool:
    """Determine if two headlines describe the same underlying news event."""
    canon_a, tok_a, bi_a = sig_a
    canon_b, tok_b, bi_b = sig_b
    if not canon_a or not canon_b:
        return False
    if canon_a == canon_b:
        return True
    if len(tok_a) < 3 or len(tok_b) < 3:
        return False

    inter = len(tok_a & tok_b)
    if inter < 3:
        return False
    union = len(tok_a | tok_b)
    jaccard = inter / union if union else 0.0
    overlap_min = inter / min(len(tok_a), len(tok_b))
    bi_overlap = len(bi_a & bi_b) / max(1, min(len(bi_a), len(bi_b)))

    return (
        jaccard >= 0.50
        or (overlap_min >= 0.72 and inter >= 4)
        or (bi_overlap >= 0.45 and inter >= 4)
    )


def _has_tier1_geo_theatre(text_lower: str) -> bool:
    for kw in TIER1_GEO_THEATRES:
        if len(kw) <= 3:
            if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                return True
        elif kw in text_lower:
            return True
    return False


def _has_macro_transmission_anchor(text_lower: str) -> bool:
    for kw in MACRO_TRANSMISSION_ANCHORS:
        if len(kw) <= 3:
            if re.search(r"\b" + re.escape(kw) + r"\b", text_lower):
                return True
        elif kw in text_lower:
            return True
    return False


def clean_html_text(raw_html: str) -> str:
    """Strip HTML tags and unescape entities."""
    if not raw_html:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html.unescape(text)
    text = text.replace('\xa0', ' ').replace('\u2019', "'").replace('\u2018', "'").replace('\u201c', '"').replace('\u201d', '"').replace('\ufffd', "'")
    return re.sub(r"\s+", " ", text).strip()


def parse_rfc_date(date_str: str) -> Optional[datetime]:
    """Parse RFC 822/2822 or ISO date string into UTC datetime."""
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


class WorldNewsEngine:
    """
    Autonomous Decoupled World News, Geopolitical & Speech Intelligence Engine.
    Provides real-time narrative sentiment, severity grading, pair attribution,
    and speech briefs with zero Finnhub dependence.
    """

    def __init__(self, cache_file: str = CACHE_FILE, poll_interval: int = 180):
        self.cache_file = cache_file
        self.poll_interval = poll_interval
        self.items: List[Dict[str, Any]] = []
        self.speeches: List[Dict[str, Any]] = []
        self.last_fetch_time: Optional[datetime] = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

        # Load cached state if available
        self._load_cache()

        # Background polling worker
        self._bg_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._bg_thread.start()

    def _normalize_cached_item(self, it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Re-clean and re-validate a cached item through all current noise & market-transmission gates."""
        raw_title = it.get("title", "")
        explicit_pub = it.get("publisher", "") or infer_default_publisher(it.get("source", ""))
        clean_title, pub = split_title_and_publisher(raw_title, explicit_pub)
        if not clean_title:
            return None
        clean_sum = clean_google_summary(it.get("summary", ""), clean_title, pub)
        pre_ai = None
        if it.get("sentiment"):
            pre_ai = {"label": it["sentiment"], "confidence": it.get("sentiment_conf", 0.5)}
        candidate = {
            **it,
            "title": clean_title,
            "summary": clean_sum,
            "publisher": pub or explicit_pub or it.get("source", ""),
        }
        enriched = self._enrich_item(candidate, precomputed_ai=pre_ai)
        if enriched is None:
            return None
        # Preserve multi-wire cluster metadata if already tracked
        if it.get("wire_sources"):
            enriched["wire_sources"] = it["wire_sources"]
            enriched["source_count"] = len(it["wire_sources"])
        return enriched

    def _cluster_and_dedup_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Cluster duplicate/near-duplicate headlines within a 48h window,
        keep the highest-authority publisher headline, track `source_count`,
        and throttle stale price recaps to at most 1 per 12h per primary asset.
        """
        ordered = sorted(items, key=lambda x: x.get("timestamp", 0), reverse=True)
        clusters: List[Dict[str, Any]] = []
        cluster_sigs: List[tuple] = []
        recap_buckets: set = set()

        for it in ordered:
            ts = int(it.get("timestamp", 0) or 0)
            title = it.get("title", "")
            pub = (it.get("publisher") or it.get("source") or "").strip()
            tier = get_publisher_tier(pub, it.get("source", ""))

            # Throttle backward-looking price recaps to 1 per 12h per primary asset
            if is_price_recap_headline(title):
                primary_pair = (it.get("impacted_pairs") or ["GLOBAL"])[0]
                bucket = (primary_pair, ts // 43200)
                if bucket in recap_buckets:
                    continue
                recap_buckets.add(bucket)

            sig = build_story_signature(title)
            matched_idx = None
            for idx, existing in enumerate(clusters):
                # Only cluster stories within 48h of each other
                if abs(int(existing.get("timestamp", 0) or 0) - ts) > 48 * 3600:
                    continue
                if stories_are_similar(sig, cluster_sigs[idx]):
                    matched_idx = idx
                    break

            if matched_idx is not None:
                existing = clusters[matched_idx]
                wires = list(existing.get("wire_sources") or [])
                if not wires and (existing.get("publisher") or existing.get("source")):
                    wires = [existing.get("publisher") or existing.get("source")]
                pub_norm = pub.lower()
                if pub and all(w.lower() != pub_norm for w in wires):
                    wires.append(pub)
                existing_tier = get_publisher_tier(existing.get("publisher", ""), existing.get("source", ""))
                # Upgrade to higher-authority wire (or newer if same tier)
                if tier > existing_tier:
                    upgraded = {**it, "wire_sources": wires, "source_count": max(1, len(wires))}
                    clusters[matched_idx] = upgraded
                    cluster_sigs[matched_idx] = sig
                else:
                    existing["wire_sources"] = wires
                    existing["source_count"] = max(1, len(wires))
            else:
                wires = list(it.get("wire_sources") or ([pub] if pub else []))
                new_it = {**it, "wire_sources": wires, "source_count": max(1, len(wires))}
                clusters.append(new_it)
                cluster_sigs.append(sig)

        return clusters

    def _dedup_speeches(self, speeches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Deduplicate speeches across syndicated outlets within 48h windows."""
        ordered = sorted(speeches, key=lambda s: s.get("timestamp", 0), reverse=True)
        kept: List[Dict[str, Any]] = []
        sigs: List[tuple] = []
        for sp in ordered:
            t0 = (sp.get("takeaways") or [""])[0]
            sig = build_story_signature(t0)
            ts = int(sp.get("timestamp", 0) or 0)
            dup = False
            for idx, ex in enumerate(kept):
                if abs(int(ex.get("timestamp", 0) or 0) - ts) <= 48 * 3600:
                    if ex.get("speaker") == sp.get("speaker") and stories_are_similar(sig, sigs[idx]):
                        dup = True
                        break
            if not dup:
                kept.append(sp)
                sigs.append(sig)
        return kept[:150]

    def _load_cache(self) -> bool:
        if not os.path.exists(self.cache_file):
            return False
        try:
            with open(self.cache_file, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            try:
                data = json.loads(content, strict=False)
            except Exception:
                # If corrupt/truncated, perform a clean sync
                log.warning("[WorldNewsEngine] Cache syntax invalid, triggering fresh sync.")
                return False

            cutoff_ts = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
            loaded_items = data.get("items", [])
            loaded_speeches = data.get("speeches", [])

            valid_items = []
            for it in loaded_items:
                if it.get("timestamp", 0) >= cutoff_ts:
                    cleaned = self._normalize_cached_item(it)
                    if cleaned is not None:
                        valid_items.append(cleaned)

            deduped_items = self._cluster_and_dedup_items(valid_items)[:3000]

            cleaned_speeches = []
            for sp in loaded_speeches:
                if sp.get("timestamp", 0) < cutoff_ts:
                    continue
                raw_takeaways = list(sp.get("takeaways") or [])
                clean_t0, sp_pub = split_title_and_publisher(raw_takeaways[0] if raw_takeaways else "")
                if is_blocked_publisher(sp_pub, clean_t0):
                    continue
                if raw_takeaways:
                    raw_takeaways[0] = clean_t0
                    sp["takeaways"] = raw_takeaways
                t_all = " ".join(raw_takeaways)
                if not self._is_valid_speech_text(clean_t0, t_all, sp.get("speaker", "")):
                    continue
                for k, info in KNOWN_SPEAKERS.items():
                    if info["name"].lower() == sp.get("speaker", "").lower():
                        sp["title"] = info["title"]
                        if info.get("is_former"):
                            sp["tone"] = "COMMENTARY (FORMER OFFICIAL)"
                            sp["occasion"] = f"Retrospective / Commentary ({sp.get('occasion', '').split('(')[-1]}"
                            sp["implications"] = ["Fed: Historical / Former Policy Commentary"]
                        break
                cleaned_speeches.append(sp)
            deduped_speeches = self._dedup_speeches(cleaned_speeches)

            with self._lock:
                self.items = deduped_items
                self.speeches = deduped_speeches
                last_str = data.get("last_fetch_time")
                if last_str:
                    self.last_fetch_time = datetime.fromisoformat(last_str)

            pruned = (len(deduped_items) != len(loaded_items)) or (len(deduped_speeches) != len(loaded_speeches))
            if pruned:
                self._save_cache()
                log.info(
                    "[WorldNewsEngine] Retro-scrubbed cache: %d->%d news items, %d->%d speeches.",
                    len(loaded_items), len(deduped_items), len(loaded_speeches), len(deduped_speeches),
                )
            else:
                log.info("[WorldNewsEngine] Loaded %d news items, %d speeches from 30-day cache.",
                         len(self.items), len(self.speeches))
            return True
        except Exception as e:
            log.warning("[WorldNewsEngine] Error loading cache: %s", e)
            return False

    def _save_cache(self):
        try:
            os.makedirs(os.path.dirname(self.cache_file), exist_ok=True)
            with self._lock:
                data = {
                    "last_fetch_time": self.last_fetch_time.isoformat() if self.last_fetch_time else None,
                    "count": len(self.items),
                    "items": self.items[:3000],  # 30-day cumulative archive (up to 3000 items)
                    "speeches": self.speeches[:150],  # 30-day speech briefs (up to 150 speeches)
                }
            tmp_path = f"{self.cache_file}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)

            # Resilient atomic replace on Windows with exponential backoff & direct write fallback
            saved = False
            for attempt in range(4):
                try:
                    os.replace(tmp_path, self.cache_file)
                    saved = True
                    break
                except OSError:
                    if attempt < 3:
                        time.sleep(0.06 * (attempt + 1))
                    else:
                        # Fallback direct write to bypass file-lock collision on destination
                        try:
                            with open(self.cache_file, "w", encoding="utf-8") as f:
                                json.dump(data, f, indent=2, ensure_ascii=False)
                            saved = True
                            if os.path.exists(tmp_path):
                                os.remove(tmp_path)
                        except Exception as fallback_err:
                            log.error("[WorldNewsEngine] Direct fallback write failed: %s", fallback_err)
            if not saved:
                log.warning("[WorldNewsEngine] Cache save deferred; will persist on next sync cycle.")
        except Exception as e:
            log.error("[WorldNewsEngine] Error saving cache: %s", e)

    def _worker_loop(self):
        """Periodic background refresh loop."""
        # Initial run shortly after startup
        time.sleep(2)
        while not self._stop_event.is_set():
            try:
                self.sync_feeds()
            except Exception as e:
                log.error("[WorldNewsEngine] Sync cycle encountered error: %s", e)
            self._stop_event.wait(self.poll_interval)

    def stop(self):
        self._stop_event.set()

    def _fetch_truth_social_posts(self) -> List[Dict[str, Any]]:
        """Fetch real-time direct posts from Donald Trump's official Truth Social account."""
        url = "https://truthsocial.com/api/v1/accounts/107780257626128497/statuses?exclude_replies=true&limit=25"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        items = []
        now = datetime.now(timezone.utc)
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                statuses = json.loads(resp.read().decode("utf-8", errors="replace"))

            for s in statuses:
                raw_html = s.get("content") or ""
                text = clean_html_text(raw_html)
                if not text or len(text) < 15:
                    continue
                # Skip pure re-tweets/re-truths without original text
                if text.startswith("RT:") or text.startswith("RT @"):
                    continue

                # Format title: first sentence or first 130 chars
                sentences = re.split(r"[.!?]\s+", text)
                first_sentence = sentences[0].strip() if sentences else text
                if len(first_sentence) > 130:
                    title = f"Donald Trump (Truth Social): \"{first_sentence[:125]}...\""
                else:
                    title = f"Donald Trump (Truth Social): \"{first_sentence}\""

                created_str = s.get("created_at")
                pub_dt = parse_rfc_date(created_str) or now
                link = s.get("url") or f"https://truthsocial.com/@realDonaldTrump/{s.get('id', '')}"

                items.append({
                    "title": title,
                    "link": link,
                    "summary": text[:400],
                    "published_at": pub_dt.isoformat(),
                    "timestamp": int(pub_dt.timestamp()),
                    "source": "Truth Social (@realDonaldTrump)",
                    "publisher": "Truth Social (@realDonaldTrump)",
                    "base_category": "Trade & Policy",
                })
        except Exception as e:
            log.warning("[WorldNewsEngine] Truth Social direct feed skipped: %s", e)
        return items

    def sync_feeds(self, force: bool = False):
        """Fetch all configured RSS feeds and Truth Social direct stream, process, classify, and update cache."""
        now = datetime.now(timezone.utc)
        all_raw_items = []

        # 1. Direct Truth Social Stream (@realDonaldTrump)
        truth_posts = self._fetch_truth_social_posts()
        if truth_posts:
            all_raw_items.extend(truth_posts)
            log.info("[WorldNewsEngine] Ingested %d posts directly from Truth Social.", len(truth_posts))

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        }

        for feed_cfg in RSS_FEEDS:
            url = feed_cfg["url"]
            source_name = feed_cfg["name"]
            default_cat = feed_cfg["category"]

            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=12) as resp:
                    xml_content = resp.read()
                    root = ET.fromstring(xml_content)

                    # Standard RSS items (<item>)
                    for item_elem in root.findall(".//item"):
                        raw_title = clean_html_text(item_elem.findtext("title") or "")
                        link = (item_elem.findtext("link") or "").strip()
                        raw_desc = clean_html_text(item_elem.findtext("description") or "")
                        pub_elem = item_elem.find("source")
                        explicit_pub = clean_html_text(pub_elem.text) if (pub_elem is not None and pub_elem.text) else ""
                        if not explicit_pub:
                            explicit_pub = infer_default_publisher(source_name)
                        clean_title, pub = split_title_and_publisher(raw_title, explicit_pub)
                        if not clean_title:
                            continue

                        clean_desc = clean_google_summary(raw_desc, clean_title, pub)
                        pub_str = item_elem.findtext("pubDate") or ""
                        pub_dt = parse_rfc_date(pub_str) or now

                        all_raw_items.append({
                            "title": clean_title,
                            "link": link,
                            "summary": clean_desc[:300] if clean_desc else clean_title,
                            "published_at": pub_dt.isoformat(),
                            "timestamp": int(pub_dt.timestamp()),
                            "source": source_name,
                            "publisher": pub or source_name,
                            "base_category": default_cat,
                        })
            except Exception as e:
                log.warning("[WorldNewsEngine] Failed to poll feed '%s': %s", source_name, e)
                emit_flow("up.world_rss_truth", "eng.world_news_engine", STATE_FALLBACK,
                          items=0, detail=f"RSS wire '{source_name}' failed: {type(e).__name__}: {e}")

        if not all_raw_items:
            log.info("[WorldNewsEngine] No items retrieved from feeds.")
            emit_flow("up.world_rss_truth", "eng.world_news_engine", STATE_ERROR,
                      items=0, detail="0 headlines retrieved across all 10 RSS wires & Truth Social")
            return

        # Snapshot existing story signatures (48h window) to skip FinBERT inference on duplicates
        cutoff_30d = int((now - timedelta(days=30)).timestamp())
        cutoff_48h = int((now - timedelta(hours=48)).timestamp())

        with self._lock:
            existing_recent_sigs = [
                (build_story_signature(it.get("title", "")), it)
                for it in self.items
                if it.get("timestamp", 0) >= cutoff_48h and it.get("title")
            ]
            existing_canon_keys = {sig[0] for sig, _ in existing_recent_sigs if sig[0]}

        # Sort newest first
        all_raw_items.sort(key=lambda x: x["timestamp"], reverse=True)

        processed_items = []
        batch_sigs: List[tuple] = []
        new_speeches = []
        updated_existing_wires = False

        for raw in all_raw_items:
            if raw["timestamp"] < cutoff_30d:
                continue

            # Gate 1+2 fast rejection before clustering or AI inference
            if is_noise_or_collision(raw["title"], raw["summary"], raw.get("publisher", ""), raw.get("source", "")):
                continue

            sig = build_story_signature(raw["title"])
            if not sig[0]:
                continue

            # Skip if duplicate within current batch
            if any(stories_are_similar(sig, bs) for bs in batch_sigs):
                continue

            # Check against already-cached stories (48h window) to avoid re-running FinBERT
            matched_existing = None
            if sig[0] in existing_canon_keys:
                for ex_sig, ex_it in existing_recent_sigs:
                    if ex_sig[0] == sig[0]:
                        matched_existing = ex_it
                        break
            if matched_existing is None:
                for ex_sig, ex_it in existing_recent_sigs:
                    if stories_are_similar(sig, ex_sig):
                        matched_existing = ex_it
                        break

            if matched_existing is not None:
                new_pub = (raw.get("publisher") or raw.get("source") or "").strip()
                if new_pub:
                    with self._lock:
                        wires = list(matched_existing.get("wire_sources") or [])
                        if not wires and (matched_existing.get("publisher") or matched_existing.get("source")):
                            wires = [matched_existing.get("publisher") or matched_existing.get("source")]
                        if all(w.lower() != new_pub.lower() for w in wires):
                            wires.append(new_pub)
                            matched_existing["wire_sources"] = wires
                            matched_existing["source_count"] = len(wires)
                            updated_existing_wires = True
                batch_sigs.append(sig)
                continue

            batch_sigs.append(sig)

            # Analyze severity, categories, pairs, and speech potential (fresh unique items only)
            enriched = self._enrich_item(raw)
            if enriched is None:
                continue
            processed_items.append(enriched)

            # Check for speech brief
            speech_brief = self._extract_speech_brief(enriched)
            if speech_brief:
                new_speeches.append(speech_brief)

        with self._lock:
            combined_items = [it for it in self.items if it.get("timestamp", 0) >= cutoff_30d] + processed_items
            self.items = self._cluster_and_dedup_items(combined_items)[:3000]

            combined_speeches = [s for s in self.speeches if s.get("timestamp", 0) >= cutoff_30d] + new_speeches
            self.speeches = self._dedup_speeches(combined_speeches)

            self.last_fetch_time = now

        if processed_items or new_speeches or updated_existing_wires:
            self._save_cache()
        emit_flow("up.world_rss_truth", "eng.world_news_engine",
                  STATE_LIVE if analyze_news_item else STATE_FALLBACK,
                  items=len(self.items),
                  detail=f"Synced {len(self.items)} headlines & {len(self.speeches)} speeches ({'FinBERT ONNX' if analyze_news_item else 'keyword fallback'})")
        emit_flow("eng.world_news_engine", "cache.world_news_json", STATE_LIVE,
                  items=len(self.items), detail=f"Saved world_news_cache.json ({len(self.items)} items)")
        log.info("[WorldNewsEngine] Feed sync complete: %d items in 30-day archive, %d speech briefs.",
                 len(self.items), len(self.speeches))

    def _enrich_item(self, item: Dict[str, Any], precomputed_ai: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Classify severity, macro category, directional sentiment, and correlated pairs."""
        explicit_pub = item.get("publisher", "") or infer_default_publisher(item.get("source", ""))
        clean_title, pub = split_title_and_publisher(item.get("title", ""), explicit_pub)
        clean_summary = clean_google_summary(item.get("summary", ""), clean_title, pub)

        if is_noise_or_collision(clean_title, clean_summary, pub, item.get("source", "")):
            return None

        text = f"{clean_title} {clean_summary}".lower()

        # 1. AI Classification (FinBERT ONNX) with graceful fallback
        ai_res = None
        if analyze_news_item:
            try:
                ai_res = analyze_news_item(clean_title, clean_summary, precomputed_ai=precomputed_ai)
            except Exception as e:
                log.warning("[WorldNewsEngine] AI classification error: %s", e)

        is_tier1_geo = _has_tier1_geo_theatre(text)
        ceasefire_violated = bool(CEASEFIRE_VIOLATED_PATTERN.search(text))
        is_price_recap = is_price_recap_headline(clean_title)

        # 2. Severity Classification (AI override or keyword fallback)
        if ai_res and ai_res.get("severity_override"):
            severity = ai_res["severity_override"]
        else:
            is_de_escalation = any(p in text for p in DE_ESCALATION_PHRASES) and not ceasefire_violated
            severity = "MONITOR"
            for kw in CRITICAL_KEYWORDS:
                if kw in text and not is_de_escalation and (is_tier1_geo or _has_macro_transmission_anchor(text)):
                    severity = "CRITICAL"
                    break

            if severity != "CRITICAL":
                for kw in HIGH_KEYWORDS:
                    if kw in text:
                        if kw in ("tariff", "tariffs", "trade war", "sanction", "sanctions", "retaliatory", "retaliatory tariff", "embargo", "export ban", "mobilization") and not is_tier1_geo:
                            continue
                        severity = "HIGH"
                        break

            if severity == "MONITOR":
                for kw in MEDIUM_KEYWORDS:
                    if kw in text:
                        severity = "MEDIUM"
                        break

        # Cap backward-looking price recaps so they never trigger live CRITICAL/HIGH shock banners
        if is_price_recap and severity in ("CRITICAL", "HIGH"):
            severity = "MEDIUM"

        # 3. Category Classification
        category = "Geopolitics"
        if any(w in text for w in ["speech", "remarks", "press conference", "testimony", "addresses", "fomc presser"]):
            category = "Speeches"
        elif any(w in text for w in ["fomc", "federal reserve", "rate hike", "rate cut", "treasury yield", "10-year yield", "bond yields", "ecb rate", "bank of japan", "bank of england", "pboc", "reserve requirement"]):
            category = "Rates & Central Banks"
        elif any(w in text for w in ["spot gold", "gold price", "xauusd", "bullion", "dollar index", "dxy", "eurusd", "usdjpy", "gbpusd"]):
            category = "Metals & FX"
        elif any(w in text for w in ["tariff", "tariffs", "trade war", "sanction", "sanctions", "export ban", "import duty", "trade deal"]):
            category = "Trade & Policy"
        elif any(w in text for w in ["crude", "oil", "opec", "energy", "pipeline", "gas", "tanker", "brent", "wti"]):
            category = "Energy & Commodities"
        elif any(w in text for w in ["strike", "missile", "war", "military", "defense", "army", "drone", "conflict", "israel", "gaza", "iran", "ukraine", "russia", "red sea", "taiwan", "hormuz"]):
            category = "Geopolitics & Defense"
        elif any(w in text for w in ["earthquake", "tsunami", "flood", "disaster", "outbreak", "bank failure"]):
            category = "Crisis & Black Swan"

        # 4. Correlated Pairs & Implications (AI primary, regional FX supplement)
        impacted_pairs = list(ai_res.get("impacted_pairs", [])) if ai_res else []
        if impacted_pairs == ["GLOBAL"]:
            impacted_pairs = []
        implications = list(ai_res.get("implications", [])) if ai_res else []

        # JPY & Bank of Japan specific catalyst watch
        if any(w in text for w in ["yen", "boj", "bank of japan", "ueda", "tokyo", "japan", "intervention", "nikkei"]):
            for p in ["USDJPY", "GBPJPY", "EURJPY"]:
                if p not in impacted_pairs:
                    impacted_pairs.append(p)
            if len(implications) < 2:
                if any(w in text for w in ["intervention", "verbal warning", "currency check"]):
                    implications.append("USDJPY: FX Intervention Threat (JPY Surge Risk)")
                elif any(w in text for w in ["rate hike", "hike rates", "tightening"]):
                    implications.append("USDJPY: BOJ Rate Hike Catalyst (Bearish USDJPY)")
                elif any(w in text for w in ["hold", "dovish", "cautious", "easy policy"]):
                    implications.append("USDJPY: Dovish BOJ Stance (Yield Gap Intact)")

        # EUR & European Central Bank specific catalyst watch
        if any(w in text for w in ["ecb", "lagarde", "eurozone", "germany", "france", "brussels", "euro"]):
            for p in ["EURUSD", "EURJPY", "EURGBP"]:
                if p not in impacted_pairs:
                    impacted_pairs.append(p)
            if len(implications) < 2:
                if any(w in text for w in ["tariff", "trade war"]) and not any("EURUSD" in imp for imp in implications):
                    implications.append("EURUSD: Export Headwind (Bearish EUR)")
                elif any(w in text for w in ["rate cut", "easing", "rate reduction"]):
                    implications.append("EURUSD: ECB Easing Bias (Yield Drag)")

        # GBP & Bank of England specific catalyst watch
        if any(w in text for w in ["boe", "bank of england", "bailey", "sterling", "pound", "uk budget", "gilt", "london", "britain"]):
            for p in ["GBPUSD", "GBPJPY", "EURGBP"]:
                if p not in impacted_pairs:
                    impacted_pairs.append(p)
            if len(implications) < 2:
                if any(w in text for w in ["rate cut", "easing"]):
                    implications.append("GBPUSD: BOE Rate Cut Easing")
                elif any(w in text for w in ["sticky inflation", "hike", "wage growth"]):
                    implications.append("GBPUSD: Sticky UK Inflation (Rate Support)")

        # China / PBOC & Global Energy catalyst watch
        if any(w in text for w in ["pboc", "people's bank of china", "china central bank", "reserve requirement ratio"]):
            for p in ["XAUUSD", "USDJPY"]:
                if p not in impacted_pairs:
                    impacted_pairs.append(p)
        if any(w in text for w in ["crude oil", "wti", "brent", "opec", "oil price", "oil prices", "oil supply"]):
            if "XAUUSD" not in impacted_pairs:
                impacted_pairs.append("XAUUSD")

        # Gold / Metals & USD / Fed Rates catalyst watch
        if any(w in text for w in ["spot gold", "gold price", "xauusd", "bullion", "gold falls", "gold drops", "gold plunges", "gold tumbles", "gold slides", "gold surges", "gold rallies"]):
            if "XAUUSD" not in impacted_pairs:
                impacted_pairs.append("XAUUSD")
        if any(w in text for w in ["fomc", "federal reserve", "fed ", "rate hike", "rate cut", "treasury yield", "10-year yield", "dollar index", "dxy", "u.s. dollar", "us dollar"]):
            for p in ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY"]:
                if p not in impacted_pairs:
                    impacted_pairs.append(p)

        # USD / Federal Reserve: Distinguish Active Policy vs Former Officials
        is_about_powell = ("powell" in text or "jerome powell" in text) and not any(w in text for w in ["warsh", "kevin warsh"])
        if is_about_powell:
            if not any("Former Official" in imp for imp in implications):
                implications.append("Fed: Former Official Commentary (Non-Actionable)")

        # Gate 3: Mandatory Market-Transmission Gate — drop unmapped GLOBAL filler
        if not impacted_pairs:
            if severity in ("CRITICAL", "HIGH") and _has_macro_transmission_anchor(text):
                impacted_pairs = ["GLOBAL"]
            else:
                return None

        display_pub = pub or explicit_pub or item.get("source", "")
        wire_sources = item.get("wire_sources") or ([display_pub] if display_pub else [])

        return {
            "id": f"news_{item['timestamp']}_{abs(hash(clean_title)) % 100000}",
            "title": clean_title,
            "summary": clean_summary,
            "link": item["link"],
            "source": item["source"],
            "publisher": display_pub,
            "wire_sources": wire_sources,
            "source_count": max(1, len(wire_sources)),
            "published_at": item["published_at"],
            "timestamp": item["timestamp"],
            "severity": severity,
            "category": category,
            "impacted_pairs": impacted_pairs,
            "implications": implications[:2],  # top 2 key points
            "sentiment": ai_res.get("sentiment", "neutral") if ai_res else (precomputed_ai.get("label", "neutral") if precomputed_ai else "neutral"),
            "sentiment_conf": round(ai_res.get("confidence", 0.5), 3) if ai_res else round(float((precomputed_ai or {}).get("confidence", 0.5)), 3),
        }

    def _is_valid_speech_text(self, title: str, full_text: str, expected_speaker: str = "") -> bool:
        """Gate 5: Ensure the tracked official is the actual speaker and the topic is macro/policy relevant."""
        tl = (title or "").lower()
        fl = (full_text or "").lower()
        for w in EXCLUDED_KEYWORDS:
            if re.search(r"\b" + re.escape(w) + r"\b", fl):
                return False
        if any(bad in fl for bad in [
            "free speech", "hate speech", "speech fight", "speech battle", "freedom of speech", "speech lawsuit",
            "ex trump aide", "ex-trump aide", "former aide", "speechwriter", "melania trump", "trump critic",
            "fact check", "ai video", "fabricates", "cuts off", "meandering", "empty chair", "reacts to",
            "creeps out", "savages trump", "farm bill"
        ]):
            return False

        # Must carry at least one macro/FX/central-bank/geopolitical policy anchor
        if not any(re.search(r"\b" + re.escape(k) + r"\b", fl) for k in TRUTH_SOCIAL_MARKET_ANCHORS):
            return False

        # Verify speaker-as-subject when speaker name is known
        surnames = ("warsh", "bessent", "trump", "powell", "ueda", "lagarde", "bailey")
        target_surnames = [s for s in surnames if s in expected_speaker.lower()] if expected_speaker else list(surnames)
        if not target_surnames:
            target_surnames = list(surnames)

        for sn in target_surnames:
            if re.search(
                rf"\b{sn}(?:'s)?\s+(?:[a-z]+\s+){{0,3}}(?:speech|remarks|address|testimony|presser|press\s+conference|briefing|comments|speaks|addresses|delivers|warns|says|signals|hints|testifies|told)\b"
                rf"|\b(?:remarks|speech|address|testimony)\s+(?:by|from|of)\s+(?:[a-z]+\s+){{0,3}}{sn}\b"
                rf"|\btranscript:.*\b{sn}\b",
                tl or fl,
            ):
                return True
        return False

    def _extract_speech_brief(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Identify if item reports on a policy speech and generate an executive brief."""
        text = f"{item['title']} {item['summary']}".lower()

        is_speech = any(k in text for k in ["speech", "remarks", "press conference", "testimony", "addresses", "speaks", "delivers speech", "fomc conference", "presser", "briefing"])
        if not is_speech:
            return None

        # Detect speaker
        speaker_info = None
        for key, info in KNOWN_SPEAKERS.items():
            if re.search(r"\b" + re.escape(key) + r"\b", text):
                speaker_info = info
                break

        if not speaker_info:
            return None

        if not self._is_valid_speech_text(item.get("title", ""), text, speaker_info["name"]):
            return None

        pub_label = (item.get("publisher") or item.get("source", "")).split("(")[0].strip()

        # Determine tone & speaker authority
        if speaker_info.get("is_former"):
            tone = "COMMENTARY (FORMER OFFICIAL)"
            occasion = f"Retrospective / Commentary ({pub_label})"
            speech_implications = ["Fed: Historical / Former Policy Commentary"]
        else:
            occasion = f"Official Address / Briefing ({pub_label})"
            speech_implications = item.get("implications") or []
            tone = "BALANCED"
            # Check hawkish / dovish / trade tones with word boundaries to avoid 'ban' in 'bank'
            if any(w in text for w in ["hike", "not in a hurry", "sticky", "inflation persistence", "higher for longer", "resilient", "cautious on cut", "hold rate"]):
                tone = "HAWKISH 🦅"
            elif any(w in text for w in ["rate cut", "cuts rate", "easing", "cool", "slowdown", "rate reduction", "labor softening"]):
                tone = "DOVISH 🕊️"
            elif any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in ["tariff", "tariffs", "levy", "export ban", "trade ban", "retaliation", "sanction", "sanctions", "trade war", "protectionism"]):
                tone = "PROTECTIONIST / TARIFF"

        # Generate bullet takeaways from title and summary sentences
        sentences = re.split(r"[.!?]\s+", item["summary"])
        clean_sentences = [s.strip() for s in sentences if len(s.strip()) > 15]

        # Normalized deduplication so near-identical summary/title sentences don't repeat
        norm_seen = set()
        deduped_takeaways = []
        for t in [item["title"]] + (clean_sentences[:2] if clean_sentences else []):
            clean_t = t.strip()
            comp_key = re.sub(r"[^a-zA-Z0-9]", "", clean_t.lower())
            if comp_key and comp_key not in norm_seen:
                norm_seen.add(comp_key)
                deduped_takeaways.append(clean_t)

        takeaways = deduped_takeaways[:3]

        return {
            "id": f"speech_{abs(hash(speaker_info['name'] + item['title'])) % 1000000}",
            "speaker": speaker_info["name"],
            "title": speaker_info["title"],
            "occasion": occasion,
            "tone": tone,
            "timestamp": item["timestamp"],
            "published_at": item["published_at"],
            "takeaways": takeaways,
            "impacted_pairs": speaker_info["pairs"],
            "implications": speech_implications,
            "link": item["link"],
        }

    # -------------------------------------------------------------------------
    # Public Query Methods
    # -------------------------------------------------------------------------

    def get_news(self, pair: Optional[str] = None, category: Optional[str] = None,
                 severity: Optional[str] = None, limit: int = 150) -> List[Dict[str, Any]]:
        """Retrieve filtered news items."""
        with self._lock:
            result = list(self.items)

        if pair and pair.upper() != "ALL":
            p = pair.upper()
            result = [it for it in result if p in it.get("impacted_pairs", [])]

        if category and category.lower() != "all":
            c = category.lower()
            result = [it for it in result if c in it.get("category", "").lower()]

        if severity and severity.upper() != "ALL":
            s = severity.upper()
            result = [it for it in result if it.get("severity") == s]

        return result[:limit]

    def get_speeches(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Retrieve recent speech executive briefs."""
        with self._lock:
            return list(self.speeches)[:limit]

    def get_active_shocks(self, max_age_minutes: int = 60) -> List[Dict[str, Any]]:
        """Retrieve active CRITICAL or HIGH severity geopolitical shocks within max_age."""
        now_ts = int(datetime.now(timezone.utc).timestamp())
        cutoff_ts = now_ts - (max_age_minutes * 60)

        with self._lock:
            shocks = [
                it for it in self.items
                if it.get("severity") in ["CRITICAL", "HIGH"]
                and it.get("timestamp", 0) >= cutoff_ts
            ]
        return shocks

    def get_macro_brief_headlines(self, max_hours: int = 36, limit: int = 15) -> List[Dict[str, Any]]:
        """
        Retrieve compact, deduplicated macro/FX/metals/geopolitical headlines from the last `max_hours`
        sorted by severity priority then recency — designed for Pre-Session Briefing context.
        """
        now_ts = int(datetime.now(timezone.utc).timestamp())
        cutoff_ts = now_ts - (max_hours * 3600)
        sev_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "MONITOR": 3}
        cat_boost = {"Rates & Central Banks": 0, "Metals & FX": 0, "Speeches": 1, "Energy & Commodities": 1, "Trade & Policy": 1, "Geopolitics & Defense": 2}

        with self._lock:
            candidates = [it for it in self.items if it.get("timestamp", 0) >= cutoff_ts]

        # Prioritize high-signal macro/market items over generic MONITOR noise
        candidates.sort(
            key=lambda x: (
                sev_rank.get(x.get("severity", "MONITOR"), 3),
                cat_boost.get(x.get("category", ""), 3),
                -int(x.get("timestamp", 0)),
            )
        )

        seen_norms = set()
        brief_items: List[Dict[str, Any]] = []
        for it in candidates:
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:60]
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            item_dict: Dict[str, Any] = {
                "title": title,
                "source": it.get("source", ""),
                "published_at": it.get("published_at", ""),
                "severity": it.get("severity", "MONITOR"),
                "category": it.get("category", ""),
                "sentiment": it.get("sentiment", "neutral"),
                "impacted_pairs": it.get("impacted_pairs", ["GLOBAL"]),
            }
            summary = re.sub(r"\s+", " ", str(it.get("summary") or "")).strip()
            if summary and summary.lower() != title.lower():
                item_dict["summary"] = summary[:180]
            brief_items.append(item_dict)
            if len(brief_items) >= limit:
                break
        return brief_items


# Singleton instance helper
_world_news_engine: Optional[WorldNewsEngine] = None


def get_world_news_engine() -> WorldNewsEngine:
    global _world_news_engine
    if _world_news_engine is None:
        _world_news_engine = WorldNewsEngine()
    return _world_news_engine
