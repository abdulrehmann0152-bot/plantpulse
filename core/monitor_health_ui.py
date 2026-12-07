"""The heat exchanger health view: session settings, the U and fouling charts, the details tab, and the text for the PDF report.

All numbers come from calc_engine.hx_health; this module only shows them."""
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from calc_engine import hx_health
from core import branding as b
from core import downsample

Z_CHOICES = {"80% (z = 0.84)": 0.84, "90% (z = 1.28)": 1.28, "95% (z = 1.64)": 1.64}
AS_CLEANED = "As-cleaned U: the median after the latest cleaning"
DESIGN = "Design clean U (from My Equipment)"
LEVEL_TEXT = {"ok": "HEALTHY", "warning": "WATCH", "critical": "ACTION NEEDED", "pending": "CHECKING", "data_quality": "DATA QUALITY", "nodata": "NO DATA"}


def settings_panel(eid, df, params, notes):
    """Session-only settings (nothing is stored in the database). Returns (settings dict, cleaning dates, baseline key)."""
    d = hx_health.DEFAULTS
    with st.expander("Data quality and alert logic (these settings last for this session only)"):
        st.caption("These settings decide which readings are trusted and how sure PlantPulse must be before it raises an alert. They are not saved: after you reload the page the defaults return.")
        c = st.columns(3)
        tol = c[0].number_input("Heat-balance tolerance (%)", 0.5, 50.0, float(d["balance_tol_pct"]), 0.5, key=f"mon_tol_{eid}",
                                help="A reading whose hot and cold duties differ by more than this is quarantined: shown on the chart but not used for the health decision. About 2.2 times the scatter that your instruments cause is a good value (suggested below).")
        st_k = c[1].number_input("Temperature uncertainty (± K)", 0.01, 5.0, float(d["sigma_t_k"]), 0.05, key=f"mon_st_{eid}",
                                 help="How far one temperature reading can be wrong (one standard deviation). A good RTD is 0.1 to 0.5 K. It sets the uncertainty band on U.")
        sm_p = c[2].number_input("Flow uncertainty (± %)", 0.1, 20.0, float(d["sigma_m_pct"]), 0.1, key=f"mon_sm_{eid}",
                                 help="How far one flow reading can be wrong, in percent of the reading (one standard deviation). Magnetic and vortex meters are about 0.5 to 1%; orifice plates 1.5 to 2%.")
        needed = ["m_hot_kg_s", "cp_hot_kj_kgk", "t_hot_in_c", "t_hot_out_c", "m_cold_kg_s", "cp_cold_kj_kgk", "t_cold_in_c", "t_cold_out_c"]
        with np.errstate(all="ignore"):
            usable = df[needed].dropna()
            scatter = float(np.nanmedian(hx_health.balance_sigma_pct(usable, st_k, sm_p))) if len(usable) else float("nan")
        if np.isfinite(scatter):
            st.caption(f"With these uncertainties the hot and cold duties of a good exchanger disagree by about ±{scatter:.1f}% (one standard deviation) in your data. A tolerance of about {2.2 * scatter:.1f}% is suggested.")
        a = st.columns(4)
        window = a[0].number_input("Smoothing window (readings)", 1, 51, int(d["window"]), key=f"mon_win_{eid}", help="The status uses the median of this many recent trusted readings, so one noisy reading cannot change it.")
        persist = a[1].number_input("Readings to confirm an alert", 1, 20, int(d["persist"]), key=f"mon_per_{eid}", help="How many readings in a row must be past a level before an alert is raised, and below it before the alert clears.")
        hyst = a[2].number_input("Hysteresis (points)", 0.0, 20.0, float(d["hysteresis_pts"]), 0.5, key=f"mon_hys_{eid}", help="An alert clears only when the loss falls this many percentage points below its level, so it does not switch on and off around the level.")
        z_label = a[3].selectbox("Confidence for the loss", list(Z_CHOICES), index=1, key=f"mon_z_{eid}", help="The loss must be above the level by this many standard deviations of its uncertainty before an alert is raised. Higher confidence means fewer false alarms and a later alert.")
        labels = [f"{n['note_date']}: {n['note'].strip().splitlines()[0][:50]}" for n in notes]
        default = [l for l, n in zip(labels, notes) if "clean" in n["note"].lower()]
        sel = st.multiselect("Notes that mark a cleaning", labels, default=default, key=f"mon_ev_{eid}_{len(notes)}",
                             help="Pick the maintenance notes (added under Data notes) that record a cleaning. They split the history for the fouling forecast and give the cleaning effectiveness.")
        events = [pd.Timestamp(n["note_date"]) for l, n in zip(labels, notes) if l in sel]
        base_label = st.radio("Clean-U baseline", [DESIGN, AS_CLEANED], key=f"mon_base_{eid}", horizontal=True,
                              help="The loss of U is measured against this value. Use the as-cleaned value when the exchanger never returns to its design U after cleaning (for example some tubes are plugged).")
    s = {"balance_tol_pct": tol, "sigma_t_k": st_k, "sigma_m_pct": sm_p, "window": int(window), "persist": int(persist), "hysteresis_pts": hyst, "z": Z_CHOICES[z_label]}
    return s, events, ("post_cleaning" if base_label == AS_CLEANED else "design")


