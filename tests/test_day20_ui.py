"""Package A, page tests: the import panel (mapping, dates, units, preview, rejected rows), one-reading entry, and the heat exchanger health view."""
import os, sys
from datetime import datetime
import numpy as np
import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import hx_health as hh, monitor as mon
from core import db, monitor_health_ui as mhu, monitor_import_ui as miu, report

ROOT = os.path.dirname(os.path.dirname(__file__))
DATA = os.path.join(ROOT, "tests", "data")
HX = {"area_m2": 150.0, "u_clean": 1200.0, "flow": "shell_1_2"}
PUMP = {"d_mm": 200.0, "length_m": 200.0, "material": "Commercial steel (0.045 mm)", "sum_k": 8.0, "static_m": 10.0, "curve": [[0.0, 30.0], [200.0, 25.0], [300.0, 17.0]], "eta_pct": 70.0}


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANTPULSE_DB", str(tmp_path / "d20.db"))
    db.init_db()


class FakeUpload:
    """Stands in for the object st.file_uploader returns (AppTest cannot pick a file)."""
    def __init__(self, data, name="plant.csv"):
        self._d, self.name, self.size, self.type = data, name, len(data), "text/csv"
    def getvalue(self):
        return self._d
    def read(self):
        return self._d


def upload(monkeypatch, data):
    real = st.file_uploader
    monkeypatch.setattr(st, "file_uploader", lambda label, *a, **k: FakeUpload(data) if str(k.get("key", "")).startswith("mon_file_") else real(label, *a, **k))


def start(kind="pump", params=None, tag="E-01", email="e@plant.pk"):
    at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=90).run()
    at.text_input(key="reg_name").input("Engr E"); at.text_input(key="reg_email").input(email); at.text_input(key="reg_pw").input("secret12")
    at.button(key="do_register").click().run()
    uid = at.session_state["user"]["id"]
    eid = db.add_equipment(uid, kind, tag, "Unit", params or (PUMP if kind == "pump" else HX))
    at.switch_page("views/monitor.py").run()
    return at, uid, eid


def metric(at, label):
    return next(m.value for m in at.metric if m.label == label)

def select(at, label):
    return next(s for s in at.selectbox if s.label == label)

def csv_of(rows, header):
    return ("\n".join([header] + [",".join(map(str, r)) for r in rows]) + "\n").encode()

def banner(at):
    return " ".join(x.value for x in list(at.success) + list(at.error) + list(at.warning) + list(at.info) if any(k in x.value for k in ("HEALTHY", "WATCH", "ACTION NEEDED", "CHECKING", "DATA QUALITY")))


# ====================================================================== the users own file, through the page
def test_the_users_pump_file_is_mapped_checked_and_imported(monkeypatch):
    raw = open(os.path.join(DATA, "user_pump_data.csv"), "rb").read()
    upload(monkeypatch, raw)
    at, uid, eid = start("pump", tag="Test Pump")
    assert not at.exception
    assert [select(at, l).value for l in ("Date and time", "Flow", "Head", "Water temperature (optional)")] == ["Date", "Flow_m3h", "Head_m", "Temperature_C"]
    assert not [r for r in at.radio if "mon_dord" in r.key]                                           # 13/11/2026 settles the date order: nothing to ask
    assert (metric(at, "Rows in the file"), metric(at, "Valid"), metric(at, "Rejected"), metric(at, "Dates")) == ("30", "29", "1 (3%)", "01 Nov 2026 to 30 Nov 2026")
    assert any("suspected spike" in w.value and "350" in w.value for w in at.warning)
    assert any(e.label.startswith("Rejected rows (1)") for e in at.expander)
    btn = at.button(key="mon_import")
    assert btn.label == "Import 29 valid reading(s)" and not btn.disabled
    assert db.list_logs(uid, eid) == []                                                                # nothing is saved until the button is pressed
    btn.click().run()
    assert not at.exception and len(db.list_logs(uid, eid)) == 29
    assert any("1 row(s) were rejected and not saved" in s.value for s in at.success)
    days = set(mon.df_from_logs(db.list_logs(uid, eid), "pump")["timestamp"].dt.day)
    assert 15 not in days and days == set(range(1, 31)) - {15}
    assert banner(at)                                                                                  # the pump analysis ran on the imported data

def test_the_rejected_rows_can_be_downloaded_with_their_reason(monkeypatch):
    upload(monkeypatch, open(os.path.join(DATA, "user_pump_data.csv"), "rb").read())
    at, uid, eid = start("pump")
    assert any(d.proto.label == "Download the rejected rows (CSV)" for d in at.get("download_button"))
    out = miu.csv_bytes(pd.DataFrame({"row": [3], "reason": ["=cmd|' /C calc'!A0"]}))
    assert out.startswith(b"\xef\xbb\xbf") and b"'=cmd" in out                                       # spreadsheet formulas are neutralised

