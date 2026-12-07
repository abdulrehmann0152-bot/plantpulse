"""The pump health view: session settings, charts, the details tab and the text for the PDF report. All numbers come from calc_engine.pump_health."""
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from calc_engine import pump_health as ph
from core import branding as b
from core import downsample

CAUSE_LABEL = {"ok": "none: both curves match", "wear": "pump wear or similar", "resistance": "extra resistance in the line", "data": "instrument problem (fits neither curve)"}


def settings_panel(eid):
    """Session-only settings. Returns (warn, crit, other settings)."""
    d = ph.DEFAULTS
    with st.expander("Pump alert levels and data checks (these settings last for this session only)"):
        st.caption("They decide how far the head may be from a curve before an alert, how sure PlantPulse must be, and what to assume when the data are incomplete. They are not saved: after you reload the page the defaults return.")
        c = st.columns(3)
        warn = c[0].number_input("Watch level (% off a curve)", 0.5, 50.0, float(d["warn_pct"]), 0.5, key=f"mon_pwarn_{eid}",
                                 help="The head is this many percent away from the pump curve (wear) or from the system curve (extra resistance) before a watch alert is raised.")
        crit = c[1].number_input("Alarm level (% off a curve)", 1.0, 90.0, float(d["crit_pct"]), 0.5, key=f"mon_pcrit_{eid}", help="The distance from a curve at which the alert becomes ACTION NEEDED. It must be higher than the watch level.")
        temp = c[2].number_input("Assumed water temperature (°C)", 0.0, 100.0, float(d["assumed_temp_c"]), 1.0, key=f"mon_ptemp_{eid}",
                                 help="Used only for readings that have no water temperature, and always reported as an assumption. It sets the density and viscosity of the water.")
        a = st.columns(4)
        sh = a[0].number_input("Head uncertainty (± %)", 0.1, 20.0, float(d["sigma_h_pct"]), 0.1, key=f"mon_psh_{eid}", help="How far one head reading can be wrong, in percent of the reading (one standard deviation). A pressure gauge or transmitter is about 0.5 to 2%.")
        sq = a[1].number_input("Flow uncertainty (± %)", 0.1, 20.0, float(d["sigma_q_pct"]), 0.1, key=f"mon_psq_{eid}", help="How far one flow reading can be wrong, in percent of the reading (one standard deviation).")
        win = a[2].number_input("Smoothing window (readings)", 1, 51, int(d["window"]), key=f"mon_pwin_{eid}", help="The status uses the median of this many recent trusted readings, so one noisy reading cannot change it.")
        per = a[3].number_input("Readings to confirm an alert", 1, 20, int(d["persist"]), key=f"mon_pper_{eid}", help="How many readings in a row must be past a level before an alert is raised, and back inside it before the alert clears.")
        e = st.columns(4)
        hy = e[0].number_input("Hysteresis (points)", 0.0, 20.0, float(d["hysteresis_pts"]), 0.5, key=f"mon_phys_{eid}", help="An alert clears only when the deviation falls this many percentage points back inside its level, so it does not switch on and off around the level.")
        z_label = e[1].selectbox("Confidence", ["80% (z = 0.84)", "90% (z = 1.28)", "95% (z = 1.64)"], index=1, key=f"mon_pz_{eid}", help="The deviation must beat the level by this many standard deviations of its uncertainty before an alert is raised.")
        npshr = e[2].number_input("NPSH required (m, 0 = unknown)", 0.0, 100.0, 0.0, 0.1, key=f"mon_pnpsh_{eid}", help="From the pump datasheet at the operating flow. Needed, together with a suction-pressure column in your data, to check for cavitation. Leave at 0 if you do not know it.")
        mar = e[3].number_input("NPSH margin (m)", 0.0, 20.0, float(d["npsh_margin_m"]), 0.1, key=f"mon_pmar_{eid}", help="The extra NPSH you want above the required value. Between the required value and the required value plus this margin the check shows a cavitation risk.")
    over = {"assumed_temp_c": temp, "sigma_h_pct": sh, "sigma_q_pct": sq, "window": int(win), "persist": int(per), "hysteresis_pts": hy, "z": {"80% (z = 0.84)": 0.84, "90% (z = 1.28)": 1.28, "95% (z = 1.64)": 1.64}[z_label],
            "npshr_m": npshr or None, "npsh_margin_m": mar}
    return warn, crit, over


