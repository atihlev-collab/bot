"""Rolling live-match dynamics ported from main-v4.

Snapshots are persisted locally. The evaluator uses a baseline nearest to ten minutes before the current scan.
No cumulative-from-kickoff statistic is used to qualify a LIVE signal.
"""
import math
import os
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = os.getenv("BOT_MATCH_DYNAMICS_DB", "v3_ai.db")
SNAPSHOT_INTERVAL_SECONDS = 45
DYNAMICS_WINDOW_SECONDS = 1200
MIN_DYNAMICS_AGE_SECONDS = 600
LAST5_WINDOW_MIN_SECONDS = 150
LAST5_WINDOW_MAX_SECONDS = 480


def _num(value):
    try:
        if value is None:
            return 0.0
        if isinstance(value, str):
            value = value.replace("%", "").strip()
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _total(stats, *keys):
    home = stats.get("home") or {}
    away = stats.get("away") or {}
    total = 0.0
    for side in (home, away):
        for key in keys:
            if key in side and side.get(key) is not None:
                total += _num(side.get(key))
                break
    return total


@contextmanager
def _database():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS live_match_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER NOT NULL,
            captured_at REAL NOT NULL,
            minute INTEGER NOT NULL,
            home_goals INTEGER NOT NULL DEFAULT 0,
            away_goals INTEGER NOT NULL DEFAULT 0,
            shots REAL NOT NULL DEFAULT 0,
            shots_on REAL NOT NULL DEFAULT 0,
            dangerous REAL NOT NULL DEFAULT 0,
            xg REAL NOT NULL DEFAULT 0,
            corners REAL NOT NULL DEFAULT 0,
            fouls REAL NOT NULL DEFAULT 0,
            yellow REAL NOT NULL DEFAULT 0,
            red REAL NOT NULL DEFAULT 0,
            home_shots REAL NOT NULL DEFAULT 0,
            away_shots REAL NOT NULL DEFAULT 0,
            home_shots_on REAL NOT NULL DEFAULT 0,
            away_shots_on REAL NOT NULL DEFAULT 0,
            home_dangerous REAL NOT NULL DEFAULT 0,
            away_dangerous REAL NOT NULL DEFAULT 0,
            home_xg REAL NOT NULL DEFAULT 0,
            away_xg REAL NOT NULL DEFAULT 0,
            home_corners REAL NOT NULL DEFAULT 0,
            away_corners REAL NOT NULL DEFAULT 0,
            home_fouls REAL NOT NULL DEFAULT 0,
            away_fouls REAL NOT NULL DEFAULT 0,
            home_yellow REAL NOT NULL DEFAULT 0,
            away_yellow REAL NOT NULL DEFAULT 0,
            home_red REAL NOT NULL DEFAULT 0,
            away_red REAL NOT NULL DEFAULT 0,
            home_dangerous_valid INTEGER NOT NULL DEFAULT 0,
            away_dangerous_valid INTEGER NOT NULL DEFAULT 0,
            home_xg_valid INTEGER NOT NULL DEFAULT 0,
            away_xg_valid INTEGER NOT NULL DEFAULT 0,
            home_fouls_valid INTEGER NOT NULL DEFAULT 0,
            away_fouls_valid INTEGER NOT NULL DEFAULT 0,
            home_yellow_valid INTEGER NOT NULL DEFAULT 0,
            away_yellow_valid INTEGER NOT NULL DEFAULT 0,
            home_red_valid INTEGER NOT NULL DEFAULT 0,
            away_red_valid INTEGER NOT NULL DEFAULT 0
        )
    """)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(live_match_snapshots)")}
    for column in (
        "home_shots", "away_shots", "home_shots_on", "away_shots_on",
        "home_dangerous", "away_dangerous", "home_xg", "away_xg",
        "home_corners", "away_corners", "home_fouls", "away_fouls",
        "home_yellow", "away_yellow", "home_red", "away_red",
        "home_dangerous_valid", "away_dangerous_valid",
        "home_xg_valid", "away_xg_valid",
        "home_fouls_valid", "away_fouls_valid",
        "home_yellow_valid", "away_yellow_valid",
        "home_red_valid", "away_red_valid",
    ):
        if column not in existing:
            conn.execute(
                f"ALTER TABLE live_match_snapshots ADD COLUMN {column} REAL NOT NULL DEFAULT 0"
            )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_live_snapshots_fixture_time
        ON live_match_snapshots(fixture_id, captured_at)
    """)
    return conn


