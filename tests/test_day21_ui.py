"""Package B, page tests: the pump twin, the fleet overview, the reading window, the analysis memo, downsampled charts and the pump report."""
import math, os, sys, time
import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from calc_engine import monitor as mon, pump_health as ph, pump_pipe as pp
from core import db, monitor_fleet_ui, pump_health_ui, report
from test_day20_ui import PUMP, HX, banner, csv_of, metric, start, upload
from test_day21 import P, pump_series, wear_ramp, suction_for

DATA = os.path.join(os.path.dirname(__file__), "data")


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANTPULSE_DB", str(tmp_path / "d21.db"))
    db.init_db()


def load(uid, eid, df, demo=False):
    db.add_logs_bulk(uid, eid, mon.rows_for_db(df, demo=demo))


def texts(at):
    return " ".join(m.value for m in list(at.markdown) + list(at.caption) + list(at.success) + list(at.warning) + list(at.error) + list(at.info))


# ====================================================================== the pump twin on the page
def test_the_users_file_is_called_an_instrument_problem_with_the_reason(monkeypatch):
    upload(monkeypatch, open(os.path.join(DATA, "user_pump_data.csv"), "rb").read())
    at, uid, eid = start("pump", tag="Test Pump")
    at.button(key="mon_import").click().run()
    assert not at.exception and "DATA QUALITY" in banner(at) and "fit neither pump wear nor extra resistance" in banner(at)
    assert metric(at, "Trusted readings") == "28 of 29" and metric(at, "Outside the pump data") == "1" and metric(at, "Status") == "DATA QUALITY"
    rules = " ".join(" ".join(map(str, r)) for d in at.dataframe for r in d.value.to_numpy())
    assert "outside the pump data range (0 to 300 m³/h)" in rules and "check the instruments" in rules
    assert any("Check the flow meter calibration and the pressure gauge zero" in w.value for w in at.markdown)

@pytest.mark.parametrize("scenario,label,text", [("Healthy pump", "HEALTHY", "Head matches both curves"), ("Valve throttled / line blocked", "ACTION NEEDED", "above the system curve"),
                                                 ("Worn pump", "ACTION NEEDED", "below the pump curve")])
def test_the_demo_scenarios_get_the_right_physical_diagnosis(scenario, label, text):
    at, uid, eid = start("pump")
    at.selectbox(key="mon_scn").set_value(scenario)
    at.button(key="mon_demo").click().run()
    assert not at.exception and label in banner(at) and text in banner(at)
    assert any(e.label == "How the status is decided" for e in at.expander)

def test_the_deviation_and_head_charts_are_the_new_ones():
    at, uid, eid = start("pump")
    at.selectbox(key="mon_scn").set_value("Worn pump")
    at.button(key="mon_demo").click().run()
    figs = [__import__("json").loads(c.proto.spec) for c in at.get("plotly_chart")]
    names = [[t.get("name") for t in f["data"]] for f in figs]
    assert any(n[:3] == ["Measured head", "Expected on pump curve", "Expected on system curve"] for n in names)
    assert any("Vs pump curve (%)" in n and any(x and x.startswith("Vs pump curve, median of 5") for x in n) for n in names)

def test_pump_alert_levels_are_session_settings_and_change_the_status():
    at, uid, eid = start("pump")
    at.selectbox(key="mon_scn").set_value("Worn pump")
    at.button(key="mon_demo").click().run()
    assert "ACTION NEEDED" in banner(at)
    at.number_input(key=f"mon_pwarn_{eid}").set_value(20.0)
    at.number_input(key=f"mon_pcrit_{eid}").set_value(40.0).run()
    assert not at.exception and "HEALTHY" in banner(at) and "ACTION NEEDED" not in banner(at) and "DATA QUALITY" not in banner(at)
    at.number_input(key=f"mon_pwarn_{eid}").set_value(10.0)
    at.number_input(key=f"mon_pcrit_{eid}").set_value(8.0).run()
    assert any("alarm level" in e.value for e in at.error)
    assert db.get_alert_settings(uid, eid)["u_warn_pct"] == 10.0                                          # nothing about the pump was written to the database (these are the untouched heat exchanger defaults)