# ====================================================================== dates asked for, never guessed
AMBIGUOUS = csv_of([(f"{d:02d}/02/2026 08:00", 100 + d, 20 - d * 0.1) for d in range(1, 11)], "Date,Flow_m3h,Head_m")

def test_ambiguous_dates_ask_for_the_format_and_block_the_import_until_answered(monkeypatch):
    upload(monkeypatch, AMBIGUOUS)
    at, uid, eid = start("pump")
    radio = next(r for r in at.radio if "mon_dord" in r.key)
    assert radio.value is None and at.button(key="mon_import").disabled and any("Choose the date format" in i.value for i in at.info)
    radio.set_value(miu.DAY_FIRST).run()
    assert metric(at, "Dates") == "01 Feb 2026 to 10 Feb 2026" and not at.button(key="mon_import").disabled
    next(r for r in at.radio if "mon_dord" in r.key).set_value(miu.MONTH_FIRST).run()
    assert metric(at, "Dates") == "02 Jan 2026 to 02 Oct 2026"                                        # the other reading of the same file

def test_a_file_that_mixes_date_formats_is_refused(monkeypatch):
    upload(monkeypatch, csv_of([("13/02/2026 08:00", 100, 20), ("02/14/2026 08:00", 101, 20), ("05/02/2026 08:00", 102, 20)], "Date,Flow_m3h,Head_m"))
    at, uid, eid = start("pump")
    assert any("mixes day-first dates" in e.value for e in at.error) and at.button(key="mon_import").disabled

def test_a_guessed_column_needs_the_users_confirmation(monkeypatch):
    upload(monkeypatch, csv_of([("2026-11-0%d 08:00" % d, 100 + d, 20.0) for d in range(1, 8)], "Sample date and clock,Pump Flow Rate Now,Delivered head"))
    at, uid, eid = start("pump")
    box = next(c for c in at.checkbox if "mon_conf" in c.key)
    assert at.button(key="mon_import").disabled and any("guessed from its words" in c.value for c in at.caption)
    box.check().run()
    assert not at.button(key="mon_import").disabled

def test_missing_cp_needs_an_explicit_fixed_value(monkeypatch):
    header = "Time,Hot Flow (kg/s),Hot In (°C),Hot Out (°C),Cold Flow (kg/s),Cold In (°C),Cold Out (°C)"
    rows = [("2026-11-%02d 08:00" % d, 1.5, 100, 60, 2.0, 20, 50) for d in range(1, 9)]
    upload(monkeypatch, csv_of(rows, header))
    at, uid, eid = start("heat_exchanger")
    assert at.button(key="mon_import").disabled and any("Choose the column for 'Hot Cp'" in i.value for i in at.info)
    select(at, "Hot Cp").set_value(miu.FIXED_OPT).run()
    select(at, "Cold Cp").set_value(miu.FIXED_OPT).run()
    assert at.button(key="mon_import").disabled is False and metric(at, "Valid") == "8"
    at.button(key="mon_import").click().run()
    df = mon.df_from_logs(db.list_logs(uid, eid), "heat_exchanger")
    assert len(df) == 8 and (df["cp_hot_kj_kgk"] == 4.18).all()

def test_units_in_the_headers_are_shown_and_converted(monkeypatch):
    upload(monkeypatch, csv_of([("2026-11-0%d 08:00" % d, 100 + d, 65.6168, 86) for d in range(1, 8)], "timestamp,Flow (L/s),Head (ft),Temp (F)"))
    at, uid, eid = start("pump")
    assert select(at, "Flow (L/s)").value == "L/s" and select(at, "Head (ft)").value == "ft" and select(at, "Temp (F)").value == "°F"
    at.button(key="mon_import").click().run()
    df = mon.df_from_logs(db.list_logs(uid, eid), "pump")
    assert df["flow_m3_h"].iloc[0] == pytest.approx(101 * 3.6) and df["head_m"].iloc[0] == pytest.approx(20.0, rel=1e-4)

def test_an_unreadable_file_gets_a_clear_message(monkeypatch):
    upload(monkeypatch, b"a,b,a\n1,2,3\n")
    at, uid, eid = start("pump")
    assert any("appear more than once" in e.value for e in at.error) and at.button(key="mon_import").disabled and not at.exception

# ====================================================================== one reading
def test_one_pump_reading_is_checked_and_saved():
    at, uid, eid = start("pump")
    at.number_input(key=f"mon1_flow_{eid}").set_value(120.0); at.number_input(key=f"mon1_head_{eid}").set_value(18.5)
    at.button(key=f"mon1_save_{eid}").click().run()
    assert not at.exception and len(db.list_logs(uid, eid)) == 1 and any("Reading saved" in s.value for s in at.success)
    at.button(key=f"mon1_save_{eid}").click().run()                                                    # the same minute again
    assert len(db.list_logs(uid, eid)) == 1 and any("already stored" in w.value for w in at.warning)

