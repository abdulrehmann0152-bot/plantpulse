"""One line per equipment: the status of the whole fleet, with the reason, and a warning when the data are old (pure functions)."""
import pandas as pd

from . import heat_exchanger as hx
from . import hx_health, pump_health
from . import monitor as mon

RANK = {"critical": 0, "warning": 1, "data_quality": 2, "stale": 3, "nodata": 4, "pending": 5, "ok": 6}
LABEL = {"critical": "ACTION NEEDED", "warning": "WATCH", "data_quality": "DATA QUALITY", "stale": "STALE", "nodata": "NO DATA", "pending": "CHECKING", "ok": "HEALTHY"}
ICON = {"critical": "🔴", "warning": "🟠", "data_quality": "🟡", "stale": "⚪", "nodata": "⚫", "pending": "🔵", "ok": "🟢"}
PUMP_LEVELS = (5.0, 10.0)


def stale_threshold(ts, factor=3.0, min_days=2.0):
    """How long without a reading before the data count as old: 3 times the usual interval, but at least 2 days."""
    usual = ts.sort_values().diff().dropna().median() if len(ts) > 1 else pd.NaT
    floor = pd.Timedelta(days=min_days)
    return (max(factor * usual, floor) if pd.notna(usual) else floor), usual


def summarize(eq, logs, cfg, now, pump_levels=PUMP_LEVELS):
    """Status of one equipment from its stored readings. cfg: the saved alert settings (u_warn_pct, u_crit_pct) of a heat exchanger."""
    base = {"eid": eq["id"], "tag": eq["tag"], "kind": eq["eq_type"], "last": None, "age_days": None, "n": 0, "demo": False, "stale": False}
    if not logs:
        return {**base, "status": "nodata", "last_known": "nodata", "why": ["No readings yet. Upload a file or enter a reading."], "alerts": 0}
    df = mon.df_from_logs(logs, eq["eq_type"])
    demo = mon.has_demo_rows(df)
    try:
        if eq["eq_type"] == "heat_exchanger":
            h = hx_health.assess(df, eq["params"], cfg["u_warn_pct"], cfg["u_crit_pct"])
        else:
            h = pump_health.assess(df, eq["params"], *pump_levels)
        status, text, alerts = h["status"], h["text"], h["alerts"]
    except (hx.InputError, KeyError, ValueError) as e:
        status, text, alerts = "data_quality", f"The readings could not be assessed: {e}", []
    last = df["timestamp"].max()
    threshold, usual = stale_threshold(df["timestamp"])
    age = now - last
    stale = (not demo) and age > threshold
    why = [text]
    why += [a["rule"] for a in alerts if a["severity"] in ("critical", "warning")][:2]
    shown = status
    if stale:
        usual_txt = f" (usually every {usual.total_seconds() / 86400:.1f} days)" if pd.notna(usual) and usual >= pd.Timedelta(days=1) else (f" (usually every {usual.total_seconds() / 3600:.0f} hours)" if pd.notna(usual) else "")
        why.insert(0, f"No reading for {age.total_seconds() / 86400:.0f} days{usual_txt}.")
        if status in ("ok", "pending"):
            shown = "stale"
            why.append(f"The last known status was {LABEL[status]}: it is not current.")
    return {**base, "status": shown, "last_known": status, "why": why, "alerts": len(alerts), "last": last, "age_days": age.total_seconds() / 86400, "n": len(df), "demo": demo, "stale": stale}


def sort_fleet(rows):
    return sorted(rows, key=lambda r: (RANK[r["status"]], r["tag"].lower()))


def counts(rows):
    out = {k: 0 for k in RANK}
    for r in rows:
        out[r["status"]] += 1
    return out
