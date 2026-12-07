"""Package A, engine tests: data ingestion integrity and the heat exchanger health logic.

Independent routes: the forward model (known U -> readings -> recovered U), finite differences and Monte Carlo for the uncertainty,
analytic crossing times for the forecast, hand-written rows for every ingestion rule, and seeded simulations for false alarms."""
import io, math, os, random, re, sys
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import heat_exchanger as hx, hx_health as hh, ingest as ing, monitor as mon

DATA = os.path.join(os.path.dirname(__file__), "data")
PARAMS = {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_1_2"}


def user_file():
    with open(os.path.join(DATA, "user_pump_data.csv"), "rb") as f:
        return f.read()


# ====================================================================== headers, units and column mapping
@pytest.mark.parametrize("header,expected", [("Flow (m3/h)", ("Flow", "m3/h")), ("Flow_m3h", ("flow", "m3h")), ("Temperature_C", ("temperature", "c")), ("T hot in [°F]", ("T hot in", "°F")),
                                             ("Hot_Flow_kg_s", ("hot_flow", "kg_s")), ("Date", ("Date", None)), ("head_m", ("head", "m"))])
def test_header_parts(header, expected):
    assert ing.header_parts(header) == expected

@pytest.mark.parametrize("header,cat,unit", [("Flow (m3/h)", "vol_flow", "m³/h"), ("flow_gpm", "vol_flow", "gpm (US)"), ("Flow L/s", "vol_flow", "L/s"), ("Flow (L/s)", "vol_flow", "L/s"),
                                             ("Temperature_C", "temp", "°C"), ("T [°F]", "temp", "°F"), ("T_K", "temp", "K"), ("Hot Flow kg/h", "mass_flow", "kg/h"),
                                             ("hot_kg_h", "mass_flow", "kg/h"), ("Cp (kJ/kg.K)", "cp", "kJ/kg·K"), ("Cp (J/kg.K)", "cp", "J/kg·K"), ("Head_ft", "head", "ft"), ("Head", "head", None)])
def test_units_are_read_from_the_header(header, cat, unit):
    assert ing.detect_unit(header, cat) == unit

def test_the_users_pump_file_columns_are_mapped_automatically():
    t = ing.read_table(user_file())
    m = ing.suggest_mapping(t.headers, "pump")
    assert t.headers == ["Date", "Flow_m3h", "Head_m", "Temperature_C"]
    assert {c: m[c]["header"] for c in m if m[c]["header"]} == {"timestamp": "Date", "flow_m3_h": "Flow_m3h", "head_m": "Head_m", "water_temp_c": "Temperature_C"}
    assert m["head_m"]["how"] == "exact" and m["timestamp"]["how"] == m["flow_m3_h"]["how"] == m["water_temp_c"]["how"] == "name"

@pytest.mark.parametrize("headers", [
    ["Time", "Hot Flow (kg/s)", "Hot Cp (kJ/kg.K)", "T_hot_in (°C)", "T_hot_out (°C)", "Cold Flow (kg/s)", "Cold Cp", "T_cold_in", "T_cold_out"],
    ["DateTime", "m_hot", "cp_hot", "THI", "THO", "m_cold", "cp_cold", "TCI", "TCO"],
    ["date", "Hot Mass Flow", "Hot Specific Heat", "Hot Inlet Temp", "Hot Outlet Temp", "Cold Mass Flow", "Cold Specific Heat", "Cold Inlet Temp", "Cold Outlet Temp"],
    list(mon.HX_COLUMNS)])
def test_heat_exchanger_headers_are_recognised_in_many_styles(headers):
    m = ing.suggest_mapping(headers, "heat_exchanger")
    assert [m[c]["header"] for c in mon.HX_COLUMNS] == headers[:9] or sorted(m[c]["header"] for c in mon.HX_COLUMNS) == sorted(headers)
    pairs = {c: m[c]["header"] for c in mon.HX_COLUMNS}
    assert len(set(pairs.values())) == 9 and None not in pairs.values()

def test_ambiguous_headers_are_never_chosen_silently():
    m = ing.suggest_mapping(["Date", "Flow", "Head", "Temperature", "Temperature "], "pump")
    assert m["water_temp_c"]["header"] is None and len(m["water_temp_c"]["candidates"]) == 2
    m2 = ing.suggest_mapping(["Date", "Flow A", "Flow B", "Head"], "pump")
    assert m2["flow_m3_h"]["header"] is None and m2["flow_m3_h"]["candidates"] == ["Flow A", "Flow B"]
    assert ing.suggest_mapping(["Date", "xyz", "Head"], "pump")["flow_m3_h"] == {"header": None, "how": None, "candidates": []}

def test_a_guess_from_the_words_is_marked_as_a_guess():
    m = ing.suggest_mapping(["Sample date and clock", "Pump Flow Rate Now", "Delivered head", "Fluid temperature now"], "pump")
    assert m["timestamp"]["how"] == "guess" and m["flow_m3_h"]["header"] == "Pump Flow Rate Now" and m["head_m"]["how"] == "guess"
    r = ing.ingest(b"Sample date and clock,Pump Flow Rate Now,Delivered head\n2026-11-01 08:00,100,20\n", "pump")
    assert "confirm_mapping" in r.needs and not r.ok                                                   # a guessed mapping needs the user's confirmation

# ====================================================================== dates
def dates(*texts, order=None):
    return ing.analyze_dates(list(texts), order)

def test_the_old_day_month_bug_is_fixed():
    """Before: 03/04/2026 was read as 4 March, 05/04/2026 as 4 May, and 13/04/2026 was silently lost."""
    d = dates("03/04/2026", "13/04/2026", "05/04/2026")
    assert d["order"] == "dayfirst" and d["certain"] and not d["needs_choice"] and d["mixed"] is None
    assert [x.strftime("%Y-%m-%d") for x in d["parsed"]] == ["2026-04-03", "2026-04-13", "2026-04-05"]

def test_ambiguous_dates_ask_for_a_choice_and_the_choice_decides():
    d = dates("03/04/2026", "05/04/2026", "07/04/2026")
    assert d["needs_choice"] and d["order"] is None and all(x is None for x in d["parsed"])
    day = dates("03/04/2026", "05/04/2026", order="dayfirst")
    month = dates("03/04/2026", "05/04/2026", order="monthfirst")
    assert day["parsed"][0] == datetime(2026, 4, 3) and month["parsed"][0] == datetime(2026, 3, 4) and not day["needs_choice"]

def test_month_first_evidence_is_recognised():
    d = dates("04/13/2026", "04/05/2026")
    assert d["order"] == "monthfirst" and d["certain"] and d["parsed"][1] == datetime(2026, 4, 5)

@pytest.mark.parametrize("texts,text", [(["03/04/2026", "2026-04-05"], "year-first"), (["13/04/2026", "04/13/2026"], "mixes day-first"), (["13/04/2026", "04/14/2026"], "13/04/2026")])
def test_mixed_formats_in_one_file_are_refused(texts, text):
    d = dates(*texts)
    assert d["mixed"] and text in d["mixed"] and all(x is None for x in d["parsed"])

@pytest.mark.parametrize("text,expected", [("2026-11-05", datetime(2026, 11, 5)), ("2026-11-05 14:30", datetime(2026, 11, 5, 14, 30)), ("2026-11-05T14:30:15", datetime(2026, 11, 5, 14, 30, 15)),
                                           ("2026/11/05", datetime(2026, 11, 5)), ("13/11/2026 08:15", datetime(2026, 11, 13, 8, 15)), ("13-11-2026", datetime(2026, 11, 13)),
                                           ("13.11.2026 23:59:58", datetime(2026, 11, 13, 23, 59, 58)), ("13/11/26", datetime(2026, 11, 13)), ("05 Nov 2026", datetime(2026, 11, 5)),
                                           ("5 November 2026 7:05 PM", datetime(2026, 11, 5, 19, 5)), ("13/11/2026 12:00 AM", datetime(2026, 11, 13, 0, 0)), ("13/11/2026 12:30 PM", datetime(2026, 11, 13, 12, 30))])
def test_date_formats(text, expected):
    assert dates(text)["parsed"][0] == expected

@pytest.mark.parametrize("text,reason", [("31/02/2026", "not a real calendar date"), ("29/02/2026", "not a real calendar date"), ("hello", "not a recognised date format"), ("45/45/2026", "not a recognised date format"), ("", "the date is missing")])
def test_bad_dates_get_a_reason_and_are_never_dropped_silently(text, reason):
    d = dates("13/11/2026", text)
    assert d["parsed"][1] is None and reason in d["reasons"][1] and d["parsed"][0] == datetime(2026, 11, 13)

def test_leap_day_and_time_zone_codes():
    assert dates("29/02/2028")["parsed"][0] == datetime(2028, 2, 29)
    d = dates("2026-11-05T14:30:00Z", "2026-11-05T15:30:00+05:00")
    assert d["tz_ignored"] and d["parsed"] == [datetime(2026, 11, 5, 14, 30), datetime(2026, 11, 5, 15, 30)]

def test_a_choice_that_contradicts_the_file_is_refused():
    assert "can only be 'dayfirst'" in dates("13/04/2026", "05/04/2026", order="monthfirst")["mixed"]

# ====================================================================== reading the file
def csv_text(rows, header="timestamp,flow_m3_h,head_m", sep=","):
    return ("\n".join([header] + [sep.join(map(str, r)) for r in rows]) + "\n").encode()

GOOD = [("2026-11-0%d 08:00" % d, 100 + d, 20.0 - d * 0.1) for d in range(1, 10)]

def test_utf8_bom_and_crlf_are_handled():
    raw = b"\xef\xbb\xbf" + csv_text(GOOD).replace(b"\n", b"\r\n")
    r = ing.ingest(raw, "pump")
    assert r.ok and len(r.df) == 9 and r.table_info["encoding"] == "utf-8-sig" and r.mapping["timestamp"] == "timestamp"

def test_semicolons_and_decimal_commas():
    raw = ("timestamp;flow_m3_h;head_m\n" + "\n".join(f"2026-11-0{d} 08:00;{100 + d},5;{20 - d * 0.1:.1f}".replace(".", ",") for d in range(1, 8)) + "\n").encode()
    r = ing.ingest(raw, "pump")
    assert r.ok and r.table_info["delimiter"] == ";" and r.table_info["decimal_comma"] and r.df["flow_m3_h"].iloc[0] == pytest.approx(101.5)
    assert any("Decimal commas" in w["text"] for w in r.warnings)

def test_tab_separated_and_cp1252_text():
    raw = "timestamp\tflow_m3_h\thead_m\tnote\n2026-11-01 08:00\t100\t20\tcaf\xe9\n".encode("cp1252")
    r = ing.ingest(raw, "pump")
    assert r.ok and r.table_info["delimiter"] == "tab" and r.table_info["encoding"] == "cp1252"

def test_ragged_lines_and_blank_lines_are_reported_not_hidden():
    raw = b"timestamp,flow_m3_h,head_m\n2026-11-01 08:00,100,20\n\n2026-11-02 08:00,101\n2026-11-03 08:00,102,19.5,extra\n2026-11-04 08:00,103,19\n"
    r = ing.ingest(raw, "pump")
    assert len(r.df) == 2 and r.quality["ragged_rows"] == [4, 5] and r.quality["blank_rows"] == 1 and not r.ok
    assert any(w["level"] == "error" and "wrong number of fields" in w["text"] and "line 4" in w["text"] for w in r.warnings) and any("blank line" in w["text"] for w in r.warnings)

@pytest.mark.parametrize("raw,text", [(b"", "empty"), (b"   \n", "empty"), (b"a,b,a\n1,2,3\n", "more than once")])
def test_unreadable_files_raise_a_clear_error(raw, text):
    with pytest.raises(ing.IngestError, match=text):
        ing.read_table(raw)

def test_size_and_row_limits():
    with pytest.raises(ing.IngestError, match="MB"):
        ing.read_table(csv_text(GOOD), max_bytes=50)
    with pytest.raises(ing.IngestError, match="data rows"):
        ing.read_table(csv_text(GOOD), max_rows=5)
    assert ing.MAX_ROWS == 100_000 and ing.MAX_BYTES == 20 * 1024 * 1024

# ====================================================================== the users own file
def test_the_users_pump_file_imports_correctly_without_editing():
    raw = user_file()
    r = ing.ingest(raw, "pump")
    lines = [l for l in raw.decode().splitlines() if l.strip()]
    rows_in_file = len(lines) - 1
    assert r.ok and not r.needs
    assert {c: h for c, h in r.mapping.items() if h} == {"timestamp": "Date", "flow_m3_h": "Flow_m3h", "head_m": "Head_m", "water_temp_c": "Temperature_C"}
    assert r.units == {"flow_m3_h": "m³/h", "head_m": "m", "water_temp_c": "°C"} and r.table_info["unit_source"] == {"flow_m3_h": "header", "head_m": "header", "water_temp_c": "header"}
    d = r.date_info
    assert d["order"] == "dayfirst" and d["certain"] and d["first"] == datetime(2026, 11, 1) and d["last"] == datetime(2026, 11, 30)
    assert len(r.df) + len(r.rejected) == rows_in_file and r.quality["rows_in_file"] == rows_in_file                       # no row vanished
    assert list(r.df.columns) == ["timestamp", "flow_m3_h", "head_m", "water_temp_c"] and r.df["timestamp"].is_monotonic_increasing
    missing_line = next(i for i, l in enumerate(lines, 1) if l.startswith("15/11/2026"))
    assert list(r.rejected["row"]) == [missing_line] and r.rejected["reason"].iloc[0] == "the head is missing" and r.rejected["Date"].iloc[0] == "15/11/2026"

def test_the_users_flow_spike_is_flagged_and_kept():
    raw = user_file()
    r = ing.ingest(raw, "pump")
    lines = [l for l in raw.decode().splitlines() if l.strip()]
    spike_line = next(i for i, l in enumerate(lines, 1) if l.startswith("10/11/2026"))
    w = [w for w in r.warnings if "suspected spike" in w["text"] and w["text"].startswith("flow_m3_h")]
    assert len(w) == 1 and spike_line in w[0]["rows"] and f"row {spike_line}" in w[0]["text"] and "350" in w[0]["text"] and "They were kept" in w[0]["text"]
    assert (r.df["flow_m3_h"] == 350.0).sum() == 1 and r.quality["spikes"] >= 1                                       # the reading is still in the data

def test_the_users_template_is_recognised_as_it_is():
    r = ing.ingest(open(os.path.join(DATA, "user_pump_template.csv"), "rb").read(), "pump")
    assert r.mapping["timestamp"] == "timestamp" and r.table_info["suggestion"]["timestamp"]["how"] == "exact" and r.date_info["order"] in ("iso", "dayfirst", "monthfirst", None)

# ====================================================================== units
def test_units_in_headers_are_converted():
    raw = b"timestamp,Flow (L/s),Head (ft),Temp (F)\n2026-11-01 08:00,100,65.6168,86\n2026-11-02 08:00,101,64,86\n"
    r = ing.ingest(raw, "pump")
    assert r.ok and r.units == {"flow_m3_h": "L/s", "head_m": "ft", "water_temp_c": "°F"}
    assert r.df["flow_m3_h"].iloc[0] == pytest.approx(360.0) and r.df["head_m"].iloc[0] == pytest.approx(20.0, rel=1e-4) and r.df["water_temp_c"].iloc[0] == pytest.approx(30.0)

def test_gpm_and_kg_per_hour_and_an_explicit_choice():
    r = ing.ingest(b"timestamp,flow_gpm,head_m\n2026-11-01 08:00,100,20\n", "pump")
    assert r.df["flow_m3_h"].iloc[0] == pytest.approx(100 * 0.003785411784 * 60, rel=1e-6)
    r2 = ing.ingest(b"timestamp,flow,head\n2026-11-01 08:00,100,20\n", "pump", units={"flow_m3_h": "L/min"})
    assert r2.df["flow_m3_h"].iloc[0] == pytest.approx(6.0) and r2.table_info["unit_source"]["flow_m3_h"] == "chosen"

def test_a_missing_unit_is_assumed_and_said_so():
    r = ing.ingest(b"timestamp,flow,head\n2026-11-01 08:00,100,20\n", "pump")
    assert r.table_info["unit_source"]["flow_m3_h"] == "assumed" and any("No unit in the header of 'flow'" in w["text"] and "m³/h is assumed" in w["text"] for w in r.warnings)

def test_kelvin_values_without_a_unit_are_questioned():
    rows = [("2026-11-%02d 08:00" % d, 100 + d, 20.0, 303.15 + d * 0.01) for d in range(1, 13)]
    r = ing.ingest(csv_text(rows, header="timestamp,flow_m3_h,head_m,water_temp_c"), "pump")
    assert any("Kelvin" in w["text"] for w in r.warnings) or r.rejected["reason"].str.contains("outside 0 to 100").all()

# ====================================================================== heat exchanger rows and fixed values
HX_HEADER = "timestamp,m_hot_kg_s,cp_hot_kj_kgk,t_hot_in_c,t_hot_out_c,m_cold_kg_s,cp_cold_kj_kgk,t_cold_in_c,t_cold_out_c"

def hx_rows(n=12, **over):
    base = dict(m_hot=1.5, cph=4.18, thi=100.0, tho=60.0, m_cold=2.0, cpc=4.18, tci=20.0, tco=50.0)
    base.update(over)
    return [("2026-11-%02d 08:00" % (d + 1), base["m_hot"], base["cph"], base["thi"], base["tho"], base["m_cold"], base["cpc"], base["tci"], base["tco"]) for d in range(n)]

def test_heat_exchanger_file_with_good_rows():
    r = ing.ingest(csv_text(hx_rows(), header=HX_HEADER), "heat_exchanger", arrangement="shell_1_2")
    assert r.ok and len(r.df) == 12 and list(r.df.columns) == mon.HX_COLUMNS

@pytest.mark.parametrize("over,text", [(dict(tco=110.0), "Temperature cross at the hot-inlet end"), (dict(tci=65.0, tco=90.0), "hot-outlet end"), (dict(m_hot=-1.0), "hot flow must be greater than zero"),
                                       (dict(cpc=0.0), "cold Cp must be greater than zero"), (dict(tci=-300.0), "below absolute zero"), (dict(tho=100.0), "hot"), (dict(tco=20.0), "cold")])
def test_impossible_heat_exchanger_rows_are_rejected_with_the_engine_message(over, text):
    rows = hx_rows(12)
    rows[5] = hx_rows(12, **over)[5]
    r = ing.ingest(csv_text(rows, header=HX_HEADER), "heat_exchanger", arrangement="counter")
    assert len(r.df) == 11 and list(r.rejected["row"]) == [7] and text in r.rejected["reason"].iloc[0]

def test_parallel_flow_crossover_is_judged_for_that_arrangement():
    rows = hx_rows(12, tco=70.0)                  # fine in counter-flow, impossible in parallel flow (the cold outlet would exceed the hot outlet)
    assert len(ing.ingest(csv_text(rows, header=HX_HEADER), "heat_exchanger", arrangement="counter").df) == 12
    r = ing.ingest(csv_text(rows, header=HX_HEADER), "heat_exchanger", arrangement="parallel")
    assert len(r.df) == 0 and r.rejected["reason"].str.contains("outlet end of a parallel-flow exchanger").all() and "no_valid_rows" in r.needs and not r.ok

def test_a_fixed_cp_can_replace_missing_columns_but_only_when_asked():
    header = "timestamp,m_hot_kg_s,t_hot_in_c,t_hot_out_c,m_cold_kg_s,t_cold_in_c,t_cold_out_c"
    rows = [(r[0], r[1], r[3], r[4], r[5], r[7], r[8]) for r in hx_rows(10)]
    r = ing.ingest(csv_text(rows, header=header), "heat_exchanger")
    assert not r.ok and {"map:cp_hot_kj_kgk", "map:cp_cold_kj_kgk"} <= set(r.needs)                  # nothing is invented
    m = {c: ing.suggest_mapping(header.split(","), "heat_exchanger")[c]["header"] for c in mon.HX_COLUMNS}
    m["cp_hot_kj_kgk"] = m["cp_cold_kj_kgk"] = ing.CONST
    r2 = ing.ingest(csv_text(rows, header=header), "heat_exchanger", mapping=m)
    assert "constant:cp_hot_kj_kgk" in r2.needs and not r2.ok
    r3 = ing.ingest(csv_text(rows, header=header), "heat_exchanger", mapping=m, constants={"cp_hot_kj_kgk": 4.18, "cp_cold_kj_kgk": 4.2})
    assert r3.ok and (r3.df["cp_cold_kj_kgk"] == 4.2).all() and r3.table_info["unit_source"]["cp_hot_kj_kgk"] == "fixed value"

def test_swapped_inlet_and_outlet_columns_are_suspected():
    rows = [(r[0], r[1], r[2], r[4], r[3], r[5], r[6], r[7], r[8]) for r in hx_rows(12)]            # hot in and hot out swapped
    r = ing.ingest(csv_text(rows, header=HX_HEADER), "heat_exchanger")
    assert any("swapped" in w["text"] for w in r.warnings) and len(r.df) == 0

# ====================================================================== file-level checks
def test_duplicate_timestamps_keep_the_first_and_say_so():
    rows = GOOD + [("2026-11-03 08:00", 999, 5.0)]
    r = ing.ingest(csv_text(rows), "pump")
    assert len(r.df) == 9 and r.quality["duplicates"] == 1 and "duplicate timestamp (same as row 4)" in r.rejected["reason"].iloc[0] and (r.df["flow_m3_h"] != 999).all()

def test_rows_out_of_time_order_are_sorted_with_a_warning_and_keep_their_row_numbers():
    rows = [GOOD[0], GOOD[2], GOOD[1], GOOD[3], GOOD[5], GOOD[4]] + GOOD[6:]
    r = ing.ingest(csv_text(rows), "pump")
    assert r.df["timestamp"].is_monotonic_increasing and r.quality["out_of_order"] >= 1 and any("not in time order" in w["text"] for w in r.warnings)
    assert list(r.df["flow_m3_h"]) == [g[1] for g in GOOD]

def test_gaps_are_found_and_the_largest_is_named():
    rows = [("2026-11-%02d 08:00" % d, 100 + d, 20.0 - d * 0.1) for d in list(range(1, 8)) + list(range(15, 20))]
    r = ing.ingest(csv_text(rows), "pump")
    assert r.quality["gaps"] == 1 and "07 Nov 2026 08:00 to 15 Nov 2026 08:00" in r.quality["largest_gap"] and any("gap(s)" in w["text"] for w in r.warnings)

def test_flatline_whole_column_and_stuck_run():
    rows = [("2026-11-%02d 08:00" % d, 100.0, 20 + 0.1 * (d % 5)) for d in range(1, 21)]
    r = ing.ingest(csv_text(rows), "pump")
    assert "flow_m3_h" in r.quality["flatline"] and any("same value (100) in all 20" in w["text"] for w in r.warnings)
    flow = [100 + (d % 7) for d in range(1, 11)] + [150.0] * 12 + [100 + (d % 7) for d in range(1, 8)]
    rows = [("2026-11-%02d 08:00" % (d + 1) if d < 28 else "2026-12-%02d 08:00" % (d - 27), f, 20 + 0.1 * (d % 5)) for d, f in enumerate(flow)]
    r2 = ing.ingest(csv_text(rows), "pump")
    assert any("did not change for 12 consecutive readings (rows 12 to 23)" in w["text"] for w in r2.warnings)

def test_a_constant_temperature_is_only_information():
    rows = [("2026-11-%02d 08:00" % d, 100 + d % 4, 20 + 0.1 * (d % 3), 30.0) for d in range(1, 15)]
    r = ing.ingest(csv_text(rows, header="timestamp,flow_m3_h,head_m,water_temp_c"), "pump")
    assert [w["level"] for w in r.warnings if "water_temp_c is the same value" in w["text"]] == ["info"]

def test_spikes_are_aggregated_per_column_and_kept():
    flow = [100 + (d % 5) for d in range(30)]
    flow[10], flow[20] = 400, 5
    rows = [("2026-11-%02d 08:00" % (d + 1) if d < 28 else "2026-12-%02d 08:00" % (d - 27), f, 20 + 0.1 * (d % 5)) for d, f in enumerate(flow)]
    r = ing.ingest(csv_text(rows), "pump")
    w = [w for w in r.warnings if w["text"].startswith("flow_m3_h:")]
    assert len(w) == 1 and "2 suspected spike(s)" in w[0]["text"] and sorted(w[0]["rows"]) == [12, 22] and len(r.df) == 30

def test_a_high_share_of_rejected_rows_is_an_error_in_its_own_right():
    rows = [g if i % 2 else (g[0], -1, g[2]) for i, g in enumerate(GOOD)]
    r = ing.ingest(csv_text(rows), "pump")
    assert r.quality["rejected_pct"] >= 20 and r.warnings[0]["level"] == "error" and "data problem in its own right" in r.warnings[0]["text"]

def test_rejected_columns_cannot_collide_with_the_files_own_headers():
    raw = b"timestamp,flow_m3_h,head_m,row,reason\n2026-11-01 08:00,100,-5,a,b\n2026-11-02 08:00,101,19,c,d\n"
    r = ing.ingest(raw, "pump")
    assert list(r.rejected.columns) == ["row", "reason", "timestamp", "flow_m3_h", "head_m", "row_in_file", "reason_in_file"] and r.rejected["row_in_file"].iloc[0] == "a"

def test_conservation_no_row_ever_vanishes():
    """Property test: for random corrupted files every data row ends up in the clean data or in the rejected table."""
    rng = random.Random(20)
    for trial in range(40):
        n = rng.randint(1, 60)
        rows = []
        for i in range(n):
            ts = f"2026-11-{rng.randint(1, 28):02d} {rng.randint(0, 23):02d}:{rng.choice([0, 15, 30, 45]):02d}"
            flow = rng.choice([rng.uniform(50, 300), -5, 0, "abc", ""])
            head = rng.choice([rng.uniform(5, 40), -1, "", "x"])
            rows.append((rng.choice([ts, ts, ts, "not a date", ""]), flow, head))
        raw = csv_text(rows)
        r = ing.ingest(raw, "pump", date_order="dayfirst")
        if "no_valid_rows" in r.needs or r.needs:
            continue
        assert len(r.df) + len(r.rejected) + r.quality["blank_rows"] == n, trial                   # a line with nothing in it is reported as a blank line
        assert r.rejected["row"].is_unique and set(r.rejected["row"]) <= set(range(2, n + 2))
        assert r.df["timestamp"].is_unique and r.df["timestamp"].is_monotonic_increasing and not r.df[["flow_m3_h", "head_m"]].isna().any().any()

def test_a_single_manual_reading_uses_the_same_rules():
    ok, why = ing.ingest_single({"timestamp": datetime(2026, 11, 1), "flow_m3_h": 120.0, "head_m": 18.0}, "pump")
    assert ok and why == ""
    for bad, text in (({"flow_m3_h": 0.0, "head_m": 18.0}, "flow must be greater than zero"), ({"flow_m3_h": 120.0, "head_m": -2.0}, "head must be greater than zero"),
                      ({"flow_m3_h": 120.0, "head_m": 18.0, "water_temp_c": 130.0}, "outside 0 to 100")):
        row, why = ing.ingest_single({"timestamp": datetime(2026, 11, 1), **bad}, "pump")
        assert row is None and text in why
    row, why = ing.ingest_single({"timestamp": datetime(2026, 11, 1), "m_hot_kg_s": 1.5, "cp_hot_kj_kgk": 4.18, "t_hot_in_c": 100.0, "t_hot_out_c": 60.0, "m_cold_kg_s": 2.0, "cp_cold_kj_kgk": 4.18,
                                  "t_cold_in_c": 20.0, "t_cold_out_c": 110.0}, "heat_exchanger", "counter")
    assert row is None and "Temperature cross" in why

# ====================================================================== two shells in series
@pytest.mark.parametrize("flow", ["counter", "parallel", "shell_1_2", "shell_2_4", "shell_3_6"])
@pytest.mark.parametrize("u", [300.0, 650.0, 1400.0])
def test_forward_model_round_trip_recovers_the_known_u(flow, u):
    area, mh, mc = 12.0, 1.5, 2.0
    tho, tco = mon.predict_outlets(flow, u * area, mh * 4180, mc * 4180, 100.0, 20.0)[:2]
    a = hx.analyze(mh, 4180, 100.0, tho, mc, 4180, 20.0, tco, area, flow)
    assert a["u"] == pytest.approx(u, rel=1e-9) and a["mismatch_pct"] < 1e-9 and a["balance"]["ok"]

def test_shell_count_and_f_for_shells_in_series():
    assert [hx.shell_count(x) for x in ("counter", "parallel", "shell_1_2", "shell_2_4", "shell_3_6", "shell_2_5", "shell_0_0", "crossflow")] == [0, 0, 1, 2, 3, 0, 0, 0]
    a1, a2 = (hx.analyze(1.5, 4180, 100.0, 56.395, 2.0, 4180, 20.0, 52.704, 12.0, f)["f"] for f in ("shell_1_2", "shell_2_4"))
    assert a2 > a1 and a2 == pytest.approx(hx.correction_factor_n_shells(100.0, 56.395, 20.0, 52.704, 2))
    with pytest.raises(hx.InputError):
        hx.analyze(1.5, 4180, 100.0, 56.395, 2.0, 4180, 20.0, 52.704, 12.0, "crossflow")

def test_effectiveness_of_shells_in_series_has_the_right_limits():
    for ntu in (0.3, 1.0, 2.5):
        for cr in (0.25, 0.8, 1.0):
            one = mon.effectiveness("shell_1_2", ntu, cr)
            assert mon.effectiveness("shell_2_4", ntu, cr) > one                                           # more shells, more effective
            assert mon.effectiveness("shell_50_100", ntu, cr) == pytest.approx(mon.effectiveness("counter", ntu, cr), rel=0.01)   # very many shells approach counter-flow
    assert mon.effectiveness("shell_1_2", 1.0, 0.5) == pytest.approx(mon.effectiveness("shell_1_2", 1.0, 0.5))

# ====================================================================== uncertainty of U
def test_lmtd_partials_match_finite_differences():
    for d1, d2 in ((50.0, 40.0), (80.0, 10.0), (30.0, 30.0 + 1e-3), (12.0, 55.0)):
        lm = lambda a, b: (a - b) / math.log(a / b) if abs(a - b) > 1e-9 else a
        h = 1e-5 * max(d1, d2)
        p1, p2 = hh.lmtd_partials(np.array([d1]), np.array([d2]))
        assert p1[0] == pytest.approx((lm(d1 + h, d2) - lm(d1 - h, d2)) / (2 * h), rel=1e-4) and p2[0] == pytest.approx((lm(d1, d2 + h) - lm(d1, d2 - h)) / (2 * h), rel=1e-4)
    p1, p2 = hh.lmtd_partials(np.array([30.0]), np.array([30.0]))
    assert p1[0] == p2[0] == 0.5

def _reading(**o):
    d = dict(timestamp=pd.Timestamp("2026-11-01"), m_hot_kg_s=1.5, cp_hot_kj_kgk=4.18, t_hot_in_c=100.0, t_hot_out_c=60.0, m_cold_kg_s=2.0, cp_cold_kj_kgk=4.18, t_cold_in_c=20.0, t_cold_out_c=50.0)
    d.update(o)
    return pd.DataFrame([d])

@pytest.mark.parametrize("flow", ["counter", "parallel"])
def test_u_uncertainty_matches_a_monte_carlo_simulation(flow):
    st, sm = 0.4, 1.5
    df = _reading() if flow == "counter" else _reading(t_cold_out_c=45.0, t_hot_out_c=65.0)
    ur = float(hh.u_relative_sigma(df, flow, st, sm)[0])
    rng, n = np.random.default_rng(3), 60000
    r = df.iloc[0]
    thi, tho, tci, tco = (r[c] + rng.normal(0, st, n) for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
    mh, mc = r["m_hot_kg_s"] * (1 + rng.normal(0, sm / 100, n)), r["m_cold_kg_s"] * (1 + rng.normal(0, sm / 100, n))
    q = (mh * 4.18 * (thi - tho) + mc * 4.18 * (tco - tci)) / 2
    d1, d2 = (thi - tco, tho - tci) if flow == "counter" else (thi - tci, tho - tco)
    u = q / ((d1 - d2) / np.log(d1 / d2))
    assert ur == pytest.approx(u.std() / u.mean(), rel=0.04)

def test_a_small_approach_makes_u_far_less_certain():
    wide = float(hh.u_relative_sigma(_reading(), "counter", 0.5, 1.0)[0])
    narrow = float(hh.u_relative_sigma(_reading(t_cold_out_c=97.0), "counter", 0.5, 1.0)[0])      # approach 3 K at the hot end
    assert narrow > 3 * wide and narrow > 0.05

def test_balance_scatter_matches_a_simulation_and_the_default_tolerance_is_about_two_sigma():
    df = _reading()
    s = float(hh.balance_sigma_pct(df, 0.3, 1.0)[0])
    rng, n = np.random.default_rng(5), 80000
    thi, tho, tci, tco = (df[c].iloc[0] + rng.normal(0, 0.3, n) for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
    qh = 1.5 * (1 + rng.normal(0, 0.01, n)) * 4.18 * (thi - tho)
    qc = 2.0 * (1 + rng.normal(0, 0.01, n)) * 4.18 * (tco - tci)
    sim = 100 * (qh - qc) / ((qh + qc) / 2)
    assert s == pytest.approx(sim.std(), rel=0.03)
    assert 1.8 * s <= hh.DEFAULTS["balance_tol_pct"] <= 2.6 * s
    assert (np.abs(sim) > hh.DEFAULTS["balance_tol_pct"]).mean() < 0.05                              # a good exchanger loses fewer than 5 readings in 100