def u_figure(h, warn, crit, max_points=2000):
    r, ub = h["res"], h["baseline"]["u_used"]
    good = downsample.minmax(r[r["valid"]], ["u"], max_points, keep=r["quarantined"][r["valid"]].to_numpy())
    fig = go.Figure()
    fig.add_scatter(x=good["timestamp"], y=good["u"], name="Observed U", line=dict(color=b.BLUE, width=3))
    t = downsample.minmax(r[r["trend_ok"]], ["u", "loss_smooth"], max_points)
    if len(t):
        band = 1.645 * t["u"] * t["u_rel_sigma"]
        fig.add_scatter(x=list(t["timestamp"]) + list(t["timestamp"])[::-1], y=list(t["u"] + band) + list(t["u"] - band)[::-1], fill="toself", fillcolor="rgba(47,109,168,0.15)",
                        line=dict(width=0), name="90% uncertainty of U", hoverinfo="skip")
        fig.add_scatter(x=t["timestamp"], y=ub * (1 - t["loss_smooth"] / 100), name=f"Smoothed U (median of {h['settings']['window']})", line=dict(color=b.NAVY, width=2, dash="dot"))
    q = r[r["quarantined"]]
    if len(q):
        fig.add_scatter(x=q["timestamp"], y=q["u"], mode="markers", name="Fails heat balance (not trusted)", marker=dict(symbol="x", size=9, color=b.GREY))
    clean_label = "Clean U" if h["baseline"]["used"] == "design" else "As-cleaned U"
    for y, color, label in ((ub, b.GREEN, clean_label), (ub * (1 - warn / 100), b.AMBER, f"{warn:g}% loss (watch)"), (ub * (1 - crit / 100), b.RED, f"{crit:g}% loss (act)")):
        fig.add_hline(y=y, line=dict(color=color, dash="dash"), annotation_text=label, annotation_position="top left")
    fig.update_layout(yaxis_title="Overall U (W/m²K)", template="plotly_white", legend=dict(orientation="h", y=1.12), margin=dict(t=30))
    return fig


def rf_figure(h, warn, crit, max_points=2000):
    r, ub, f = h["res"], h["baseline"]["u_used"], h["forecast"]
    good = downsample.minmax(r[r["valid"]], ["rf"], max_points)
    fig = go.Figure()
    fig.add_scatter(x=good["timestamp"], y=good["rf"], name="Fouling resistance Rf", line=dict(color=b.NAVY, width=3))
    if f.get("status") == "ok":
        p, model, t0, t_last = f["params"], f["model"], f["segment_start"], f["t_last_days"]
        crit_days = f["forecasts"]["critical"]["days_from_last"]
        end = t_last * 1.5 if not crit_days or crit_days <= 0 or crit_days > hx_health.DEFAULTS["horizon_factor"] * t_last else t_last + crit_days * 1.05
        days = np.linspace(0, max(end, t_last * 1.05), 80)
        y = p[0] + p[1] * days if model == "linear" else hx_health._asym(days, *p)
        stamps = [t0 + pd.Timedelta(days=float(x)) for x in days]
        fig.add_scatter(x=stamps, y=y, name=f"Fit ({'straight line' if model == 'linear' else 'levelling off'}), dotted beyond the data", line=dict(color=b.BLUE, width=2, dash="dot"))
        for lv, color, label in ((warn, b.AMBER, f"{warn:g}% loss (watch)"), (crit, b.RED, f"{crit:g}% loss (act)")):
            fig.add_hline(y=(1 / ub) * (1 / (1 - lv / 100) - 1), line=dict(color=color, dash="dash"), annotation_text=label, annotation_position="top left")
    fig.update_layout(yaxis_title="Rf (m²K/W)", template="plotly_white", legend=dict(orientation="h", y=1.12), margin=dict(t=30))
    return fig


