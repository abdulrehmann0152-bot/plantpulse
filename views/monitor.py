from datetime import date, timedelta

import pandas as pd
import streamlit as st
import plotly.graph_objects as go
from core import chart_notes, db, importer, memo, monitor_fleet_ui, monitor_health_ui, monitor_import_ui, pump_health_ui, report, units
from calc_engine import hx_health, pump_health
from calc_engine import monitor as mon
from calc_engine.heat_exchanger import InputError

NAVY, BLUE, RED, AMB, GRN = "#0B2545", "#2F6DA8", "#D64550", "#F5A623", "#2E7D4F"
user = st.session_state["user"]
st.title("📈 Monitor & Digital Twin")
st.caption("Upload readings, compare them with the twin, and get alerts before performance is lost.")
if user["id"] is None:
    st.info("Guests cannot save readings. Log out and create an account to use the monitor.")
    st.stop()
items = db.list_equipment(user["id"])
if not items:
    st.info("Add equipment first, then come back to upload readings.")
    st.page_link("views/equipment.py", label="Go to My Equipment", icon="🗂️")
    st.stop()

NAMES = {"heat_exchanger": "Heat exchanger", "pump": "Pump & pipeline"}
by_label = {f"{e['tag']} ({NAMES[e['eq_type']]})": e for e in items}
monitor_fleet_ui.fleet_panel(user, items, {e["id"]: label for label, e in by_label.items()})
eq = by_label[st.selectbox("Equipment", list(by_label), key="mon_eq")]
kind, params, eid = eq["eq_type"], eq["params"], eq["id"]
cfg = db.get_alert_settings(user["id"], eid)
warn, crit = cfg["u_warn_pct"], cfg["u_crit_pct"]
data_notes = db.list_maintenance(user["id"], eid)

if "flash" in st.session_state:
    getattr(st, st.session_state["flash"][0])(st.session_state.pop("flash")[1])


def flash(level, msg):
    st.session_state["flash"] = (level, msg)
    monitor_fleet_ui.bump()
    st.rerun()


logs = db.list_logs(user["id"], eid)
monitor_import_ui.import_panel(user, eid, kind, params, logs, flash)

if kind == "heat_exchanger":
    def _reset_alerts():
        db.reset_alert_settings(user["id"], eid)
        st.session_state[f"mon_warn_{eid}"], st.session_state[f"mon_crit_{eid}"] = db.DEFAULT_U_WARN, db.DEFAULT_U_CRIT

    with st.expander(f"Alert settings: warn at {warn:g}% loss of U, alarm at {crit:g}% loss" + ("" if cfg["custom"] else " (default)")):
        st.caption("The warning level turns the status amber (WATCH); the alarm level turns it red (ACTION NEEDED). Set them for this exchanger. They also move the lines on the U chart and the alerts in the report.")
        with st.form(f"mon_alert_form_{eid}"):
            a1, a2 = st.columns(2)
            w_in = a1.number_input("Warn me at (% loss of U)", min_value=0.1, max_value=94.9, value=float(warn), step=1.0, key=f"mon_warn_{eid}",
                                   help="The loss of U below its clean value at which you want a warning. U loss = (1 - U now / U clean) x 100. For example 10 means U has fallen to 90% of clean.")
            c_in = a2.number_input("Alarm me at (% loss of U)", min_value=0.2, max_value=95.0, value=float(crit), step=1.0, key=f"mon_crit_{eid}",
                                   help="The loss at which you want an alarm. It must be higher than the warning level. For example 25 means U has fallen to 75% of clean.")
            if st.form_submit_button("Save alert settings", key=f"mon_alert_save_{eid}"):
                try:
                    db.set_alert_settings(user["id"], eid, w_in, c_in)
                    flash("success", f"Alert settings saved: warn at {w_in:g}% and alarm at {c_in:g}% loss of U.")
                except db.DBError as err:
                    st.error(str(err))
        st.button(f"Reset to the defaults ({db.DEFAULT_U_WARN:g}% and {db.DEFAULT_U_CRIT:g}%)", key=f"mon_alert_reset_{eid}", on_click=_reset_alerts, disabled=not cfg["custom"])

if not logs:
    st.info("No readings yet. Upload a CSV or load demo data above.")
    st.stop()

df = mon.df_from_logs(logs, kind)
n_all = len(df)
win = st.radio("Readings to use", ["Last 7 days", "Last 30 days", "Last 90 days", "All readings"], index=3, horizontal=True, key=f"mon_range_{eid}",
               help="Limits the status, the charts and the report to the most recent readings, counted back from the latest reading. 'All readings' uses everything that is stored. The forecast of a heat exchanger needs a long period.")
