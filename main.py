#=========================================================
# MAIN V3
# CLEAN BETTING SYSTEM
# =========================================================
еевфбкбсдйк
import requests
import sqlite3
import asyncio
import threading
import time
import logging
import re
 
    

from scipy.stats import poisson
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from telegram import Bot

from config import BOT_TOKEN, API_KEY, CHAT_ID
from live_match_dynamics import record_live_snapshot, evaluate_match_dynamics

# =========================================================
# CONFIG
# =========================================================

BASE_URL = "https://v3.football.api-sports.io"

HEADERS = {
    "x-apisports-key": API_KEY
}
LIVE_BETS = {}

TZ = ZoneInfo("Europe/Sofia")

LIVE_SCAN_INTERVAL = 60  # LIVE scan every minute, start-to-start
LIVE_HEDGE_ENABLED = True
LIVE_HEDGE_MIN_ODD = 2.20
LIVE_HEDGE_MAX_ODD = 3.50
LIVE_HEDGE_STAKE = 10.0  # virtual units per leg during testing
PREMATCH_SCAN_INTERVAL = 3600  # PREMATCH scan every hour

bot = Bot(token=BOT_TOKEN)

logging.basicConfig(level=logging.WARNING)

# =========================================================
# LEAGUE FILTERS
# =========================================================

BLOCKED_WORDS = [
    "reserve",
    "reserves",
    "jong",
    "academy",
    "friendly",
    "friendlies",
    "amateur",
]

BAD_COUNTRIES = [

    "Russia",
    "Belarus"
]


# =========================================================
# CACHE
# =========================================================

sent_live = {}

sent_prematch = {}
team_form_cache = {}
odds_cache = {}
prematch_odds_cache = {}
live_market_cache = {}
betano_market_cache = {}
live_hedge_odds_cache = {}

# =========================================================
# DATABASE
# =========================================================

def init_database():
    conn = sqlite3.connect("v3_ai.db")
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER,
            country TEXT,
            league TEXT,
            home_team TEXT,
            away_team TEXT,
            market TEXT,
            odd REAL,
            confidence REAL,
            result TEXT,
            created_at TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS live_signal_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER NOT NULL,
            market TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            UNIQUE(fixture_id, signal_date)
        )
    """)

    # Keep the legacy table intact for historical records. The new table
    # permits multiple distinct LIVE markets from the same fixture per day.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS live_signal_log_multi (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER NOT NULL,
            market TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            minute INTEGER,
            home_goals_at_signal INTEGER,
            away_goals_at_signal INTEGER,
            rule_score REAL,
            result TEXT,
            settled_at TEXT,
            UNIQUE(fixture_id, market, signal_date)
        )
    """)
    # Safe in-place migration: retain every historical LIVE log row.
    existing_columns = {
        row[1] for row in cursor.execute(
            "PRAGMA table_info(live_signal_log_multi)"
        ).fetchall()
    }
    for column, definition in (
        ("minute", "INTEGER"),
        ("home_goals_at_signal", "INTEGER"),
        ("away_goals_at_signal", "INTEGER"),
        ("rule_score", "REAL"),
        ("result", "TEXT"),
        ("settled_at", "TEXT"),
    ):
        if column not in existing_columns:
            cursor.execute(
                f"ALTER TABLE live_signal_log_multi ADD COLUMN {column} {definition}"
            )
    cursor.execute("""
        INSERT OR IGNORE INTO live_signal_log_multi
            (fixture_id, market, signal_date, sent_at)
        SELECT fixture_id, market, signal_date, sent_at
        FROM live_signal_log
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS live_hedge_pairs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER NOT NULL,
            signal_date TEXT NOT NULL,
            market_key TEXT NOT NULL,
            market_name TEXT NOT NULL,
            period TEXT NOT NULL,
            line REAL NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            country TEXT,
            league TEXT,
            first_selection TEXT NOT NULL,
            first_odd REAL NOT NULL,
            first_minute INTEGER,
            first_home_goals INTEGER,
            first_away_goals INTEGER,
            second_selection TEXT,
            second_odd REAL,
            second_minute INTEGER,
            second_home_goals INTEGER,
            second_away_goals INTEGER,
            stake REAL NOT NULL DEFAULT 10.0,
            provider TEXT,
            status TEXT NOT NULL DEFAULT 'WAITING_SECOND',
            first_result TEXT,
            second_result TEXT,
            net_profit REAL,
            created_at TEXT NOT NULL,
            paired_at TEXT,
            settled_at TEXT,
            UNIQUE(fixture_id, signal_date, market_key)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_live_hedge_pending
        ON live_hedge_pairs(status, fixture_id)
    """)

    conn.commit()
    conn.close()

# =========================================================
# TELEGRAM
# =========================================================

def send_telegram(message):                       

    try:                                            

        r = requests.post(                         
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",  
            json={                                 
                "chat_id": CHAT_ID,                 
                "text": message                     
            },                                     
            timeout=20                             
        )                                          

        if r.status_code == 200:                   
            return True                            

        print(                                     
            "TELEGRAM SEND FAILED:",                
            r.status_code,                         
            r.text                                 
        )                                           

        return False                               

    except Exception as e:                         

        print("TELEGRAM ERROR")                    
        print(repr(e))                              

        return False                               

# =========================================================
# FILTERS
# =========================================================

def blocked_league(league):

    text = league.lower()

    for word in BLOCKED_WORDS:

        if word in text:

            return True

    return False

# =========================================================
# LIVE MATCHES
# =========================================================

def get_live_matches():
    """
    Fetch live fixtures. If the provider's live=all filter unexpectedly returns
    an empty list, fall back to today's fixtures in Sofia time and retain only
    statuses that are actually in play. This avoids treating an empty live
    filter response as proof that there are no live matches.
    """
    live_statuses = {
        "1H", "HT", "2H", "ET", "BT", "P", "LIVE",
        "INT", "SUSP", "PEN"
    }

    def request_fixtures(params, label):
        try:
            response = requests.get(
                f"{BASE_URL}/fixtures",
                headers=HEADERS,
                params=params,
                timeout=25
            )
            print(f"{label} API HTTP:", response.status_code)
            response.raise_for_status()
            data = response.json()
            errors = data.get("errors") or {}
            if errors:
                print(f"{label} API ERRORS:", errors)
            fixtures = data.get("response") or []
            print(
                f"{label} API RESULTS:",
                len(fixtures),
                "| paging=", data.get("paging"),
                "| parameters=", data.get("parameters")
            )
            return fixtures
        except requests.exceptions.RequestException as e:
            print(f"{label} API REQUEST ERROR:", repr(e))
            if getattr(e, "response", None) is not None:
                print(f"{label} API ERROR BODY:", e.response.text[:1000])
            return None
        except (ValueError, TypeError, AttributeError) as e:
            print(f"{label} API PARSE ERROR:", repr(e))
            return None
        except Exception as e:
            print(f"{label} API UNEXPECTED ERROR:", repr(e))
            return None

    # Primary API-Football live endpoint.
    live_fixtures = request_fixtures({"live": "all"}, "LIVE")
    if live_fixtures:
        return live_fixtures

    print("LIVE API FALLBACK: live=all returned no fixtures; checking today's fixtures")
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    daily_fixtures = request_fixtures(
        {"date": today, "timezone": "Europe/Sofia"},
        "LIVE DATE FALLBACK"
    )
    if daily_fixtures is None:
        return []

    live_results = []
    for fixture in daily_fixtures:
        try:
            status = str(
                fixture.get("fixture", {}).get("status", {}).get("short", "")
            ).upper()
            if status in live_statuses:
                live_results.append(fixture)
        except (AttributeError, TypeError):
            continue

    print(
        "LIVE DATE FALLBACK IN-PLAY RESULTS:",
        len(live_results),
        "| date=", today,
        "| statuses=", sorted({
            str(x.get("fixture", {}).get("status", {}).get("short", ""))
            for x in live_results
        })
    )
    return live_results

# =========================================================
# LIVE STATISTICS
# =========================================================

def get_statistics(fixture_id):

    try:

        r = requests.get(

            f"{BASE_URL}/fixtures/statistics",

            headers=HEADERS,

            params={
                "fixture": fixture_id
            },

            timeout=20

        ).json()

        print(
            "STATS RAW:",
            fixture_id,
            r
        )
        
        return r.get(
            "response",
            []
        )

    except:

        return []

# =========================================================
# ODDS
# =========================================================

def get_odds(fixture_id):

    try:

        r = requests.get(

            f"{BASE_URL}/odds",

            headers=HEADERS,

            params={
                "fixture": fixture_id
            },

            timeout=20

        ).json()

        return r.get(
            "response",
            []
        )

    except:

        return []