def head_figure(h, max_points=2000):
    r = h["res"]
    t = r[r["trend_ok"]]
    td = downsample.minmax(t, ["head_m", "h_pump_expected", "h_sys_expected"], max_points)
    fig = go.Figure()
    fig.add_scatter(x=td["timestamp"], y=td["head_m"], name="Measured head", line=dict(color=b.RED, width=3))
    fig.add_scatter(x=td["timestamp"], y=td["h_pump_expected"], name="Expected on pump curve", line=dict(color=b.BLUE, dash="dash"))
    fig.add_scatter(x=td["timestamp"], y=td["h_sys_expected"], name="Expected on system curve", line=dict(color=b.NAVY, dash="dot"))
    for mask, name, symbol in ((r["extrapolated"], "Outside the pump data range (not used)", "x"), (r["below_static"], "Head at or below the static head (not used)", "diamond-open")):
        u = r[mask & r["valid"]]
        if len(u):
            fig.add_scatter(x=u["timestamp"], y=u["head_m"], mode="markers", name=name, marker=dict(symbol=symbol, size=9, color=b.GREY))
    fig.update_layout(yaxis_title="Head (m)", template="plotly_white", legend=dict(orientation="h", y=1.12), margin=dict(t=30))
    return fig


def flow_figure(h, max_points=2000):
    r = h["res"]
    v = r[r["valid"]]
    d = downsample.minmax(v, ["flow_m3_h"], max_points, keep=v["extrapolated"].to_numpy())
    fig = go.Figure()
    fig.add_scatter(x=d["timestamp"], y=d["flow_m3_h"], name="Measured flow", line=dict(color=b.BLUE, width=3))
    lo, hi = h["settings"]["q_range_m3h"]
    fig.add_hline(y=hi, line=dict(color=b.AMBER, dash="dash"), annotation_text="End of the datasheet curve", annotation_position="top left")
    fig.update_layout(yaxis_title="Flow (m³/h)", template="plotly_white", margin=dict(t=30), showlegend=False)
    return fig


def deviation_figure(h, max_points=2000):
    r, s = h["res"], h["settings"]
    t = r[r["trend_ok"]]
    td = downsample.minmax(t, ["pump_dev_pct", "sys_dev_pct"], max_points)
    fig = go.Figure()
    fig.add_scatter(x=td["timestamp"], y=td["pump_dev_pct"], name="Vs pump curve (%)", line=dict(color=b.BLUE, width=1), opacity=0.45)
    fig.add_scatter(x=td["timestamp"], y=td["sys_dev_pct"], name="Vs system curve (%)", line=dict(color=b.NAVY, width=1), opacity=0.45)
    sm = downsample.minmax(t, ["dp_smooth", "ds_smooth"], max_points)
    fig.add_scatter(x=sm["timestamp"], y=sm["dp_smooth"], name=f"Vs pump curve, median of {s['window']}", line=dict(color=b.BLUE, width=3))
    fig.add_scatter(x=sm["timestamp"], y=sm["ds_smooth"], name=f"Vs system curve, median of {s['window']}", line=dict(color=b.NAVY, width=3))
    for y, color, label in ((s["warn_pct"], b.AMBER, f"+{s['warn_pct']:g}%"), (-s["warn_pct"], b.AMBER, f"-{s['warn_pct']:g}%"), (s["crit_pct"], b.RED, f"+{s['crit_pct']:g}%"), (-s["crit_pct"], b.RED, f"-{s['crit_pct']:g}%")):
        fig.add_hline(y=y, line=dict(color=color, dash="dash"), annotation_text=label, annotation_position="top left")
    fig.update_layout(yaxis_title="Deviation (%)", template="plotly_white", legend=dict(orientation="h", y=1.12), margin=dict(t=30))
    return fig