def test_an_impossible_single_reading_is_refused_with_the_reason():
    at, uid, eid = start("pump")
    at.number_input(key=f"mon1_flow_{eid}").set_value(0.0)
    at.button(key=f"mon1_save_{eid}").click().run()
    assert db.list_logs(uid, eid) == [] and any("not saved" in e.value and "flow must be greater than zero" in e.value for e in at.error)
    at, uid, eid = start("heat_exchanger", email="f@plant.pk")
    at.number_input(key=f"mon1_tco_{eid}").set_value(120.0)
    at.button(key=f"mon1_save_{eid}").click().run()
    assert db.list_logs(uid, eid) == [] and any("Temperature cross" in e.value for e in at.error)

def test_one_heat_exchanger_reading_is_saved_and_analysed_with_the_others():
    at, uid, eid = start("heat_exchanger")
    at.button(key="mon_demo").click().run()
    n0 = len(db.list_logs(uid, eid))
    at.number_input(key=f"mon1_mh_{eid}").set_value(1.5)
    at.button(key=f"mon1_save_{eid}").click().run()
    assert not at.exception and len(db.list_logs(uid, eid)) == n0 + 1

# ====================================================================== the health view
def test_the_health_view_shows_trusted_readings_and_the_forecast():
    at, uid, eid = start("heat_exchanger")
    at.button(key="mon_demo").click().run()
    assert not at.exception and banner(at).startswith("**ACTION NEEDED:**") or "ACTION NEEDED" in banner(at)
    assert metric(at, "Trusted readings") == "60 of 60" and metric(at, "Fail the heat balance") == "0" and metric(at, "Status") == "ACTION NEEDED"
    assert "±" in metric(at, "Loss of U (smoothed)")
    text = " ".join(m.value for m in at.markdown)
    assert "Fitted with a straight line" in text and "Time to the alarm level of 25% loss" in text
    assert any(d.proto.label == "Download the alert episodes (CSV)" for d in at.get("download_button"))
    assert any(e.label == "How the status is decided" for e in at.expander)

def test_a_strict_tolerance_quarantines_readings_and_says_so():
    at, uid, eid = start("heat_exchanger")
    at.button(key="mon_demo").click().run()
    at.number_input(key=f"mon_tol_{eid}").set_value(0.5).run()
    q = int(metric(at, "Fail the heat balance"))
    assert q > 0 and metric(at, "Trusted readings") == f"{60 - q} of 60"
    assert any("Heat balance fails" in " ".join(map(str, r)) for df_ in at.dataframe for r in df_.value.to_numpy())

def test_the_settings_panel_explains_a_suggested_tolerance():
    at, uid, eid = start("heat_exchanger")
    at.button(key="mon_demo").click().run()
    assert any("A tolerance of about" in c.value and "is suggested" in c.value for c in at.caption)
    assert at.number_input(key=f"mon_tol_{eid}").value == 5.0 and at.number_input(key=f"mon_st_{eid}").value == 0.3 and at.number_input(key=f"mon_sm_{eid}").value == 1.0

def test_asking_for_an_as_cleaned_baseline_without_a_cleaning_falls_back_and_says_so():
    at, uid, eid = start("heat_exchanger")
    at.button(key="mon_demo").click().run()
    at.radio(key=f"mon_base_{eid}").set_value(mhu.AS_CLEANED).run()
    assert not at.exception and any("design clean U is used" in w.value for w in at.warning)