if win != "All readings":
    df = df[df["timestamp"] >= df["timestamp"].max() - pd.Timedelta(days=int(win.split()[1]))].reset_index(drop=True)
    st.caption(f"Using the {len(df):,} readings of the {win.lower()} out of {n_all:,} stored.")
health = None
if kind == "heat_exchanger":
    hs, clean_events, baseline = monitor_health_ui.settings_panel(eid, df, params, data_notes)
    try:
        health = memo.memo("hx", df, {"p": params, "w": warn, "c": crit, "hs": hs, "ev": [str(x) for x in clean_events], "b": baseline},
                           lambda: hx_health.assess(df, params, warn, crit, events=clean_events, baseline=baseline, **hs))
    except InputError as err:
        st.error(str(err))
        st.stop()
    health["settings"]["baseline_requested"] = baseline
else:
    warn, crit, pump_over = pump_health_ui.settings_panel(eid)
    try:
        health = memo.memo("pump", df, {"p": params, "w": warn, "c": crit, "o": pump_over}, lambda: pump_health.assess(df, params, warn, crit, **pump_over))
    except InputError as err:
        st.error(str(err))
        st.stop()
res, status, text, alerts = health["res"], health["status"], health["text"], health["alerts"]
good = res[res["error"] == ""]
{"ok": st.success, "warning": st.warning, "critical": st.error, "nodata": st.info, "pending": st.info, "data_quality": st.warning}[status](
    f"**{monitor_health_ui.LEVEL_TEXT[status]}:** {text}")
has_demo = mon.has_demo_rows(df)
if has_demo:
    st.info("This equipment includes synthetic demo readings (generated from the physical model, not plant measurements).")
st.caption(f"{len(res)} readings from {res['timestamp'].min():%d %b %Y} to {res['timestamp'].max():%d %b %Y}"
           + (f" ({len(res) - len(good)} skipped)" if len(good) < len(res) else ""))
if good.empty:
    st.dataframe(res, hide_index=True, width="stretch")
    st.stop()
last = health["trend"].iloc[-1] if health is not None and len(health["trend"]) else good.iloc[-1]


events = chart_notes.event_markers(data_notes, good["timestamp"].min(), good["timestamp"].max())


def mark_notes(fig):
    """Draw each note of this equipment as a dotted vertical line with its first words."""
    for ev in events:
        x = ev["date"].isoformat()
        fig.add_shape(type="line", x0=x, x1=x, y0=0, y1=1, xref="x", yref="paper", line=dict(color="#6B7280", width=1, dash="dot"))
        fig.add_annotation(x=x, y=1, xref="x", yref="paper", text=ev["text"], showarrow=False, textangle=-90, xanchor="left", yanchor="top",
                           font=dict(size=10, color="#6B7280"))


def line_chart(series, ytitle, hlines=(), band=None):
    fig = go.Figure()
    for name, col, color, dash in series:
        fig.add_scatter(x=good["timestamp"], y=good[col], name=name, line=dict(color=color, width=3, dash=dash))
    for y, color, label in hlines:
        fig.add_hline(y=y, line=dict(color=color, dash="dash"), annotation_text=label, annotation_position="top left")
    mark_notes(fig)
    fig.update_layout(yaxis_title=ytitle, template="plotly_white", legend=dict(orientation="h", y=1.12), margin=dict(t=30))
    st.plotly_chart(fig, width="stretch")


def data_table(frame):
    """The results table: all rows when short, the latest 1,000 when long (a browser should not draw 20,000 rows), with the whole table to download."""
    shown = frame.round({c: 3 for c in frame.select_dtypes("number").columns})
    if len(shown) > 1000:
        st.caption(f"Showing the latest 1,000 of {len(shown):,} rows. Download the whole table to see the rest.")
        st.download_button(f"Download all {len(shown):,} rows (CSV)", monitor_import_ui.csv_bytes(shown), file_name=f"PlantPulse_{eq['tag']}_analysis.csv", mime="text/csv", key="mon_all_rows_csv")
    st.dataframe(shown.tail(1000), hide_index=True, width="stretch")


def alert_table():
    if not alerts:
        st.success("No alerts. All readings are within limits.")
        return
    a = pd.DataFrame(alerts).rename(columns={"first_seen": "First seen", "severity": "Severity", "rule": "Rule", "detail": "Details"})
    st.dataframe(a, hide_index=True, width="stretch")


