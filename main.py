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
        # Snapshot windows are selected around their target times. Accept a
        # wider edge tolerance here so a small provider/scan jitter cannot
        # deadlock every market after a rolling sample becomes available.
        if (
            dynamics.get("ready") is not True
            or window_minutes < 10.0
            or window_minutes > 20.0
            or dynamics.get("last5_ready") is not True
            or last5_window < 2.5
            or last5_window > 8.0
        ):
            print(
                f"LIVE HOLD | fixture={fixture_id} | minute={minute} | "
                f"reason=need_15m_window_and_5m_confirmation | "
                f"window={window_minutes:.1f}m | last5={last5_window:.1f}m | "
                f"snapshots={dynamics.get('snapshot_count', 0)} | "
                f"oldest_age={dynamics.get('oldest_snapshot_age_minutes', 0.0)}m | "
                f"latest_age={dynamics.get('latest_snapshot_age_minutes', 0.0)}m",
                flush=True,
            )
            return [red_card_signal] if red_card_signal else []

        home = dynamics.get("home_deltas") or {}
        away = dynamics.get("away_deltas") or {}
        required = ("shots", "shots_on", "dangerous", "xg", "corners", "fouls", "yellow", "red")
        if any(key not in home or key not in away for key in required):
            print(f"LIVE HOLD | fixture={fixture_id} | reason=missing rolling deltas", flush=True)
            return []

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
            return []
        h5 = {key: _v(last5_home, key) for key in required}
        a5 = {key: _v(last5_away, key) for key in required}