def test_a_missing_water_temperature_is_flagged_and_the_assumed_value_is_a_setting(monkeypatch):
    upload(monkeypatch, csv_of([("2026-11-%02d 08:00" % d, 280 + d % 3, 17.0 + 0.1 * (d % 4)) for d in range(1, 15)], "timestamp,flow_m3_h,head_m"))
    at, uid, eid = start("pump")
    at.button(key="mon_import").click().run()
    assert any("Water temperature assumed for 14 reading(s)" in " ".join(map(str, r)) for d in at.dataframe for r in d.value.to_numpy())
    assert at.number_input(key=f"mon_ptemp_{eid}").value == 30.0
    at.number_input(key=f"mon_ptemp_{eid}").set_value(60.0).run()
    assert any("60 °C was used" in " ".join(map(str, r)) for d in at.dataframe for r in d.value.to_numpy())

def test_power_and_suction_columns_give_efficiency_and_a_cavitation_check(monkeypatch):
    rows = []
    for d in range(1, 13):
        q = 280 + d % 3
        rows.append(("2026-11-%02d 08:00" % d, q, 17.5 + 0.05 * (d % 3), 30, 32.0, suction_for(9.0, flow=q) / 100.0))
    upload(monkeypatch, csv_of(rows, "timestamp,flow_m3_h,head_m,water_temp_c,Motor power (kW),Suction pressure (bar abs)"))
    at, uid, eid = start("pump")
    labels = [s.label for s in at.selectbox]
    assert "Electrical power (optional)" in labels and "Suction pressure, absolute (optional)" in labels
    at.button(key="mon_import").click().run()
    stored = mon.df_from_logs(db.list_logs(uid, eid), "pump")
    assert {"power_kw", "suction_kpa"} <= set(stored.columns) and stored["power_kw"].iloc[0] == 32.0 and stored["suction_kpa"].iloc[0] == pytest.approx(suction_for(9.0, flow=stored["flow_m3_h"].iloc[0]), rel=1e-6)
    assert "Not evaluated" not in texts(at) or "Enter the NPSH required" in texts(at)                   # before the NPSH required is known, the page says what is missing
    assert "Enter the NPSH required (from the datasheet)" in texts(at)
    at.number_input(key=f"mon_pnpsh_{eid}").set_value(4.5).run()
    assert not at.exception and metric(at, "NPSH available") == "9.0 m" and metric(at, "NPSH required") == "4.5 m" and metric(at, "Margin") == "+4.5 m"
    assert metric(at, "Specific energy").endswith("kWh/m³") and metric(at, "Overall efficiency").endswith("%")
    at.number_input(key=f"mon_pnpsh_{eid}").set_value(8.8).run()
    assert any("cavitation risk" in w.value.lower() for w in at.warning)

def test_the_pump_report_has_the_new_sections_and_no_old_claims():
    pymupdf = pytest.importorskip("pymupdf")
    df = pump_series(80, scale=wear_ramp(0.15, 80), noise_h=0.005, noise_q=0.005, seed=3)
    df.loc[10, "flow_m3_h"] = 340.0
    h = ph.assess(df, P)
    eq = {"tag": "P-1", "name": "Cooling pump", "location": "Unit 2", "kind": "pump", "params": P}
    for status in ("ok", "warning", "critical", "nodata", "pending", "data_quality"):
        pdf = report.build_report("pump", eq, h["res"], h["alerts"], status, "text", {"name": "A", "role": "engineer"}, "", False, (5.0, 10.0), None,
                                  extra_sections=pump_health_ui.report_sections(h), balance_tol_pct=5.0)
        assert pdf[:5] == b"%PDF-"
    text = "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
    for needle in ("Data quality", "What the readings say", "Alert episodes", "Colebrook-White", "Levels: watch at 5% and alarm at 10%", "outside the pump data range"):
        assert needle in text, needle
    assert "Swamee-Jain" not in text and "two consecutive readings" not in text