def get_prematch_match_odds(fixture_id):

    if fixture_id in prematch_odds_cache:
        cache_time, data = prematch_odds_cache[fixture_id]
        if time.time() - cache_time < 120:
            return data

    try:
        print("GET ODDS FOR:", fixture_id)

        odds = get_odds(fixture_id)
        if not odds:
            return None

        bookmakers = odds[0].get("bookmakers", [])

        print(
            "BOOKMAKERS:",
            [(b.get("id"), b.get("name")) for b in bookmakers]
        )

        # PREMATCH uses any API-Football bookmaker with a valid 1X2 market.
        # Do not require Betano or a minimum bookmaker count.
        selected_bookmaker = None

        # A listed Match Winner market can still have incomplete Home/Draw/Away prices.
        # Select only a bookmaker that provides all three valid odds.
        def _norm_prematch(value):
            return " ".join(
                str(value or "").strip().lower().replace("_", " ").split()
            )

        for bookmaker in bookmakers:
            bookmaker_bets = bookmaker.get("bets", [])
            complete_1x2 = False

            for bet in bookmaker_bets:
                bet_name = _norm_prematch(bet.get("name"))
                if bet_name not in ("match winner", "1x2", "winner"):
                    continue

                outcomes = {
                    _norm_prematch(v.get("value")): v.get("odd")
                    for v in bet.get("values", [])
                }

                try:
                    home_price = float(outcomes.get("home"))
                    draw_price = float(outcomes.get("draw"))
                    away_price = float(outcomes.get("away"))
                    complete_1x2 = all(
                        price > 1.0
                        for price in (home_price, draw_price, away_price)
                    )
                except (TypeError, ValueError):
                    complete_1x2 = False

                if complete_1x2:
                    break

            if complete_1x2:
                selected_bookmaker = bookmaker
                break

        if selected_bookmaker is None:
            print("PREMATCH NO BOOKMAKER WITH COMPLETE 1X2:", fixture_id)
            return None

        bets = selected_bookmaker.get("bets", [])
        print("PREMATCH USING API-FOOTBALL BOOKMAKER:", selected_bookmaker.get("id"), selected_bookmaker.get("name"))

        home_odd = None
        draw_odd = None
        away_odd = None
        over25_odd = None
        under25_odd = None
        btts_odd = None
        home_over15_odd = None
        away_over15_odd = None
        over35_odd = None

        def clean_text(value):
            return " ".join(str(value or "").strip().lower().replace("_", " ").split())

        def safe_float(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        for bet in bets:
            bet_name_raw = bet.get("name", "")
            bet_name = clean_text(bet_name_raw)
            values = bet.get("values", [])

            print("BET NAME:", bet_name_raw)

            # 1X2
            if bet_name in ("match winner", "1x2", "winner"):
                for value in values:
                    value_name = clean_text(value.get("value"))
                    odd = safe_float(value.get("odd"))
                    if value_name == "home":
                        home_odd = odd
                    elif value_name == "draw":
                        draw_odd = odd
                    elif value_name == "away":
                        away_odd = odd

            # BTTS
            if (
                "both teams to score" in bet_name
                or bet_name == "btts"
            ):
                for value in values:
                    if clean_text(value.get("value")) in ("yes", "btts yes"):
                        btts_odd = safe_float(value.get("odd"))

            # Full-match goal totals: Over 2.5 / Under 2.5 / Over 3.5
            is_full_goal_total = (
                bet_name in ("goals over/under", "over/under", "total goals")
                or (
                    "goal" in bet_name
                    and "over/under" in bet_name
                    and "home" not in bet_name
                    and "away" not in bet_name
                    and "team" not in bet_name
                    and "first half" not in bet_name
                    and "second half" not in bet_name
                )
            )

            if is_full_goal_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    odd = safe_float(value.get("odd"))
                    if value_name in ("over 2.5", "over 2.5 goals"):
                        over25_odd = odd
                    elif value_name in ("under 2.5", "under 2.5 goals"):
                        under25_odd = odd
                    elif value_name in ("over 3.5", "over 3.5 goals"):
                        over35_odd = odd

            # Betano/API naming differs by competition. Support the common
            # Home/Away Team Total variants without confusing them with 1X2.
            is_home_total = (
                ("home" in bet_name and "total" in bet_name and "goal" in bet_name)
                or bet_name in (
                    "home team over/under",
                    "home team total",
                    "home goals over/under"
                )
            )

            is_away_total = (
                ("away" in bet_name and "total" in bet_name and "goal" in bet_name)
                or bet_name in (
                    "away team over/under",
                    "away team total",
                    "away goals over/under"
                )
            )

            if is_home_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    if value_name in ("over 1.5", "over 1.5 goals"):
                        home_over15_odd = safe_float(value.get("odd"))

            if is_away_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    if value_name in ("over 1.5", "over 1.5 goals"):
                        away_over15_odd = safe_float(value.get("odd"))

        # PREMATCH safety: use the lowest valid price for each goal/BTTS
        # market across bookmakers returned by API-Football, not just the first
        # bookmaker selected for 1X2. This avoids overstating the displayed price.
        conservative = {
            "over25": [], "under25": [], "btts": [],
            "home_over15": [], "away_over15": [], "over35": []
        }
        for book in bookmakers:
            for bet in book.get("bets", []):
                name = clean_text(bet.get("name", ""))
                vals = bet.get("values", [])
                if "both teams to score" in name or name == "btts":
                    for val in vals:
                        if clean_text(val.get("value")) in ("yes", "btts yes"):
                            price = safe_float(val.get("odd"))
                            if price and price > 1:
                                conservative["btts"].append(price)
                full_total = (
                    name in ("goals over/under", "over/under", "total goals")
                    or ("goal" in name and "over/under" in name
                        and not any(k in name for k in ("home", "away", "team", "first half", "second half")))
                )
                if full_total:
                    for val in vals:
                        outcome = clean_text(val.get("value"))
                        price = safe_float(val.get("odd"))
                        if not price or price <= 1:
                            continue
                        if outcome in ("over 2.5", "over 2.5 goals"):
                            conservative["over25"].append(price)
                        elif outcome in ("under 2.5", "under 2.5 goals"):
                            conservative["under25"].append(price)
                        elif outcome in ("over 3.5", "over 3.5 goals"):
                            conservative["over35"].append(price)
                is_home_total = ("home" in name and "total" in name and "goal" in name) or name in ("home team over/under", "home team total", "home goals over/under")
                is_away_total = ("away" in name and "total" in name and "goal" in name) or name in ("away team over/under", "away team total", "away goals over/under")
                if is_home_total or is_away_total:
                    for val in vals:
                        if clean_text(val.get("value")) in ("over 1.5", "over 1.5 goals"):
                            price = safe_float(val.get("odd"))
                            if price and price > 1:
                                conservative["home_over15" if is_home_total else "away_over15"].append(price)

        if conservative["over25"]:
            over25_odd = min(conservative["over25"])
        if conservative["under25"]:
            under25_odd = min(conservative["under25"])
        if conservative["btts"]:
            btts_odd = min(conservative["btts"])
        if conservative["home_over15"]:
            home_over15_odd = min(conservative["home_over15"])
        if conservative["away_over15"]:
            away_over15_odd = min(conservative["away_over15"])
        if conservative["over35"]:
            over35_odd = min(conservative["over35"])

        print(
            "ODDS FOUND:",
            home_odd,
            draw_odd,
            away_odd,
            over25_odd,
            under25_odd,
            btts_odd,
            home_over15_odd,
            away_over15_odd,
            over35_odd
        )

        # Keep 1X2 as the basic bookmaker market-integrity check, but goal-market
        # odds are allowed to be None when the selected bookmaker does not offer that market.
        if (
            home_odd is None
            or draw_odd is None
            or away_odd is None
        ):
            print("PREMATCH INCOMPLETE 1X2 ODDS:", home_odd, draw_odd, away_odd)
            return None

        result = (
            home_odd,
            draw_odd,
            away_odd,
            over25_odd,
            under25_odd,
            btts_odd,
            home_over15_odd,
            away_over15_odd,
            over35_odd
        )

        prematch_odds_cache[fixture_id] = (time.time(), result)
        return result

    except Exception as e:
        print("GET PREMATCH MATCH ODDS ERROR:", repr(e))
        return None


# =========================================================
# MATCH ODDS
# =========================================================

def get_match_odds(fixture_id):

    if fixture_id in odds_cache:
        cache_time, data = odds_cache[fixture_id]
        if time.time() - cache_time < 900:
            return data

    try:
        print("GET ODDS FOR:", fixture_id)

        odds = get_odds(fixture_id)
        if not odds:
            return None

        bookmakers = odds[0].get("bookmakers", [])

        print(
            "BOOKMAKERS:",
            [(b.get("id"), b.get("name")) for b in bookmakers]
        )

        if len(bookmakers) < 3:
            print("WEAK MARKET:", fixture_id)
            return None

        betano = None
        for bookmaker in bookmakers:
            if (
                bookmaker.get("id") == 32
                or str(bookmaker.get("name", "")).lower() == "betano"
            ):
                betano = bookmaker
                break

        if betano is None:
            print("BETANO NOT FOUND:", fixture_id)
            return None

        bets = betano.get("bets", [])
        print("USING BOOKMAKER:", betano.get("id"), betano.get("name"))

        home_odd = None
        draw_odd = None
        away_odd = None
        over25_odd = None
        under25_odd = None
        btts_odd = None
        home_over15_odd = None
        away_over15_odd = None
        over35_odd = None

        def clean_text(value):
            return " ".join(str(value or "").strip().lower().replace("_", " ").split())

        def safe_float(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        for bet in bets:
            bet_name_raw = bet.get("name", "")
            bet_name = clean_text(bet_name_raw)
            values = bet.get("values", [])

            print("BET NAME:", bet_name_raw)

            # 1X2
            if bet_name in ("match winner", "1x2", "winner"):
                for value in values:
                    value_name = clean_text(value.get("value"))
                    odd = safe_float(value.get("odd"))
                    if value_name == "home":
                        home_odd = odd
                    elif value_name == "draw":
                        draw_odd = odd
                    elif value_name == "away":
                        away_odd = odd

            # BTTS
            if (
                "both teams to score" in bet_name
                or bet_name == "btts"
            ):
                for value in values:
                    if clean_text(value.get("value")) in ("yes", "btts yes"):
                        btts_odd = safe_float(value.get("odd"))

            # Full-match goal totals: Over 2.5 / Under 2.5 / Over 3.5
            is_full_goal_total = (
                bet_name in ("goals over/under", "over/under", "total goals")
                or (
                    "goal" in bet_name
                    and "over/under" in bet_name
                    and "home" not in bet_name
                    and "away" not in bet_name
                    and "team" not in bet_name
                    and "first half" not in bet_name
                    and "second half" not in bet_name
                )
            )

            if is_full_goal_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    odd = safe_float(value.get("odd"))
                    if value_name in ("over 2.5", "over 2.5 goals"):
                        over25_odd = odd
                    elif value_name in ("under 2.5", "under 2.5 goals"):
                        under25_odd = odd
                    elif value_name in ("over 3.5", "over 3.5 goals"):
                        over35_odd = odd

            # Betano/API naming differs by competition. Support the common
            # Home/Away Team Total variants without confusing them with 1X2.
            is_home_total = (
                ("home" in bet_name and "total" in bet_name and "goal" in bet_name)
                or bet_name in (
                    "home team over/under",
                    "home team total",
                    "home goals over/under"
                )
            )

            is_away_total = (
                ("away" in bet_name and "total" in bet_name and "goal" in bet_name)
                or bet_name in (
                    "away team over/under",
                    "away team total",
                    "away goals over/under"
                )
            )

            if is_home_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    if value_name in ("over 1.5", "over 1.5 goals"):
                        home_over15_odd = safe_float(value.get("odd"))

            if is_away_total:
                for value in values:
                    value_name = clean_text(value.get("value"))
                    if value_name in ("over 1.5", "over 1.5 goals"):
                        away_over15_odd = safe_float(value.get("odd"))

        print(
            "ODDS FOUND:",
            home_odd,
            draw_odd,
            away_odd,
            over25_odd,
            under25_odd,
            btts_odd,
            home_over15_odd,
            away_over15_odd,
            over35_odd
        )

        # Keep 1X2 as the basic Betano market-integrity check, but goal-market
        # odds are allowed to be None when Betano does not offer that market.
        if (
            home_odd is None
            or draw_odd is None
            or away_odd is None
        ):
            print("INCOMPLETE 1X2 ODDS:", home_odd, draw_odd, away_odd)
            return None

        result = (
            home_odd,
            draw_odd,
            away_odd,
            over25_odd,
            under25_odd,
            btts_odd,
            home_over15_odd,
            away_over15_odd,
            over35_odd
        )

        odds_cache[fixture_id] = (time.time(), result)
        return result

    except Exception as e:
        print("GET MATCH ODDS ERROR:", repr(e))
        return None


# =========================================================
# EXTRACT STAT
# =========================================================

def extract(team, stat_name):
    """Read API-Football stats with normalized names and decimal support."""
    aliases = {
        "expected goals": {"expected goals", "expected_goals", "expected goals (xg)", "xg"},
        "shots on goal": {"shots on goal", "shots on target"},
        "total shots": {"total shots"},
        "corner kicks": {"corner kicks", "corners"},
        "ball possession": {"ball possession"},
    }

    def normalize(value):
        return " ".join(
            str(value or "").strip().lower().replace("_", " ").split()
        )

    wanted = normalize(stat_name)
    accepted = aliases.get(wanted, {wanted})

    try:
        for stat in team.get("statistics", []):
            if normalize(stat.get("type")) not in accepted:
                continue

            value = stat.get("value")
            if value is None or value == "":
                return 0

            if isinstance(value, str):
                value = value.replace("%", "").strip()

            number = float(value)
            return int(number) if number.is_integer() else number
    except (TypeError, ValueError, AttributeError):
        pass

    return 0


# =========================================================
# PRESSURE ENGINE
# =========================================================

def calculate_pressure(team):

    pressure = 0

    possession = extract(
        team,
        "Ball Possession"
    )

    shots_on = extract(
        team,
        "Shots on Goal"
    )

    total_shots = extract(
        team,
        "Total Shots"
    )

    corners = extract(
        team,
        "Corner Kicks"
    )

    attacks = extract(
        team,
        "Dangerous Attacks"
    )

    if shots_on == 0 and attacks < 35:
        return 0

 
    # possession

    if possession >= 55:
        pressure += 8

    if possession >= 60:
        pressure += 10

    if possession >= 65:
        pressure += 12

    # shots on target

    if shots_on >= 3:
        pressure += 18

    if shots_on >= 5:
        pressure += 18

    if shots_on >= 7:
        pressure += 25

    # total shots

    if total_shots >= 8:
        pressure += 8

    if total_shots >= 12:
        pressure += 10

    if total_shots >= 16:
        pressure += 12

    # corners

    if corners >= 4:
        pressure += 6

    if corners >= 7:
        pressure += 8

    if corners >= 10:
        pressure += 10

    # dangerous attacks

    if attacks >= 15:
        pressure += 18

    if attacks >= 25:
        pressure += 18

    if attacks >= 35:
        pressure += 12

    return min(
        pressure,
        100
    )
 

# =========================================================
# UPCOMING MATCHES
# =========================================================

def get_upcoming_matches():
    """Fetch not-yet-started fixtures in the next 24 hours (Sofia local time)."""
    matches = []
    now = datetime.now(TZ)
    seen_fixture_ids = set()
    upcoming_statuses = {"NS", "TBD"}

    # Two calendar dates are needed because a 24-hour window can cross midnight.
    for i in range(2):
        date = (now + timedelta(days=i)).strftime("%Y-%m-%d")
        try:
            response = requests.get(
                f"{BASE_URL}/fixtures",
                headers=HEADERS,
                params={
                    "date": date,
                    "timezone": "Europe/Sofia"
                },
                timeout=25
            )
            print("PREMATCH API HTTP:", date, response.status_code)
            response.raise_for_status()
            data = response.json()
            errors = data.get("errors") or {}
            if errors:
                print("PREMATCH API ERRORS:", date, errors)
            day_matches = data.get("response") or []
            print("PREMATCH API RESULTS:", date, len(day_matches))

            for match in day_matches:
                fixture = match.get("fixture") or {}
                status = str((fixture.get("status") or {}).get("short") or "").upper()
                if status not in upcoming_statuses:
                    continue

                fixture_id = fixture.get("id")
                if fixture_id is None or fixture_id in seen_fixture_ids:
                    continue

                fixture_date = fixture.get("date")
                if not fixture_date:
                    continue

                fixture_time = datetime.fromisoformat(
                    fixture_date.replace("Z", "+00:00")
                ).astimezone(TZ)
                minutes_left = (fixture_time - now).total_seconds() / 60

                if 0 <= minutes_left <= 24 * 60:
                    matches.append(match)
                    seen_fixture_ids.add(fixture_id)

        except requests.exceptions.RequestException as e:
            print("PREMATCH API REQUEST ERROR:", date, repr(e))
            if getattr(e, "response", None) is not None:
                print("PREMATCH API ERROR BODY:", e.response.text[:1000])
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            print("PREMATCH API PARSE ERROR:", date, repr(e))
        except Exception as e:
            print("PREMATCH API UNEXPECTED ERROR:", date, repr(e))

    matches.sort(key=lambda x: x["fixture"]["date"])
    print("PREMATCH MATCHES IN NEXT 24H WINDOW:", len(matches))
    return matches


# =========================================================
# BETANO / LIVE MARKET AVAILABILITY
# =========================================================

def _norm_market_text(value):
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def get_betano_market_catalog(fixture_id):
    """Return Betano pre-match bet names/values for this fixture.

    This confirms that Betano covers the market family for the fixture.
    Cached to protect the API request budget.
    """
    cached = betano_market_cache.get(fixture_id)
    if cached and time.time() - cached[0] < 900:
        return cached[1]

    catalog = []
    try:
        odds = get_odds(fixture_id)
        if odds:
            bookmakers = odds[0].get("bookmakers", [])
            betano = next(
                (
                    b for b in bookmakers
                    if b.get("id") == 32
                    or _norm_market_text(b.get("name")) == "betano"
                ),
                None
            )
            if betano:
                for bet in betano.get("bets", []):
                    catalog.append({
                        "name": _norm_market_text(bet.get("name")),
                        "values": [
                            _norm_market_text(v.get("value"))
                            for v in bet.get("values", [])
                        ]
                    })
    except Exception as e:
        print("BETANO MARKET CATALOG ERROR:", fixture_id, repr(e))

    betano_market_cache[fixture_id] = (time.time(), catalog)
    return catalog


def get_live_market_catalog(fixture_id):
    """Return currently open in-play market names/values from API-Football."""
    cached = live_market_cache.get(fixture_id)
    if cached and time.time() - cached[0] < 30:
        return cached[1]

    catalog = []
    try:
        data = requests.get(
            f"{BASE_URL}/odds/live",
            headers=HEADERS,
            params={"fixture": fixture_id},
            timeout=15
        ).json()

        for event in data.get("response", []):
            status = event.get("status", {}) or {}
            if status.get("blocked") or status.get("finished"):
                continue

            # API-Football live odds are returned as bet objects. Keep this
            # parser tolerant to both direct `odds` and bookmaker-like shapes.
            groups = []
            if isinstance(event.get("odds"), list):
                groups.extend(event.get("odds", []))
            if isinstance(event.get("bets"), list):
                groups.extend(event.get("bets", []))
            for bookmaker in event.get("bookmakers", []) or []:
                groups.extend(bookmaker.get("bets", []) or [])

            for bet in groups:
                values = bet.get("values", []) or []
                catalog.append({
                    "name": _norm_market_text(bet.get("name")),
                    "values": [
                        _norm_market_text(v.get("value"))
                        for v in values
                    ]
                })
    except Exception as e:
        print("LIVE MARKET CATALOG ERROR:", fixture_id, repr(e))

    live_market_cache[fixture_id] = (time.time(), catalog)
    return catalog


def _catalog_has_market(catalog, market_type):
    """Check only whether Betano lists the requested market category."""
    market_type = str(market_type or "").upper()
    for bet in catalog or []:
        name = _norm_market_text(bet.get("name", ""))
        joined = " ".join([name] + [
            _norm_market_text(value) for value in (bet.get("values") or [])
        ])
        if market_type in ("FH_CORNERS", "NEXT_CORNERS"):
            if "corner" in joined and not any(token in name for token in (
                "handicap", "asian", "race to", "team total", "home team",
                "away team", "first corner", "last corner", "most corners",
                "corner winner",
            )):
                return True
        elif market_type == "NEXT_CARDS":
            if any(token in joined for token in ("card", "booking")) and not any(
                token in name for token in (
                    "handicap", "asian", "team total", "player", "most cards",
                )
            ):
                return True
    return False


def betano_live_market_available(fixture_id, market_type):
    """Fail-closed, category-wide Betano check for corner/card LIVE signals.

    No exact line, selection, or price is required. A missing or failed
    catalogue check returns False and blocks only this category signal.
    """
    if market_type not in ("FH_CORNERS", "NEXT_CORNERS", "NEXT_CARDS"):
        return False
    betano_catalog = get_betano_market_catalog(fixture_id)
    live_catalog = get_live_market_catalog(fixture_id)
    # Accept a category confirmed by Betano or the API-Football LIVE odds feed.
    betano_available = bool(betano_catalog) and _catalog_has_market(betano_catalog, market_type)
    api_live_available = bool(live_catalog) and _catalog_has_market(live_catalog, market_type)
    available = betano_available or api_live_available
    print(
        "LIVE CATEGORY CHECK:",
        fixture_id,
        market_type,
        "BETANO=", betano_available,
        "API_LIVE=", api_live_available,
        "AVAILABLE=", available,
    )
    return available

# =========================================================
# CARD PRESSURE
# =========================================================

def calculate_card_pressure(          

    minute,                           

    home_fouls,                       
    away_fouls,                       

    home_yellow,                    
    away_yellow,                    

    home_red,                       
    away_red,                       

    home_danger,                      
    away_danger                      

):                                    

    pressure = 50                     

    total_fouls = (                  

        home_fouls                    
        +                            
        away_fouls                   

    )                                 

    total_yellow = (                  

        home_yellow                   
        +                            
        away_yellow                   

    )                                

    total_red = (                     

        home_red                     
        +                             
        away_red                     

    )                                

    total_danger = (                  

        home_danger                  
        +                            
        away_danger                   

    )                                 


    pressure += min(                 

        20,                          

        total_fouls                  

    )                               


    pressure += min(                

        24,                          

        total_yellow                  
        *                           
        8                             

    )                                


    pressure += min(                 

        10,                           

        total_red                    
        *                           
        5                             

    )                                 


    pressure += min(                  

        15,                         

        total_danger                  
        //                            
        10                            

    )                                


    if minute >= 70:                  

        pressure += 10               

    elif minute >= 55:                

        pressure += 5                


    return min(                       

        95,                          

        pressure                     

    )                                

             
# =========================================================
# RED-CARD ADVANTAGE WATCH
# =========================================================

def get_red_cards_from_events(fixture_id, home_team, away_team):
    """Fallback red-card detection from API-Football fixture events."""
    try:
        response = requests.get(
            f"{BASE_URL}/fixtures/events",
            headers=HEADERS,
            params={"fixture": fixture_id},
            timeout=10,
        ).json().get("response", [])
        home_name = str(home_team or "").strip().casefold()
        away_name = str(away_team or "").strip().casefold()
        home_red = 0
        away_red = 0
        for event in response if isinstance(response, list) else []:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("type") or "").strip().casefold()
            detail = str(event.get("detail") or "").strip().casefold()
            is_red = (
                "red card" in detail
                or "second yellow" in detail
                or "2nd yellow" in detail
            )
            if event_type != "card" or not is_red:
                continue
            team = event.get("team") or {}
            team_name = str(team.get("name") or "").strip().casefold()
            if team_name and team_name == home_name:
                home_red += 1
            elif team_name and team_name == away_name:
                away_red += 1
        return home_red, away_red
    except Exception as exc:
        print("RED CARD EVENTS FALLBACK ERROR:", fixture_id, repr(exc), flush=True)
        return 0, 0


def monitor_red_card_advantage(fixture_id, minute, home_team, away_team,
                               home_stats, away_stats):
    """
    Detect a newly observed red card, then check every LIVE scan whether the
    team with the numerical advantage has sustained attacking pressure over
    the immediately preceding five minutes. Red-card timing is the first
    scan that observes the cumulative red-card counter increase.
    """
    try:
        # Red-card monitoring starts at minute 20 and stops after minute 80.
        if int(minute or 0) < 20 or int(minute or 0) > 80:
            return None

        home_red = int(extract(home_stats, "Red Cards") or 0)
        away_red = int(extract(away_stats, "Red Cards") or 0)
        # Stats are preferred; fixture events are the fallback when the
        # competition/provider does not populate the Red Cards statistic.
        if home_red + away_red == 0:
            event_home_red, event_away_red = get_red_cards_from_events(
                fixture_id, home_team, away_team
            )
            home_red = max(home_red, event_home_red)
            away_red = max(away_red, event_away_red)
        home_danger = float(extract(home_stats, "Dangerous Attacks") or 0)
        away_danger = float(extract(away_stats, "Dangerous Attacks") or 0)
        home_shots = float(extract(home_stats, "Total Shots") or 0)
        away_shots = float(extract(away_stats, "Total Shots") or 0)
        home_xg = float(extract(home_stats, "Expected Goals") or 0)
        away_xg = float(extract(away_stats, "Expected Goals") or 0)
        now = time.time()

        conn = sqlite3.connect("v3_ai.db", timeout=10)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS red_card_advantage_watch (
                fixture_id INTEGER PRIMARY KEY,
                home_red INTEGER NOT NULL DEFAULT 0,
                away_red INTEGER NOT NULL DEFAULT 0,
                advantaged_side TEXT,
                detected_at REAL,
                sent INTEGER NOT NULL DEFAULT 0
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS red_card_advantage_samples (
                fixture_id INTEGER NOT NULL,
                captured_at REAL NOT NULL,
                home_danger REAL NOT NULL,
                away_danger REAL NOT NULL,
                home_shots REAL NOT NULL,
                away_shots REAL NOT NULL,
                home_xg REAL NOT NULL,
                away_xg REAL NOT NULL,
                PRIMARY KEY (fixture_id, captured_at)
            )
        """)
        cur.execute(
            "SELECT home_red, away_red FROM red_card_advantage_watch WHERE fixture_id=?",
            (fixture_id,),
        )
        previous = cur.fetchone()

        if previous is None:
            # If the bot starts or encounters a fixture after the card, begin
            # monitoring from this first observation instead of losing it.
            advantaged_side = (
                "away" if home_red > away_red
                else "home" if away_red > home_red
                else None
            )
            detected_at = now if (home_red + away_red) > 0 and advantaged_side else None
            cur.execute("""
                INSERT INTO red_card_advantage_watch
                    (fixture_id, home_red, away_red, advantaged_side, detected_at, sent)
                VALUES (?, ?, ?, ?, ?, 0)
            """, (fixture_id, home_red, away_red, advantaged_side, detected_at))
            if detected_at is not None:
                cur.execute("""
                    INSERT OR IGNORE INTO red_card_advantage_samples
                        (fixture_id, captured_at, home_danger, away_danger,
                         home_shots, away_shots, home_xg, away_xg)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    fixture_id, now, home_danger, away_danger,
                    home_shots, away_shots, home_xg, away_xg,
                ))
                print(
                    f"RED CARD WATCH INITIALIZED | fixture={fixture_id} | "
                    f"advantage={advantaged_side} | detected_at_first_scan",
                    flush=True,
                )
            conn.commit()
            conn.close()
            return None

        previous_home_red, previous_away_red = int(previous[0]), int(previous[1])
        new_red_card = (home_red + away_red) > (previous_home_red + previous_away_red)
        if new_red_card:
            advantaged_side = (
                "away" if home_red > away_red
                else "home" if away_red > home_red
                else None
            )
            cur.execute("""
                UPDATE red_card_advantage_watch
                SET home_red=?, away_red=?, advantaged_side=?,
                    detected_at=?, sent=0
                WHERE fixture_id=?
            """, (home_red, away_red, advantaged_side, now, fixture_id))
            cur.execute(
                "DELETE FROM red_card_advantage_samples WHERE fixture_id=?",
                (fixture_id,),
            )
            print(
                f"RED CARD DETECTED | fixture={fixture_id} | "
                f"home_red={home_red} | away_red={away_red} | "
                f"advantage={advantaged_side}",
                flush=True,
            )
        else:
            cur.execute("""
                UPDATE red_card_advantage_watch
                SET home_red=?, away_red=?
                WHERE fixture_id=?
            """, (home_red, away_red, fixture_id))

        cur.execute("""
            SELECT advantaged_side, detected_at, sent
            FROM red_card_advantage_watch WHERE fixture_id=?
        """, (fixture_id,))
        watch = cur.fetchone()
        if not watch or not watch[0] or watch[1] is None or int(watch[2] or 0):
            conn.commit()
            conn.close()
            return None

        advantaged_side, detected_at, sent = watch

        # Save a cumulative-stat snapshot on every minute, including the
        # first observation of the red card, so a true five-minute baseline
        # exists when the rolling window becomes ready.
        cur.execute("""
            INSERT OR IGNORE INTO red_card_advantage_samples
                (fixture_id, captured_at, home_danger, away_danger,
                 home_shots, away_shots, home_xg, away_xg)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            fixture_id, now, home_danger, away_danger,
            home_shots, away_shots, home_xg, away_xg,
        ))

        if now - float(detected_at) < 115:
            conn.commit()
            conn.close()
            return None

        cur.execute("""
            SELECT home_danger, away_danger, home_shots, away_shots,
                   home_xg, away_xg
            FROM red_card_advantage_samples
            WHERE fixture_id=? AND captured_at<=? AND captured_at>=?
            ORDER BY ABS(captured_at-?) ASC LIMIT 1
        """, (fixture_id, now - 115, float(detected_at), now - 115))
        baseline = cur.fetchone()
        conn.commit()
        conn.close()

        if not baseline:
            return None

        if advantaged_side == "home":
            dangerous_delta = max(0.0, home_danger - float(baseline[0]))
            shots_delta = max(0.0, home_shots - float(baseline[2]))
            xg_delta = max(0.0, home_xg - float(baseline[4]))
            market = "🎯 NEXT GOAL HOME"
            attacking_team = home_team
        else:
            dangerous_delta = max(0.0, away_danger - float(baseline[1]))
            shots_delta = max(0.0, away_shots - float(baseline[3]))
            xg_delta = max(0.0, away_xg - float(baseline[5]))
            market = "🎯 NEXT GOAL AWAY"
            attacking_team = away_team

        # Red-card pressure rule (rolling five minutes):
        # Do not make Dangerous Attacks mandatory because this API field is
        # missing/inconsistent in some competitions. Strong shot volume or
        # xG growth can independently confirm sustained pressure.
        pressure_score = (
            dangerous_delta * 0.75
            + shots_delta * 3.0
            + xg_delta * 25.0
        )
        # Require at least two independent signs of pressure after the red card.
        pressure_evidence_count = sum((
            dangerous_delta >= 5.0,
            shots_delta >= 2.0,
            xg_delta >= 0.15,
        ))
        if pressure_evidence_count < 2 or pressure_score < 12.0:
            print(
                f"RED CARD WATCH | fixture={fixture_id} | "
                f"side={advantaged_side} | 5m_dangerous={dangerous_delta:.1f} | "
                f"5m_shots={shots_delta:.1f} | 5m_xg={xg_delta:.2f} | "
                f"pressure={pressure_score:.1f} | waiting",
                flush=True,
            )
            return None

        # Historical red-card rating: fixed 85 to pass the common LIVE quality floor.
        rule_score = 85.0
        print(
            f"RED CARD NEXT GOAL CANDIDATE | fixture={fixture_id} | "
            f"team={attacking_team} | 5m_dangerous={dangerous_delta:.1f} | "
            f"pressure={pressure_score:.1f} | score={rule_score}",
            flush=True,
        )
        return (market, rule_score, minute, rule_score, "RED_CARD_ADVANTAGE")

    except Exception as exc:
        print("RED CARD WATCH ERROR:", fixture_id, repr(exc), flush=True)
        return None


# =========================================================
# LIVE ANALYSIS
# =========================================================

def analyze_live_match(fixture):
    """
    LIVE-only signal engine. Every market is qualified from team-level
    deltas over a rolling fifteen-minute window, with a separate last-five-
    minute activity confirmation. Cumulative totals are not signal evidence.
    """
    red_card_signal = None
    try:
        fixture_id = int(fixture["fixture"]["id"])
        minute = int(fixture["fixture"]["status"].get("elapsed") or 0)
        home_team = fixture["teams"]["home"]["name"]
        away_team = fixture["teams"]["away"]["name"]
        country = fixture["league"].get("country", "")
        league_name = fixture["league"].get("name", "")
        check_text = f"{country} {league_name} {home_team} {away_team}".lower()
        if country in BAD_COUNTRIES or any(x in check_text for x in BLOCKED_WORDS):
            return []

        stats = get_statistics(fixture_id)
        if not isinstance(stats, list) or len(stats) < 2:
            return []
        home_stats, away_stats = stats[0], stats[1]

        # Dedicated red-card advantage monitor runs before ordinary LIVE gates.
        red_card_signal = monitor_red_card_advantage(
            fixture_id, minute, home_team, away_team, home_stats, away_stats
        )
        if minute < 20 or minute > 90:
            return [red_card_signal] if red_card_signal else []

        home_score = fixture["goals"].get("home") or 0
        away_score = fixture["goals"].get("away") or 0
        goal_diff = abs(home_score - away_score)

        def _stat_present(team_stats, name):
            wanted = name.strip().lower()
            return any(
                str(item.get("type") or "").strip().lower() == wanted
                and item.get("value") not in (None, "")
                for item in (team_stats or {}).get("statistics", [])
                if isinstance(item, dict)
            )

        # Require only the core counters used as the basis for rolling
        # pressure. Dangerous Attacks is optional because API-Football does
        # not provide it consistently across competitions. Missing values are
        # treated as unavailable/zero by extract(), without blocking the match.
        core_stats_complete = all(
            _stat_present(side, name)
            for side in (home_stats, away_stats)
            for name in ("Total Shots", "Shots on Goal", "Corner Kicks")
        )
        if not core_stats_complete:
            print(
                f"LIVE HOLD | fixture={fixture_id} | reason=missing essential shots/corners",
                flush=True,
            )
            return [red_card_signal] if red_card_signal else []

        dynamics_stats = {
            "home": {
                "total shots": extract(home_stats, "Total Shots"),
                "shots on goal": extract(home_stats, "Shots on Goal"),
                "dangerous attacks": extract(home_stats, "Dangerous Attacks"),
                "expected goals": extract(home_stats, "Expected Goals"),
                "corner kicks": extract(home_stats, "Corner Kicks"),
                "fouls": extract(home_stats, "Fouls"),
                "yellow cards": extract(home_stats, "Yellow Cards"),
                "red cards": extract(home_stats, "Red Cards"),
            },
            "away": {
                "total shots": extract(away_stats, "Total Shots"),
                "shots on goal": extract(away_stats, "Shots on Goal"),
                "dangerous attacks": extract(away_stats, "Dangerous Attacks"),
                "expected goals": extract(away_stats, "Expected Goals"),
                "corner kicks": extract(away_stats, "Corner Kicks"),
                "fouls": extract(away_stats, "Fouls"),
                "yellow cards": extract(away_stats, "Yellow Cards"),
                "red cards": extract(away_stats, "Red Cards"),
            },
        }
        record_live_snapshot(
            fixture_id, minute, dynamics_stats, home_score, away_score
        )
        dynamics = evaluate_match_dynamics(
            fixture_id, minute, dynamics_stats, home_score, away_score
        )

        window_minutes = float(dynamics.get("window_minutes") or 0.0)
        last5_window = float(dynamics.get("last5_window_minutes") or 0.0)
        if (
            dynamics.get("ready") is not True
            or window_minutes < 14.5
            or window_minutes > 15.5
            or dynamics.get("last5_ready") is not True
            or last5_window < 4.5
            or last5_window > 5.5
        ):
            print(
                f"LIVE HOLD | fixture={fixture_id} | minute={minute} | "
                f"reason=need_15m_window_and_5m_confirmation | "
                f"window={window_minutes:.1f}m | last5={last5_window:.1f}m",
                flush=True,
            )
            return [red_card_signal] if red_card_signal else []

        home = dynamics.get("home_deltas") or {}
        away = dynamics.get("away_deltas") or {}
        required = ("shots", "shots_on", "dangerous", "xg", "corners", "fouls", "yellow", "red")
        if any(key not in home or key not in away for key in required):
            print(f"LIVE HOLD | fixture={fixture_id} | reason=missing rolling deltas", flush=True)
            return [red_card_signal] if red_card_signal else []

        def _v(side, key):
            try:
                return max(0.0, float(side.get(key) or 0.0))
            except (TypeError, ValueError):
                return 0.0

        h = {key: _v(home, key) for key in required}
        a = {key: _v(away, key) for key in required}
        combined = {key: h[key] + a[key] for key in required}

        last5_home = dynamics.get("last5_home_deltas") or {}
        last5_away = dynamics.get("last5_away_deltas") or {}
        if any(key not in last5_home or key not in last5_away for key in required):
            print(f"LIVE HOLD | fixture={fixture_id} | reason=missing last5 confirmation", flush=True)
            return [red_card_signal] if red_card_signal else []
        h5 = {key: _v(last5_home, key) for key in required}
        a5 = {key: _v(last5_away, key) for key in required}
        combined5 = {key: h5[key] + a5[key] for key in required}

        def _pressure(values):
            # Pressure is built only from events accumulated in the rolling fifteen-minute window.
            return (
                values["shots"] * 5.0
                + values["shots_on"] * 10.0
                + values["dangerous"] * 1.0
                + values["corners"] * 8.0
                + values["xg"] * 20.0
            )

        home_pressure = _pressure(h)
        away_pressure = _pressure(a)
        home_pressure_5 = _pressure(h5)
        away_pressure_5 = _pressure(a5)
        total_pressure = home_pressure + away_pressure
        pressure_gap = abs(home_pressure - away_pressure)
        best_pressure = max(home_pressure, away_pressure)
        recent_attack = float(dynamics.get("attack_index") or 0.0)
        score_changed = dynamics.get("score_changed_in_window") is True
        red_in_window = combined["red"] > 0

        # We do not have event timestamps for every stat delta. Therefore,
        # if a goal happened anywhere in this fifteen-minute sample, do not use
        # that same sample to justify another-goal prediction.
        goal_activity_ok = not score_changed

        signals = [red_card_signal] if red_card_signal else []

        def _add(market, quality_score, minimum=86.0):
            # Rule-based score, not a calibrated probability. Corners/cards
            # use a slightly lower floor because their evidence gates are separate.
            quality_score = round(max(0.0, min(90.0, float(quality_score))), 1)
            if quality_score >= minimum:
                signals.append((market, quality_score, minute, quality_score))

        # 1) NEXT GOAL HOME / AWAY — require sustained directional pressure
        # over 15 minutes AND fresh attacking evidence in the last five.
        if 25 <= minute <= 78 and goal_activity_ok:
            home_support = sum((
                h["shots_on"] >= 1,
                h["xg"] >= 0.08,
                h["corners"] >= 1,
                h["dangerous"] >= 8,
            ))
            home_fresh_support = (
                h5["shots"] >= 2
                and (
                    h5["shots_on"] >= 1
                    or h5["dangerous"] >= 5
                    or h5["corners"] >= 1
                )
                and home_pressure_5 >= away_pressure_5 + 5
                and home_pressure_5 >= 14
            )
            if (
                h["shots"] >= 9
                and h["shots_on"] >= 3
                and home_pressure >= 62
                and home_pressure >= away_pressure + 34
                and home_support >= 3
                and home_fresh_support
                and not (goal_diff >= 3 and (home_pressure < 55 or home_pressure < away_pressure + 15))
            ):
                p = 81 + min(5, max(0, home_pressure - 36) * 0.08) + min(3, h["shots_on"] * 1.2) + min(1, max(0, home_pressure - away_pressure - 12) * 0.04)
                _add("🎯 NEXT GOAL HOME", p)

            away_support = sum((
                a["shots_on"] >= 1,
                a["xg"] >= 0.08,
                a["corners"] >= 1,
                a["dangerous"] >= 8,
            ))
            away_fresh_support = (
                a5["shots"] >= 2
                and (
                    a5["shots_on"] >= 1
                    or a5["dangerous"] >= 5
                    or a5["corners"] >= 1
                )
                and away_pressure_5 >= home_pressure_5 + 4
                and away_pressure_5 >= 10
            )
            if (
                a["shots"] >= 9
                and a["shots_on"] >= 4
                and away_pressure >= 68
                and away_pressure >= home_pressure + 40
                and away_support >= 3
                and away_fresh_support
                and a5["shots"] >= 2
                and away_pressure_5 >= home_pressure_5 + 6
                and away_pressure_5 >= 16
                and not (goal_diff >= 3 and (away_pressure < 60 or away_pressure < home_pressure + 20))
            ):
                p = 81 + min(5, max(0, away_pressure - 36) * 0.08) + min(3, a["shots_on"] * 1.2) + min(1, max(0, away_pressure - home_pressure - 12) * 0.04)
                _add("🎯 NEXT GOAL AWAY", p)

        # 2) OVER 0.5 FIRST-HALF GOALS — tightened after the supplied
        # results: require stronger total pressure AND a fresh last-five-minute
        # goal threat, not just older activity inside the 15m window.
        if 20 <= minute <= 40 and goal_activity_ok and not red_in_window:
            first_half_support = sum((
                combined["dangerous"] >= 12,
                combined["xg"] >= 0.22,
                combined["corners"] >= 3,
                best_pressure >= 32,
            ))
            recent_goal_threat = (
                combined5["shots"] >= 2
                and (
                    combined5["shots_on"] >= 1
                    or combined5["xg"] >= 0.07
                    or combined5["dangerous"] >= 6
                )
            )
            if (
                combined["shots"] >= 6
                and combined["shots_on"] >= 3
                and total_pressure >= 60
                and first_half_support == 4
                and recent_goal_threat
                and combined5["shots"] >= 3
                and (
                    combined5["shots_on"] >= 1
                    or combined5["xg"] >= 0.10
                    or combined5["dangerous"] >= 8
                )
            ):
                p = 82 + min(5, total_pressure * 0.07) + min(3, combined["shots_on"] * 0.8)
                _add("⚽ OVER 0.5 FIRST HALF GOALS (GOAL BEFORE HALF-TIME)", p, minimum=88.0)

        # 3) UNDER 0.5 FIRST-HALF GOALS — intentionally conservative:
        # both teams must be quiet across the complete rolling window.
        if 29 <= minute <= 36 and not red_in_window:
            if (
                combined["shots"] <= 2
                and combined["shots_on"] == 0
                and combined["dangerous"] <= 7
                and combined["xg"] <= 0.07
                and combined["corners"] <= 1
                and not score_changed
                and dynamics.get("cooling") is True
            ):
                _add("⚽ UNDER 0.5 FIRST HALF GOALS (NO MORE GOALS BEFORE HT)", 86, minimum=86)

        # 4) FIRST HALF OVER 1.5 CORNERS — require a corner in the last
        # five minutes plus stronger 15m pressure to avoid stale corner bursts.
        if 29 <= minute <= 38 and goal_diff <= 2:
            recent_corner_pressure = _pressure(combined5)
            if (
                combined["corners"] >= 5
                and combined5["corners"] >= 2
                and combined["shots"] >= 4
                and (combined["dangerous"] >= 14 or combined["shots_on"] >= 3)
                and total_pressure >= 50
                and recent_corner_pressure >= 18
            ):
                if betano_live_market_available(fixture_id, "FH_CORNERS") is True:
                    p = 81 + min(5, combined["corners"] * 1.2) + min(3, total_pressure * 0.04)
                    _add("🚩 FIRST HALF OVER 1.5 CORNERS", p, minimum=88.0)

        # 5) OVER 1.5 NEXT CARDS — qualify from sustained foul tempo,
        # not from cards already shown. Require both 15m accumulation and
        # fresh last-five-minute continuation.
        if 70 <= minute <= 78 and goal_diff <= 2:
            foul_team_activity = (
                (h["fouls"] >= 3 and a["fouls"] >= 3)
                or max(h["fouls"], a["fouls"]) >= 5
            )
            card_foul_activity = (
                combined["fouls"] >= 8
                and combined5["fouls"] >= 3
                and foul_team_activity
            )
            if card_foul_activity:
                p = 84.0 + min(5.0, combined["fouls"] * 0.35) + min(3.0, combined5["fouls"] * 0.4)
                if betano_live_market_available(fixture_id, "NEXT_CARDS") is True:
                    _add("🟨 OVER 1.5 NEXT CARDS", p, minimum=88.0)

        # 6) OVER 1.5 REMAINING GOALS — requires multiple clear attacking
        # indicators, but not every statistic to cross a separate high threshold.
        if 25 <= minute <= 60 and goal_activity_ok and not red_in_window:
            remaining_support = sum((
                combined["dangerous"] >= 20,
                combined["xg"] >= 0.40,
                combined["corners"] >= 3,
                best_pressure >= 36,
            ))
            if (
                combined["shots"] >= 8
                and combined["shots_on"] >= 4
                and total_pressure >= 72
                and combined5["shots"] >= 3
                and (combined5["shots_on"] >= 1 or combined5["dangerous"] >= 7 or combined5["xg"] >= 0.10)
                and remaining_support >= 3
                and not (goal_diff >= 3 and total_pressure < 80)
            ):
                # The stricter entry thresholds now align with the shared
                # score floor: minimum qualifying values produce score 86.
                p = 81 + min(5, total_pressure * 0.04) + min(3, combined["shots_on"] * 0.5)
                _add("🚀 OVER 1.5 REMAINING GOALS", p)

        # 7) OVER 1.5 NEXT CORNERS — require recent corner momentum
        # plus a live attacking continuation, not only older match pressure.
        recent_corner_support = sum((
            combined5["shots"] >= 2,
            combined5["shots_on"] >= 1,
            combined5["dangerous"] >= 5,
            combined5["xg"] >= 0.08,
        ))
        recent_corner_pressure = _pressure(combined5)
        if 72 <= minute <= 78 and goal_diff <= 2:
            if (
                combined["corners"] >= 5
                and combined5["corners"] >= 1
                and recent_corner_support >= 1
                and recent_corner_pressure >= 12
                and combined["shots"] >= 6
                and (combined["dangerous"] >= 12 or combined["shots_on"] >= 3)
                and total_pressure >= 48
            ):
                if betano_live_market_available(fixture_id, "NEXT_CORNERS") is True:
                    p = 84 + min(5, combined5["corners"] * 1.5 + recent_corner_pressure * 0.08) + min(3, total_pressure * 0.04)
                    _add("🚩 OVER 1.5 NEXT CORNERS", p, minimum=88.0)

        # 8) UNDER 0.5 REMAINING GOALS — keep a strict cooling requirement.
        if 70 <= minute <= 80:
            if (
                combined["shots"] <= 1
                and combined["shots_on"] == 0
                and combined["dangerous"] <= 5
                and combined["xg"] <= 0.03
                and combined["corners"] <= 1
                and combined5["shots"] == 0
                and combined5["shots_on"] == 0
                and combined5["dangerous"] <= 1
                and combined5["xg"] <= 0.01
                and combined5["corners"] == 0
                and not score_changed
                and dynamics.get("cooling") is True
            ):
                _add("⚽ UNDER 0.5 GOALS (NO MORE GOALS)", 86, minimum=86)

        # 9) LATE GOAL — require sustained 15m match threat and
        # at least two independent signs of attacking activity in the last 5m.
        if 75 <= minute <= 85 and goal_activity_ok and not red_in_window and goal_diff <= 1:
            late_support = sum((
                combined["dangerous"] >= 15,
                combined["xg"] >= 0.25,
                combined["corners"] >= 3,
                total_pressure >= 45,
            ))
            recent_late_support = sum((
                combined5["shots"] >= 3,
                combined5["shots_on"] >= 1,
                combined5["xg"] >= 0.08,
                combined5["corners"] >= 1,
                combined5["dangerous"] >= 7,
            ))
            recent_late_threat = (
                recent_late_support >= 2
                and _pressure(combined5) >= 14
            )
            if (
                combined["shots"] >= 6
                and combined["shots_on"] >= 3
                and late_support >= 3
                and recent_late_threat
            ):
                p = 84 + min(5, total_pressure * 0.05) + min(3, combined5["shots_on"] * 1.5)
                _add("🔥 LATE GOAL", p)

        print(
            f"LIVE 15M | {home_team} vs {away_team} | minute={minute} | "
            f"window={window_minutes:.1f}m | H={h} | A={a} | "
            f"pressure={home_pressure:.1f}:{away_pressure:.1f} | "
            f"score_changed={score_changed} | signals={len(signals)}",
            flush=True,
        )
        return signals

    except Exception as e:
        print("LIVE ANALYSIS ERROR:", repr(e), flush=True)
        return [red_card_signal] if red_card_signal else []


def calculate_rest_fatigue(                                    
    games                                                       
):                                                              

    try:                                                       

        if not games:                                           
            return 0                                            

        now = datetime.now(                                     
            timezone.utc                                        
        )                                                       

        match_dates = []                                       

        for game in games[:5]:                                 

            try:                                               

                game_date = datetime.fromisoformat(             
                    game["fixture"]["date"].replace(             
                        "Z",                                    
                        "+00:00"                                
                    )                                           
                )                                               

                match_dates.append(                             
                    game_date                                  
                )                                               

            except Exception:                                  
                continue                                       

        if not match_dates:                                    
            return 0                                            

        # -------------------------------------------------     
        # SORT: NEWEST MATCH FIRST                              
        # -------------------------------------------------    

        match_dates.sort(                                       
            reverse=True                                        
        )                                                       

        last_match = match_dates[0]                             

        rest_days = (                                          
            now                                                 
            -                                                   
            last_match                                         
        ).total_seconds() / 86400                               

        # -------------------------------------------------    
        # MATCHES IN LAST 8 DAYS                                
        # -------------------------------------------------     

        matches_last_8 = 0                                     

        for game_date in match_dates:                           

            days_ago = (                                        
                now                                            
                -                                              
                game_date                                       
            ).total_seconds() / 86400                          

            if (                                                
                0                                              
                <=                                              
                days_ago                                      
                <=                                             
                8                                               
            ):                                                 

                matches_last_8 += 1                             

        # -------------------------------------------------     
        # FATIGUE SCORE                                         
        # -------------------------------------------------     

        fatigue_adjustment = 0                                

        # Very short recovery                                   

        if rest_days < 3:                                       
            fatigue_adjustment -= 4                            

        elif rest_days < 4:                                     
            fatigue_adjustment -= 3                            

        elif rest_days < 5:                                    
            fatigue_adjustment -= 1                            

        # Good recovery                                         

        elif (                                                  
            rest_days >= 6                                      
            and                                                 
            rest_days <= 9                                     
        ):                                                    

            fatigue_adjustment += 2                             

        # Too long without a competitive match                 

        elif rest_days >= 15:                                  
            fatigue_adjustment -= 1                            

        # -------------------------------------------------     
        # FIXTURE CONGESTION                                   
        # -------------------------------------------------     

        if matches_last_8 >= 4:                                 
            fatigue_adjustment -= 3                            

        elif matches_last_8 >= 3:                               
            fatigue_adjustment -= 2                             

        # -------------------------------------------------     
        # SAFETY LIMIT                                         
        # -------------------------------------------------     

        fatigue_adjustment = max(                             
            -4,                                                 
            min(                                               
                4,                                             
                fatigue_adjustment                             
            )                                                  
        )                                                       

        print(                                                  
            "REST FATIGUE:",                                    
            "REST=",                                           
            round(rest_days, 1),                                
            "MATCHES_8D=",                                      
            matches_last_8,                                    
            "ADJ=",                                             
            fatigue_adjustment                                 
        )                                                       

        return fatigue_adjustment                               

    except Exception as e:                                     

        print(                                                 
            "REST FATIGUE ERROR:",                              
            repr(e)                                            
        )                                                      

        return 0                                               


# =========================================================
# TEAM FORM
# =========================================================

def get_team_form(team_id, venue=None): 

    cache_key = f"{team_id}_{venue}"

    if cache_key in team_form_cache:

        cache_time, data = team_form_cache[cache_key]

        if time.time() - cache_time < 21600:
            return data

    try:

        r = requests.get(

            f"{BASE_URL}/fixtures",

            headers=HEADERS,

            params={
                "team": team_id,
                "last": 10
            },

            timeout=20

        ).json()

        games = r.get(
            "response",
            []
        )

        if not games:
            return None

        filtered_games = []

        for g in games:

            home_id = g["teams"]["home"]["id"]

            if venue == "home":

                if home_id == team_id:
                    filtered_games.append(g)

            elif venue == "away":

                if home_id != team_id:
                    filtered_games.append(g)

            else:

                filtered_games.append(g)

        games = filtered_games

        if len(games) < 3:
            return None

        # REST & FATIGUE                                     

        fatigue_adjustment = calculate_rest_fatigue(         
            games                                             
        )                                                    

        print(                                              
            "TEAM FATIGUE:",                                 
            team_id,                                          
            "ADJ=",                                          
            fatigue_adjustment                               
        )                                                    

        scored = 0
        conceded = 0

        wins = 0
        losses = 0
        draws = 0
        home_wins = 0        
        away_wins = 0       

        home_games = 0       
        away_games = 0        
        clean_sheets = 0  
        scored_games = 0         
        over25 = 0
        btts = 0

        for g in games:

            home_id = g["teams"]["home"]["id"]

            gh = g["goals"]["home"] or 0
            ga = g["goals"]["away"] or 0

            if team_id == home_id:

                team_goals = gh
                opp_goals = ga

            else:

                team_goals = ga
                opp_goals = gh

            scored += team_goals
            conceded += opp_goals

            if team_goals > 0:       
                scored_games += 1     

            if opp_goals == 0:       
                clean_sheets += 1     

            if team_goals > opp_goals:     

                wins += 1                 
            
                if team_id == home_id:      
            
                    home_wins += 1         
            
                else:                       
            
                    away_wins += 1         

            elif team_goals < opp_goals:
                losses += 1

            else:
                draws += 1

            if (gh + ga) >= 3:
                over25 += 1

            if gh > 0 and ga > 0:
                btts += 1

        recent_games = games[:5]      

        recent_points = 0             
        recent_over25 = 0    
        recent_scored = 0            
        recent_conceded = 0
        recent_goal_diff = 0  
        weights = [5, 4, 3, 2, 1]

        
        max_weight_points = 0

             
        for i, g in enumerate(recent_games):    

            home_id = g["teams"]["home"]["id"]  

            gh = g["goals"]["home"] or 0        
            ga = g["goals"]["away"] or 0        

            if team_id == home_id:              

                team_goals = gh                 
                opp_goals = ga                  
                home_games += 1                 

            else:                              

                team_goals = ga                  
                opp_goals = gh                  
                away_games += 1                  

            recent_scored += team_goals         
            recent_conceded += opp_goals        

            recent_goal_diff += (                
                team_goals                       
                -                               
                opp_goals                        
            )                                    

            weight = weights[i]                  

            max_weight_points += (             
                weight                          
                *                              
                3                             
            )                                   

            if team_goals > opp_goals:          

                recent_points += (            
                    3                          
                    *                          
                    weight                     
                )                              

            elif team_goals == opp_goals:      

                recent_points += (             
                    1                          
                    *                        
                    weight                     
                )                               

            if (gh + ga) >= 3:                

                recent_over25 += 1                                          

        recent_form_pct = round(            

            (                              

                recent_points             

                /                         

                max_weight_points          

            ) * 100,                        

            2                              

        ) if max_weight_points > 0 else 0  

        print(                            

            "RECENT FORM:",                 

            recent_points,                  

            max_weight_points,             

            recent_form_pct               

        )                                 
               

        recent_avg_scored = round(     
            recent_scored / len(recent_games),
            2
)                                

        recent_avg_conceded = round(     
            recent_conceded / len(recent_games),
            2
)                                

        total = len(games)

        points = wins * 3

        form_pct = round(
            (points / (total * 3)) * 100,
            2
        )

        momentum = round(
            recent_form_pct
            -
            form_pct,
            2
        )

        unbeaten = wins + draws

        unbeaten_pct = round(
            (unbeaten / total) * 100,
            2
        )

        clean_sheet_pct = round(     
            (clean_sheets / total) * 100, 
            2                        
        )      

        scored_pct = round(           
            (scored_games / total) * 100, 
            2                        
        )                            

        goal_diff = (            
            scored              
            -               
            conceded            
        )                     

        result = {

            "fatigue_adjustment":                             
                fatigue_adjustment,                        

            "home_wins":           
                home_wins,          

            "away_wins":           
                away_wins,          

            "home_games":          
                home_games,         

            "away_games":          
                away_games,        
         
            "scored_pct":           
                 scored_pct,       

            "clean_sheet_pct":      
                clean_sheet_pct,    

            "momentum":           
                momentum,       

            "avg_scored":
                round(scored / total, 2),

            "total_scored":
                scored,

            "goal_diff":
                goal_diff,

            "recent_goal_diff":        
                recent_goal_diff,      

            "avg_conceded":
                round(conceded / total, 2),

            "wins":
                wins,

            "losses":
                losses,

            "draws":
                draws,

            "unbeaten":
                unbeaten,

            "unbeaten_pct":
                unbeaten_pct,

            "over25":                   
                over25,                 

            "over25_pct":               
                round(                   
                    (over25 / total) * 100, 
                    2                   
                ),                      

            "btts":                     
                btts,                    

            "played":                   
                total,                  

            "form_pct":
                form_pct,
         
            "recent_form_pct":
                recent_form_pct,

            "recent_avg_scored":
                recent_avg_scored,

            "recent_avg_conceded":
                recent_avg_conceded,

            "recent_over25":
                recent_over25,
        }

        team_form_cache[cache_key] = (
            time.time(),
            result
        )

        return result

    except:

        return None


#############################################
# STANDINGS
#############################################

standings_cache = {}

def get_league_table(

    league_id,

    season

):

    key = (

        f"{league_id}_{season}"

    )

    if (

        key in standings_cache

    ):

        return (

            standings_cache[key]

        )

    url = (

        f"{BASE_URL}/standings"

        f"?league={league_id}&season={season}"

    )

    try:

        response = (

            requests.get(

                url,

                headers=HEADERS,

                timeout=20

            ).json()

        )

        table = {}

        if (

            response.get("response")

        ):

            standings = (

                response["response"][0]["league"]["standings"][0]

            )

            for row in standings:

                table[

                    row["team"]["id"]

                ] = {

                    "rank":

                        row["rank"],

                    "points":

                        row["points"],

                    "played":

                        row["all"]["played"],

                    "goal_diff":

                        row["goalsDiff"]

                }

        standings_cache[key] = table

        return table

    except Exception as e:

        print(

            "STANDINGS ERROR:",

            e

        )

        return {}

    

# =========================================================
# POISSON
# =========================================================

def poisson_over25(home_attack, away_attack):

    

    prob = 0

    for h in range(8):

        for a in range(8):

            total = h + a

            p = (
                poisson.pmf(
                    h,
                    home_attack
                )
                *
                poisson.pmf(
                    a,
                    away_attack
                )
            )

            if total >= 3:

                prob += p

    return round(
        prob * 100,
        2
    )

# =========================================================
# BTTS POISSON
# =========================================================

def poisson_btts(home_attack, away_attack):

    prob = 0

    for h in range(8):

        for a in range(8):

            p = (
                poisson.pmf(
                    h,
                    home_attack
                )
                *
                poisson.pmf(
                    a,
                    away_attack
                )
            )

            if h > 0 and a > 0:

                prob += p

    return round(
        prob * 100,
        2
    )
 
# =========================================================
# FORM SCORE
# =========================================================

def calculate_form_score(            

    home_form,                       
    away_form                        

):                                   

    score = 0                       

    score += (                      
        home_form["form_pct"]        
        +                            
        away_form["form_pct"]        
    ) * 0.20                        

    score += (                      
        home_form["recent_form_pct"] 
        +
        away_form["recent_form_pct"]
    ) * 0.25                         

    score += (                      
        home_form["over25_pct"]     
        +                           
        away_form["over25_pct"]      
    ) * 0.15                        

    score += (                       
        home_form["btts"]            
        +                           
        away_form["btts"]           
    ) * 1.5                         

    score += (                      
        home_form["recent_avg_scored"] 
        +                             
        away_form["recent_avg_scored"] 
    ) * 8                             

    score += (                     
        home_form["scored_pct"]     
        +                           
        away_form["scored_pct"]      
    ) * 0.10                       

    return min(                      
        100,                        
        round(score, 2)             
    )                              
    
# =========================================================
# HOME WIN SCORE
# =========================================================

def home_win_score(

    home_form,
    away_form

):

    score = 0

    score += (
        home_form["total_scored"]
        -
        away_form["total_scored"]
    ) * 0.5

    score += (
        home_form["goal_diff"]
        -
        away_form["goal_diff"]
    ) * 0.5

    score += (                          
        home_form["recent_goal_diff"]   
        -                              
        away_form["recent_goal_diff"]  
    ) * 0.7                            

    score += (
        away_form["losses"]
        -
        home_form["losses"]
    ) * 2

    score += (
        home_form["form_pct"]
        -
        away_form["form_pct"]
    )* 0.4

    score += (                         
        home_form["recent_form_pct"]    
        -                               
        away_form["recent_form_pct"]   
    ) * 0.3    

    score += (                     
        home_form["momentum"]       
        -                           
        away_form["momentum"]   
    ) * 0.4                        

    score += (
        home_form["unbeaten_pct"]
        -
        away_form["unbeaten_pct"]
    ) * 0.1

    score += (
        home_form["avg_scored"]
        -
        away_form["avg_scored"]
    ) * 8

    score += (                               
        home_form["recent_avg_scored"]       
        -                                    
        away_form["recent_avg_scored"]        
    ) * 6                                   

    score += (
        away_form["avg_conceded"]
        -
        home_form["avg_conceded"]
    ) * 5

    score += (                              
        away_form["recent_avg_conceded"]     
        -                                   
        home_form["recent_avg_conceded"]      
    ) * 4           

    print(                       

        "SCORE PARTS:",          

        home_form["total_scored"] - away_form["total_scored"],     

        home_form["goal_diff"] - away_form["goal_diff"],           

        home_form["recent_goal_diff"] - away_form["recent_goal_diff"], 

        home_form["form_pct"] - away_form["form_pct"],             

        home_form["recent_form_pct"] - away_form["recent_form_pct"], 

        home_form["momentum"] - away_form["momentum"]               

    )                         

    return round(score, 2)

# =========================================================
# TEAM STRENGTH
# =========================================================

def team_strength(                    

    form                            

):                                  

    score = 0                        

    score += form["form_pct"] * 0.25            

    score += form["recent_form_pct"] * 0.25     

    score += form["unbeaten_pct"] * 0.10     

    score += form["clean_sheet_pct"] * 0.08  

    score += form["avg_scored"] * 10             

    score += form["recent_avg_scored"] * 12      

    score += form["over25_pct"] * 0.08          

    score -= form["avg_conceded"] * 8           

    score -= form["recent_avg_conceded"] * 10    

    return round(              
        score,                    
        2                        
    )         

# =========================================================
# H2H SCORE
# =========================================================

def h2h_score(                        

    home_id,                           
    away_id                            

):                                     

    try:                               

        r = requests.get(             

            f"{BASE_URL}/fixtures/headtohead",

            headers=HEADERS,

            params={                   

                "h2h":                 
                    f"{home_id}-{away_id}",

                "last": 5             

            },

            timeout=20                

        ).json()                     

        games = r.get(                
            "response",
            []
        )

        score = 0                     

        for i, g in enumerate(games):        

            gh = g["goals"]["home"] or 0      
            ga = g["goals"]["away"] or 0     

            hid = g["teams"]["home"]["id"]   

            weight = 2 if i < 3 else 1           

            hid = g["teams"]["home"]["id"]    

            if hid == home_id:        

                if gh > ga:           

                    score += weight   

                elif gh < ga:         

                    score -= weight    

            else:                   

                if ga > gh:          

                    score += weight  

                elif ga < gh:         

                    score -= weight       

        return score                 

    except:                           

        return 0     

# =========================================================
# ODDS SCORE
# =========================================================

def odds_score(               

    probability,              
    odd                       

):                           

    try:                      

        implied = (           
            100               
            /                
            odd              
        )                     

        edge = (              
            probability      
            -                 
            implied           
        )                   

        return max(           
            -20,              
            min(              
                20,           
                edge          
            )                 
        )                     

    except:                  

        return 0            

    
# =========================================================
# LEAGUE WEIGHT
# =========================================================

TOP_GOAL_COUNTRIES = [

    "Netherlands",
    "Norway",
    "Sweden",
    "Denmark",
    "Belgium",
    "Austria"

]

LOW_GOAL_COUNTRIES = [

    "Peru",
    "Paraguay",
    "Bolivia",
    "Ecuador",
    "Venezuela"

]

def league_score(country, market):

    score = 0

    if country in TOP_GOAL_COUNTRIES:

        if market == "⚽ OVER 2.5":
            score += 10

        elif market == "💎 BTTS":
            score += 8

    if country in LOW_GOAL_COUNTRIES:

        if market == "⚽ OVER 2.5":
            score -= 10

        elif market == "💎 BTTS":
            score -= 8

    return score

# =========================================================
# FAIR ODDS
# =========================================================

def fair_odds(probability):

    if probability <= 0:
        return 999

    return round(
        100 / probability,
        2
    )

# =========================================================
# VALUE
# =========================================================

def value_edge(                    

    probability,                   

    odd                            

):                                 

    try:                           

        market_prob = (            

            100                    

            /                      

            odd                    

        )                           

        edge = (                    

            (

                probability          

                /                  

                100                  

            )                       

            *

            odd                     

            -                        

            1                       

        ) * 100                      

        edge += (                  

            probability              

            -                        

            market_prob              

        ) * 0.25                    

        return round(               

            edge,                   

            2                       

        )                            

    except:                         

        return 0                    

# =========================================================
# NO VIG
# =========================================================

def no_vig_probabilities(          

    home_odd,                     
    draw_odd,                     
    away_odd                       

):                                 

    try:                           

        home = (                   

            1                      
            /                      
            home_odd               

        )                         

        draw = (                  

            1                     
            /                      
            draw_odd               

        )                          

        away = (                   

            1                      
            /                      
            away_odd               

        )                          
     

        total = (                  

            home                   
            +                      
            draw                   
            +                      
            away                   

        )                          

        return (                   

            round(                 

                home               
                /                  
                total              
                *                 
                100,               
                2                  

            ),                     

            round(                 

                draw               
                /                  
                total              
                *                  
                100,               
                2                 

            ),                     

            round(                 

                away               
                /                  
                total              
                *                  
                100,               
                2                  

            )                      

        )                          

    except:                        

        return None                


    
# =========================================================
# SAVE SIGNAL
# =========================================================

def save_signal(

    fixture_id,
    country,
    league,

    home,
    away,

    market,

    odd,
    confidence

):

    conn = sqlite3.connect(
        "v3_ai.db"
    )

    cur = conn.cursor()

    cur.execute(

        """
        INSERT INTO signals (

            fixture_id,

            country,
            league,

            home_team,
            away_team,

            market,

            odd,
            confidence,

            created_at

        )

        VALUES (?,?,?,?,?,?,?,?,?)
        """,

        (

            fixture_id,

            country,
            league,

            home,
            away,

            market,

            odd,
            confidence,

            datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S"
            )

        )

    )

    conn.commit()
    conn.close()


# =========================================================    
# PREMATCH RESULT CHECKER                                    
# =========================================================   

def evaluate_prematch_result(                                
    market,                                                    
    home_goals,                                               
    away_goals                                                
):                                                            

    try:                                                      

        market_text = str(                                     
            market                                             
        ).upper()                                             

        total_goals = (                                       
            home_goals                                        
            +                                                  
            away_goals                                         
        )                                                     

        if "HOME WIN" in market_text:                          
            return (                                          
                "WIN"                                          
                if home_goals > away_goals                     
                else "LOSS"                                   
            )                                                  

        if "AWAY WIN" in market_text:                          
            return (                                           
                "WIN"                                          
                if away_goals > home_goals                     
                else "LOSS"                                   
            )                                                  

        if "HOME OVER 1.5" in market_text:                     
            return (                                          
                "WIN"                                          
                if home_goals >= 2                             
                else "LOSS"                                   
            )                                                  

        if "AWAY OVER 1.5" in market_text:                      
            return (                                           
                "WIN"                                         
                if away_goals >= 2                            
                else "LOSS"                                   
            )                                                  

        if "OVER 3.5" in market_text:                         
            return (                                           
                "WIN"                                          
                if total_goals >= 4                           
                else "LOSS"                                    
            )                                                 
        if "OVER 2.5" in market_text:                           
            return (                                         
                "WIN"                                          
                if total_goals >= 3                            
                else "LOSS"                                    
            )                                                 

        if "UNDER 2.5" in market_text:                         
            return (                                          
                "WIN"                                          
                if total_goals <= 2                           
                else "LOSS"                                    
            )                                                  

        if "BTTS" in market_text:                              
            return (                                           
                "WIN"                                          
                if (                                           
                    home_goals >= 1                            
                    and                                        
                    away_goals >= 1                          
                )                                              
                else "LOSS"                                  
            )                                                  

        return None                                            

    except Exception as e:                                    

        print(                                                
            "RESULT EVALUATE ERROR:",                          
            market,                                           
            repr(e)                                           
        )                                                     

        return None                                            


def check_prematch_results():                                 

    conn = None                                              

    try:                                                      

        conn = sqlite3.connect(                                
            "v3_ai.db"                                         
        )                                                      

        cur = conn.cursor()                                   

        cur.execute(                                         
            """                                               
            SELECT                                            
                id,                                           
                fixture_id,                                    
                market                                         
            FROM signals                                       
            WHERE result IS NULL                              
            OR TRIM(result) = ''                              
            """                                               
        )                                                     

        pending = cur.fetchall()                              

        print(                                                 
            "RESULT CHECK PENDING:",                          
            len(pending)                                      
        )                                                      

        for (                                                 
            signal_id,                                        
            fixture_id,                                       
            market                                            
        ) in pending:                                          

            try:                                              

                response = requests.get(                       
                    f"{BASE_URL}/fixtures",                    
                    headers=HEADERS,                            
                    params={                                  
                        "id": fixture_id                        
                    },                                         
                    timeout=20                                 
                ).json()                                      

                fixtures = response.get(                      
                    "response",                               
                    []                                         
                )                                             

                if not fixtures:                               
                    continue                                   

                fixture = fixtures[0]                         

                status = (                                     
                    fixture                                   
                    .get(                                      
                        "fixture",                             
                        {}                                    
                    )                                          
                    .get(                                      
                        "status",                              
                        {}                                    
                    )                                          
                    .get(                                     
                        "short"                                 
                    )                                          
                )                                              

                if status not in (                            
                    "FT",                                      
                    "AET",                                     
                    "PEN"                                      
                ):                                             
                    continue                                   

                home_goals = (                                
                    fixture                                    
                    .get(                                     
                        "goals",                                
                        {}                                    
                    )                                          
                    .get(                                      
                        "home"                                 
                    )                                          
                )                                             

                away_goals = (                                
                    fixture                                   
                    .get(                                      
                        "goals",                                
                        {}                                    
                    )                                          
                    .get(                                     
                        "away"                                  
                    )                                          
                )                                             

                if (                                           
                    home_goals is None                         
                    or                                        
                    away_goals is None                        
                ):                                             
                    continue                                  

                result = evaluate_prematch_result(            
                    market,                                    
                    home_goals,                                
                    away_goals                                
                )                                             

                if result is None:                             
                    continue                                  

                cur.execute(                                  
                    """                                        
                    UPDATE signals                             
                    SET result = ?                             
                    WHERE id = ?                               
                    """,                                       
                    (                                          
                        result,                                
                        signal_id                              
                    )                                         
                )                                              

                conn.commit()                                 

                print(                                        
                    "RESULT SAVED:",                            
                    fixture_id,                                
                    market,                                    
                    home_goals,                                
                    "-",                                      
                    away_goals,                               
                    result                                    
                )                                              

            except Exception as e:                            

                print(                                         
                    "FIXTURE RESULT ERROR:",                    
                    fixture_id,                               
                    repr(e)                                   
                )                                              

    except Exception as e:                                    

        print(                                                 
            "RESULT CHECK ERROR:",                             
            repr(e)                                           
        )                                                     

    finally:                                                  

        if conn is not None:                                   
            conn.close()                                       


# =========================================================   
# MARKET PERFORMANCE / ROI                                    
# =========================================================   

def get_market_performance(                                   
    market,                                                   
    limit=100                                                 
):                                                            

    conn = None                                               

    try:                                                      

        conn = sqlite3.connect(                                
            "v3_ai.db"                                        
        )                                                      

        cur = conn.cursor()                                   

        cur.execute(                                          
            """                                                
            SELECT odd, result                                
            FROM signals                                      
            WHERE market = ?                                  
            AND result IS NOT NULL                            
            AND TRIM(result) != ''                            
            ORDER BY id DESC                                  
            LIMIT ?                                            
            """,                                              
            (                                                  
                market,                                       
                limit                                         
            )                                                 
        )                                                     

        rows = cur.fetchall()                                 

        settled = 0                                           
        wins = 0                                             
        losses = 0                                            
        total_staked = 0.0                                     
        total_return = 0.0                                    
        odds_sum = 0.0                                        
        odds_count = 0                                        

        for odd, result in rows:                              

            result_text = str(                                
                result                                         
            ).strip().upper()                                 

            if result_text not in (                           
                "WIN",                                         
                "LOSS"                                         
            ):                                               
                continue                                      

            settled += 1                                      
            total_staked += 1.0                               

            try:                                             
                odd_value = float(odd)                         
            except (                                          
                TypeError,                                    
                ValueError                                    
            ):                                                
                odd_value = 0.0                              

            if odd_value > 1.0:                               
                odds_sum += odd_value                         
                odds_count += 1                                

            if result_text == "WIN":                            
                wins += 1                                     

                if odd_value > 1.0:                           
                    total_return += odd_value                   

            elif result_text == "LOSS":                       
                losses += 1                                  

        if settled == 0:                                      
            return {                                         
                "bets": 0,                                    
                "wins": 0,                                     
                "losses": 0,                                  
                "win_rate": 0.0,                               
                "avg_odd": 0.0,                                
                "roi": 0.0                                     
            }                                                 

        win_rate = (                                          
            wins                                              
            /                                                 
            settled                                           
        ) * 100                                               

        if total_staked > 0:                                  
            roi = (                                            
                (                                             
                    total_return                               
                    -                                         
                    total_staked                              
                )                                             
                /                                              
                total_staked                                   
            ) * 100                                          
        else:                                                  
            roi = 0.0                                          

        if odds_count > 0:                                    
            avg_odd = (                                        
                odds_sum                                       
                /                                              
                odds_count                                     
            )                                                 
        else:                                                
            avg_odd = 0.0                                     

        return {                                              
            "bets": settled,                                   
            "wins": wins,                                     
            "losses": losses,                                 
            "win_rate": round(win_rate, 1),                   
            "avg_odd": round(avg_odd, 2),                    
            "roi": round(roi, 1)                              
        }                                                     

    except Exception as e:                                   

        print(                                                
            "MARKET ROI ERROR:",                              
            market,                                           
            repr(e)                                            
        )                                                      

        return {                                              
            "bets": 0,                                        
            "wins": 0,                                        
            "losses": 0,                                       
            "win_rate": 0.0,                                  
            "avg_odd": 0.0,                                   
            "roi": 0.0                                        
        }                                                     

    finally:                                                 

        if conn is not None:                                  
            conn.close()     


# =========================================================   
# MARKET ROI REPORT                                           
# =========================================================    

def market_roi_report():                                     

    conn = None                                               

    try:                                                       

        conn = sqlite3.connect(                               
            "v3_ai.db"                                         
        )                                                     

        cur = conn.cursor()                                   

        cur.execute(                                           
            """                                                
            SELECT DISTINCT market                           
            FROM signals                                       
            WHERE result IS NOT NULL                           
            AND TRIM(result) != ''                             
            ORDER BY market                                   
            """                                               
        )                                                     

        rows = cur.fetchall()                                 

        if not rows:                                          

            print(                                            
                "ROI REPORT: NO SETTLED SIGNALS"              
            )                                                  

            return []                                         

        report = []                                           

        for row in rows:                                      

            market = row[0]                                   

            if not market:                                     
                continue                                       

            stats = get_market_performance(                   
                market,                                       
                100                                           
            )                                                 

            if stats["bets"] == 0:                             
                continue                                       

            report.append(                                    
                (                                              
                    stats["roi"],                              
                    stats["win_rate"],                         
                    stats["bets"],                             
                    stats["avg_odd"],                          
                    market                                    
                )                                              
            )                                                  

        report.sort(                                           
            reverse=True,                                      
            key=lambda x: x[0]                                 
        )                                                      

        print(                                                 
            "=================================="                
        )                                                     
        print(                                                 
            "MARKET PERFORMANCE / ROI"                         
        )                                                      
        print(                                                
            "=================================="                
        )                                                     

        for (                                                  
            roi,                                               
            win_rate,                                          
            bets,                                              
            avg_odd,                                           
            market                                            
        ) in report:                                           

            print(                                             
                market,                                       
                "| BETS:",                                     
                bets,                                          
                "| WIN:",                                      
                f"{win_rate}%",                                
                "| AVG ODD:",                                  
                avg_odd,                                      
                "| ROI:",                                     
                f"{roi:+.1f}%"                                
            )                                                 

        print(                                                 
            "=================================="                
        )                                                     

        return report                                         

    except Exception as e:                                     

        print(                                                
            "MARKET ROI REPORT ERROR:",                        
            repr(e)                                            
        )                                                      

        return []                                             

    finally:                                                  

        if conn is not None:                                   
            conn.close()    


# =========================================================    
# PROBABILITY CALIBRATION                                     
# =========================================================    

def get_calibrated_probability(                                
    market,                                                   
    raw_probability,                                          
    min_samples=20                                             
):                                                            

    try:                                                      

        raw_probability = float(                              
            raw_probability                                   
        )                                                     

        # PROBABILITY BUCKET                                   

        bucket_start = int(                                    
            raw_probability // 5                              
        ) * 5                                                  

        bucket_end = (                                        
            bucket_start + 4.999                              
        )                                                      

        bucket_start = max(                                   
            0,                                                 
            bucket_start                                       
        )                                                      

        bucket_end = min(                                      
            100,                                               
            bucket_end                                        
        )                                                      

        # DATABASE                                            

        conn = sqlite3.connect(                                
            "v3_ai.db"                                        
        )                                                     

        cursor = conn.cursor()                                

        cursor.execute(                                       
            """                                               
            SELECT result                                     
            FROM signals                                      
            WHERE market = ?                                   
            AND confidence >= ?                                
            AND confidence <= ?                               
            AND result IN ('WIN', 'LOSS')                     
            """,                                             
            (                                                  
                market,                                        
                bucket_start,                                  
                bucket_end                                   
            )                                                  
        )                                                     

        rows = cursor.fetchall()                              

        conn.close()                                         

        samples = len(rows)                                   

        # NOT ENOUGH HISTORY                                  

        if samples < min_samples:                              

            print(                                             
                "CALIBRATION:",                               
                market,                                        
                "RAW=",                                       
                round(raw_probability, 1),                    
                "SAMPLES=",                                   
                samples,                                      
                "STATUS=NOT ENOUGH DATA"                       
            )                                                  

            return round(                                    
                raw_probability,                               
                1                                              
            )                                                

        # HISTORICAL RESULTS                                  

        wins = sum(                                            
            1                                                  
            for row in rows                                   
            if row[0] == "WIN"                                
        )                                                      

        losses = sum(                                         
            1                                                 
            for row in rows                                    
            if row[0] == "LOSS"                               
        )                                                     

        total = (                                              
            wins                                               
            +                                                  
            losses                                             
        )                                                     

        if total == 0:                                        

            return round(                                      
                raw_probability,                              
                1                                              
            )                                                  

        historical_probability = (                            
            wins                                               
            /                                                  
            total                                            
        ) * 100                                              

        # HISTORY WEIGHT                                      

        history_weight = min(                                 
            0.50,                                              
            max(                                              
                0.20,                                         
                samples / 200                                 
            )                                                 
        )                                                      

        raw_weight = (                                         
            1.0                                                
            -                                                  
            history_weight                                     
        )                                                     

        calibrated_probability = (                             
            raw_probability                                   
            *                                                 
            raw_weight                                        
            +                                                  
            historical_probability                             
            *                                                  
            history_weight                                    
        )                                                      

        calibrated_probability = max(                          
            5,                                                
            min(                                               
                95,                                            
                calibrated_probability                        
            )                                                  
        )                                                     

        calibrated_probability = round(                       
            calibrated_probability,                           
            1                                                
        )                                                     

        print(                                                
            "CALIBRATION:",                                    
            market,                                            
            "RAW=",                                           
            round(raw_probability, 1),                        
            "HIST=",                                          
            round(historical_probability, 1),                  
            "CAL=",                                           
            calibrated_probability,                            
            "WINS=",                                           
            wins,                                              
            "LOSSES=",                                         
            losses,                                           
            "SAMPLES=",                                        
            samples,                                          
            "WEIGHT=",                                        
            round(history_weight, 2)                          
        )                                                     

        return calibrated_probability                        

    except Exception as e:                                    

        print(                                                
            "CALIBRATION ERROR:",                              
            market,                                            
            repr(e)                                           
        )                                                      

        return round(                                         
            float(raw_probability),                            
            1                                                  
        )                                                      


# =========================================================   
# MARKET SELECTOR V2 - MARKET AGREEMENT                       
# =========================================================    

def market_selector_score(                                    
    market,                                                   
    probability,                                               
    confidence,                                               
    odds_text                                                  
):                                                            

    try:                                                      

        probability = float(probability)                      
        confidence = float(confidence)   


        # CALIBRATED PROBABILITY                              

        raw_probability = probability                         

        calibrated_probability = (                            
            get_calibrated_probability(                       
                market,                                        
                raw_probability                               
            )                                                  
        )                                                     

        probability = calibrated_probability                   

        print(                                                 
            "SELECTOR CALIBRATION:",                            
            market,                                            
            "RAW=",                                           
            round(raw_probability, 1),                        
            "CAL=",                                            
            round(calibrated_probability, 1)                   
        )                                                      

        # -------------------------------------------------    
        # BASE SCORE                                          
        # -------------------------------------------------   

        base_score = (                                        
            probability                                       
            +                                                 
            confidence                                         
        ) / 2                                                  


        # -------------------------------------------------    
        # MARKET AGREEMENT                                     
        # -------------------------------------------------    

        market_bonus = 0.0                                    
        market_gap = 0.0                                       
        market_probability = 0.0                              
        market_status = "NO ODDS"                             

        try:                                                  
            odd = float(odds_text)                             
        except (                                               
            TypeError,                                         
            ValueError                                         
        ):                                                    
            odd = 0.0                                         


        if odd > 1.0:                                         

            market_probability = (                            
                100                                            
                /                                             
                odd                                           
            )                                                  

            market_gap = (                                     
                probability                                    
                -                                              
                market_probability                            
            )                                                  


            # BOT clearly stronger than market                
            if market_gap >= 25:                              

                market_bonus = 7                               
                market_status = "STRONG VALUE"                 


            elif market_gap >= 15:                             

                market_bonus = 5                               
                market_status = "VALUE"                        


            elif market_gap >= 8:                              

                market_bonus = 3                               
                market_status = "GOOD VALUE"                  


            # Model and market relatively close                
            elif market_gap >= 0:                              

                market_bonus = 1                             
                market_status = "MARKET CONFIRMED"             


            # Market slightly disagrees                       
            elif market_gap >= -8:                             

                market_bonus = 0                              
                market_status = "NEUTRAL"                      


            # Market strongly disagrees                       
            elif market_gap >= -15:                            

                market_bonus = -2                             
                market_status = "MARKET WARNING"               


            else:                                              

                market_bonus = -4                             
                market_status = "STRONG WARNING"              


        # -------------------------------------------------   
        # HISTORICAL MARKET ROI                               
        # -------------------------------------------------    

        performance = get_market_performance(                
            market                                             
        )                                                     

        roi_bonus = 0.0                                       

        if performance["bets"] >= 20:                         

            roi = performance["roi"]                          

            if roi >= 15:                                     
                roi_bonus = 8                                  

            elif roi >= 8:                                    
                roi_bonus = 5                                  

            elif roi >= 3:                                    
                roi_bonus = 2                                  

            elif roi <= -10:                                  
                roi_bonus = -8                                 

            elif roi <= -5:                                   
                roi_bonus = -4                                 


        # -------------------------------------------------   
        # FINAL SELECTOR SCORE                                
        # -------------------------------------------------    

        final_score = (                                       
            base_score                                        
            +                                                 
            market_bonus                                      
            +                                                  
            roi_bonus                                          
        )                                                      

        final_score = max(                                    
            0,                                                
            min(                                              
                100,                                           
                final_score                                   
            )                                                
        )                                                      


        print(                                               
            "MARKET SELECTOR V2:",                             
            market,                                           
            "MODEL=",                                         
            round(probability, 1),                            
            "MARKET=",                                         
            round(market_probability, 1),                      
            "GAP=",                                            
            round(market_gap, 1),                             
            "STATUS=",                                         
            market_status,                                     
            "BONUS=",                                         
            market_bonus,                                     
            "ROI=",                                           
            performance["roi"],                               
            "FINAL=",                                         
            round(final_score, 1)                            
        )                                                      

        return round(                                         
            final_score,                                       
            2                                                  
        )                                                     


    except Exception as e:                                     

        print(                                                 
            "MARKET SELECTOR ERROR:",                          
            repr(e)                                            
        )                                                      

        return 0                                              
# =========================================================
# PREMATCH SCORE
# =========================================================

def calculate_final_score(

    form_score,
    poisson_score,

    value_score,
    league_bonus

):

    score = (

        form_score * 0.25 +

        poisson_score * 0.55 +

        value_score * 0.15 +

        league_bonus * 0.05

    )

    return round(score, 2)



# =========================================================
# CONFIDENCE
# =========================================================

def confidence_from_score(score):     

    if (                              

        score >= 85                    

    ):                                 

        return 90                    

    elif (                           

        score >= 70                    

    ):                                 

        return 80                     

    elif (                            

        score >= 55                    

    ):                                

        return 70                     

    elif (                             

        score >= 40                   

    ):                                 

        return 60                     

    return 50       


# =========================================================   
# INJURIES & SUSPENSIONS ENGINE                               
# =========================================================  

injuries_cache = {}                                          


def get_team_absences(                                      
    fixture_id,                                               
    team_id                                                  
):                                                            

    cache_key = f"{fixture_id}_{team_id}"                    

    if cache_key in injuries_cache:                          

        cache_time, cached_data = (                          
            injuries_cache[cache_key]                         
        )                                                     

        if (                                                 
            time.time()                                       
            -                                                
            cache_time                                        
            < 1800                                           
        ):                                                    
            return cached_data                              


    result = {                                               
        "total": 0,                                           
        "injuries": 0,                                       
        "suspensions": 0,                                     
        "adjustment": 0                                       
    }                                                         


    try:                                                     

        response = requests.get(                             
            f"{BASE_URL}/injuries",                           
            headers=HEADERS,                                 
            params={                                         
                "fixture": fixture_id,                        
                "team": team_id                               
            },                                               
            timeout=20                                        
        ).json()                                              


        players = response.get(                              
            "response",                                       
            []                                                
        )                                                    


        injuries = 0                                         
        suspensions = 0                                      


        for item in players:                                 

            reason = str(                                     
                item.get(                                    
                    "player",                                
                    {}                                       
                ).get(                                       
                    "reason",                               
                    ""                                       
                )                                            
            ).lower()                                         


            if (                                             
                "suspension" in reason                       
                or                                           
                "suspended" in reason                         
                or                                            
                "red card" in reason                          
            ):                                                

                suspensions += 1                              

            else:                                             

                injuries += 1                                


        total = (                                            
            injuries                                         
            +                                                
            suspensions                                       
        )                                                    


        adjustment = 0                                       


        if total >= 5:                                       
            adjustment = -5                                   

        elif total == 4:                                      
            adjustment = -4                                   

        elif total == 3:                                     
            adjustment = -3                                 

        elif total == 2:                                      
            adjustment = -2                                   

        elif total == 1:                                     
            adjustment = -1                                   


        if suspensions >= 2:                                  
            adjustment -= 1                                   


        adjustment = max(                                   
            -5,                                              
            min(                                              
                0,                                            
                adjustment                                    
            )                                                 
        )                                                     


        result = {                                          
            "total": total,                                  
            "injuries": injuries,                             
            "suspensions": suspensions,                      
            "adjustment": adjustment                          
        }                                                     


        injuries_cache[cache_key] = (                        
            time.time(),                                      
            result                                            
        )                                                    


        print(                                              
            "ABSENCES:",                                      
            team_id,                                         
            "TOTAL=",                                         
            total,                                          
            "INJ=",                                          
            injuries,                                         
            "SUSP=",                                         
            suspensions,                                     
            "ADJ=",                                          
            adjustment                                        
        )                                                    


        return result                                       


    except Exception as e:                                    

        print(                                               
            "ABSENCES ERROR:",                                
            team_id,                                          
            repr(e)                                          
        )                                                     

        return result                                        



# =========================================================
# PREMATCH ANALYSIS
# =========================================================

def analyze_prematch_match(match):

    home_over15_probability = 0
    away_over15_probability = 0

    try:

        fixture_id = match["fixture"]["id"]
        match_odds = get_prematch_match_odds(
            fixture_id
        )

      
         
        if not match_odds:
            return None

        home_odd = match_odds[0]                   
        draw_odd = match_odds[1]                   
        away_odd = match_odds[2]                 
        over25_odd = match_odds[3] 
        under25_odd = match_odds[4]
        btts_odd = match_odds[5]                  

        market_prob = None                   
        market_home = None                  
        market_draw = None                   
        market_away = None                   

        if (                                
            home_odd is not None            
            and                             
            draw_odd is not None             
            and                            
            away_odd is not None            
        ):                                                              

            market_prob = no_vig_probabilities(      

                home_odd,                            
                draw_odd,                          
                away_odd                             
    
            )                                                             
    
            if market_prob:                         
    
                market_home = market_prob[0]        
                market_draw = market_prob[1]        
                market_away = market_prob[2]        

            print(                              

                "NO VIG:",                       

                market_home,                    
                market_draw,                    
                market_away                      

            )                                  
      

        country = match["league"]["country"]
        league = match["league"]["name"]

        if country in [

            "Russia",
            "Belarus"

        ]:
            return None

        bad_words = [

            "u17",
            "u18",
            "u19",
            "u20",
            "u21",
            "u23",

            "women",

            "reserve",
            "reserves",

            "friendly",

            "russia",
            "russian",

            "belarus",
            "belarusian",

        ]

        league_text = (
            country +
            " " +
            league
        ).lower()

        for word in bad_words:

            if word in league_text:
                return None

        if country in BAD_COUNTRIES:
            return None

        if blocked_league(league):
            return None

        home = match["teams"]["home"]["name"]
        away = match["teams"]["away"]["name"]

        full_match_text = f"{country} {league} {home} {away}".lower()
        women_words = [
            "women", "woman", "female", "ladies", "femenina",
            "feminine", "feminin", "femminile", "frauen", "damen",
            "feminino"
        ]
        if any(word in full_match_text for word in women_words):
            print("PREMATCH BLOCKED WOMEN:", home, away, league)
            return None

        if home.strip().lower().endswith((" w", " women", " ladies")):
            return None

        if away.strip().lower().endswith((" w", " women", " ladies")):
            return None

        if " II" in home:
            return None

        if " II" in away:
            return None

        home_id = match["teams"]["home"]["id"]
        away_id = match["teams"]["away"]["id"]


        # =================================================   
        # INJURIES & SUSPENSIONS                               
        # =================================================   

        home_absences = get_team_absences(                    
            fixture_id,                                       
            home_id                                           
        )                                                     

        away_absences = get_team_absences(                    
            fixture_id,                                       
            away_id                                            
        )                                                    


        home_absence_adjustment = home_absences.get(           
            "adjustment",                                     
            0                                                  
        )                                                      

        away_absence_adjustment = away_absences.get(            
            "adjustment",                                     
            0                                                  
        )                                                    


        print(                                               
            "HOME ABSENCES:",                                  
            home,                                              
            "TOTAL=",                                        
            home_absences.get("total", 0),                    
            "INJ=",                                           
            home_absences.get("injuries", 0),                 
            "SUSP=",                                           
            home_absences.get("suspensions", 0),              
            "ADJ=",                                            
            home_absence_adjustment                            
        )                                                      

        print(                                                
            "AWAY ABSENCES:",                                 
            away,                                              
            "TOTAL=",                                         
            away_absences.get("total", 0),                     
            "INJ=",                                           
            away_absences.get("injuries", 0),                  
            "SUSP=",                                           
            away_absences.get("suspensions", 0),              
            "ADJ=",                                           
            away_absence_adjustment                            
        )                                                      

        league_id = match["league"]["id"]          

        season = match["league"]["season"]        

        table = get_league_table(                 

            league_id,                            

            season                               

        )                                        

        home_rank = None                          
        away_rank = None                          

        home_points = None                        
        away_points = None                         

        if (                                      

            home_id in table                     

        ):                                         

            home_rank = (                         

                table[home_id]["rank"]            

            )                                     

            home_points = (                        

                table[home_id]["points"]          

            )                                      

        if (                                     

            away_id in table                      

        ):                                       

            away_rank = (                          

                table[away_id]["rank"]            

            )                                    

            away_points = (                       

                table[away_id]["points"]           

            )                                   

        print(                                     

            "TABLE:",                             

            home_rank,                             

            away_rank,                           

            home_points,                           

            away_points                           

        )                                          

       

        home_form = get_team_form(
            home_id,
            venue="home"
        )

        away_form = get_team_form(
            away_id,
            venue="away"
        )
        if not home_form or not away_form:
            return None

        if (
            home_form["played"] < 3
            or
            away_form["played"] < 3
        ):
            return None

        if (
            away_form["avg_scored"] < 0.8
            and
            home_form["avg_scored"] < 1.0
        ):
            return None

            
     
        print(                 
            "OVER ANALYZE:",    
            home,               
            away                
        )                       

        home_attack = (                             
            home_form["avg_scored"]                 
            +                                        
            away_form["avg_conceded"]                
        ) / 2      

        home_attack += (                       

            home_form["recent_avg_scored"]    

            -                                

            home_form["avg_scored"]          

        ) * 0.20                             

        away_attack = (                              
            away_form["avg_scored"]                 
            +                                        
            home_form["avg_conceded"]                
        ) / 2  

        away_attack += (                     

            away_form["recent_avg_scored"]     

            -                              

            away_form["avg_scored"]           

        ) * 0.20                             

        expected_goals = (         
            
            home_attack                 
            +                              
            away_attack                    
        )            


        # HOT ATTACK BONUS                

        if (                               

            home_form["recent_avg_scored"] 

            >=                             

            home_form["avg_scored"] + 0.5  

        ):                                

            expected_goals += 0.15        

        if (                               

            away_form["recent_avg_scored"]

            >=                            

            away_form["avg_scored"] + 0.5 

        ):                                

            expected_goals += 0.15         

        over_prob = poisson_over25(    

            home_attack,                             
            away_attack                              

        )       


        # BOTH DEFENCES WEAK BONUS         

        if (                              

            home_form["avg_conceded"] >= 1.5  

            and                            

            away_form["avg_conceded"] >= 1.5 

        ):                                

            over_prob += 2                

        over_prob = min(                  

            95,                           

            over_prob                     

        )                                


        # HIGH SCORING FORM BONUS        

        if (                              

            home_form["recent_avg_scored"] 

            >= 2.0                        

            and                           

            away_form["recent_avg_scored"]

            >= 1.5                         

        ):                               

            over_prob += 1                 

        over_prob = min(                  

            95,                           

            over_prob                     

        )                                

        btts_home_attack = (                
            home_form["avg_scored"]          
            +                                
            away_form["avg_conceded"]       
        ) / 2                              
        
        btts_away_attack = (                 
            away_form["avg_scored"]         
            +                                
            home_form["avg_conceded"]        
        ) / 2                               
        
        btts_prob = poisson_btts(           
        
            btts_home_attack,               
            btts_away_attack                 
        
        )   


        # BTTS MOMENTUM BONUS              

        if (                              

            home_form["recent_avg_scored"] >= 1.6  

            and                            

            away_form["recent_avg_scored"] >= 1.3  

        ):                                

            btts_prob += 3                

        btts_prob = min(                  

            95,                           

            btts_prob                     

        )                                

        form_score = calculate_form_score(
            home_form,
            away_form
        )
        
        print(                  
            "SIGNALS START:",  
            home,              
            away               
        )                       
     
        signals = []
        
        home_odds_ok = False
        away_odds_ok = False
        
                # HOME WIN

        home_strength = team_strength(      
            home_form                     
        )      

             

        away_strength = team_strength(     
            away_form                       
        )     

          

        h2h = h2h_score(             
            home_id,                   
            away_id                   
        )                            

        home_score = home_win_score(       
            home_form,                     
            away_form                       
        )    
           
        home_score *= 0.6


        # HOME REST & FATIGUE                                 

        home_fatigue = home_form.get(                         
            "fatigue_adjustment",                              
            0                                                 
        )                                                     

        home_score += home_fatigue                            

        print(                                                
            "HOME FATIGUE:",                                   
            home,                                             
            "ADJ=",                                           
            home_fatigue,                                     
            "SCORE=",                                         
            round(home_score, 2)                               
        )             


        # HOME INJURIES & SUSPENSIONS                         

        home_score += home_absence_adjustment                

        print(                                                
            "HOME ABSENCE SCORE:",                             
            home,                                             
            "ADJ=",                                           
            home_absence_adjustment,                          
            "SCORE=",                                         
            round(home_score, 2)                             
        )                                                                                                  


        if (                                 

            home_rank                           
            and                                
            away_rank                         

        ):                                     

            rank_gap = (                       

                away_rank                      
                -                             
                home_rank                       

            )                                

            point_gap = (                      

                home_points                    
                -                              
                away_points                    

            )                                

            if rank_gap >= 8:                 

                home_score += 6                

            elif rank_gap >= 5:              

                home_score += 3              

            if point_gap >= 15:             

                home_score += 4              

            elif point_gap >= 8:             

                home_score += 2           


            goal_gap = (                     

                table[home_id]["goal_diff"]   
                -                             
                table[away_id]["goal_diff"]   

            )                              

            if goal_gap >= 15:               

                home_score += 3             

            elif goal_gap >= 8:             

                home_score += 2          

            if (                              

                table[home_id]["played"] >= 10 
                and                            
                table[away_id]["played"] >= 10 

            ):                               

                home_score += 2               

            print(                           

                "HOME TABLE BONUS:",         
                rank_gap,                     
                point_gap,                  
                home_score                  

            )                               


        goal_match = False                       

        if (                                    

            home_form["avg_scored"] >= 1.60        

            and                                    

            away_form["avg_scored"] >= 1.60       

            and                                    

            home_form["avg_conceded"] >= 1.00     

            and                                  

            away_form["avg_conceded"] >= 1.00      

            and                                   

            expected_goals >= 2.80                

        ):                                        

            goal_match = True                     

            home_score -= 8                        

        print(                   

            "HOME RAW SCORE:",    

            home,                  

            away,                 

            home_score            

        )    

         
        strength_gap = (                

            home_strength               

            -                            

            away_strength                

        )           


        # BIG STRENGTH BONUS         

        if (                        

            strength_gap >= 30        

        ):                          

            home_score += 3           

        elif (                       

            strength_gap >= 20        

        ):                            

            home_score += 1          

        elif (                       

            strength_gap <= -30       

        ):                           

            home_score -= 3           

        home_score += (                  

            strength_gap                

            *                            

            0.35                       

        )                                

        if (                            

            strength_gap >= 25          

        ):                              

            home_score += 3              

        elif (                           

            strength_gap >= 15           

        ):                              

            home_score += 1       


        # ATTACK / DEFENSE INDEX      

        attack_gap = (                 

            (

                home_form["avg_scored"]       

                +

                home_form["recent_avg_scored"] 

            )                                 

            -

            (

                away_form["avg_conceded"]       

                +

                away_form["recent_avg_conceded"]

            )                                 

        )                                      

        if (                        

            attack_gap >= 1.80       

        ):                           

            home_score += 4          

        elif (                        

            attack_gap >= 1.40        

        ):                           

            home_score += 2         

        elif (                        

            attack_gap >= 1.00       

        ):                            

            home_score += 1          
        debug_base = home_score

        print(                     

            "HOME BASE SCORE:",      
                   
            home,                    

            away,                   

            home_score              

        )                            
       

        home_score += h2h  


        # LEAGUE TABLE BONUS                    

        if (                                  

            home_rank                         
            and                                 
            away_rank                           

        ):                                     

            rank_gap = (                       

                away_rank                      
                -                               
                home_rank                       

            )                                

            point_gap = (                      
                home_points                   
                -                              
                away_points                    

            )                                

            goal_gap = (                       

                table[home_id]["goal_diff"]    
                -                               
                table[away_id]["goal_diff"]    

            )                                 

            if rank_gap >= 8:                 

                home_score += 6               

            elif rank_gap >= 5:              

                home_score += 3              

            if point_gap >= 15:               

                home_score += 4              

            elif point_gap >= 8:             

                home_score += 2              

            if goal_gap >= 15:               

                home_score += 3            

            elif goal_gap >= 8:              

                home_score += 2               

            if (                              

                table[home_id]["played"] >= 10 
                and                            
                table[away_id]["played"] >= 10 

            ):                              

                home_score += 2             

            print(                           

                "HOME TABLE BONUS:",         
                rank_gap,                    
                point_gap,                    
                goal_gap,                    
                home_score                   

            )         

        # HOME ANOMALY FILTER                

        if (                                 

            home_rank                         
            and                               
            away_rank                          

        ):                                  

            if (                              

                away_rank <= 3                
                and                            
                home_rank >= 9                 

            ):                               

                home_score -= 12             


            if (                              

                (
                    away_points              
                    -                        
                    home_points               
                )
                >= 12                        

            ):                              

                home_score -= 8              


            if (                               

                away_rank <= 3               
                and                           
                home_rank >= 9               
                and                           

                (
                    away_points              
                    -                        
                    home_points              
                )
                >= 12                        

            ):                                

                home_score -= 10              


            print(                             

                "HOME ANOMALY:",               
                away_rank,                   
                home_rank,                    
                away_points - home_points,     
                home_score                    

            )                                           

        # STRONG H2H BONUS            

        if (                         

            h2h >= 5                    

        ):                            

            home_score += 3          

        elif (                       

            h2h >= 3                   

        ):                            

            home_score += 2            

        elif (                        

            h2h <= -5                 

        ):                            

            home_score -= 3           

        elif (                         

            h2h <= -3                  

        ):                            

            home_score -= 2           


        # GOAL DIFFERENCE BONUS       

        goal_diff = (                 

            home_form["avg_scored"]    

            -                          

            home_form["avg_conceded"]  

        )                             

        if (                           

            goal_diff >= 1.40         

        ):                            

            home_score += 4          

        elif (                         

            goal_diff >= 0.90         

        ):                             

            home_score += 2           

        elif (                        

            goal_diff >= 0.50          

        ):                             

            home_score += 1            

        print(
            "AFTER STRENGTH:",
            home_score
        )
                 
        # HOME VENUE BONUS                

        if (                              
        
            home_form["home_games"] >= 3   
        
        ):                                
        
            home_home_winrate = (          
        
                home_form["home_wins"]    
        
                /                        
        
                home_form["home_games"]    
        
            ) * 100                       
        
            if (                           
        
                home_home_winrate >= 70   
        
            ):                            
        
                home_score += 5           
        
            elif (                        
        
                home_home_winrate >= 55    
        
            ):                            
        
                home_score += 3          

        if h2h >= 4:          

            home_score += 2  

        elif h2h >= 2:       

            home_score += 2   

        if home_form["home_games"] > 0:    

            home_score += (                

                (
                    home_form["home_wins"]  
                    /
                    home_form["home_games"]
                )

                * 3                       

            )                               

        if match_odds:                   

            home_edge_score = odds_score( 
                min(95, home_score),      
                home_odd              
            )                                          

            home_score += (              
                home_edge_score           
                *                        
                0.25                       
            )      

        print(
            "HOME EDGE SCORE:",
            home,
            away,
            home_edge_score
        )

        print(            

            "AFTER ODDS:", 

            home_score     

        )                  

     

        print(
            "AFTER VENUE:",
            home_score
        )

                
        # FORM COLLAPSE BONUS

        if (
            away_form["losses"] >= 5
            or
            away_form["form_pct"] <= 35
        ):

            home_score += 6

     

        # GOAL DOMINANCE BONUS          

        if (                           

            home_form["avg_scored"]     
            >=                         
            2.0                         

            and                          

            away_form["avg_conceded"]   
            >=                           
            1.4                         

        ):                               

            home_score += 3       

        # EXPECTED GOALS BONUS         

        if (                            

            expected_goals >= 3.2       

            and                        

            home_form["avg_scored"]    
            >=                          
            1.8                        

            and                        

            away_form["avg_conceded"]   
            >=                         
            1.3                        

        ):                             

            home_score += 4             

        elif (                         

            expected_goals >= 3.0       

        ):                             

            home_score += 2             
     

        # SUPER FORM BONUS                

        if (                             

            home_form["form_pct"] >= 80   

            and                          

            home_form["wins"] >= 6       

        ):                               

            home_score += 3               


        # DEFENSIVE BONUS                

        if (                             

            home_form["clean_sheet_pct"] >= 50  

        ):                               

            home_score += 2               

        elif (                           

            home_form["clean_sheet_pct"] >= 35   

        ):                              

            home_score += 1                     

        print(               

            "AFTER DEFENSE:", 

            home_score        

        )   

        print(
            "AFTER COLLAPSE+DEFENSE:",
            home_score
        )

        # HOME EDGE                   

        home_edge = (                 

            (                          

                home_form["wins"]      

                -

                away_form["wins"]      

            )                          

            +

            (                         

                home_form["goal_diff"] 

                -

                away_form["goal_diff"] 

            ) * 0.20                   

        )                             
          

        # WIN EDGE BONUS                

        if (                             

            home_edge >= 4               

        ):                               

            home_score += 3             

        elif (                           

            home_edge >= 2              

        ):                              

            home_score += 1              

        form_gap = (                         
            home_form["form_pct"]             
            -
            away_form["form_pct"]             
        )         

        print(
            "AFTER WIN EDGE:",
            home_score
        )

        # FORM STABILITY              

        home_stability = 0             

        if (                          
            home_form["losses"] == 0    

        ):                             

            home_stability += 2         

        elif (                          

            home_form["losses"] == 1  

        ):                             

            home_stability += 1        

        if (                            

            home_form["recent_form_pct"] >= 80   

        ):                             

            home_stability += 2         

        elif (                        

            home_form["recent_form_pct"] >= 65  

        ):                            

            home_stability += 1        

        home_score += home_stability   


        # FORM RELIABILITY            

        form_difference = abs(        

            home_form["form_pct"]      

            -

            home_form["recent_form_pct"] 

        )                             

        if (                          

            form_difference <= 8        

        ):                             

            home_score += 3           

        elif (                       

            form_difference <= 15      

        ):                            

            home_score += 1            

        # WIN STREAK BONUS               

        if (                             
         
            home_form["wins"] >= 7         
         
        ):                               
         
            home_score += 4                 
         
        elif (                             
         
            home_form["wins"] >= 5         
         
        ):                               
         
            home_score += 2                 
       

        # MOMENTUM BONUS               

        momentum_gap = (              

            home_form["momentum"]      

            -                         

            away_form["momentum"]     

        )                             

        if (                           

            momentum_gap >= 20         

        ):                             

            home_score += 3           

        elif (                        

            momentum_gap >= 10        

        ):                            

            home_score += 1            

        recent_gap = (                        
            home_form["recent_form_pct"]      
            -
            away_form["recent_form_pct"]      
        )       


        # FORM TREND BONUS           

        if (                           

            home_form["momentum"] >= 15

            and

            away_form["momentum"] <= -10 

        ):                             

            home_score += 4            

        elif (                         

            home_form["momentum"] >= 8 

            and

            away_form["momentum"] <= -5 

        ):                             

            home_score += 2            


        # RECENT FORM EXPLOSION BONUS     
       
        if (                              

            recent_gap >= 40            

        ):                               

            home_score += 5              

        elif (                            
            
            recent_gap >= 30            

        ):                              

            home_score += 3              

        elif (                           

            recent_gap >= 20              

        ):                             

            home_score += 1               

        print(               

            "AFTER RECENT:", 

            home_score      

        )                   


        # RECENT GOAL DIFF BONUS         

        if (                            

            home_form["recent_goal_diff"] >= 8   

        ):                               

            home_score += 3              

        elif (                          

            home_form["recent_goal_diff"] >= 5   

        ):                              

            home_score += 1             

        home_super_value = False
        home_value = False

        if match_odds:                   

            if (                           

            home_odd is not None        

            ):                           

                prob = min(                

                    95,                    

                    home_score            

                )                         

                print(                  

                    "VALUE PROB:",      

                    prob                

                )                        

                edge = value_edge(       

                    prob,                

                    home_odd           

                )                         

                print(                   

                    "EDGE:",             

                    edge                  

                )                        

                print(                   

                    "HOME VALUE EDGE:",   

                    home,               

                    away,                

                    edge                 

                )                         

                print(
                    "HOME VALUE INPUT:",
                    home,
                    away,
                    home_score,
                    home_odd   
               )


                # SMART VALUE SCORE        

                value_score = (             

                    edge                    

                    +

                    home_edge * 2           

                    +

                    (

                        home_score         

                        /

                        10

                    )                      

                    +

                    (                         

                        min(                  

                            95,              

                            home_score + 50   

                        )                    

                        -                    

                        market_home           

                    ) * 0.30                  

                )                         


                if (                             

                    value_score >= 28             

                    and                          

                    min(                          

                        95,                       

                        home_score + 50          

                    ) >= 70                      

                ):                               

                    home_super_value = True       

                    home_score += 4              


                elif (                           

                    value_score >= 22            

                    and                         

                    min(                        

                        95,                     

                        home_score + 50         

                    ) >= 65                     

                ):                             

                    home_value = True           

                    home_score += 2             

                print(                    

                    "HOME VALUE SCORE:",   

                    home,                 

                    away,                  

                    round(                 

                        value_score,      

                        2                 

                    )                    

                )                         

        print(             

            "AFTER VALUE:", 

            home_score      

        )                   
        
        if (                              
            home_odd is not None           
        ):                                

            home_odds_ok = (               

                1.30                       
                <=                       
                home_odd                  
                <=                        
                2.10                      

            )                            
     
        print(
            "HOME BONUS TOTAL:",
            home,
            away,
            home_score - debug_base
        )       
      

         # COMPLETE TEAM BONUS        

        if (                          

            home_form["avg_scored"] >= 1.8     

            and

            home_form["avg_conceded"] <= 0.9   

            and

            home_form["clean_sheet_pct"] >= 40 

        ):                          

            home_score += 3         


        # EASY GOALS PENALTY        

        if (                         

            home_form["avg_scored"] >= 2.0     

            and

            home_form["avg_conceded"] >= 1.5    

        ):                           

            home_score -= 3           

      

                       
           

        # QUALITY CONFIRMATION          

        if (                            

            home_form["wins"] >= 5      

            and                          

            home_form["losses"] <= 1     

            and                          

            home_form["form_pct"] >= 70 

            and                         

            home_edge >= 3               

            and                         

            market_home >= 52            

        ):                              

            home_score += 3             

        elif (                           

            home_form["wins"] >= 4       

            and                         

            home_form["form_pct"] >= 65  

            and                          

            home_edge >= 2             

        ):                               

            home_score += 1             

        # STRONG FAVOURITE BONUS        

        if (                        

            home_score >= 72         

            and                       

            home_edge >= 3           

            and                       

            home_form["wins"] >= 4     

            and                       

            home_form["losses"] <= 1   

        ):                             

            home_score += 1           

        elif (                         

            home_score >= 68           

            and                       

            home_edge >= 2             

        ):                           

            home_score += 2            


        # CONSENSUS BONUS             

        if (                         

            home_score >= 65          

            and                       

            home_edge >= 3            

            and                        

            market_home >= 55          

        ):                           

            home_score += 2           


        bonus_total = (               

            home_score                

            -                         

            debug_base                

        )                             

        if (                         

            bonus_total > 30         

        ):                             

            home_score -= (           

                bonus_total           

                -                      

                28                    

            )                         


        home_score = max(            

            -80,                     

            min(                      

                85,                   

                round(                

                    home_score,       

                    2                 

                )                      

            )                         

        )                              

        print(                 

            "HOME SCORE:",     

            home,               

            away,              

            home_score          

        )    


        # HOME PROBABILITY            

        home_probability = max(       

            5,                        

            min(                       

                95,                    

                round(                 

                    50                 

                    +

                    (

                        home_score     

                        *              

                        0.60           

                    ),                 

                    1                  

                )                      

            )                          

        )                              

       

        print(                  
            "HOME PROB:",       
            home,              
            away,               
            home_probability    
        )                      

       

        home_signal = False


        print(
            "HOME FILTERS:",
            home,
            away,
            "score=", home_score,
            "odds_ok=", home_odds_ok,
            "edge=", home_edge,
            "form_gap=", form_gap,
            "recent_gap=", recent_gap,
            "recent_form=", home_form["recent_form_pct"],
            "prob=", home_probability
        )
                   
       

        # ATTACK / DEFENSE FILTER         

        home_balance = (                  

            home_form["avg_scored"]        

            -                              

            home_form["avg_conceded"]      

        )                                 

        away_balance = (                   

            away_form["avg_scored"]       

            -                             

            away_form["avg_conceded"]      

        )                                 

        home_balance_ok = (
            home_balance >= 0.30
       )    


        # SUPER DOMINANCE FILTER     

        goal_gap = (                

            home_form["avg_scored"]   

            -                       

            away_form["avg_scored"]  

        )                            

        defense_gap = (              

            away_form["avg_conceded"] 

            -                         

            home_form["avg_conceded"] 

        )                             

        dominance_ok = (             

            goal_gap >= 0.25          

            and                       

            defense_gap >= 0.15       

        )       


        # FORM CONSISTENCY           

        consistency_ok = (           

            home_form["wins"]        

            >=                       

            home_form["losses"] * 2   

        )          
     

        # MARKET AGREEMENT           

        market_ok = (                 

            home_probability          

            >=                      

            market_home + 5         

            and                      

            home_edge >= 0.5            

        )       


        # ELITE HOME FILTER            

        elite_home = (                 

            home_form["form_pct"]       

            >=                        

            65                          

            and                        

            home_form["recent_form_pct"]

            >=                         

            60                         

            and                         

            home_form["avg_scored"]     

            >=                          

            1.60                       

            and                         

            home_form["avg_conceded"]   

            <=                         

            1.10                        

            and                        

            home_edge                   

            >=                          

            3                           

            and                         

            home_probability           

            >=                         

            70                         

        )          


        # DEFENSIVE COLLAPSE          

        defense_ok = (             

            home_form["recent_avg_conceded"]   

            <=                                 

            1.60                               

            and                                 

            away_form["recent_avg_scored"]     

            <=                                

            2.20                               

        )               


        # FALSE FAVOURITE FILTER     

        false_favourite = (                  

            home_odd is not None            

            and

            home_odd <= 1.80               

            and

            home_probability < 68            

            and                       

            home_edge < 2             

            and                       

            market_home >= 55         

            and                       

            form_gap < 10         

            and
           
            market_home >= home_probability + 10    

        )        


        # STABLE FAVOURITE           

        stable_home = (              

            home_form["wins"]         

            >=                        

            4                        

            and                       

            home_form["losses"]      

            <=                        

            2                        

            and                       

            home_form["recent_form_pct"] 

            >=                           

            55                          

            and                          

            home_form["avg_scored"]      

            >=                           

            1.50                         

        )            


        # RECENT GOALS FILTER         

        recent_attack_ok = (          

            home_form["recent_avg_scored"]   

            >=                                

            1.40                             

            and                               

            away_form["recent_avg_conceded"] 

            >=                                

            1.00                              

        )         


        # DRAW RISK FILTER           

        draw_risk = (                

            abs(                     

                home_form["form_pct"] 

                -                   

                away_form["form_pct"] 

            )                        

            <=                       

            10                       

            and                      

            abs(                      

                home_form["avg_scored"]   

                -                         

                away_form["avg_scored"]  

            )                            

            <=                           

            0.30                          

        )      

        print("DOMINANCE:", dominance_ok)
        print("MARKET:", market_ok)
        print("ELITE:", elite_home)
        print("DEFENSE:", defense_ok)
        print("FALSE:", false_favourite)
        print("STABLE:", stable_home)
        print("RECENT:", recent_attack_ok)
        print("DRAW:", draw_risk)

        print(
            "HOME FINAL:",
            home_score,
            home_odds_ok,
            home_balance_ok,
            consistency_ok,
            dominance_ok,
            market_ok,
            defense_ok,
            false_favourite,
            draw_risk,
        )

        if dominance_ok:
            home_score += 2

        if stable_home:
            home_score += 1

        if recent_attack_ok:
            home_score += 1

        home_probability = max(                    
            5,                                     
            min(                                   
                95,                                
                round(                             
                    50 + (home_score * 0.60),      
                    1                              
                )                                  
            )                                      
        )                                          
        
        if (
            not goal_match                       
            and                                
            home_score >= 76
            and
            away_form["clean_sheet_pct"] <= 33      
            and
            home_odds_ok
            and
            home_form["unbeaten_pct"] >= 68
            and
            home_form["wins"] >= 4 
            and                         
            home_form["losses"] <= 1     
            and                        
            home_form["draws"] <= 2   
            and                         
            home_edge >= 4.0                 
            and
            form_gap >= 2.3
            and
            recent_gap >= 14
            and
            home_form["recent_form_pct"] >= 62                                                      
            and                                   
            home_form["avg_scored"] >= 1.60
            and
          
            (
                home_form["avg_scored"]
                -
                away_form["avg_scored"]
            ) >= 0.50
            and                           

            (
                home_form["avg_scored"]  

                -

                home_form["avg_conceded"] 

            ) >= 0.30     
            and

            (
                home_form["goal_diff"]
                -
                away_form["goal_diff"]
            ) >= 2
            and
            home_form["recent_avg_scored"] >= 1.50
            and                           
            home_form["recent_goal_diff"] >= 3  
            and
            home_form["avg_conceded"] <= 1.10
            and
            away_form["avg_conceded"] >= 1.40
            and
            away_form["recent_avg_conceded"] >= 0.80      
            and
            home_probability >= 76
            and
            home_balance_ok 
            and
            dominance_ok
            and
            consistency_ok
            and
            market_ok       
            and
            defense_ok
            and
            not false_favourite        
            and
            not draw_risk
        ):

            print(
                "HOME SIGNAL:",
                home_score                
            )

                        

            signals.append(              

                (                          

                    "🏆 HOME WIN",          

                    confidence_from_score(  
                        home_score          
                    ),                    

                    round(                  
                        home_probability,  
                        1                  
                    )                       

                )                          

            )        

      
       
            home_signal = True
     
        # AWAY WIN

        away_score = (

            (
                away_form["total_scored"]
                -
                home_form["total_scored"]
            ) * 0.5

           +
         
           (
                away_form["goal_diff"]
                -
                home_form["goal_diff"]
            ) * 0.5

            +

            (
                away_form["recent_goal_diff"]  
                -                               
                home_form["recent_goal_diff"]  
            ) * 0.7                            

            +

            (
                home_form["losses"]
                -
                away_form["losses"]
            ) * 2

            +

            (
                away_form["form_pct"]
                -
                home_form["form_pct"]
            ) * 0.4

            +

            (
                away_form["recent_form_pct"]    
                -                                
                home_form["recent_form_pct"]     
            ) * 0.3   

            +

            (
                away_form["momentum"]      
                -                          
                home_form["momentum"]      
            ) * 0.4                         

            +
         
            (
               away_form["unbeaten_pct"]
               -
               home_form["unbeaten_pct"]
            ) * 0.1

            +

            (
                away_form["avg_scored"]
                -
                home_form["avg_scored"]
            ) * 8

            +
         
           (
               away_form["recent_avg_scored"]       
               -                                    
               home_form["recent_avg_scored"]        
            ) * 6                                     

            +

            (
               home_form["avg_conceded"]
               -
               away_form["avg_conceded"]
            ) * 5

           +
           (
              home_form["recent_avg_conceded"]      
              -                                   
              away_form["recent_avg_conceded"]    
           ) * 4                                     

           )

        away_score *= 0.6


        # AWAY REST & FATIGUE                                 

        away_fatigue = away_form.get(                         
            "fatigue_adjustment",                              
            0                                                  
        )                                                     

        away_score += away_fatigue                           

        print(                                                 
            "AWAY FATIGUE:",                                  
            away,                                              
            "ADJ=",                                            
            away_fatigue,                                     
            "SCORE=",                                          
            round(away_score, 2)                               
        )      

        # AWAY INJURIES & SUSPENSIONS                          

        away_score += away_absence_adjustment                

        print(                                                
            "AWAY ABSENCE SCORE:",                             
            away,                                             
            "ADJ=",                                           
            away_absence_adjustment,                          
            "SCORE=",                                          
            round(away_score, 2)                               
        )                                                     

        # AWAY INJURIES & SUSPENSIONS                          

        away_score += away_absence_adjustment                  

        print(                                                
            "AWAY ABSENCE SCORE:",                            
            away,                                              
            "ADJ=",                                           
            away_absence_adjustment,                          
            "SCORE=",                                          
            round(away_score, 2)                              
        )                                                     

        # AWAY EASY GOALS PENALTY          

        if (                                 
            away_form["avg_scored"] >= 2.0   
            and                              
            away_form["avg_conceded"] >= 1.5 
        ):                                  

            away_score -= 3                 


        # AWAY ANOMALY FILTER                  

        if (                              

            home_rank                         
            and                             
            away_rank                       

        ):                                   

            if (                             

                home_rank <= 3               
                and                          
                away_rank >= 9               

            ):                              

                away_score -= 12            


            if (                             

                (
                    home_points             
                    -                       
                    away_points             
                )
                >= 12                       

            ):                              

                away_score -= 8             


            if (                             

                home_rank <= 3              
                and                          
                away_rank >= 9              
                and                         

                (
                    home_points              
                    -                        
                    away_points            
                )
                >= 12                       

            ):                              

                away_score -= 10            


            print(                          

                "AWAY ANOMALY:",              
                home_rank,                    
                away_rank,                    
                home_points - away_points,   
                away_score                    

            )                               

        if (                                  

            home_rank                         
            and                                 
            away_rank                          

        ):                                      

            rank_gap = (                      

                away_rank                      
                -                              
                home_rank                      

            )                                  

            point_gap = (                       

                home_points                    
                -                              
                away_points                    

            )                                 

            goal_gap = (                       

                table[away_id]["goal_diff"]    
                -                              
                table[home_id]["goal_diff"]    

            )                                 

            if rank_gap <= -8:                 

                away_score += 6                

            elif rank_gap <= -5:               

                away_score += 3               

            if point_gap <= -15:              

                away_score += 4               

            elif point_gap <= -8:              

                away_score += 2               

            if goal_gap >= 15:                

                away_score += 3              

            elif goal_gap >= 8:               

                away_score += 2              

            if (                               

                table[home_id]["played"] >= 10 
                and                             
                table[away_id]["played"] >= 10 

            ):                               

                away_score += 2                

            print(                           

                "AWAY TABLE BONUS:",           
                rank_gap,                      
                point_gap,                     
                goal_gap,                     
                away_score                    

            )                               

        print(                    

            "AWAY RAW SCORE:",     

            home,                  

            away,                  

            away_score             

        )      

      
        
        strength_gap = (               

            away_strength                

            -                           

            home_strength               

        )           


        # BIG STRENGTH BONUS         

        if (                        

            strength_gap >= 30       

        ):                           

            away_score += 3          

        elif (                        

            strength_gap >= 20       

        ):                           

            away_score += 1           

        elif (                       

            strength_gap <= -30       

        ):                           

            away_score -= 3           

        away_score += (                 

            strength_gap                 

            *                           

            0.35                        

        )                              

        if (                            

            strength_gap >= 25           

        ):                              

            away_score += 3              

        elif (                           

            strength_gap >= 15          

        ):                              

            away_score += 1     


        # ATTACK / DEFENSE INDEX      

        attack_gap = (               

            (                        

                away_form["avg_scored"]         

                +                              

                away_form["recent_avg_scored"]  

            )                                 

            -                                  

            (                                  

                home_form["avg_conceded"]       

                +   

                home_form["recent_avg_conceded"]

            )                                  

        )                                      

        if (                                   

            attack_gap >= 1.80                

        ):                                     

            away_score += 4                   

        elif (                                 

            attack_gap >= 1.40                

        ):                                     

            away_score += 2                   

        elif (                               

            attack_gap >= 1.00                 

        ):                                    

            away_score += 1                   
     

        print(                      

            "AWAY BASE SCORE:",      

            home,                    

            away,                   

            away_score              

        )                           

        away_score -= h2h * 2    


        # AWAY ANOMALY FILTER                  

        if (                                   

            home_rank                           
            and                                 
            away_rank                          

        ):                                     

            rank_gap = (                        

                home_rank                       
                -                                
                away_rank                       

            )                                  

            point_gap = (                      

                home_points                    
                -                                
                away_points                    

            )                                  


            if (                              

                home_rank <= 3                 
                and                            
                away_rank >= 9                 

            ):                                

                away_score -= 12               


            if point_gap >= 12:             

                away_score -= 8               


            if (                             

                home_rank <= 3                 
                and                           
                away_rank >= 9                
                and                           
                point_gap >= 12                

            ):                               

                away_score -= 10             


            print(                           

                "AWAY ANOMALY:",              
                rank_gap,                    
                point_gap,                   
                away_score                   

            )                               


        # STRONG H2H BONUS            

        if (                          

            h2h <= -5                 

        ):                            

            away_score += 3          

        elif (                        

            h2h <= -3                 

        ):                             

            away_score += 2           

        elif (                        

            h2h >= 5                  

        ):                            

            away_score -= 3           

        elif (                        

            h2h >= 3                 

        ):                            

            away_score -= 2            


        # GOAL DIFFERENCE BONUS       

        goal_diff = (                

            away_form["avg_scored"]   

            -                         

            away_form["avg_conceded"]  

        )                              

        if (                          

            goal_diff >= 1.40         

        ):                             

            away_score += 4           

        elif (                        

            goal_diff >= 0.90          

        ):                             

            away_score += 2         

        elif (                         

            goal_diff >= 0.50          

        ):                             

            away_score += 1          


        # AWAY VENUE BONUS             

        if (                           

            away_form["away_games"] >= 3 

        ):                              

            away_away_winrate = (       

                away_form["away_wins"] 

                /                       

                away_form["away_games"] 

            ) * 100                     

            if (                        

                away_away_winrate >= 70 

            ):                          

                away_score += 5         

            elif (                     

                away_away_winrate >= 55 

            ):                          

                away_score += 3         
        
        if h2h <= -4:
             away_score += 4

        elif h2h <= -2:
             away_score += 2

        if away_form["away_games"] > 0:   

            away_score += (               

                (
                    away_form["away_wins"] 
                    /
                    away_form["away_games"] 
                )

                * 5                       

            )                            

        if away_odd is not None:                

            away_edge_score = odds_score(       
                min(95, away_score),            
                away_odd                         
            )                                    
        
            print(                               
        
                "AWAY EDGE SCORE:",              
                home,                     
        
                away,                     
        
                away_edge_score           
        
            )                            


            away_score += (             
                away_edge_score          
                *                        
                0.25                      
            )            

       

        print(
            "AFTER HOME DROP:",
            away_score
        )
        
        # FORM COLLAPSE BONUS

        if (
            home_form["losses"] >= 5
            or
            home_form["form_pct"] <= 35
        ):

            away_score += 6

          

        # GOAL DOMINANCE BONUS          

        if (                            

            away_form["avg_scored"]     
            >=                         
            2.0                         

            and                          

            home_form["avg_conceded"]    
            >=                           
            1.4                          

        ):                               

            away_score += 3      


        # EXPECTED GOALS BONUS         

        if (                           

            expected_goals >= 3.2       

            and                       

            away_form["avg_scored"]     
            >=                         
            1.8                         

            and                         

            home_form["avg_conceded"]  
            >=                          
            1.3                         

        ):                             

            away_score += 4            

        elif (                         

            expected_goals >= 2.8      

        ):                             

            away_score += 2            
     

               # SUPER FORM BONUS             

        if (                          

            away_form["form_pct"] >= 80 

            and                         

            away_form["wins"] >= 6      

        ):                              

            away_score += 3     

        print(
            "AFTER COLLAPSE:",
            away_score
        )

        # DEFENSIVE BONUS             

        if (                           

            away_form["clean_sheet_pct"] >= 50  

        ):                             

            away_score += 2            

        elif (                        

            away_form["clean_sheet_pct"] >= 35  

        ):                              

            away_score += 1            
         
 
        # AWAY EDGE                   

        away_edge = (                  

            (                          

                away_form["wins"]     

                -

                home_form["wins"]      

            )                         
            +

            (                          

                away_form["goal_diff"] 

                -

                home_form["goal_diff"] 

            ) * 0.20                   

        )                             

           

        # WIN EDGE BONUS                 

        if (                            

            away_edge >= 4               

        ):                              

            away_score += 3             

        elif (                          

            away_edge >= 2               

        ):                               

            away_score += 1             

        away_gap = (
            away_form["form_pct"]
            -
            home_form["form_pct"]
        )

        # FORM STABILITY               

        away_stability = 0            

        if (                         

            away_form["losses"] == 0    

        ):                             

            away_stability += 2        

        elif (                         

            away_form["losses"] == 1    

        ):                              

            away_stability += 1        

        if (                           

            away_form["recent_form_pct"] >= 80   

        ):                             

            away_stability += 2       

        elif (                         

            away_form["recent_form_pct"] >= 65   

        ):                             

            away_stability += 1        

        away_score += away_stability   


        # FORM RELIABILITY            

        form_difference = abs(         

            away_form["form_pct"]     

            -

            away_form["recent_form_pct"] 

        )                             

        if (                         

            form_difference <= 8       

        ):                             

            away_score += 3           

        elif (                         

            form_difference <= 15       

        ):                           

            away_score += 1            

        # WIN STREAK BONUS                

        if (                             
      
            away_form["wins"] >= 7         
      
        ):                                
      
            away_score += 4                 
      
        elif (                            
      
            away_form["wins"] >= 5         
      
        ):                                
      
            away_score += 2               
         

        # MOMENTUM BONUS                

        momentum_gap = (              

            away_form["momentum"]      

            -                         

            home_form["momentum"]      

        )                             

        if (                           

            momentum_gap >= 20         

        ):                            

            away_score += 3           

        elif (                        

            momentum_gap >= 10         

        ):                             

            away_score += 1           

        recent_away_gap = (                   
            away_form["recent_form_pct"]       
            -
            home_form["recent_form_pct"]    
        )      


        # FORM TREND BONUS            

        if (                            

            away_form["momentum"] >= 15

            and

            home_form["momentum"] <= -10 

        ):                             

            away_score += 4             

        elif (                        

            away_form["momentum"] >= 8  

            and

            home_form["momentum"] <= -5 

        ):                            

            away_score += 2            


        # RECENT FORM EXPLOSION BONUS      

        if (                              

            recent_away_gap >= 40        

        ):                                

            away_score += 5              

        elif (                           

            recent_away_gap >= 30         

        ):                               

            away_score += 3              

        elif (                           

            recent_away_gap >= 20         

        ):                                

            away_score += 1              

        # RECENT GOAL DIFF BONUS         

        if (                             

            away_form["recent_goal_diff"] >= 8  

        ):                              

            away_score += 3

        elif (                           

            away_form["recent_goal_diff"] >= 5  

        ):                              

            away_score += 1             
             
        away_super_value = False
        away_value = False                     

        if (                                  

            away_odd is not None             
        
        ):                                    
        
            edge = value_edge(                
        
                min(95, away_score),          
        
                away_odd                       
        
            )                                 

            # SMART VALUE SCORE

            value_score = (                   

                    edge                    

                    +

                    away_edge * 2           

                    +

                    (

                        away_score           

                        /

                        10

                    )                       

                    +

                    (                          

                        min(                  

                            95,             

                            away_score + 50   

                        )                   
                       
                        -                     

                        market_away           

                    ) * 0.30                 

                )                           

            if (                             
                value_score >= 28            
                and                          
                min(                         
                    95,                      
                    away_score + 50         
                ) >= 70                      
            ):                               
                away_super_value = True      
                away_score += 4               
        
            elif (                           
                value_score >= 22             
                and                         
                min(                          
                    95,                     
                    away_score + 50         
                ) >= 65                      
            ):                               
                away_value = True            
                away_score += 2              
        
            print(                           
                "AWAY VALUE SCORE:",         
                home,                        
                away,                        
                round(                       
                    value_score,              
                    2                        
                )                            
            )                                       
        
        away_odds_ok = True                      

        if (                                      
        
            away_odd is not None                  
        
        ):                                        
        
            away_odds_ok = (                      
        
                1.30 <= away_odd <= 2.10         
        
            )                                    
         
            print(  
                
                "AWAY SCORE:",        
                home,                 
                away,                
                away_score,           
                away_strength,       
                home_strength,        
                h2h                   
            )         

      
   

        # EXTREME MOMENTUM BONUS          

        if (                             

            home_form["momentum"] >= 25   

        ):                               

            home_score += 3             


        # AWAY MOMENTUM                  

        if (                             

            away_form["momentum"] >= 25  

        ):                               

            away_score += 3             

        elif (                           

            away_form["momentum"] <= -20  

        ):                               

            away_score -= 4               

        elif (                           

            away_form["momentum"] <= -10  

        ):                               

            away_score -= 2               

        home_score = min(                

            80,                         

            max(                         

                -80,                     

                home_score                

            )                            

        )                                

        # FINAL SCORE LIMIT            

                            

        total_strength = (               

            max(                          

                1,                        

                (

                    home_score           

                    +                    

                    80                   

                )                        

                +

                (

                    away_score           

                    +                    

                    80                   

                )                        

            )                             

        )                                 

        home_probability = max(                 
            5,                                  
            min(                                
                95,                             
                round(                          
                    (                           
                        max(                     
                            1,                   
                            home_score + 80      
                        )                       
                        /                       
                        total_strength          
                    ) * 100,                    
                    1                           
                )                               
            )                                   
        )                                       

        away_probability = max(                 
            5,                                  
            min(                                
                95,                             
                round(                          
                    (                           
                        max(                     
                            1,                   
                            away_score + 80      
                        )                       
                        /                       
                        total_strength          
                    ) * 100,                    
                    1                           
                )                               
            )                                   
        )                                       


        
     

        score_gap = abs(                 

            home_score                    

            -                             

            away_score                   

        )                                 

        away_score_gap = (               

            away_score                    

            -                            

            home_score                   

        )        


        # HOME MARKET FILTER               

        if (                              

            home_odd is not None           
            and                          
            away_odd is not None           

        ):                                 

            if (                           

                home_probability >= 65     
                and                          
                home_odd >= 3.00              
                and                          
                away_odd <= 2.20             

            ):                              

                home_score -= 12            

                print(                         

                    "HOME MARKET PENALTY",    
                    home_odd,                 
                    away_odd,                
                    home_score                

                )                            


        # AWAY MARKET FILTER                

        if (                                 

            home_odd is not None            
            and                             
            away_odd is not None             

        ):                                   

            if (                            

                away_probability >= 65       
                and                          
                away_odd >= 3.00              
                and                         
                home_odd <= 2.20              

            ):                              

                away_score -= 12              

                print(                         

                    "AWAY MARKET PENALTY",    
                    home_odd,               
                    away_odd,                 
                    away_score                

                )                           

        # RISK SCORE                 

        home_risk = 0                 
        away_risk = 0                 

        if (                         
            draw_risk                 
        ):                            
            home_risk += 5            
            away_risk += 5           

        if (                         
            home_form["losses"] >= 2  
        ):                           
            home_risk += 3           

        if (                         
            away_form["losses"] >= 2  
        ):                            
            away_risk += 3            

        if (                          
            abs(                     
                market_home          
                -
                home_probability     
            ) >= 15                 
        ):                            
            home_risk += 4           

        if (                        
            abs(                      
                market_away           
                -
                away_probability      
            ) >= 15                   
        ):                           
            away_risk += 4            

        if (                         
            recent_gap < 10          
        ):                            
            home_risk += 2            

        if (                          
            recent_away_gap < 10      
        ):                           
            away_risk += 2          

        print(                       
            "HOME RISK:",             
            home_risk                 
        )                             

        print(                       
            "AWAY RISK:",             
            away_risk                 
        )                             

        # RISK PENALTY

        home_score -= home_risk * 0.8

        away_score -= away_risk * 0.8


        # DRAW RISK FILTER                

        probability_gap = abs(            
         
            home_probability              
            -                              
            away_probability               

        )                                 

        if (                               

            probability_gap <= 8            
            and                             

            abs(                           

                home_score                 
                -                           
                away_score                 

            ) <= 8                         

        ):                                 

            home_score -= 6                
            away_score -= 6                

            print(                         

                "DRAW RISK",                
                probability_gap,           
                home_score,                
                away_score                 

            )                            
                              
        # DOMINANCE BONUS                

        if (                             

            score_gap >= 50               

        ):                               

            if (                         

                home_score > away_score  

            ):                            

                home_score += 2          

            else:                         

                away_score += 2          

        elif (                           

            score_gap >= 35               

        ):                               

            if (                         

                home_score > away_score   

            ):                            

                home_score += 1          

            else:                        

                away_score += 1      


             

      


        # QUALITY CONFIRMATION         

        if (                            

            away_form["wins"] >= 5      

            and                         

            away_form["losses"] <= 1    

            and                          

            away_form["form_pct"] >= 70  

            and                         

            away_edge >= 3               

            and                          

            market_away >= 52            

        ):                              

            away_score += 3              

        elif (                           

            away_form["wins"] >= 4      

            and                         

            away_form["form_pct"] >= 65  

            and                          

            away_edge >= 2              

        ):                              

            away_score += 1              

        # STRONG AWAY BONUS            

        if (                        

            away_score >= 72        

            and                        

            away_edge >= 3             

            and                       

            away_form["wins"] >= 4    

            and                       

            away_form["losses"] <= 1  

        ):                            

            away_score += 2            

        elif (                        

            away_score >= 68           

            and                        

            away_edge >= 2            

        ):                            

            away_score += 1            

        
        # CONSENSUS BONUS             

        if (                           

            away_score >= 65          

            and                       

            away_edge >= 3            

            and                       

            market_away >= 55         

        ):                            

            away_score += 2            


        # BONUS LIMIT                 

        bonus_total = (               

            away_score                 

            -                          

            debug_base                 

        )                            

        if (                          

            bonus_total > 30           

        ):                             

            away_score -= (            

                bonus_total            

                -                      

                28                     

            )                         


        away_score = max(              

            -80,                      

            min(                       

                85,                    

                round(                

                    away_score,        

                    2                 

                )                      

            )                          

        )                              
           

        away_score_gap = (
            away_score
            -
            home_score
        )

        away_balance = (                  

            away_form["avg_scored"]        
      
            -                              
      
            away_form["avg_conceded"]     
      
        )                                  
      
        away_balance_ok = (                
      
            away_balance >= 0.30           
      
        )                                 

        # SUPER DOMINANCE FILTER     

        goal_gap = (                  

            away_form["avg_scored"]   

            -                        

            home_form["avg_scored"]  

        )                            

        defense_gap = (             

            home_form["avg_conceded"] 

            -                        

            away_form["avg_conceded"] 

        )                            

        dominance_ok = (             

            goal_gap >= 0.25         

            and                       

            defense_gap >= 0.15       

        )       


        # FORM CONSISTENCY          

        consistency_ok = (            

            away_form["wins"]         

            >=                        

            away_form["losses"] * 2   

        )      


        # FAVOURITE PROTECTION              

        if (                                

            home_probability >= 72          
            and                              
            home_score >= 45                
            and                             
            away_score >= home_score - 5    

        ):                                  

            away_score -= 8                 

            print(                          

                "HOME FAVOURITE",           
                home_score,                  
                away_score                 

            )                              


        if (                                

            away_probability >= 72          
            and                             
            away_score >= 45                
            and                             
            home_score >= away_score - 5    

        ):                                  

            home_score -= 8                 

            print(                          

                "AWAY FAVOURITE",           
                home_score,                
                away_score                  

            )                              


        # MARKET AGREEMENT          

        market_ok = (                 

            away_probability          

            >=                        

            market_away + 5          

            and                       

            away_edge >= 0.5           

        )           


        # ELITE AWAY FILTER            

        elite_away = (                  

            away_form["form_pct"]       

            >=                         

            65                          

            and                         

            away_form["recent_form_pct"]

            >=                         

            60                         

            and                        

            away_form["avg_scored"]     

            >=                          

            1.60                        

            and                        

            away_form["avg_conceded"]   

            <=                         

            1.10                       

            and                         

            away_edge                  

            >=                         

            3                           

            and                         

            away_probability            

            >=                         

            70                          

        )      


        # DEFENSIVE COLLAPSE         

        defense_ok = (              

            away_form["recent_avg_conceded"]  

            <=                                  

            1.60                                

            and                                

            home_form["recent_avg_scored"]      

            <=                                 

            2.20                              

        ) 


        # COMPLETE TEAM BONUS         

        if (                         

            away_form["avg_scored"] >= 1.8     

            and

            away_form["avg_conceded"] <= 0.9    

            and

            away_form["clean_sheet_pct"] >= 40  

        ):                          

            away_score += 3         


        # FALSE FAVOURITE FILTER          

        false_favourite = (              

            away_odd is not None         

            and                          

            away_odd <= 1.80            

            and                          

            away_probability < 68        
                                      
            and                      

            away_edge < 2             

            and                      

            market_away >= 55        

            and                       

            form_gap > -10    
           
            and
           
            market_away >= away_probability + 10     

        )             


        # STABLE FAVOURITE           

        stable_away = (               

            away_form["wins"]        

            >=                       

            4                         

            and                      

            away_form["losses"]       

            <=                       

            2                         

            and                       

            away_form["recent_form_pct"] 

            >=                           

            55                           

            and                          

            away_form["avg_scored"]     

            >=                          

            1.50                        

        )     


        # RECENT GOALS FILTER         

        recent_attack_ok = (          

            away_form["recent_avg_scored"]   

            >=                               

            1.40                             

            and                               

            home_form["recent_avg_conceded"]  

            >=                               

            1.00                            

        )        


        # DRAW RISK FILTER           

        draw_risk = (                

            abs(                     

                away_form["form_pct"] 

                -                    

                home_form["form_pct"] 

            )                        

            <=                        

            10                        

            and                      

            abs(                      

                away_form["avg_scored"]   

                -                        

                home_form["avg_scored"]  

            )                            

            <=                            

            0.30                         

        )      

        print(
            "AWAY FINAL:",
            away_score,
            away_odds_ok,
            away_balance_ok,
            consistency_ok,
            dominance_ok,
            market_ok,
            defense_ok,
            false_favourite,
            draw_risk,
        )

        if dominance_ok:
            away_score += 2
       
        if stable_away:
            away_score += 1

        if recent_attack_ok:
            away_score += 1


        away_probability = max(                   
            5,                                     
            min(                                   
                95,                                
                round(                             
                    (                              
                        max(                        
                            1,                      
                            away_score + 80         
                        )                          
                        /                          
                        total_strength            
                    ) * 100,                       
                    1                              
                )                                  
            )                                      
        )                                          
     
        
        if (
            not goal_match                        
            and                                
            away_score >= 68
            and
            away_odds_ok
            and
            away_form["unbeaten_pct"] >=64
            and
            away_form["wins"] >= 3
            and                          
            away_form["losses"] <= 1   
            and                         
            away_form["draws"] <= 2     
            and                        
            away_edge >= 4              
            and
            away_score_gap >= 9
            and
            away_gap >= 12
            and
            recent_away_gap >= 9
            and                         
            away_form["recent_form_pct"] >= 60    
            and
            away_form["avg_scored"] >= 1.60
            and
            
            (
                away_form["avg_scored"]
                -
                home_form["avg_scored"]
            ) >= 0.30
            and                          

            (
                away_form["avg_scored"]   

                -

                away_form["avg_conceded"]

            ) >= 0.30       
            and

            (
                away_form["goal_diff"]
                -
                home_form["goal_diff"]
            ) >= 2
            and                                   
            away_form["recent_avg_scored"] >= 1.50 
            and                          
            away_form["recent_goal_diff"] >= 3  
            and
            away_form["avg_conceded"] <= 1.20
            and
            home_form["avg_conceded"] >= 1.30
            and                                   
            home_form["recent_avg_conceded"] >= 0.80     
            and
            away_probability >= 68
            and
            away_balance_ok         
            and
            consistency_ok
            and
            market_ok           
            and
            defense_ok
            and
            not false_favourite      
            and                     
            not draw_risk
        ):                               

            print(                       
                "AWAY SIGNAL:",          
                away_score                
            )     

                       
        
            signals.append(              

                (                         

                    "✈️ AWAY WIN",        

                    confidence_from_score(
                        away_score       
                    ),                   

                    round(               
                        away_probability, 
                        1                 
                    )                     

                )                        

            )         


      
        print(                           
            "OVER CHECK:",               
            home,
            away,
            over_prob,
            home_form["over25"],
            away_form["over25"]
        )
        # =========================================================
        # PREMATCH GOAL MARKETS - QUALITY SCORING
        # =========================================================
        # Instead of requiring every statistic to clear a hard threshold,
        # each market first passes sensible safety gates and then collects
        # agreement points from independent indicators. This keeps signals
        # selective without one borderline stat killing an otherwise strong bet.

        # ---------------------------------------------------------
        # OVER 2.5
        # ---------------------------------------------------------
        over_league = league_score(country, "⚽ OVER 2.5")
        over_value = expected_goals * 10
        over_final = calculate_final_score(
            form_score,
            over_prob,
            over_value,
            over_league
        )
        over_conf = confidence_from_score(over_final)

        over_quality = 0
        if over_prob >= 80:
            over_quality += 3
        elif over_prob >= 76:
            over_quality += 2
        elif over_prob >= 72:
             over_quality += 1

        if expected_goals >= 3.60:
            over_quality += 2
        elif expected_goals >= 3.00:
            over_quality += 1

        if home_form["avg_scored"] + away_form["avg_scored"] >= 3.00:
            over_quality += 1
        if home_form["recent_avg_scored"] + away_form["recent_avg_scored"] >= 2.70:
            over_quality += 1
        if home_form["avg_conceded"] + away_form["avg_conceded"] >= 2.10:
            over_quality += 1
        if min(home_form["over25_pct"], away_form["over25_pct"]) >= 60:
            over_quality += 1
        if home_form["recent_over25"] + away_form["recent_over25"] >= 5:
            over_quality += 1
        if max(home_form["clean_sheet_pct"], away_form["clean_sheet_pct"]) <= 45:
            over_quality += 1

        print(
            "OVER QUALITY:", home, away,
            "PROB=", over_prob,
         
            "CONF=", over_conf,
            "xG=", expected_goals,
            "Q=", over_quality
        )

        over_signal = False
        if (
            over_prob >= 74
            and over_conf >= 68
            and expected_goals >= 3.20
            and over_quality >= 4
            and home_form["avg_scored"] >= 1.30
            and away_form["avg_scored"] >= 1.10
        ):
            signals.append((
                "⚽ OVER 2.5",
                over_conf,
                round(over_prob, 1)
            ))
            over_signal = True

        # ---------------------------------------------------------
        # BTTS
        # ---------------------------------------------------------
        btts_league = league_score(country, "💎 BTTS")
        btts_value = (
            home_form["recent_avg_scored"]
            + away_form["recent_avg_scored"]
        ) * 5
        btts_final = calculate_final_score(
            form_score,
            btts_prob,
            btts_value,
            btts_league
        )
        btts_conf = confidence_from_score(btts_final)

        home_btts_rate = (
            home_form["btts"] / max(1, home_form["played"])
        )
        away_btts_rate = (
            away_form["btts"] / max(1, away_form["played"])
        )

        btts_quality = 0
        if btts_prob >= 70:
            btts_quality += 2
        elif btts_prob >= 64:
            btts_quality += 1

        if expected_goals >= 3.50:
            btts_quality += 2
        elif expected_goals >= 2.80:
            btts_quality += 1

        if min(home_form["scored_pct"], away_form["scored_pct"]) >= 75:
            btts_quality += 2
        elif min(home_form["scored_pct"], away_form["scored_pct"]) >= 65:
            btts_quality += 1

        if min(
            home_form["recent_avg_scored"],
            away_form["recent_avg_scored"]
        ) >= 1.20:
            btts_quality += 1

        if min(home_btts_rate, away_btts_rate) >= 0.60:
            btts_quality += 1
        elif min(home_btts_rate, away_btts_rate) >= 0.50:
            btts_quality += 0.5

        if min(
            home_form["recent_avg_conceded"],
            away_form["recent_avg_conceded"]
        ) >= 0.80:
            btts_quality += 1

        if max(home_form["clean_sheet_pct"], away_form["clean_sheet_pct"]) <= 50:
            btts_quality += 1

        print(
            "BTTS QUALITY:", home, away,
            "PROB=", btts_prob,
            "CONF=", btts_conf,
            "xG=", expected_goals,
            "Q=", btts_quality
        )

        if (
            btts_prob >= 72
            and btts_conf >= 70
            and expected_goals >= 2.90
            and min(home_form["scored_pct"], away_form["scored_pct"]) >= 60
            and btts_quality >= 3.5
        ):
            signals.append((
                "💎 BTTS",
                btts_conf,
                round(btts_prob, 1)
            ))

        # ---------------------------------------------------------
        # TEAM OVER 1.5 GOALS
        # ---------------------------------------------------------
        home_over15_probability = (
            1
            - poisson.pmf(0, home_attack)
            - poisson.pmf(1, home_attack)
        ) * 100
        home_over15_probability = round(
            max(5, min(95, home_over15_probability)), 1
        )

        away_over15_probability = (
            1
            - poisson.pmf(0, away_attack)
            - poisson.pmf(1, away_attack)
        ) * 100
        away_over15_probability = round(
            max(5, min(95, away_over15_probability)), 1
        )

        home_over15_quality = 0
        if home_over15_probability >= 62:
            home_over15_quality += 2
        elif home_over15_probability >= 58:
            home_over15_quality += 1
        if home_form["avg_scored"] >= 1.80:
            home_over15_quality += 1
        if home_form["recent_avg_scored"] >= 1.70:
            home_over15_quality += 1
        if away_form["avg_conceded"] >= 1.30:
            home_over15_quality += 1
        if away_form["recent_avg_conceded"] >= 1.20:
            home_over15_quality += 1
        if home_form["scored_pct"] >= 75:
            home_over15_quality += 1
        if home_strength > away_strength:
            home_over15_quality += 1
        if home_edge >= 2:
            home_over15_quality += 1
        if home_form["recent_goal_diff"] >= 1:
            home_over15_quality += 1

        print(
            "HOME O1.5 QUALITY:", home, away,
            "PROB=", home_over15_probability,
            "Q=", home_over15_quality
        )

        home_over15_signal = False
        if (
            home_score >= 66
            and home_over15_probability >= 64
            and expected_goals >= 2.50
            and home_over15_quality >= 3
        ):
            signals.append((
                "🏠 HOME OVER 1.5",
                confidence_from_score(home_over15_probability),
                round(home_over15_probability, 1)
            ))
            home_over15_signal = True

        away_over15_quality = 0
        if away_over15_probability >= 62:
            away_over15_quality += 2
        elif away_over15_probability >= 58:
            away_over15_quality += 1
        if away_form["avg_scored"] >= 1.80:
            away_over15_quality += 1
        if away_form["recent_avg_scored"] >= 1.70:
            away_over15_quality += 1
        if home_form["avg_conceded"] >= 1.30:
            away_over15_quality += 1
        if home_form["recent_avg_conceded"] >= 1.20:
            away_over15_quality += 1
        if away_form["scored_pct"] >= 75:
            away_over15_quality += 1
        if away_strength > home_strength:
            away_over15_quality += 1
        if away_edge >= 2:
            away_over15_quality += 1
        if away_form["recent_goal_diff"] >= 1:
            away_over15_quality += 1

        print(
            "AWAY O1.5 QUALITY:", home, away,
            "PROB=", away_over15_probability,
            "Q=", away_over15_quality
        )

        away_over15_signal = False
        if (
            away_score >= 66
            and away_over15_probability >= 62
            and expected_goals >= 2.50
            and away_over15_quality >= 3
        ):
            signals.append((
                "✈️ AWAY OVER 1.5",
                confidence_from_score(away_over15_probability),
                round(away_over15_probability, 1)
            ))
            away_over15_signal = True

        # ---------------------------------------------------------
        # UNDER 2.5
        # ---------------------------------------------------------
        under_prob = 100 - over_prob
        under_quality = 0

        if under_prob >= 80:
            under_quality += 2
        elif under_prob >= 64:
            under_quality += 1
        if expected_goals <= 2.00:
            under_quality += 2
        elif expected_goals <= 2.30:
            under_quality += 1
        if home_form["avg_scored"] + away_form["avg_scored"] <= 2.30:
            under_quality += 1
        if home_form["recent_avg_scored"] + away_form["recent_avg_scored"] <= 2.40:
            under_quality += 1
        if home_form["avg_conceded"] + away_form["avg_conceded"] <= 2.40:
            under_quality += 1
        if max(home_form["over25_pct"], away_form["over25_pct"]) <= 50:
            under_quality += 1
        if min(home_form["clean_sheet_pct"], away_form["clean_sheet_pct"]) >= 30:
            under_quality += 1
        if (
            home_form["recent_avg_conceded"]
            +
            away_form["recent_avg_conceded"]
        ) <= 2.20:
            under_quality += 1

        print(
            "UNDER QUALITY:", home, away,
            "PROB=", under_prob,
            "xG=", expected_goals,
            "Q=", under_quality
        )

        if (
            under_prob >= 70
            and expected_goals <= 1.80
            and under_quality >= 4
            and home_form["avg_scored"] <= 1.40
            and away_form["avg_scored"] <= 1.40    
            and home_form["recent_avg_scored"] <= 1.20
            and away_form["recent_avg_scored"] <= 1.20
            and (
                home_form["avg_conceded"]
                +
                away_form["avg_conceded"]
            ) <= 2.20
        ):
            signals.append((
                "🛡 UNDER 2.5",
                confidence_from_score(under_prob),
                round(under_prob, 1)
            ))

        # ---------------------------------------------------------
        # OVER 3.5
        # ---------------------------------------------------------
        over35_prob = 0
        for h in range(8):
            for a in range(8):
                if h + a >= 4:
                    over35_prob += (
                        poisson.pmf(h, home_attack)
                        * poisson.pmf(a, away_attack)
                    )

        over35_prob = round(
            max(5, min(95, over35_prob * 100)), 1
        )

        over35_quality = 0
        if over35_prob >= 58:
            over35_quality += 2
        elif over35_prob >= 55:
            over35_quality += 1
        if expected_goals >= 4.00:
            over35_quality += 2
        elif expected_goals >= 3.50:
            over35_quality += 1
        if home_form["avg_scored"] + away_form["avg_scored"] >= 3.20:
            over35_quality += 1
        if home_form["recent_avg_scored"] + away_form["recent_avg_scored"] >= 3.20:
            over35_quality += 1
        if min(home_form["over25_pct"], away_form["over25_pct"]) >= 60:
            over35_quality += 1
        if home_form["recent_over25"] + away_form["recent_over25"] >= 5:
            over35_quality += 1
        if home_form["avg_conceded"] + away_form["avg_conceded"] >= 2.40:
            over35_quality += 1

        print(
            "OVER3.5 QUALITY:", home, away,
            "PROB=", over35_prob,
            "xG=", expected_goals,
            "Q=", over35_quality
        )

        if (
            over35_prob >= 62
            and expected_goals >= 3.4
            and over35_quality >= 4.0
        ):
            signals.append((
                "🚀 OVER 3.5",
                confidence_from_score(over35_prob),
                round(over35_prob, 1)
            ))

        print(
            "SIGNAL:",
            signals
        )

        signals = signals[:10]        
         
        print(
            "RETURN SIGNALS:", 
            home, 
            away, 
            len(signals)
        )
     
        return signals

    except Exception as e:
                           
        print(
            "PREMATCH ERROR:",
            repr(e)
        )

        return None
        
# =========================================================
# SEND PREMATCH SIGNAL
# =========================================================

def send_prematch_signal(        

    fixture_id,                  

    match_date,                 
    kickoff_time,                

    country,                     
    league,                      

    home,                        
    away,                        

    market,                       

    confidence,                  
    probability,                  
    odds_text                     

):                                

    message = f"""               
🔥 PREMATCH V4

🏆 {home} vs {away}

🗓 Date: {match_date}
🕒 Kickoff: {kickoff_time}

🌍 {country}
🏟 {league}

🔥📊 Market:
{market}🔥

🎯 Probability:
{probability}%

💰 Odds:
{odds_text}

💎 Confidence:
{confidence}%
"""                               

    sent_ok = send_telegram(message)                

    if not sent_ok:                                 
        return False                              
    try:                                           
        odd_value = float(odds_text)               
    except (ValueError, TypeError):                
        odd_value = 0.0                            

    save_signal(                  

        fixture_id,               

        country,                  
        league,                   

        home,                     
        away,                    

        market,                   

        odd_value,                       
        confidence               

    )                             
                                    
    print(                                   
        "SIGNAL SAVED:",                     
        fixture_id,                           
        market,                               
        confidence                           
    )                                        

    return True                                       

# =========================================================
# PREMATCH LOOP
# =========================================================


# =========================================================
# TIPSTER PRO FINAL - BLOOM-STYLE VALUE / QUALITY ENGINE
# =========================================================

TIPSTER_RULES = {
    # PREMATCH-only quality gate: stricter probability/confidence and price edge.
    "HOME WIN":      (76.0, 82.0, 1.35, 2.80, 4.0),
    "AWAY WIN":      (76.0, 82.0, 1.40, 3.20, 4.0),
    "OVER 2.5":      (74.0, 76.0, 1.40, 2.50, 3.0),
    "BTTS":          (72.0, 76.0, 1.40, 2.50, 3.0),
    "UNDER 2.5":     (75.0, 80.0, 1.40, 2.60, 4.0),
    "HOME OVER 1.5": (75.0, 80.0, 1.35, 2.70, 4.0),
    "AWAY OVER 1.5": (75.0, 80.0, 1.40, 3.00, 4.0),
    "OVER 3.5":      (76.0, 82.0, 1.55, 3.20, 4.0),
}

def tipster_market_key(market):
    m = str(market or "").upper()
    for key in (
        "HOME OVER 1.5", "AWAY OVER 1.5", "OVER 3.5",
        "OVER 2.5", "UNDER 2.5", "BTTS", "HOME WIN", "AWAY WIN"
    ):
        if key in m:
            return key
    return m.strip()

def tipster_price_metrics(probability, odd):
    try:
        p = float(probability)
        o = float(odd)
        if o <= 1.0:
            return -999.0, -999.0
        edge = p - (100.0 / o)
        ev = (p / 100.0) * o - 1.0
        return edge, ev
    except Exception:
        return -999.0, -999.0

def tipster_final_gate(market, probability, confidence, odd):
    try:
        p = float(probability)
        c = float(confidence)
        o = float(odd)
    except Exception:
        return False, -999.0, -999.0, "BAD_DATA"

    key = tipster_market_key(market)
    min_p, min_c, min_o, max_o, min_edge = TIPSTER_RULES.get(
        key, (74.0, 80.0, 1.40, 3.00, 2.0)
    )
    edge, ev = tipster_price_metrics(p, o)

    # PREMATCH integrity guard: only reject extreme model-vs-market gaps.
    # Smaller gaps are not enough by themselves to prove the model is wrong;
    # probability calibration must be assessed against historical results.
    if edge > 12.0:
        return False, edge, ev, "MODEL_MARKET_GAP"

    if p < min_p:
        return False, edge, ev, "LOW_PROB"
    if c < min_c:
        return False, edge, ev, "LOW_CONF"
    if o < min_o:
        return False, edge, ev, "ODD_LOW"
    if o > max_o:
        return False, edge, ev, "ODD_HIGH"
    if edge < min_edge:
        return False, edge, ev, "NO_EDGE"
    if p >= 90.0 and c < 82.0:
        return False, edge, ev, "HIGH_PROB_WEAK_SUPPORT"

    return True, edge, ev, "PASS"

def tipster_selector_score(market, probability, confidence, odd):
    ok, edge, ev, _ = tipster_final_gate(
        market, probability, confidence, odd
    )
    if not ok:
        return -1000000.0

    p = float(probability)
    c = float(confidence)
    o = float(odd)
    key = tipster_market_key(market)

    score = (
        p * 0.46
        + c * 0.32
        + max(-10.0, min(edge, 25.0)) * 0.14
        + max(-0.20, min(ev, 0.50)) * 16.0
    )

    if key in ("HOME WIN", "AWAY WIN", "OVER 2.5", "BTTS"):
        score += 1.0
    if o >= 3.0:
        score -= 2.0

    return round(score, 3)

def tipster_filter_signals(all_signals):
    passed = []
    for item in all_signals:
        try:
            probability, fixture_id, match_date, kickoff_time, country, league, home, away, market, confidence, odds_text = item

            if odds_text in (None, "", "-"):
                print("TIPSTER REJECT:", home, away, market, "NO_ODDS")
                continue

            odd = float(odds_text)
            ok, edge, ev, reason = tipster_final_gate(
                market, probability, confidence, odd
            )

            print(
                "TIPSTER GATE:", home, away, market,
                "PROB=", probability,
                "CONF=", confidence,
                "ODD=", odd,
                "EDGE=", round(edge, 2),
                "EV=", round(ev, 3),
                "RESULT=", reason
            )

            if ok:
                passed.append(item)

        except Exception as e:
            print("TIPSTER FILTER ERROR:", repr(e))

    return passed

def prematch_loop():

    print("PREMATCH SCAN START")

    matches = get_upcoming_matches()

    print(
        f"Matches found: {len(matches)}"
    )

    all_signals = []

    for match in matches:

        signals = analyze_prematch_match(
            match
        )

        if not signals:
            continue

        fixture_id = match["fixture"]["id"]

        match_odds = get_prematch_match_odds(
            fixture_id
        )

        print(
            "MATCH ODDS:",
            fixture_id,
            match_odds
        )

        if not match_odds:
            continue

        home_odd = match_odds[0]                     
        draw_odd = match_odds[1]                    
        away_odd = match_odds[2]                     
        over25_odd = match_odds[3]  
        under25_odd = match_odds[4]
        btts_odd = match_odds[5]
        home_over15_odd = match_odds[6] if len(match_odds) > 6 else None
        away_over15_odd = match_odds[7] if len(match_odds) > 7 else None
        over35_odd = match_odds[8] if len(match_odds) > 8 else None

        country = match["league"]["country"]
        league = match["league"]["name"]

        home = match["teams"]["home"]["name"]
        away = match["teams"]["away"]["name"]

        fixture_time = datetime.fromisoformat(
            match["fixture"]["date"].replace(
                "Z",
                "+00:00"
            )
        ).astimezone(TZ)

        match_date = fixture_time.strftime(
            "%d.%m.%Y"
        )

        kickoff_time = fixture_time.strftime(
            "%H:%M"
        )      
   
    
        for market, confidence, probability in signals:               

            print(                                                     
                "DEBUG SIGNAL:",                                       
                market,                                                
                confidence,                                             
                probability                                            
            )                                                          

            odds_text = "-"                                            

            if (                                                        

                "HOME WIN" in market                                    
                and                                                     
                home_odd is not None                                   

            ):                                                         

                odds_text = str(home_odd)                               

            elif (                                                      

                "AWAY WIN" in market                                   
                and                                                    
                away_odd is not None                                   

            ):                                                        

                odds_text = str(away_odd)                               

            elif (                                                      

                "BTTS" in market                                       
                and                                                    
                btts_odd is not None                                   

            ):                                                         

                odds_text = str(btts_odd)                              

            elif (                                                     

                "OVER 2.5" in market                                   
                and                                                     
                over25_odd is not None                                  

            ):                                                       

                odds_text = str(over25_odd)                            
                             
            elif (
                "UNDER 2.5" in market
                and under25_odd is not None
            ):
                odds_text = str(under25_odd)

            elif (
                "HOME OVER 1.5" in market
                and home_over15_odd is not None
            ):
                odds_text = str(home_over15_odd)

            elif (
                "AWAY OVER 1.5" in market
                and away_over15_odd is not None
            ):
                odds_text = str(away_over15_odd)

            elif (
                "OVER 3.5" in market
                and over35_odd is not None
            ):
                odds_text = str(over35_odd)

            # Never send a PREMATCH recommendation without an actual
            # API-Football bookmaker price for that exact market.
            if odds_text == "-":
                print("SKIP NO PREMATCH ODDS:", home, away, market)
                continue

            all_signals.append(                               

            (                                            

                    probability,                            
                    fixture_id,                               
                    match_date,                             
                    kickoff_time,                            
                    country,                                 
                    league,                                   
                    home,                                    
                    away,                                    
                    market,                                 
                    confidence,                              
                    odds_text                               

                )                                            

            )                                                 
   

    # TIPSTER PRO FINAL GATE
    all_signals = tipster_filter_signals(
        all_signals
    )

    all_signals.sort(                          
        reverse=True,                          
        key=lambda x: tipster_selector_score(    
            x[8],                              
            x[0],                              
            x[9],                              
            x[10]                              
        )                                     
    )                                          


    top_signals = []                        
    used_fixtures = set()                   

    for signal_item in all_signals:         

        fixture_id = signal_item[1]         

        if fixture_id in used_fixtures:     
            continue                        

        top_signals.append(                 
            signal_item                     
        )                                   

        used_fixtures.add(                  
            fixture_id                      
        )                                   

        if len(top_signals) >= 5:           
            break                           

    for (
        probability,
        fixture_id,

        match_date,
        kickoff_time,

        country,
        league,

        home,
        away,

        market,
        confidence,
        odds_text,
       
    ) in top_signals:

        key = f"{fixture_id}_{market}"

        if key in sent_prematch:

            if (
                time.time()
                -
                sent_prematch[key]
            ) < 86400:

                continue       

        print(
            market,
            confidence,
            probability
        )      

             

        sent_ok = send_prematch_signal(            

            fixture_id,

            match_date,
            kickoff_time,

            country,
            league,

            home,
            away,

            market,

            confidence,
            probability,
            odds_text,
           
        )

        if sent_ok:                                
            sent_prematch[key] = time.time()                    



# =========================================================
# LIVE HEDGE — EXPERIMENTAL TWO-LEG PAPER TRACKER
# =========================================================

def get_live_hedge_odds(fixture_id):
    """Read live total-goals Over/Under prices from API-Football's live odds feed."""
    cached = live_hedge_odds_cache.get(int(fixture_id))
    if cached and time.time() - cached[0] < 20:
        return cached[1]

    markets = {}
    try:
        response = requests.get(
            f"{BASE_URL}/odds/live",
            headers=HEADERS,
            params={"fixture": int(fixture_id)},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errors"):
            print("LIVE HEDGE ODDS API ERRORS:", fixture_id, payload.get("errors"), flush=True)

        def add_bet(bet, provider):
            if not isinstance(bet, dict):
                return
            name = _norm_market_text(bet.get("name"))
            if "goal" not in name:
                return
            if any(token in name for token in (
                "home", "away", "team", "asian", "handicap",
                "correct score", "first goal", "next goal",
                "both teams", "player",
            )):
                return

            # Restrict V1 to total-goals Over/Under markets. The exact period
            # is part of the key, so full-time and first-half lines never mix.
            if not any(token in name for token in (
                "over/under", "over under", "total goals", "goals",
            )):
                return

            if any(token in name for token in ("second half", "2nd half", "2nd-half")):
                period = "SECOND_HALF"
            elif any(token in name for token in ("first half", "1st half", "1st-half", "half time")):
                period = "FIRST_HALF"
            else:
                period = "FULL_TIME"

            for value in bet.get("values", []) or []:
                if not isinstance(value, dict):
                    continue
                label = _norm_market_text(value.get("value"))
                match = re.search(r"\b(over|under)\s*(\d+(?:\.\d+)?)\b", label)
                if match:
                    selection = match.group(1).upper()
                    try:
                        line = float(match.group(2))
                    except (TypeError, ValueError):
                        continue
                else:
                    side_match = re.fullmatch(r"(over|under)", label)
                    handicap = value.get("handicap", value.get("line"))
                    if not side_match or handicap in (None, ""):
                        continue
                    selection = side_match.group(1).upper()
                    try:
                        line = float(handicap)
                    except (TypeError, ValueError):
                        continue

                # Half-goal lines avoid push/quarter-line ambiguity.
                if line <= 0 or abs(line * 2 - round(line * 2)) > 1e-8:
                    continue
                try:
                    odd = float(value.get("odd"))
                except (TypeError, ValueError):
                    continue
                if odd <= 1.0:
                    continue

                market_key = f"{period}|{line:.1f}"
                entry = markets.setdefault(market_key, {
                    "market_name": f"{period.replace('_', ' ')} TOTAL GOALS",
                    "period": period,
                    "line": line,
                    "sides": {},
                    "provider": provider or "API-Football LIVE odds",
                })
                previous = entry["sides"].get(selection)
                if previous is None or odd > previous["odd"]:
                    entry["sides"][selection] = {
                        "odd": odd,
                        "provider": provider or "API-Football LIVE odds",
                    }

        for event in payload.get("response", []) or []:
            status = event.get("status", {}) or {}
            if status.get("blocked") or status.get("finished"):
                continue

            # API-Football commonly returns direct odds/bets arrays. Also
            # tolerate bookmaker-wrapped responses if the provider supplies them.
            for bet in event.get("odds", []) or []:
                if isinstance(bet, dict) and isinstance(bet.get("values"), list):
                    add_bet(bet, event.get("bookmaker") or "API-Football LIVE odds")
                elif isinstance(bet, dict):
                    for nested in bet.get("bets", []) or []:
                        add_bet(nested, bet.get("name") or "API-Football LIVE odds")

            for bet in event.get("bets", []) or []:
                add_bet(bet, event.get("bookmaker") or "API-Football LIVE odds")

            for bookmaker in event.get("bookmakers", []) or []:
                provider = bookmaker.get("name") or "API-Football LIVE odds"
                for bet in bookmaker.get("bets", []) or []:
                    add_bet(bet, provider)

    except Exception as e:
        print("LIVE HEDGE ODDS ERROR:", fixture_id, repr(e), flush=True)

    live_hedge_odds_cache[int(fixture_id)] = (time.time(), markets)
    return markets


def _live_hedge_score_for_period(fixture, period):
    """Return the settled goal total for the market's exact time period."""
    score = fixture.get("score") or {}
    goals = fixture.get("goals") or {}

    if period == "FULL_TIME":
        home = goals.get("home")
        away = goals.get("away")
        if home is None or away is None:
            full = score.get("fulltime") or {}
            home, away = full.get("home"), full.get("away")
    elif period == "FIRST_HALF":
        half = score.get("halftime") or {}
        home, away = half.get("home"), half.get("away")
    elif period == "SECOND_HALF":
        full = score.get("fulltime") or {}
        half = score.get("halftime") or {}
        if any(value is None for value in (
            full.get("home"), full.get("away"),
            half.get("home"), half.get("away"),
        )):
            return None
        home = int(full["home"]) - int(half["home"])
        away = int(full["away"]) - int(half["away"])
    else:
        return None

    try:
        return int(home) + int(away)
    except (TypeError, ValueError):
        return None


def _live_hedge_leg_result(selection, total_goals, line):
    if total_goals == line:
        return "PUSH"
    if selection == "OVER":
        return "WIN" if total_goals > line else "LOSS"
    return "WIN" if total_goals < line else "LOSS"


def settle_live_hedge_pairs(live_fixture_ids):
    """Settle pending/paird paper legs once the fixture is officially finished."""
    conn = sqlite3.connect("v3_ai.db", timeout=10)
    try:
        rows = conn.execute("""
            SELECT id, fixture_id, market_name, period, line,
                   home_team, away_team, first_selection, first_odd,
                   second_selection, second_odd, stake
            FROM live_hedge_pairs
            WHERE status IN ('WAITING_SECOND', 'PAIRED')
        """).fetchall()
    finally:
        conn.close()

    live_ids = {int(value) for value in live_fixture_ids}
    for row in rows:
        (
            pair_id, fixture_id, market_name, period, line,
            home_team, away_team, first_selection, first_odd,
            second_selection, second_odd, stake,
        ) = row
        fixture_id = int(fixture_id)
        if fixture_id in live_ids:
            continue

        try:
            response = requests.get(
                f"{BASE_URL}/fixtures",
                headers=HEADERS,
                params={"id": fixture_id, "timezone": "Europe/Sofia"},
                timeout=15,
            )
            response.raise_for_status()
            fixtures = (response.json().get("response") or [])
            if not fixtures:
                continue
            finished = fixtures[0]
            status = str(
                ((finished.get("fixture") or {}).get("status") or {}).get("short") or ""
            ).upper()
            if status not in ("FT", "AET", "PEN"):
                continue

            total_goals = _live_hedge_score_for_period(finished, period)
            if total_goals is None:
                print("LIVE HEDGE SETTLEMENT HOLD: missing score", fixture_id, period, flush=True)
                continue

            first_result = _live_hedge_leg_result(first_selection, total_goals, float(line))
            legs = [(first_result, float(first_odd))]
            second_result = None
            if second_selection and second_odd is not None:
                second_result = _live_hedge_leg_result(
                    second_selection, total_goals, float(line)
                )
                legs.append((second_result, float(second_odd)))

            total_return = 0.0
            for result, odd in legs:
                if result == "WIN":
                    total_return += float(stake) * odd
                elif result == "PUSH":
                    total_return += float(stake)
            net_profit = round(total_return - float(stake) * len(legs), 2)
            final_status = "SETTLED_PAIR" if len(legs) == 2 else "SETTLED_SINGLE"
            settled_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")

            conn = sqlite3.connect("v3_ai.db", timeout=10)
            try:
                conn.execute("""
                    UPDATE live_hedge_pairs
                    SET status=?, first_result=?, second_result=?,
                        net_profit=?, settled_at=?
                    WHERE id=? AND status IN ('WAITING_SECOND', 'PAIRED')
                """, (
                    final_status, first_result, second_result,
                    net_profit, settled_at, pair_id,
                ))
                conn.commit()
            finally:
                conn.close()

            sign = "+" if net_profit >= 0 else ""
            result_message = (
                f"🧪 LIVE HEDGE — РЕЗУЛТАТ\n\n"
                f"🏟 {home_team} vs {away_team}\n"
                f"📊 {market_name} {line:g}\n"
                f"⚽ Общо голове за периода: {total_goals}\n"
                f"Първи залог: {first_selection} @ {float(first_odd):.2f} — {first_result}\n"
            )
            if second_selection and second_odd is not None:
                result_message += (
                    f"Втори залог: {second_selection} @ {float(second_odd):.2f} — {second_result}\n"
                )
            result_message += (
                f"💶 Виртуален нетен резултат: {sign}{net_profit:.2f}\n"
                f"Статус: {final_status}"
            )
            send_telegram(result_message)
            print(
                "LIVE HEDGE SETTLED:",
                fixture_id, market_name, first_result, second_result,
                "NET=", net_profit, flush=True,
            )
        except Exception as e:
            print("LIVE HEDGE SETTLEMENT ERROR:", fixture_id, repr(e), flush=True)


def live_hedge_scan(matches):
    """Track independent UNDER 0.5 -> OVER 0.5 pairs in both halves."""
    if not LIVE_HEDGE_ENABLED:
        return

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    live_ids = set()
    candidates = []

    try:
        for match in matches or []:
            fixture = match.get("fixture") or {}
            fixture_id = fixture.get("id")
            if fixture_id is None:
                continue
            fixture_id = int(fixture_id)
            live_ids.add(fixture_id)

            league_data = match.get("league") or {}
            league = str(league_data.get("name") or "")
            country = str(league_data.get("country") or "")
            if blocked_league(league) or country in BAD_COUNTRIES:
                continue

            minute = int(((fixture.get("status") or {}).get("elapsed")) or 0)
            goals = match.get("goals") or {}
            home_goals = int(goals.get("home") or 0)
            away_goals = int(goals.get("away") or 0)
            score = match.get("score") or {}
            halftime = score.get("halftime") or {}
            ht_home, ht_away = halftime.get("home"), halftime.get("away")

            match_status = str((fixture.get("status") or {}).get("short") or "").upper()

            # Keep an already-open pair under observation for the entire
            # remaining duration of its exact half. Entry windows below remain
            # narrow; the second leg is not restricted to those entry windows.
            # Each half is independent; stoppage time remains in its half.
            if match_status == "1H" and 1 <= minute <= 45:
                period = "FIRST_HALF"
                entry_window = True
            elif match_status == "2H" and minute >= 46:
                period = "SECOND_HALF"
                entry_window = True
            else:
                continue

            teams = match.get("teams") or {}
            home_team = str((teams.get("home") or {}).get("name") or "Home")
            away_team = str((teams.get("away") or {}).get("name") or "Away")

            # A pending pair takes priority over all new-entry filters.
            # Look only for OVER at the stored exact line and same half, for
            # as long as that half is still in progress (including added time).
            pending_conn = sqlite3.connect("v3_ai.db", timeout=10)
            try:
                pending = pending_conn.execute("""
                    SELECT id, market_key, first_odd
                    FROM live_hedge_pairs
                    WHERE fixture_id=? AND signal_date=?
                      AND period=? AND status='WAITING_SECOND'
                    ORDER BY id LIMIT 1
                """, (fixture_id, today, period)).fetchone()
            finally:
                pending_conn.close()

            if pending:
                pair_id, pending_key, first_odd = pending
                market_data = get_live_hedge_odds(fixture_id) or {}
                pending_market = market_data.get(pending_key)
                if pending_market and pending_market.get("period") == period:
                    over_details = (pending_market.get("sides") or {}).get("OVER")
                    if over_details:
                        over_odd = float(over_details.get("odd") or 0)
                        if over_odd > LIVE_HEDGE_MIN_ODD:
                            candidates.append({
                                "kind": "SECOND",
                                "activity": 0.0,
                                "fixture_id": fixture_id,
                                "pair_id": pair_id,
                                "period": period,
                                "line": float(pending_market.get("line")),
                                "market": pending_market,
                                "over_odd": over_odd,
                                "first_odd": float(first_odd),
                                "first_selection": "UNDER",
                                "provider": str(over_details.get("provider") or pending_market.get("provider") or "API-Football LIVE odds"),
                                "minute": minute,
                                "home_goals": home_goals,
                                "away_goals": away_goals,
                                "home_team": home_team,
                                "away_team": away_team,
                            })
                continue

            # Only a new first leg must pass the low-activity entry window.
            # Do not require 0-0: a goal does not automatically mean high activity.
            if not entry_window:
                continue

            stats = get_statistics(fixture_id)
            if not isinstance(stats, list) or len(stats) < 2:
                continue
            home_stats, away_stats = stats[0], stats[1]

            # Do not treat missing core statistics as zero activity.
            def has_stat(team_stats, wanted):
                wanted = str(wanted).strip().lower()
                return any(
                    str(item.get("type") or "").strip().lower() == wanted
                    and item.get("value") not in (None, "")
                    for item in (team_stats or {}).get("statistics", [])
                    if isinstance(item, dict)
                )

            required_stats = ("Total Shots", "Shots on Goal", "Corner Kicks")
            if not all(
                has_stat(team_stats, stat_name)
                for team_stats in (home_stats, away_stats)
                for stat_name in required_stats
            ):
                print("LIVE HEDGE REJECT: incomplete core stats", fixture_id, flush=True)
                continue

            # API-Football statistics are match-cumulative. For 2H, subtract
            # the last saved 40'-45' snapshot so only second-half activity is
            # evaluated. Without a reliable halftime baseline, fail closed.
            shots_now = (
                float(extract(home_stats, "Total Shots") or 0)
                + float(extract(away_stats, "Total Shots") or 0)
            )
            shots_on_now = (
                float(extract(home_stats, "Shots on Goal") or 0)
                + float(extract(away_stats, "Shots on Goal") or 0)
            )
            home_xg = extract(home_stats, "Expected Goals")
            away_xg = extract(away_stats, "Expected Goals")
            xg_now = (
                float(home_xg) + float(away_xg)
                if home_xg not in (None, "") and away_xg not in (None, "")
                else None
            )
            corners_now = (
                float(extract(home_stats, "Corner Kicks") or 0)
                + float(extract(away_stats, "Corner Kicks") or 0)
            )
            red_cards = (
                float(extract(home_stats, "Red Cards") or 0)
                + float(extract(away_stats, "Red Cards") or 0)
            )

            if period == "SECOND_HALF":
                snapshot_conn = sqlite3.connect("v3_ai.db", timeout=10)
                try:
                    halftime_baseline = snapshot_conn.execute("""
                        SELECT shots, shots_on, xg, corners, minute
                        FROM live_match_snapshots
                        WHERE fixture_id=? AND minute BETWEEN 40 AND 45
                        ORDER BY captured_at DESC LIMIT 1
                    """, (fixture_id,)).fetchone()
                except sqlite3.Error as exc:
                    print("LIVE HEDGE 2H BASELINE ERROR:", fixture_id, repr(exc), flush=True)
                    halftime_baseline = None
                finally:
                    snapshot_conn.close()

                # Prefer the true halftime baseline. If the bot started late
                # or missed the HT poll, use the earliest saved second-half
                # snapshot at least five minutes old. Missing data is never
                # treated as zero activity.
                if not halftime_baseline or int(halftime_baseline[4] or 0) < 40:
                    fallback_conn = sqlite3.connect("v3_ai.db", timeout=10)
                    try:
                        halftime_baseline = fallback_conn.execute("""
                            SELECT shots, shots_on, xg, corners, minute
                            FROM live_match_snapshots
                            WHERE fixture_id=? AND minute BETWEEN 46 AND 65
                              AND captured_at <= ?
                            ORDER BY captured_at ASC LIMIT 1
                        """, (fixture_id, time.time() - 300)).fetchone()
                    except sqlite3.Error as exc:
                        print("LIVE HEDGE 2H FALLBACK ERROR:", fixture_id, repr(exc), flush=True)
                        halftime_baseline = None
                    finally:
                        fallback_conn.close()

                if not halftime_baseline or int(halftime_baseline[4] or 0) < 46:
                    print("LIVE HEDGE REJECT: waiting for 5-minute second-half baseline", fixture_id, flush=True)
                    continue
                total_shots = max(0.0, shots_now - float(halftime_baseline[0] or 0))
                shots_on = max(0.0, shots_on_now - float(halftime_baseline[1] or 0))
                total_corners = max(0.0, corners_now - float(halftime_baseline[3] or 0))
                total_xg = (
                    max(0.0, xg_now - float(halftime_baseline[2] or 0))
                    if xg_now is not None else None
                )
            else:
                total_shots = shots_now
                shots_on = shots_on_now
                total_corners = corners_now
                total_xg = xg_now

            if (
                total_shots > 8
                or shots_on > 2
                or (total_xg is not None and total_xg > 0.60)
                or total_corners > 5
                or red_cards > 0
            ):
                continue

            activity_score = (
                total_shots * 1.0
                + shots_on * 3.0
                + (total_xg or 0.0) * 8.0
                + total_corners * 0.5
            )

            market_data = get_live_hedge_odds(fixture_id) or {}

            conn = sqlite3.connect("v3_ai.db", timeout=10)
            try:
                pending = conn.execute("""
                    SELECT id, market_key, first_selection, first_odd,
                           second_selection, second_odd, status
                    FROM live_hedge_pairs
                    WHERE fixture_id=? AND signal_date=?
                      AND period=? AND status='WAITING_SECOND'
                    ORDER BY id LIMIT 1
                """, (fixture_id, today, period)).fetchone()

                if pending:
                    pair_id, pending_key, first_selection, first_odd, second_selection, second_odd, status = pending
                    pending_market = market_data.get(pending_key)
                    if pending_market:
                        over_details = (pending_market.get("sides") or {}).get("OVER")
                        if over_details:
                            over_odd = float(over_details.get("odd") or 0)
                            if over_odd > LIVE_HEDGE_MIN_ODD:
                                candidates.append({
                                    "kind": "SECOND",
                                    "activity": activity_score,
                                    "fixture_id": fixture_id,
                                    "pair_id": pair_id,
                                    "period": pending_market.get("period"),
                                    "line": float(pending_market.get("line")),
                                    "market": pending_market,
                                    "over_odd": over_odd,
                                    "first_odd": float(first_odd),
                                    "first_selection": first_selection,
                                    "provider": str(over_details.get("provider") or pending_market.get("provider") or "API-Football LIVE odds"),
                                    "minute": minute,
                                    "home_goals": home_goals,
                                    "away_goals": away_goals,
                                    "home_team": home_team,
                                    "away_team": away_team,
                                })
                    continue

                already_started = conn.execute("""
                    SELECT 1 FROM live_hedge_pairs
                    WHERE fixture_id=? AND signal_date=? AND period=? LIMIT 1
                """, (fixture_id, today, period)).fetchone()
                if already_started:
                    continue

                eligible_markets = []
                for candidate_key, candidate in market_data.items():
                    if candidate.get("period") != period:
                        continue
                    try:
                        candidate_line = float(candidate.get("line"))
                    except (TypeError, ValueError):
                        continue
                    if abs(candidate_line - 0.5) > 1e-8:
                        continue
                    under_details = (candidate.get("sides") or {}).get("UNDER")
                    if not under_details:
                        continue
                    under_odd = float(under_details.get("odd") or 0)
                    if under_odd <= LIVE_HEDGE_MIN_ODD:
                        continue
                    eligible_markets.append((
                        under_odd - LIVE_HEDGE_MIN_ODD,
                        abs(candidate_line - 1.5),
                        candidate_line,
                        candidate_key,
                        candidate,
                        under_details,
                    ))

                if not eligible_markets:
                    continue
                eligible_markets.sort(key=lambda item: (item[0], item[1], item[2]))
                _, _, selected_line, market_key, market, under_details = eligible_markets[0]
                under_odd = float(under_details.get("odd") or 0)

                candidates.append({
                    "kind": "FIRST",
                    "activity": activity_score,
                    "fixture_id": fixture_id,
                    "market_key": market_key,
                    "period": period,
                    "line": selected_line,
                    "market": market,
                    "under_odd": under_odd,
                    "provider": str(under_details.get("provider") or market.get("provider") or "API-Football LIVE odds"),
                    "minute": minute,
                    "home_goals": home_goals,
                    "away_goals": away_goals,
                    "home_team": home_team,
                    "away_team": away_team,
                    "country": country,
                    "league": league,
                })
            finally:
                conn.close()

        candidates.sort(key=lambda item: (item["activity"], item["fixture_id"]))
        sent_this_scan = 0
        for item in candidates:
            if sent_this_scan >= 3:
                break

            fixture_id = item["fixture_id"]
            market = item["market"]
            period_label = "ПЪРВО ПОЛУВРЕМЕ" if item["period"] == "FIRST_HALF" else "ВТОРО ПОЛУВРЕМЕ"
            if item["kind"] == "FIRST":
                odd = item["under_odd"]
                message = (
                    f"🧪 LIVE HEDGE — ПЪРВИ СИГНАЛ\\n\\n"
                    f"🏟 {item['home_team']} vs {item['away_team']}\\n"
                    f"🌍 {item['country']} | {item['league']}\\n"
                    f"⏱ Минута: {item['minute']} | {period_label}\\n"
                    f"📊 UNDER {item['line']:g} ГОЛА — {period_label}\\n"
                    f"🎯 Първи залог: UNDER @ {odd:.2f}\\n"
                    f"💶 Виртуална сума: {LIVE_HEDGE_STAKE:.2f}\\n"
                    f"🔎 Чакаме OVER {item['line']:g} за същата линия и полувреме при коефициент > {LIVE_HEDGE_MIN_ODD:.2f}\\n"
                    f"📉 Ниска активност за полувремето: {item['activity']:.1f}\\n"
                    f"📡 Източник: {item['provider']}\\n"
                    f"ℹ️ Експериментален сигнал, не гаранция за печалба."
                )
                if not send_telegram(message):
                    continue
                sent_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
                conn = sqlite3.connect("v3_ai.db", timeout=10)
                try:
                    conn.execute("""
                        INSERT OR IGNORE INTO live_hedge_pairs
                            (fixture_id, signal_date, market_key, market_name,
                             period, line, home_team, away_team, country, league,
                             first_selection, first_odd, first_minute,
                             first_home_goals, first_away_goals, stake, provider,
                             status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                'UNDER', ?, ?, ?, ?, ?, ?, 'WAITING_SECOND', ?)
                    """, (
                        fixture_id, today, item["market_key"],
                        f"{period_label} TOTAL GOALS", item["period"],
                        item["line"], item["home_team"], item["away_team"], item["country"],
                        item["league"], odd, item["minute"],
                        item["home_goals"],
                        item["away_goals"],
                        LIVE_HEDGE_STAKE, item["provider"], sent_at,
                    ))
                    conn.commit()
                finally:
                    conn.close()
                sent_this_scan += 1
                print("LIVE HEDGE UNDER SENT:", fixture_id, item["period"], item["line"], odd, flush=True)

            else:
                first_odd = item["first_odd"]
                second_odd = item["over_odd"]
                stake = LIVE_HEDGE_STAKE
                first_net = round(stake * first_odd - 2 * stake, 2)
                second_net = round(stake * second_odd - 2 * stake, 2)
                message = (
                    f"🧪 LIVE HEDGE — ВТОРИ СИГНАЛ\\n\\n"
                    f"🏟 {item['home_team']} vs {item['away_team']}\\n"
                    f"📊 OVER {item['line']:g} — {period_label}\\n"
                    f"1️⃣ Първи: UNDER @ {first_odd:.2f}\\n"
                    f"2️⃣ Втори: OVER @ {second_odd:.2f}\\n"
                    f"⏱ Минута: {item['minute']}\\n"
                    f"💶 Виртуален залог на всеки: {stake:.2f}\\n"
                    f"📈 Ако спечели първият: {first_net:+.2f}\\n"
                    f"📈 Ако спечели вторият: {second_net:+.2f}\\n"
                    f"📡 Източник: {item['provider']}\\n"
                    f"ℹ️ Теоретична сметка; резултатът се отчита след официалното уреждане."
                )
                if not send_telegram(message):
                    continue
                paired_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
                conn = sqlite3.connect("v3_ai.db", timeout=10)
                try:
                    conn.execute("""
                        UPDATE live_hedge_pairs
                        SET second_selection='OVER', second_odd=?, second_minute=?,
                            second_home_goals=?, second_away_goals=?,
                            status='PAIRED', paired_at=?
                        WHERE id=? AND status='WAITING_SECOND'
                    """, (
                        second_odd, item["minute"],
                        item["home_goals"],
                        item["away_goals"],
                        paired_at, item["pair_id"],
                    ))
                    conn.commit()
                finally:
                    conn.close()
                sent_this_scan += 1
                print("LIVE HEDGE OVER SENT:", fixture_id, item["period"], item["line"], second_odd, flush=True)

        settle_live_hedge_pairs(live_ids)
    except Exception as e:
        print("LIVE HEDGE SCAN ERROR:", repr(e), flush=True)


# =========================================================
# LIVE LOOP
# =========================================================

def live_loop():
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")

    conn = sqlite3.connect("v3_ai.db")
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM live_signal_log_multi WHERE signal_date = ?",
        (today,),
    )
    sent_today = int(cur.fetchone()[0] or 0)
    cur.execute(
        "SELECT fixture_id, market FROM live_signal_log_multi WHERE signal_date = ?",
        (today,),
    )
    sent_rows = cur.fetchall()
    already_sent = {(int(row[0]), str(row[1])) for row in sent_rows}
    # One LIVE signal maximum per match per Sofia calendar day.
    sent_fixtures = {int(row[0]) for row in sent_rows}
    conn.close()

    matches = get_live_matches()
    try:
        live_hedge_scan(matches)
    except Exception:
        logging.exception("LIVE HEDGE WORKER ERROR")
    print(
        f"LIVE SCAN | matches={len(matches)} | sent_today={sent_today} "
        "| rolling_window=15m | prematch=OFF",
        flush=True,
    )

    candidates = []
    for match in matches:
        fixture_id = int(match["fixture"]["id"])
        signals = analyze_live_match(match) or []
        for signal in signals:
            if not isinstance(signal, (tuple, list)) or len(signal) < 4:
                continue
            market = str(signal[0])
            is_red_card_signal = len(signal) > 4 and signal[4] == "RED_CARD_ADVANTAGE"
            if (fixture_id, market) in already_sent or (
                fixture_id in sent_fixtures and not is_red_card_signal
            ):
                continue

            confidence = float(signal[1] or 0.0)
            probability = float(signal[3] or 0.0)
            quality_score = probability * 0.60 + confidence * 0.40

            # The analyzer has already applied the market-specific fifteen-minute
            # gates. This is a final common quality floor, not a daily quota.
            if (
                quality_score < 84.0
                or probability < 84.0
                or confidence < 84.0
            ):
                print(
                    "LIVE QUALITY REJECT:",
                    match["teams"]["home"]["name"], "vs",
                    match["teams"]["away"]["name"], market,
                    f"quality={quality_score:.1f}",
                    f"probability={probability:.1f}",
                    flush=True,
                )
                continue

            candidates.append(
                (quality_score, probability, confidence, match, signal)
            )
            # Prevent duplicate candidates for the same market in this scan.
            already_sent.add((fixture_id, market))

    candidates.sort(
        key=lambda item: (
            1 if len(item[4]) > 4 and item[4][4] == "RED_CARD_ADVANTAGE" else 0,
            item[0], item[1], item[2],
        ),
        reverse=True,
    )

    # If multiple markets qualify in one fixture during the same scan,
    # retain only its strongest candidate to avoid clustered/duplicate tips.
    best_by_fixture = {}
    for item in candidates:
        candidate_fixture_id = int(item[3]["fixture"]["id"])
        if candidate_fixture_id not in best_by_fixture:
            best_by_fixture[candidate_fixture_id] = item
    candidates = list(best_by_fixture.values())

    for quality_score, probability, confidence, match, signal in candidates:
        fixture_id = int(match["fixture"]["id"])
        home = match["teams"]["home"]["name"]
        away = match["teams"]["away"]["name"]
        country = match["league"].get("country", "")
        league = match["league"].get("name", "")
        minute = signal[2]
        home_goals = match["goals"].get("home") or 0
        away_goals = match["goals"].get("away") or 0
        market = str(signal[0])

        message = f"""🔥 LIVE SIGNAL

🏆 {home} vs {away}

🌍 {country}
🏟 {league}

📊 Score:
{home_goals} - {away_goals}

⏱ Minute: {minute}

🔥{market}🔥

💰 Odds:
N/A (LIVE odds not used)

🎯 Rule score:
{probability}/90

ℹ️ Rule-based score, not a calibrated probability.

📈 Activity window: last 15 minutes (last 5m confirmed)
"""

        sent_ok = send_telegram(message)
        if not sent_ok:
            continue

        if len(signal) > 4 and signal[4] == "RED_CARD_ADVANTAGE":
            watch_conn = sqlite3.connect("v3_ai.db", timeout=10)
            try:
                watch_conn.execute(
                    "UPDATE red_card_advantage_watch SET sent=1 WHERE fixture_id=?",
                    (fixture_id,),
                )
                watch_conn.commit()
            finally:
                watch_conn.close()

        sent_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect("v3_ai.db")
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT OR IGNORE INTO live_signal_log_multi
                    (
                        fixture_id, market, signal_date, sent_at,
                        minute, home_goals_at_signal, away_goals_at_signal,
                        rule_score
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fixture_id, market, today, sent_at,
                    int(minute or 0), int(home_goals), int(away_goals),
                    float(probability),
                ),
            )
            conn.commit()
            if cur.rowcount == 1:
                sent_today += 1
                sent_fixtures.add(fixture_id)
                print(
                    "LIVE SIGNAL SENT:",
                    home, "vs", away, market,
                    f"quality={quality_score:.1f}",
                    f"daily_count={sent_today}",
                    flush=True,
                )
        finally:
            conn.close()