def record_live_snapshot(fixture_id, minute, stats, home_goals=0, away_goals=0, now=None):
    """Persist one cumulative-stat snapshot at most once per minute per fixture."""
    if not fixture_id or not isinstance(stats, dict):
        return
    now = float(now if now is not None else time.time())
    row = (
        int(fixture_id), now, int(_num(minute)), int(_num(home_goals)),
        int(_num(away_goals)),
        _total(stats, "total shots"),
        _total(stats, "shots on goal"),
        _total(stats, "dangerous attacks"),
        _total(stats, "expected goals"),
        _total(stats, "corner kicks"),
        _total(stats, "fouls", "total fouls"),
        _total(stats, "yellow cards", "yellow card"),
        _total(stats, "red cards"),
        _num((stats.get("home") or {}).get("total shots")),
        _num((stats.get("away") or {}).get("total shots")),
        _num((stats.get("home") or {}).get("shots on goal")),
        _num((stats.get("away") or {}).get("shots on goal")),
        _num((stats.get("home") or {}).get("dangerous attacks")),
        _num((stats.get("away") or {}).get("dangerous attacks")),
        _num((stats.get("home") or {}).get("expected goals")),
        _num((stats.get("away") or {}).get("expected goals")),
        _num((stats.get("home") or {}).get("corner kicks")),
        _num((stats.get("away") or {}).get("corner kicks")),
        _num((stats.get("home") or {}).get("fouls")),
        _num((stats.get("away") or {}).get("fouls")),
        _num((stats.get("home") or {}).get("yellow cards")),
        _num((stats.get("away") or {}).get("yellow cards")),
        _num((stats.get("home") or {}).get("red cards")),
        _num((stats.get("away") or {}).get("red cards")),
        int((stats.get("home") or {}).get("dangerous attacks") is not None),
        int((stats.get("away") or {}).get("dangerous attacks") is not None),
        int((stats.get("home") or {}).get("expected goals") is not None),
        int((stats.get("away") or {}).get("expected goals") is not None),
        int((stats.get("home") or {}).get("fouls") is not None),
        int((stats.get("away") or {}).get("fouls") is not None),
        int((stats.get("home") or {}).get("yellow cards") is not None),
        int((stats.get("away") or {}).get("yellow cards") is not None),
        int((stats.get("home") or {}).get("red cards") is not None),
        int((stats.get("away") or {}).get("red cards") is not None),
    )
    try:
        with _database() as conn:
            latest = conn.execute(
                "SELECT captured_at, minute, home_goals, away_goals FROM live_match_snapshots "
                "WHERE fixture_id=? ORDER BY captured_at DESC LIMIT 1",
                (int(fixture_id),),
            ).fetchone()
            # De-duplicate rapid identical polls, but retain changed match states.
            if latest:
                latest_at, latest_minute, latest_home, latest_away = latest
                same_match_state = (
                    int(minute) == int(latest_minute)
                    and int(home_goals) == int(latest_home)
                    and int(away_goals) == int(latest_away)
                )
                if same_match_state and now - float(latest_at) < SNAPSHOT_INTERVAL_SECONDS:
                    return
            conn.execute("""
                INSERT INTO live_match_snapshots (
                    fixture_id,captured_at,minute,home_goals,away_goals,
                    shots,shots_on,dangerous,xg,corners,fouls,yellow,red,
                    home_shots,away_shots,home_shots_on,away_shots_on,
                    home_dangerous,away_dangerous,home_xg,away_xg,
                    home_corners,away_corners,home_fouls,away_fouls,
                    home_yellow,away_yellow,home_red,away_red,
                    home_dangerous_valid,away_dangerous_valid,
                    home_xg_valid,away_xg_valid,
                    home_fouls_valid,away_fouls_valid,
                    home_yellow_valid,away_yellow_valid,
                    home_red_valid,away_red_valid
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, row)
            conn.execute(
                "DELETE FROM live_match_snapshots WHERE captured_at < ?",
                (now - 7 * 86400,),
            )
    except sqlite3.Error as exc:
        print("LIVE DYNAMICS SNAPSHOT ERROR:", fixture_id, repr(exc), flush=True)


def evaluate_match_dynamics(fixture_id, minute, stats, home_goals=0, away_goals=0, now=None):
    """Return 15-minute rolling deltas, last-five-minute confirmation, and goal estimates."""
    now = float(now if now is not None else time.time())
    current = {
        "shots": _total(stats, "total shots"),
        "shots_on": _total(stats, "shots on goal"),
        "dangerous": _total(stats, "dangerous attacks"),
        "xg": _total(stats, "expected goals"),
        "corners": _total(stats, "corner kicks"),
        "fouls": _total(stats, "fouls", "total fouls"),
        "yellow": _total(stats, "yellow cards", "yellow card"),
        "red": _total(stats, "red cards"),
    }
    result = {
        "ready": False,
        "window_minutes": 0.0,
        "deltas": {key: 0.0 for key in current},
        "attack_index": 0.0,
        "cooling": False,
        "score_changed_in_window": False,
        "goal_lambda": None,
        "no_more_goals": None,
        "one_or_more_goals": None,
        "two_or_more_goals": None,
        "card_pressure": 0.0,
        "corner_pressure": 0.0,
        "home_deltas": {},
        "away_deltas": {},
        "home_dangerous_valid": False,
        "away_dangerous_valid": False,
        "home_xg_valid": False,
        "away_xg_valid": False,
        "home_attack_index": 0.0,
        "away_attack_index": 0.0,
        "last5_ready": False,
        "last5_window_minutes": 0.0,
        "last5_deltas": {},
        "last5_home_deltas": {},
        "last5_away_deltas": {},
        "snapshot_count": 0,
        "oldest_snapshot_age_minutes": 0.0,
        "latest_snapshot_age_minutes": 0.0,
    }
    if not fixture_id:
        return result

    try:
        with _database() as conn:
            snapshot_health = conn.execute(
                "SELECT COUNT(*), MIN(captured_at), MAX(captured_at) "
                "FROM live_match_snapshots WHERE fixture_id=?",
                (int(fixture_id),),
            ).fetchone()
            if snapshot_health:
                result["snapshot_count"] = int(snapshot_health[0] or 0)
                if snapshot_health[1] is not None:
                    result["oldest_snapshot_age_minutes"] = round(
                        max(0.0, now - float(snapshot_health[1])) / 60.0, 2
                    )
                if snapshot_health[2] is not None:
                    result["latest_snapshot_age_minutes"] = round(
                        max(0.0, now - float(snapshot_health[2])) / 60.0, 2
                    )
            baseline = conn.execute("""
                SELECT captured_at, home_goals, away_goals, shots, shots_on, dangerous, xg,
                       corners, fouls, yellow, red,
                       home_shots,away_shots,home_shots_on,away_shots_on,
                       home_dangerous,away_dangerous,home_xg,away_xg,
                       home_corners,away_corners,home_fouls,away_fouls,
                       home_yellow,away_yellow,home_red,away_red,
                       home_dangerous_valid,away_dangerous_valid,
                       home_xg_valid,away_xg_valid,
                       home_fouls_valid,away_fouls_valid,
                       home_yellow_valid,away_yellow_valid,
                       home_red_valid,away_red_valid,
                       home_dangerous_valid,away_dangerous_valid,
                       home_xg_valid,away_xg_valid,
                       home_fouls_valid,away_fouls_valid,
                       home_yellow_valid,away_yellow_valid,
                       home_red_valid,away_red_valid
                FROM live_match_snapshots
                WHERE fixture_id=? AND captured_at<=? AND captured_at>=?
                ORDER BY ABS(captured_at - ?) ASC LIMIT 1
            """, (
                int(fixture_id),
                now - MIN_DYNAMICS_AGE_SECONDS,
                now - DYNAMICS_WINDOW_SECONDS,
                now - 900.0,
            )).fetchone()
            baseline_5m = conn.execute("""
                SELECT captured_at, home_goals, away_goals, shots, shots_on, dangerous, xg,
                       corners, fouls, yellow, red,
                       home_shots,away_shots,home_shots_on,away_shots_on,
                       home_dangerous,away_dangerous,home_xg,away_xg,
                       home_corners,away_corners,home_fouls,away_fouls,
                       home_yellow,away_yellow,home_red,away_red
                FROM live_match_snapshots
                WHERE fixture_id=? AND captured_at<=? AND captured_at>=?
                ORDER BY ABS(captured_at - ?) ASC LIMIT 1
            """, (
                int(fixture_id),
                now - LAST5_WINDOW_MIN_SECONDS,
                now - LAST5_WINDOW_MAX_SECONDS,
                now - 300.0,
            )).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return result

    if not baseline:
        return result

    # Optional provider stats are usable only when present now and at the
    # selected 15-minute baseline. A missing field must never masquerade as 0.
    result["home_dangerous_valid"] = (
        (stats.get("home") or {}).get("dangerous attacks") is not None
        and bool(baseline[27])
    )
    result["away_dangerous_valid"] = (
        (stats.get("away") or {}).get("dangerous attacks") is not None
        and bool(baseline[28])
    )
    result["home_xg_valid"] = (
        (stats.get("home") or {}).get("expected goals") is not None
        and bool(baseline[29])
    )
    result["away_xg_valid"] = (
        (stats.get("away") or {}).get("expected goals") is not None
        and bool(baseline[30])
    )

    age = max(1.0, now - float(baseline[0]))
    if age < MIN_DYNAMICS_AGE_SECONDS:
        return result
    window_minutes = age / 60.0
    result["score_changed_in_window"] = (
        int(_num(home_goals)) != int(_num(baseline[1]))
        or int(_num(away_goals)) != int(_num(baseline[2]))
    )
    old_keys = ("shots", "shots_on", "dangerous", "xg", "corners", "fouls", "yellow", "red")
    deltas = {
        key: max(0.0, current[key] - _num(baseline[index + 3]))
        for index, key in enumerate(old_keys)
    }
    result["ready"] = True
    result["window_minutes"] = round(window_minutes, 2)
    result["deltas"] = {key: round(value, 2) for key, value in deltas.items()}

    team_keys = ("shots", "shots_on", "dangerous", "xg", "corners", "fouls", "yellow", "red")
    home_columns = ("home_shots", "home_shots_on", "home_dangerous", "home_xg",
                    "home_corners", "home_fouls", "home_yellow", "home_red")
    away_columns = ("away_shots", "away_shots_on", "away_dangerous", "away_xg",
                    "away_corners", "away_fouls", "away_yellow", "away_red")
    team_current = {
        "home": {
            "shots": _num((stats.get("home") or {}).get("total shots")),
            "shots_on": _num((stats.get("home") or {}).get("shots on goal")),
            "dangerous": _num((stats.get("home") or {}).get("dangerous attacks")),
            "xg": _num((stats.get("home") or {}).get("expected goals")),
            "corners": _num((stats.get("home") or {}).get("corner kicks")),
            "fouls": _num((stats.get("home") or {}).get("fouls")),
            "yellow": _num((stats.get("home") or {}).get("yellow cards")),
            "red": _num((stats.get("home") or {}).get("red cards")),
        },
        "away": {
            "shots": _num((stats.get("away") or {}).get("total shots")),
            "shots_on": _num((stats.get("away") or {}).get("shots on goal")),
            "dangerous": _num((stats.get("away") or {}).get("dangerous attacks")),
            "xg": _num((stats.get("away") or {}).get("expected goals")),
            "corners": _num((stats.get("away") or {}).get("corner kicks")),
            "fouls": _num((stats.get("away") or {}).get("fouls")),
            "yellow": _num((stats.get("away") or {}).get("yellow cards")),
            "red": _num((stats.get("away") or {}).get("red cards")),
        },
    }
    home_baseline_indices = (11, 13, 15, 17, 19, 21, 23, 25)
    away_baseline_indices = (12, 14, 16, 18, 20, 22, 24, 26)
    home_deltas = {
        key: max(0.0, team_current["home"][key] - _num(baseline[home_baseline_indices[i]]))
        for i, key in enumerate(team_keys)
    }
    away_deltas = {
        key: max(0.0, team_current["away"][key] - _num(baseline[away_baseline_indices[i]]))
        for i, key in enumerate(team_keys)
    }
    result["home_deltas"] = {key: round(value, 2) for key, value in home_deltas.items()}
    result["away_deltas"] = {key: round(value, 2) for key, value in away_deltas.items()}

    # Independent last-five-minute confirmation prevents an old burst of
    # pressure inside the 15-minute window from triggering a fresh signal.
    if baseline_5m:
        last5_age = max(1.0, now - float(baseline_5m[0]))
        # Allow normal scan/API timing jitter around the five-minute target.
        # Deltas are normalized to a five-minute equivalent so existing market
        # thresholds remain comparable when the selected snapshot is 3.5–6.5m old.
        if LAST5_WINDOW_MIN_SECONDS <= last5_age <= LAST5_WINDOW_MAX_SECONDS:
            scale_5m = 300.0 / last5_age
            last5_deltas = {
                key: max(0.0, current[key] - _num(baseline_5m[index + 3])) * scale_5m
                for index, key in enumerate(old_keys)
            }
            last5_home_deltas = {
                key: max(0.0, team_current["home"][key] - _num(baseline_5m[home_baseline_indices[i]])) * scale_5m
                for i, key in enumerate(team_keys)
            }
            last5_away_deltas = {
                key: max(0.0, team_current["away"][key] - _num(baseline_5m[away_baseline_indices[i]])) * scale_5m
                for i, key in enumerate(team_keys)
            }
            result["last5_ready"] = True
            result["last5_window_minutes"] = 5.0
            result["last5_sample_age_minutes"] = round(last5_age / 60.0, 2)
            result["last5_deltas"] = {key: round(value, 2) for key, value in last5_deltas.items()}
            result["last5_home_deltas"] = {key: round(value, 2) for key, value in last5_home_deltas.items()}
            result["last5_away_deltas"] = {key: round(value, 2) for key, value in last5_away_deltas.items()}

    def _team_attack(values):
        raw = (
            values["shots"] * 5.0 + values["shots_on"] * 15.0
            + values["dangerous"] * 0.30 + values["xg"] * 35.0
            + values["corners"] * 8.0
        )
        return round(min(100.0, raw * (5.0 / max(2.0, window_minutes))), 1)

    result["home_attack_index"] = _team_attack(home_deltas)
    result["away_attack_index"] = _team_attack(away_deltas)

    attack_index = (
        deltas["shots"] * 5.0
        + deltas["shots_on"] * 15.0
        + deltas["dangerous"] * 0.30
        + deltas["xg"] * 35.0
        + deltas["corners"] * 8.0
    )
    attack_index = min(100.0, attack_index * (5.0 / max(2.0, window_minutes)))
    result["attack_index"] = round(attack_index, 1)
    # A quiet-match/UNDER signal is allowed only when dangerous-attacks and
    # xG were genuinely supplied for both teams now and at the 15m baseline.
    optional_stats_valid = (
        (stats.get("home") or {}).get("dangerous attacks") is not None
        and (stats.get("away") or {}).get("dangerous attacks") is not None
        and (stats.get("home") or {}).get("expected goals") is not None
        and (stats.get("away") or {}).get("expected goals") is not None
        and all(bool(baseline[index]) for index in (27, 28, 29, 30))
    )
    result["cooling"] = (
        optional_stats_valid
        and deltas["shots"] <= 1
        and deltas["shots_on"] == 0
        and deltas["dangerous"] < 5
        and deltas["xg"] < 0.03
    )

    elapsed = max(10.0, min(float(minute or 0), 95.0))
    remaining = max(0.0, 95.0 - elapsed)
    observed_xg = current["xg"]
    if observed_xg <= 0:
        observed_xg = current["shots_on"] * 0.11 + current["shots"] * 0.025
    baseline_rate = observed_xg / elapsed

    recent_xg_proxy = deltas["xg"]
    if recent_xg_proxy <= 0.005:
        recent_xg_proxy = deltas["shots_on"] * 0.11 + deltas["shots"] * 0.025
    recent_rate = recent_xg_proxy / max(1.0, window_minutes * 60.0)

    rate = baseline_rate * 0.65 + recent_rate * 0.35
    if result["cooling"]:
        rate *= 0.68
    elif attack_index >= 35:
        rate *= 1.12
    rate = max(0.0, min(0.08, rate))
    lam = min(5.0, rate * remaining * 0.78)
    p0 = math.exp(-lam) * 100.0
    p1 = (1.0 - math.exp(-lam)) * 100.0
    p2 = (1.0 - math.exp(-lam) * (1.0 + lam)) * 100.0
    result["goal_lambda"] = round(lam, 3)
    result["no_more_goals"] = round(max(0.0, min(90.0, p0)), 1)
    result["one_or_more_goals"] = round(max(0.0, min(100.0, p1)), 1)
    result["two_or_more_goals"] = round(max(0.0, min(100.0, p2)), 1)

    result["card_pressure"] = round(min(
        100.0,
        deltas["fouls"] * 7.0
        + deltas["yellow"] * 28.0
        + deltas["red"] * 45.0
        + (12.0 if deltas["fouls"] >= 5 and abs(deltas["yellow"]) > 0 else 0.0),
    ), 1)
    result["corner_pressure"] = round(min(
        100.0,
        deltas["corners"] * 32.0
        + deltas["shots"] * 2.0
        + deltas["dangerous"] * 0.12
        + deltas["shots_on"] * 8.0,
    ), 1)
    return result