def forecast_lines(f, warn, crit):
    """Plain sentences for the forecast, used on the page and in the PDF."""
    if f["status"] == "ok":
        model = "a straight line" if f["model"] == "linear" else "a curve that levels off (Kern-Seaton type)"
        out = [f"Fitted with {model} to {f['n']} trusted readings over {f['span_days']:.0f} days (R² = {f['r2']:.2f})."]
        for name, label in (("warning", "watch"), ("critical", "alarm")):
            fc = f["forecasts"][name]
            out.append(f"Time to the {label} level of {fc['level_pct']:g}% loss: {fc['text']}")
        out.append("This is an extrapolation of the trend. It assumes the operating conditions stay the same and it cannot foresee a cleaning, a process change or a step in fouling.")
        return out
    return [f["reason"]] if f.get("reason") else ["No forecast."]


def details_tab(h, warn, crit):
    dq, s, f = h["dq"], h["settings"], h["forecast"]
    st.markdown("**Data quality**")
    c = st.columns(4)
    c[0].metric("Trusted readings", f"{dq['trusted']} of {dq['readings']}", help="Readings that are physically possible and whose hot and cold duties agree within the tolerance. Only these decide the status.")
    c[1].metric("Fail the heat balance", f"{dq['quarantined']}", help=f"Quarantined: the duties differ by more than {s['balance_tol_pct']:g}%. They are shown but not trusted.")
    c[2].metric("Skipped (impossible)", f"{dq['skipped']}", help="Readings that break a physical rule, for example a temperature cross. They are not analysed.")
    c[3].metric("Largest duty mismatch", f"{dq['max_mismatch_pct']:.1f}%", help="The largest difference between the hot-side and cold-side duty in any valid reading.")
    c = st.columns(3)
    c[0].metric("Small approach (< 5 K)", f"{dq['small_approach']}", help="Readings where a terminal temperature difference is below 5 K. U is very sensitive to reading errors there.")
    c[1].metric("Correction factor F < 0.75", f"{dq['f_low']}", help="Readings where the arrangement is a poor match for the temperatures (F below 0.75).")
    c[2].metric("Untrusted in the last readings", f"{dq['recent_untrusted_pct']:.0f}%", help=f"Share of the last {dq['recent_n']} readings that were skipped or quarantined. {s['dq_share_pct']:g}% or more is treated as a sustained instrument problem.")
    st.markdown("**Fouling forecast**")
    for line in forecast_lines(f, warn, crit):
        st.write(f"- {line}")
    st.markdown("**Cleaning events**")
    cl = h["cleaning"]
    base = h["baseline"]
    if cl.empty:
        st.caption("No cleaning is marked. Under 'Data quality and alert logic', pick the notes that record a cleaning.")
    else:
        show = cl.copy()
        show["event"] = show["event"].dt.strftime("%d %b %Y")
        st.dataframe(show.round({"u_before": 0, "u_after": 0, "recovery_pct": 0, "permanent_loss_pct": 1}).rename(columns={
            "event": "Cleaning", "n_before": "Readings before", "n_after": "Readings after", "u_before": "U before (W/m²K)", "u_after": "U after (W/m²K)",
            "recovery_pct": "Recovery of lost U (%)", "permanent_loss_pct": "Still below design (%)", "note": "Note"}), hide_index=True, width="stretch")
    if base["used"] == "post_cleaning":
        st.caption(f"The loss is measured against the as-cleaned U of {base['u_used']:,.0f} W/m²K (median after the cleaning of {base['post_cleaning_from']:%d %b %Y}); the design value is {base['design']:,.0f}.")
    elif s.get("baseline_requested") == "post_cleaning":
        st.warning("No cleaning has enough readings around it, so the design clean U is used.")
    st.markdown("**Alert episodes**")
    ep = h["episodes"]
    if ep.empty:
        st.success("No alert episode: the smoothed loss has not stayed past a level.")
    else:
        show = ep.copy()
        for col in ("start", "end", "first_critical"):
            show[col] = show[col].map(lambda x: "" if pd.isna(x) else f"{x:%d %b %Y %H:%M}")
        show["end"] = show["end"].replace("", "still active")
        st.dataframe(show.round({"peak_loss_pct": 1, "duration_days": 1}).rename(columns={
            "start": "Started", "end": "Ended", "level": "Highest level", "first_critical": "Alarm from", "peak_loss_pct": "Peak loss (%)", "readings": "Readings", "duration_days": "Days"}), hide_index=True, width="stretch")
        st.download_button("Download the alert episodes (CSV)", ("\ufeff" + show.to_csv(index=False)).encode("utf-8"), file_name="PlantPulse_alert_episodes.csv", mime="text/csv", key="mon_episodes_csv")
    with st.expander("How the status is decided"):
        st.write(f"1. Readings that are impossible are skipped; readings whose hot and cold duties differ by more than {s['balance_tol_pct']:g}% are quarantined.")
        st.write(f"2. The loss of U is smoothed with the median of the last {s['window']} trusted readings.")
        st.write(f"3. A level is raised only when the smoothed loss, minus {s['z']:g} standard deviations of its uncertainty (instrument errors of ±{s['sigma_t_k']:g} K and ±{s['sigma_m_pct']:g}%), stays above the level for {s['persist']} readings in a row.")
        st.write(f"4. It clears only when the loss stays more than {s['hysteresis_pts']:g} points below the level for {s['persist']} readings in a row.")
        st.write("5. The uncertainty treats the F factor of multi-pass exchangers as exact, so add a margin for those.")