# ====================================================================== the fleet overview
def three_items(monkeypatch):
    monkeypatch.setattr(monitor_fleet_ui, "now", lambda: pd.Timestamp("2026-12-06 09:00"))
    at, uid, p_eid = start("pump", tag="P-OK")
    hx_eid = db.add_equipment(uid, "heat_exchanger", "HX-FOUL", "Unit 1", HX)
    empty_eid = db.add_equipment(uid, "pump", "P-NEW", "Unit 3", PUMP)
    load(uid, p_eid, pump_series(40, start="2026-10-01"))                                                 # healthy, but the last reading is on 9 November: four weeks before the pinned "now"
    from test_day20_health import synth_hx
    load(uid, hx_eid, synth_hx(60, rf=lambda d: (1 / 0.65 - 1) / 800 / 59 * d, start="2026-09-01"))      # fouled, last reading on 30 October
    at.session_state["fleet_version"] = at.session_state["fleet_version"] + 1 if "fleet_version" in at.session_state else 1      # what a change made on the page does
    return at, uid, p_eid, hx_eid, empty_eid

def test_the_fleet_overview_lists_every_equipment_worst_first_with_reasons(monkeypatch):
    at, uid, p_eid, hx_eid, empty_eid = three_items(monkeypatch)
    at.switch_page("views/monitor.py").run()
    assert not at.exception
    title = next(e.label for e in at.expander if e.label.startswith("Fleet overview"))
    assert title == "Fleet overview: 3 equipment (1 need action, 1 stale)"
    flat = " | ".join(m.value for m in at.markdown)
    for needle in ("HX-FOUL (heat exchanger)", "🔴 ACTION NEEDED", "P-OK (pump)", "⚪ STALE", "P-NEW (pump)", "⚫ NO DATA", "No readings yet. Upload a file or enter a reading.", "No reading for 27 days"):
        assert needle in flat, needle
    assert "No reading for 30 days" in flat or "No reading for 37 days" in flat                              # the fouled exchanger is an alarm and says its data are old
    opens = [b.key for b in at.button if b.key and b.key.startswith("fleet_open_")]
    assert opens == [f"fleet_open_{hx_eid}", f"fleet_open_{p_eid}", f"fleet_open_{empty_eid}"]               # worst first: alarm, stale, no data

def test_one_click_opens_that_equipment_in_the_monitor(monkeypatch):
    at, uid, p_eid, hx_eid, empty_eid = three_items(monkeypatch)
    at.switch_page("views/monitor.py").run()
    first = next(s for s in at.selectbox if s.key == "mon_eq")
    assert first.value.startswith("P-OK")
    at.button(key=f"fleet_open_{hx_eid}").click().run()
    assert next(s for s in at.selectbox if s.key == "mon_eq").value.startswith("HX-FOUL") and not at.exception
    assert "Loss of U (smoothed)" in [m.label for m in at.metric]

def test_old_healthy_data_are_stale_and_never_called_healthy(monkeypatch):
    at, uid, p_eid, hx_eid, empty_eid = three_items(monkeypatch)
    from calc_engine import fleet
    items = db.list_equipment(uid)
    rows = {r["tag"]: r for r in (fleet.summarize(e, db.list_logs(uid, e["id"]), db.get_alert_settings(uid, e["id"]), pd.Timestamp("2026-12-06 09:00")) for e in items)}
    assert rows["P-OK"]["status"] == "stale" and rows["P-OK"]["why"][0].startswith("No reading for ") and rows["P-NEW"]["status"] == "nodata"
    assert rows["HX-FOUL"]["status"] == "critical"

