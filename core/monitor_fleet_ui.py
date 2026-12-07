"""Fleet overview: one line per equipment with its status, the reason and the age of its data. One click opens the equipment in the Monitor."""
import json
import time

import pandas as pd
import streamlit as st

from calc_engine import fleet
from core import db

TTL_SECONDS = 120.0
MAX_ROWS = 40
now = pd.Timestamp.now                                     # replaced in tests


def bump():
    """Call after anything that changes stored readings, so the next overview is recomputed."""
    st.session_state["fleet_version"] = st.session_state.get("fleet_version", 0) + 1


def _summary(user, e):
    cache = st.session_state.setdefault("_fleet_cache", {})
    cfg = db.get_alert_settings(user["id"], e["id"]) if e["eq_type"] == "heat_exchanger" else {"u_warn_pct": 0.0, "u_crit_pct": 0.0}
    key = (e["id"], st.session_state.get("fleet_version", 0), json.dumps(e["params"], sort_keys=True, default=str), cfg["u_warn_pct"], cfg["u_crit_pct"])
    hit = cache.get(key)
    if hit and time.time() - hit[0] < TTL_SECONDS:
        return hit[1]
    summary = fleet.summarize(e, db.list_logs(user["id"], e["id"]), cfg, now())
    cache[key] = (time.time(), summary)
    while len(cache) > 3 * MAX_ROWS:
        cache.pop(next(iter(cache)))
    return summary


def _open(label):
    st.session_state["mon_eq"] = label


def fleet_panel(user, items, labels):
    """labels: equipment id -> the label of the Monitor's equipment selector."""
    shown = items[:MAX_ROWS]
    rows = fleet.sort_fleet([_summary(user, e) for e in shown])
    c = fleet.counts(rows)
    bits = [f"{c[k]} {w}" for k, w in (("critical", "need action"), ("warning", "to watch"), ("data_quality", "with data problems"), ("stale", "stale")) if c[k]]
    with st.expander(f"Fleet overview: {len(items)} equipment" + (f" ({', '.join(bits)})" if bits else ""), expanded=bool(c["critical"] or c["warning"])):
        st.caption("The status of every piece of equipment from its stored readings, worst first. It is evaluated when this page is opened or readings change: PlantPulse does not watch your equipment in the background.")
        head = st.columns([2, 2, 5, 2, 1])
        for col, text in zip(head, ("Equipment", "Status", "Why", "Last reading", "")):
            col.markdown(f"**{text}**")
        for r in rows:
            cols = st.columns([2, 2, 5, 2, 1])
            cols[0].write(f"{r['tag']} ({'heat exchanger' if r['kind'] == 'heat_exchanger' else 'pump'})")
            cols[1].write(f"{fleet.ICON[r['status']]} {fleet.LABEL[r['status']]}" + (" (demo)" if r["demo"] else ""))
            cols[2].write(" ".join(r["why"][:2])[:260])
            cols[3].write("never" if r["last"] is None else f"{r['last']:%d %b %Y}")
            cols[4].button("Open", key=f"fleet_open_{r['eid']}", on_click=_open, args=(labels[r["eid"]],))
        if len(items) > MAX_ROWS:
            st.caption(f"Showing the first {MAX_ROWS} of {len(items)} equipment.")
    return rows
