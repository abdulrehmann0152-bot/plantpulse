"""Package B: pressure units and the refusal of gauge pressures for the suction column."""
import os, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import ingest as ing


@pytest.mark.parametrize("header,unit", [("Suction pressure (bar abs)", "bar"), ("Ps (kPa abs)", "kPa"), ("Suction_bara", "bar"), ("Suction (psia)", "psi"), ("Suction pressure (kPa)", "kPa"), ("Suction (MPa abs)", "MPa")])
def test_absolute_pressure_units_are_recognised(header, unit):
    assert ing.detect_unit(header, "pressure") == unit and not ing.is_gauge(header)


@pytest.mark.parametrize("header", ["Suction pressure (bar g)", "Suction_barg", "Suction (psig)", "Suction pressure gauge", "Ps (kPag)", "Suction (kPa gauge)"])
def test_gauge_pressure_headers_are_recognised(header):
    assert ing.is_gauge(header)


def csv(header, value):
    return (f"timestamp,flow_m3_h,head_m,{header}\n" + "\n".join(f"2026-11-0{d} 08:00,280,17.5,{value}" for d in range(1, 8)) + "\n").encode()


def test_a_gauge_suction_column_blocks_the_import_with_an_explanation():
    r = ing.ingest(csv("Suction pressure (bar g)", 0.8), "pump")
    assert "gauge:suction_kpa" in r.needs and not r.ok
    r2 = ing.ingest(csv("Suction pressure (bar g)", 0.8), "pump", mapping={"timestamp": "timestamp", "flow_m3_h": "flow_m3_h", "head_m": "head_m", "water_temp_c": None, "power_kw": None, "suction_kpa": None})
    assert r2.ok and "suction_kpa" not in r2.df.columns                                                    # leaving the column out is allowed


def test_an_absolute_suction_column_is_converted_and_checked():
    r = ing.ingest(csv("Suction pressure (bar abs)", 0.89), "pump")
    assert r.ok and r.df["suction_kpa"].iloc[0] == pytest.approx(89.0) and r.units["suction_kpa"] == "bar"
    bad = ing.ingest(csv("Suction pressure (kPa)", -3), "pump")
    assert len(bad.df) == 0 and bad.rejected["reason"].str.contains("absolute suction pressure must be greater than zero").all()


def test_power_units_and_checks():
    raw = b"timestamp,flow_m3_h,head_m,Motor power (hp)\n" + b"\n".join(f"2026-11-0{d} 08:00,280,17.5,40".encode() for d in range(1, 8)) + b"\n"
    r = ing.ingest(raw, "pump")
    assert r.ok and r.df["power_kw"].iloc[0] == pytest.approx(40 * 0.7457, rel=1e-3)
    zero = ing.ingest(raw.replace(b",40\n", b",0\n"), "pump")
    assert len(zero.df) == 0 and zero.rejected["reason"].str.contains("power must be greater than zero").all()