def test_the_fleet_is_recomputed_after_a_change_but_not_on_every_click(monkeypatch):
    at, uid, p_eid, hx_eid, empty_eid = three_items(monkeypatch)
    calls = []
    from calc_engine import fleet
    real = fleet.summarize
    monkeypatch.setattr(fleet, "summarize", lambda *a, **k: (calls.append(a[0]["tag"]), real(*a, **k))[1])
    at.switch_page("views/monitor.py").run()
    n1 = len(calls)
    assert n1 == 3
    at.radio(key=f"mon_range_{p_eid}").set_value("Last 30 days").run()
    assert len(calls) == n1                                                                                # a click that changes no data recomputes nothing
    at.selectbox(key="mon_scn").set_value("Worn pump")
    at.button(key="mon_demo").click().run()                                                                # a change of data does
    assert len(calls) > n1

# ====================================================================== window, memo and thinning
def test_the_reading_window_limits_the_analysis_and_says_so():
    at, uid, eid = start("pump")
    load(uid, eid, pump_series(100, scale=wear_ramp(0.15, 100), noise_h=0.005, noise_q=0.005, seed=2))
    at.switch_page("views/monitor.py").run()
    assert metric(at, "Trusted readings") == "100 of 100"
    at.radio(key=f"mon_range_{eid}").set_value("Last 7 days").run()
    assert not at.exception and metric(at, "Trusted readings") == "8 of 8" and any("Using the 8 readings of the last 7 days out of 100 stored" in c.value for c in at.caption)
    at.radio(key=f"mon_range_{eid}").set_value("All readings").run()
    assert metric(at, "Trusted readings") == "100 of 100"

def test_the_analysis_is_not_repeated_when_nothing_relevant_changed(monkeypatch):
    at, uid, eid = start("pump")
    load(uid, eid, pump_series(60, scale=wear_ramp(0.15, 60), noise_h=0.005, noise_q=0.005, seed=2))
    calls = []
    real = ph.assess
    monkeypatch.setattr(ph, "assess", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    at.switch_page("views/monitor.py").run()
    assert len(calls) == 1
    at.radio(key=f"mon_range_{eid}").set_value("All readings").run()                                      # the same choice: same data, same settings
    assert len(calls) == 1
    at.number_input(key=f"mon_pwarn_{eid}").set_value(6.0).run()                                          # a setting that matters
    assert len(calls) == 2

def test_the_charts_stay_light_for_twenty_thousand_readings():
    base = pump_series(60, scale=wear_ramp(0.15, 60), noise_h=0.01, noise_q=0.01)
    big = pd.concat([base] * 334, ignore_index=True)
    big["timestamp"] = pd.date_range("2026-01-01", periods=len(big), freq="1h")
    h = ph.assess(big, P)
    for fig in (pump_health_ui.head_figure(h), pump_health_ui.flow_figure(h), pump_health_ui.deviation_figure(h)):
        assert all(len(t.x) <= 2000 for t in fig.data)
    r = h["res"]
    head = pump_health_ui.head_figure(h).data[0]
    assert max(head.y) == r.loc[r["trend_ok"], "head_m"].max() and min(head.y) == r.loc[r["trend_ok"], "head_m"].min()          # no peak or dip lost

def test_a_large_history_loads_shows_one_thousand_rows_and_offers_the_whole_table():
    at, uid, eid = start("pump")
    base = pump_series(60, scale=wear_ramp(0.15, 60), noise_h=0.01, noise_q=0.01)
    big = pd.concat([base] * 40, ignore_index=True)
    big["timestamp"] = pd.date_range("2026-01-01", periods=len(big), freq="1h")
    load(uid, eid, big)
    at.switch_page("views/monitor.py").run()
    assert not at.exception and any(c.value.startswith("Showing the latest 1,000 of 2,400 rows") for c in at.caption)
    assert any(d.proto.label == "Download all 2,400 rows (CSV)" for d in at.get("download_button"))
    assert max(len(d.value) for d in at.dataframe) <= 1000