def _live_worker_loop():
    """Run LIVE independently on a fixed 60-second start-to-start cadence."""
    print(f"LIVE WORKER STARTED | interval={LIVE_SCAN_INTERVAL}s", flush=True)
    while True:
        scan_started = time.time()
        try:
            live_loop()
        except Exception:
            logging.exception("LIVE WORKER ERROR")

        elapsed = time.time() - scan_started
        time.sleep(max(0.0, LIVE_SCAN_INTERVAL - elapsed))


def _prematch_worker_loop():
    """Run PREMATCH independently on its configured hourly cadence."""
    print(
        f"PREMATCH WORKER STARTED | interval={PREMATCH_SCAN_INTERVAL}s",
        flush=True,
    )
    while True:
        scan_started = time.time()
        try:
            prematch_loop()
        except Exception:
            logging.exception("PREMATCH WORKER ERROR")

        elapsed = time.time() - scan_started
        time.sleep(max(0.0, PREMATCH_SCAN_INTERVAL - elapsed))


if __name__ == "__main__":
    print(
        f"MAIN V3 | LIVE ONLY ({LIVE_SCAN_INTERVAL}s) | PREMATCH OFF",
        flush=True,
    )
    init_database()

    live_worker = threading.Thread(
        target=_live_worker_loop,
        name="live-scanner-worker",
        daemon=True,
    )
    live_worker.start()

    # PREMATCH functions and settings remain in the file, but no
    # PREMATCH worker is started. Only LIVE scanning runs.
    while True:
        time.sleep(3600)