def test_a_cleaning_note_gives_the_recovery_table_and_an_as_cleaned_baseline():
    at, uid, eid = start("heat_exchanger")
    rf = lambda d: ((1 / 0.7 - 1) / 1200 * d / 30) if d < 30 else (1 / 1150 - 1 / 1200)
    rows = []
    for i in range(50):
        u = 1 / (1 / 1200 + rf(i))
        tho, tco = mon.predict_outlets("shell_1_2", u * 150.0, 20 * 4180, 25 * 4180, 100.0, 20.0)[:2]
        rows.append((datetime(2026, 10, 1 + i // 31 * 0, 8) if False else pd.Timestamp("2026-09-01") + pd.Timedelta(days=i), 20.0, 4.18, 100.0, tho, 25.0, 4.18, 20.0, tco))
    df = pd.DataFrame(rows, columns=mon.HX_COLUMNS)
    db.add_logs_bulk(uid, eid, mon.rows_for_db(df))
    db.add_maintenance(uid, eid, (pd.Timestamp("2026-09-01") + pd.Timedelta(days=30)).date(), "Chemical cleaning of the tube bundle")
    at.switch_page("views/monitor.py").run()
    assert not at.exception
    assert any(any("Recovery of lost U" in str(c) for c in d.value.columns) for d in at.dataframe)
    at.radio(key=f"mon_base_{eid}").set_value(mhu.AS_CLEANED).run()
    assert any("as-cleaned U of" in c.value for c in at.caption) and not at.exception

# ====================================================================== charts and the report
def _health(n=60, quarantine=()):
    from tests.test_day20_health import synth_hx
    df = synth_hx(n, rf=lambda d: (1 / 0.7 - 1) / 800 / n * d, seed=2, sigma_t=0.05, sigma_m=0.2)
    for i in quarantine:
        df.loc[i, "m_cold_kg_s"] *= 1.2
    return hh.assess(df, {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_1_2"}, 10, 25), df

def test_the_u_chart_has_the_observed_band_smoothed_and_quarantined_series():
    h, df = _health(quarantine=(5, 6))
    fig = mhu.u_figure(h, 10, 25)
    names = [t.name for t in fig.data]
    assert names[0] == "Observed U" and "90% uncertainty of U" in names and any(n.startswith("Smoothed U") for n in names) and "Fails heat balance (not trusted)" in names
    q = next(t for t in fig.data if t.name.startswith("Fails"))
    assert list(q.x) == list(h["res"].loc[[5, 6], "timestamp"]) and len(fig.layout.shapes) == 3
    band = next(t for t in fig.data if t.name == "90% uncertainty of U")
    t = h["trend"]
    assert max(band.y) == pytest.approx(max(t["u"] * (1 + 1.645 * t["u_rel_sigma"])))
    levels = sorted(round(s.y0, 6) for s in fig.layout.shapes)
    assert levels == sorted(round(800 * (1 - x / 100), 6) for x in (0, 10, 25))

def test_the_rf_chart_draws_the_fit_and_the_alert_levels_in_rf_units():
    h, df = _health()
    fig = mhu.rf_figure(h, 10, 25)
    assert fig.data[0].name == "Fouling resistance Rf" and any("Fit" in (t.name or "") for t in fig.data)
    ys = sorted(s.y0 for s in fig.layout.shapes)
    assert ys == pytest.approx(sorted((1 / 800) * (1 / (1 - x / 100) - 1) for x in (10, 25)))

def test_the_pdf_report_carries_the_new_sections_for_every_status_and_for_2_4_shells():
    pymupdf = pytest.importorskip("pymupdf")
    h, df = _health(quarantine=(5,))
    eq = {"tag": "E-9", "name": "Test", "location": "Unit 2", "kind": "heat_exchanger", "params": {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_2_4"}}
    for status in ("ok", "warning", "critical", "nodata", "pending", "data_quality"):
        pdf = report.build_report("heat_exchanger", eq, h["res"], h["alerts"], status, "text", {"name": "A", "role": "engineer"}, "", False, (10.0, 25.0), None,
                                  extra_sections=mhu.report_sections(h, 10, 25), balance_tol_pct=5.0)
        assert pdf[:5] == b"%PDF-"
    text = "".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
    for needle in ("Data quality", "Fouling forecast", "Alert episodes", "2 shell passes / 4 tube passes", "mismatch above 5%", "Assumed instrument uncertainty"):
        assert needle in text, needle


# ====================================================================== two shells in series across the app
def test_a_two_shell_exchanger_works_in_the_monitor_the_equipment_page_the_export_and_the_report():
    from core.equipment_export import equipment_csv
    params = {"area_m2": 150.0, "u_clean": 1200.0, "flow": "shell_2_4"}
    at, uid, eid = start("heat_exchanger", params, tag="HX-24", email="s@plant.pk")
    at.button(key="mon_demo").click().run()
    assert not at.exception and "ACTION NEEDED" in banner(at) and metric(at, "Trusted readings") == "60 of 60"
    res = mon.analyze_hx(mon.df_from_logs(db.list_logs(uid, eid), "heat_exchanger"), params)
    assert (res["error"] == "").all() and (res["f"] > 0.75).all() and (res["f"] < 1.0).all()           # F of two shells is between one shell and counter-flow
    at.switch_page("views/equipment.py").run()
    assert not at.exception and any("2 shell passes / 4 tube passes" in c.value for c in list(at.caption) + list(at.markdown))
    text = equipment_csv(db.list_equipment(uid))
    assert "2 shell passes / 4 tube passes" in text

def test_the_equipment_form_offers_two_shells():
    from core.templates import FLOW_LABELS
    assert list(FLOW_LABELS) == ["counter", "parallel", "shell_1_2", "shell_2_4"] and FLOW_LABELS["shell_2_4"] == "2 shell passes / 4 tube passes"