def details_tab(h):
    dq, s, r = h["dq"], h["settings"], h["res"]
    st.markdown("**Data quality**")
    c = st.columns(4)
    c[0].metric("Trusted readings", f"{dq['trusted']} of {dq['readings']}", help="Readings that are possible, inside the datasheet flow range and above the static head. Only these decide the status.")
    c[1].metric("Outside the pump data", f"{dq['extrapolated']}", help=f"Flows beyond the datasheet curve ({s['q_range_m3h'][0]:g} to {s['q_range_m3h'][1]:g} m³/h). The curve would be extrapolated there, so they are shown but not used.")
    c[2].metric("Head at or below static", f"{dq['below_static']}", help="A pump cannot deliver flow unless its head is above the static head. These readings point to a gauge or static-head problem and are not used.")
    c[3].metric("Temperature assumed", f"{dq['temp_assumed']}", help=f"Readings that have no water temperature, for which {s['assumed_temp_c']:g} °C was assumed.")
    st.markdown("**What the readings say now**")
    t = h["trend"]
    if len(t):
        last, w = t.iloc[-1], min(s["window"], len(t))
        c = st.columns(4)
        c[0].metric("Vs the pump curve", f"{last['dp_smooth']:+.1f}%", help=f"Median of the last {w} trusted readings. Negative means less head than the datasheet gives at that flow.")
        c[1].metric("Vs the system curve", f"{last['ds_smooth']:+.1f}%", help="Median of the last trusted readings. Positive means more head than the pipeline model needs at that flow.")
        c[2].metric("Head deficit", f"{float(t['head_deficit_m'].tail(w).median()):.1f} m", help="The pump-curve head at the measured flow minus the measured head.")
        c[3].metric("Equivalent extra ΣK", f"{float(t['dk'].tail(w).median()):.1f}", help="The extra loss coefficient that would explain the head if the pump matched its curve. Compare with the What-if tab on the Pump & Pipeline page.")
        st.write(f"- Most likely cause now: **{CAUSE_LABEL[last['cause']]}**.")
        st.write(f"- Uncertainty of these deviations (one standard deviation): ±{float(last['sp_smooth']):.1f} points for the pump curve and ±{float(last['ss_smooth']):.1f} points for the system curve.")
    else:
        st.caption("No trusted reading yet.")
    if "eff_overall_pct" in r and r["eff_overall_pct"].notna().any():
        st.markdown("**Efficiency and energy** (from your power column)")
        e = r[r["eff_overall_pct"].notna()]
        c = st.columns(3)
        c[0].metric("Overall efficiency", f"{float(e['eff_overall_pct'].tail(s['window']).median()):.1f}%", help="Hydraulic power (density × g × flow × head) divided by the electrical power you entered. It includes the motor and the drive, so it is lower than the pump efficiency.")
        c[1].metric("Specific energy", f"{float(e['spec_energy'].tail(s['window']).median()):.3f} kWh/m³", help="Electrical energy per cubic metre pumped. Rising specific energy at the same duty is an early sign of wear or fouling.")
        c[2].metric("Design pump efficiency", f"{s['eta_design_pct']:.0f}%" if s.get("eta_design_pct") else "n/a", help="From My Equipment. The pump alone: the overall efficiency above cannot exceed it.")
        ed = downsample.minmax(e, ["eff_overall_pct"], 2000)
        fig = go.Figure(go.Scatter(x=ed["timestamp"], y=ed["eff_overall_pct"], name="Overall efficiency", line=dict(color=b.BLUE, width=3)))
        fig.update_layout(yaxis_title="Overall efficiency (%)", template="plotly_white", margin=dict(t=20), showlegend=False)
        st.plotly_chart(fig, width="stretch")
    st.markdown("**Cavitation check (NPSH)**")
    npsh = h["npsh"]
    if npsh:
        c = st.columns(3)
        c[0].metric("NPSH available", f"{npsh['npsha_m']:.1f} m", help="From the measured absolute suction pressure, the vapour pressure at the water temperature and the velocity head in the pipe.")
        c[1].metric("NPSH required", f"{npsh['npshr_m']:g} m", help="The value you entered from the pump datasheet.")
        c[2].metric("Margin", f"{npsh['margin_m']:+.1f} m", help=f"Available minus required. You asked for at least {npsh['margin_required_m']:g} m.")
        {"ok": st.success, "risk": st.warning, "cavitation": st.error}[npsh["status"]](npsh["text"])
    elif "npsha_m" in r and r["npsha_m"].notna().any():
        st.caption("The data have a suction-pressure column. Enter the NPSH required (from the datasheet) under 'Pump alert levels and data checks' to evaluate the margin.")
    else:
        st.caption("Not evaluated: the data have no suction-pressure column (absolute pressure at the pump suction).")
    st.markdown("**Alert episodes**")
    ep = h["episodes"]
    if ep.empty:
        st.success("No alert episode: the smoothed deviations have not stayed past a level.")
    else:
        show = ep.copy()
        for col in ("start", "end", "first_critical"):
            show[col] = show[col].map(lambda x: "" if pd.isna(x) else f"{x:%d %b %Y %H:%M}")
        show["end"] = show["end"].replace("", "still active")
        show["cause"] = show["cause"].map({"wear": "Head below the pump curve", "resistance": "Head above the system curve", "data": "Fits neither curve"})
        st.dataframe(show.round({"peak_loss_pct": 1, "duration_days": 1}).rename(columns={"cause": "Cause", "start": "Started", "end": "Ended", "level": "Highest level", "first_critical": "Alarm from",
                                                                                          "peak_loss_pct": "Peak deviation (%)", "readings": "Readings", "duration_days": "Days"}), hide_index=True, width="stretch")
        st.download_button("Download the alert episodes (CSV)", ("\ufeff" + show.to_csv(index=False)).encode("utf-8"), file_name="PlantPulse_alert_episodes.csv", mime="text/csv", key="mon_episodes_csv")
    with st.expander("How the status is decided"):
        st.write("1. A pump and its pipeline can only run where the pump curve meets the system curve, so every real reading lies on both curves.")
        st.write("2. Readings outside the datasheet flow range, with a head at or below the static head, or physically impossible are shown but not used.")
        st.write(f"3. The deviations from both curves are smoothed with the median of the last {s['window']} trusted readings.")
        st.write(f"4. Below the pump curve with the system curve matching means wear or similar; above the system curve with the pump curve matching means extra resistance; off both curves means the readings cannot all be true, so the instruments are suspect.")
        st.write(f"5. A level is raised only when the deviation, minus {s['z']:g} standard deviations of its uncertainty (head ±{s['sigma_h_pct']:g}%, flow ±{s['sigma_q_pct']:g}%), stays past it for {s['persist']} readings in a row, and cleared when it stays {s['hysteresis_pts']:g} points back inside.")