if kind == "heat_exchanger":
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Latest U", f"{last['u']:,.0f} W/m²K", f"{-last['u_loss_pct']:.1f}% vs clean", delta_color="inverse")
    m2.metric("Fouling resistance Rf", f"{last['rf']:.6f} m²K/W")
    m3.metric("Duty (observed)", f"{last['q_kw']:,.0f} kW")
    m4.metric("Duty lost vs clean twin", f"{last['q_expected_kw'] - last['q_kw']:,.0f} kW", f"{last['shortfall_pct']:.1f}%", delta_color="off")
    if len(health["trend"]):
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Loss of U (smoothed)", f"{last['loss_smooth']:.1f}% ± {last['sigma_smooth']:.1f}",
                  help="The median of the last trusted readings, with the uncertainty that your instruments cause (one standard deviation). The status uses this number, not one reading.")
        k2.metric("Trusted readings", f"{health['dq']['trusted']} of {health['dq']['readings']}", help="Readings that are possible and pass the heat-balance check. Only these decide the status.")
        k3.metric("Fail the heat balance", f"{health['dq']['quarantined']}", help="Quarantined readings: the hot and cold duties disagree by more than the tolerance. They are shown but not trusted.")
        k4.metric("Status", monitor_health_ui.LEVEL_TEXT[status], help="HEALTHY, WATCH or ACTION NEEDED once an alert is confirmed; CHECKING when the loss is above a level but not yet proven; DATA QUALITY when no reading can be trusted.")
    t1, t2, t3, t4, t5 = st.tabs(["U and fouling trend", "Twin: expected vs observed", "Alerts and actions", "Data", "Health details"])
    with t1:
        fig = monitor_health_ui.u_figure(health, warn, crit)
        mark_notes(fig)
        st.plotly_chart(fig, width="stretch")
        fig = monitor_health_ui.rf_figure(health, warn, crit)
        mark_notes(fig)
        st.plotly_chart(fig, width="stretch")
    with t2:
        st.write("The twin predicts the outlet temperatures of the **clean** exchanger at the same flows and inlets.")
        fig = go.Figure()
        fig.add_scatter(x=df["timestamp"], y=df["t_cold_out_c"], name="Observed cold outlet", line=dict(color=RED, width=3))
        fig.add_scatter(x=good["timestamp"], y=good["tc_out_expected"], name="Twin (clean) cold outlet",
                        line=dict(color=GRN, width=3, dash="dash"))
        mark_notes(fig)
        fig.update_layout(yaxis_title="Cold outlet temperature (°C)", template="plotly_white",
                          legend=dict(orientation="h", y=1.12), margin=dict(t=30))
        st.plotly_chart(fig, width="stretch")
        line_chart([("Duty shortfall vs clean (%)", "shortfall_pct", RED, None)], "Shortfall (%)")
    with t3:
        alert_table()
        if status in ("warning", "critical"):
            st.markdown("**Suggested actions**")
            st.write(f"- Plan cleaning or inspection. The twin says the clean exchanger would deliver about "
                     f"**{last['q_expected_kw'] - last['q_kw']:,.0f} kW more** at today's flows and inlet temperatures.")
            st.write("- Check the trend of Rf: a steady rise points to fouling; a sudden jump points to a flow or instrument change.")
            st.write("- Use the Heat Exchanger calculator to test how a different flow or temperature would change U and duty.")
    with t4:
        data_table(res)
    with t5:
        monitor_health_ui.details_tab(health, warn, crit)