def report_sections(h, warn, crit):
    """(heading, [paragraphs]) for the PDF report."""
    dq, s, base = h["dq"], h["settings"], h["baseline"]
    out = [("Data quality", [f"{dq['trusted']} of {dq['readings']} readings were trusted. {dq['quarantined']} failed the heat balance (tolerance {s['balance_tol_pct']:g}%) and "
                             f"{dq['skipped']} were skipped as impossible. Largest duty mismatch {dq['max_mismatch_pct']:.1f}%.",
                             f"Assumed instrument uncertainty: ±{s['sigma_t_k']:g} K and ±{s['sigma_m_pct']:g}% (one standard deviation)."])]
    if not h["episodes"].empty:
        lines = []
        for _, e in h["episodes"].iterrows():
            end = "still active" if pd.isna(e["end"]) else f"cleared {e['end']:%d %b %Y}"
            lines.append(f"{e['level'].upper()} from {e['start']:%d %b %Y}, peak {e['peak_loss_pct']:.1f}% (smoothed), {e['readings']} readings, {end}.")
        out.append(("Alert episodes", lines))
    out.append(("Fouling forecast", forecast_lines(h["forecast"], warn, crit)))
    if not h["cleaning"].empty:
        lines = []
        for _, c in h["cleaning"].iterrows():
            if c["u_before"] is None or pd.isna(c["u_before"]):
                lines.append(f"{c['event']:%d %b %Y}: {c['note']}")
            else:
                rec = "n/a" if c["recovery_pct"] is None or pd.isna(c["recovery_pct"]) else f"{c['recovery_pct']:.0f}%"
                lines.append(f"{c['event']:%d %b %Y}: U {c['u_before']:.0f} to {c['u_after']:.0f} W/m2K, recovery of the lost U {rec}, {c['permanent_loss_pct']:.1f}% below design after cleaning. {c['note']}".strip())
        out.append(("Cleaning events", lines))
    if base["used"] == "post_cleaning":
        out.append(("Baseline", [f"The loss is measured against the as-cleaned U of {base['u_used']:.0f} W/m2K (design {base['design']:.0f})."]))
    return out