def report_sections(h):
    dq, s = h["dq"], h["settings"]
    out = [("Data quality", [f"{dq['trusted']} of {dq['readings']} readings were trusted: {dq['extrapolated']} were outside the pump data range ({s['q_range_m3h'][0]:g} to {s['q_range_m3h'][1]:g} m3/h), "
                             f"{dq['below_static']} had a head at or below the static head and {dq['skipped']} were skipped as impossible.",
                             f"Assumed measurement uncertainty: head ±{s['sigma_h_pct']:g}% and flow ±{s['sigma_q_pct']:g}% (one standard deviation)." + (f" Water temperature assumed to be {s['assumed_temp_c']:g} C for {dq['temp_assumed']} reading(s)." if dq["temp_assumed"] else "")])]
    t = h["trend"]
    if len(t):
        last = t.iloc[-1]
        out.append(("What the readings say", [f"Median head versus the pump curve {last['dp_smooth']:+.1f}% and versus the system curve {last['ds_smooth']:+.1f}%. Most likely cause: {CAUSE_LABEL[last['cause']]}.",
                                              f"Head deficit about {float(t['head_deficit_m'].tail(s['window']).median()):.1f} m; equivalent extra loss coefficient SigmaK {float(t['dk'].tail(s['window']).median()):.1f}."]))
    if not h["episodes"].empty:
        lines = []
        for _, e in h["episodes"].iterrows():
            end = "still active" if pd.isna(e["end"]) else f"cleared {e['end']:%d %b %Y}"
            lines.append(f"{CAUSE_LABEL[e['cause']].capitalize()}: {e['level'].upper()} from {e['start']:%d %b %Y}, peak {e['peak_loss_pct']:.1f}%, {e['readings']} readings, {end}.")
        out.append(("Alert episodes", lines))
    if h["npsh"]:
        out.append(("Cavitation check", [h["npsh"]["text"]]))
    r = h["res"]
    if "eff_overall_pct" in r and r["eff_overall_pct"].notna().any():
        e = r[r["eff_overall_pct"].notna()]
        out.append(("Efficiency and energy", [f"Overall efficiency (hydraulic power divided by electrical power) {float(e['eff_overall_pct'].tail(s['window']).median()):.1f}%, specific energy {float(e['spec_energy'].tail(s['window']).median()):.3f} kWh/m3."]))
    return out