else:
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Latest flow", f"{last['flow_m3_h']:,.0f} m³/h")
    m2.metric("Latest head", f"{last['head_m']:.1f} m")
    m3.metric("Deviation from pump curve", f"{last['pump_dev_pct']:+.1f}%")
    m4.metric("Deviation from system curve", f"{last['sys_dev_pct']:+.1f}%")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Trusted readings", f"{health['dq']['trusted']} of {health['dq']['readings']}", help="Readings that are possible, inside the datasheet flow range and above the static head. Only these decide the status.")
    k2.metric("Outside the pump data", f"{health['dq']['extrapolated']}", help="Readings whose flow is beyond the datasheet curve. They are shown on the chart but not used for the status.")
    k3.metric("Head deficit", f"{last['head_deficit_m']:.1f} m" if "head_deficit_m" in last.index and pd.notna(last["head_deficit_m"]) else "n/a", help="The pump-curve head at the measured flow minus the measured head, for the latest trusted reading.")
    k4.metric("Status", monitor_health_ui.LEVEL_TEXT[status], help="HEALTHY, WATCH or ACTION NEEDED once an alert is confirmed; CHECKING when a deviation is not yet proven; DATA QUALITY when the readings cannot all be true or none can be used.")
    t1, t2, t3, t4, t5 = st.tabs(["Head vs expected", "Deviation from twin", "Alerts and actions", "Data", "Health details"])
    with t1:
        fig = pump_health_ui.head_figure(health)
        mark_notes(fig)
        st.plotly_chart(fig, width="stretch")
        fig = pump_health_ui.flow_figure(health)
        mark_notes(fig)
        st.plotly_chart(fig, width="stretch")
    with t2:
        fig = pump_health_ui.deviation_figure(health)
        mark_notes(fig)
        st.plotly_chart(fig, width="stretch")
        st.caption(f"Within ±{warn:g}% of a curve is treated as normal. The thin lines are single readings; the thick lines are the median of the last {health['settings']['window']} trusted readings, which decide the status. "
                   "Pump wear shows as a negative deviation from the pump curve with the system curve matching; extra line resistance shows as a positive deviation from the system curve with the pump curve matching; "
                   "a deviation from both curves points to an instrument problem.")
    with t3:
        alert_table()
        advice = {"wear": ["Check impeller and wear rings for wear or damage.", "Check pump speed and suction conditions (strainer, NPSH).",
                           "Compare with the datasheet curve after maintenance."],
                  "resistance": ["Check that discharge and suction valves are fully open as intended.", "Check strainers, filters and scaling in the line.",
                                 "Use the What-if tab on the Pump page to see the effect of valve position."],
                  "data": ["Check the flow meter calibration and the pressure gauge zero.", "Check that the head is measured between the suction and discharge connections, and that the gauge is at the pump level.",
                           "Check the water temperature input, and the datasheet curve and static head in My Equipment."]}
        if last["cause"] in advice:
            st.markdown("**Possible causes to check**")
            for line in advice[last["cause"]]:
                st.write(f"- {line}")
    with t4:
        data_table(res)
    with t5:
        pump_health_ui.details_tab(health)


with st.expander(f"Data notes ({len(data_notes)})"):
    st.caption("Notes about this equipment's data, for example 'After chemical cleaning'. They are marked on the charts, printed in the PDF report and kept in My Equipment under Maintenance history.")
    for n_ in data_notes[:10]:
        st.markdown(f"**{n_['note_date']}**")
        st.text(n_["note"])
    with st.form(f"mon_dn_form_{eid}", clear_on_submit=True):
        dn_date = st.date_input("Date", value=date.today(), min_value=date(1990, 1, 1), max_value=date.today() + timedelta(days=366), format="DD/MM/YYYY", key=f"mon_dn_date_{eid}")
        dn_text = st.text_area("Note", max_chars=db.MAX_NOTE, key=f"mon_dn_text_{eid}", placeholder="e.g. After chemical cleaning")
        if st.form_submit_button("Add note", key=f"mon_dn_add_{eid}"):
            try:
                db.add_maintenance(user["id"], eid, dn_date, dn_text)
                flash("success", "Note added.")
            except db.DBError as err:
                st.error(str(err))

st.divider()
st.subheader("📄 PDF report")
st.caption("A two-page summary for your supervisor or plant head: status, charts, alerts, actions and method.")
note = st.text_input("Data source note (optional, printed on the report)", key="mon_note",
                     placeholder="e.g. Daily log sheets, Unit 2, shift A")
try:
    first_day, last_day = good["timestamp"].min().date().isoformat(), good["timestamp"].max().date().isoformat()
    report_events = sorted((n_ for n_ in data_notes if first_day <= n_["note_date"] <= last_day), key=lambda n_: n_["note_date"])
    pdf_bytes = report.build_report(kind, eq, res, alerts, status, text, user, note, has_demo, thresholds=(warn, crit), events=report_events,
                                    extra_sections=(monitor_health_ui.report_sections(health, warn, crit) if kind == "heat_exchanger" else pump_health_ui.report_sections(health)),
                                    balance_tol_pct=health["settings"].get("balance_tol_pct", 5.0))
    st.download_button("Download PDF report", pdf_bytes, mime="application/pdf", key="mon_pdf",
                       file_name=f"PlantPulse_{eq['tag']}_{date.today():%Y%m%d}.pdf")
except Exception as e:  # never let a report problem break the monitor page
    st.error(f"The PDF report could not be created: {e}")
