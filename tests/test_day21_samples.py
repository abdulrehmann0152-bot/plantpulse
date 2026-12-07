"""Package B: the sample files give the verdicts that sample_data/README.txt promises, and the generator is reproducible."""
import os, sys
import numpy as np
import pandas as pd
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import ingest as ing, pump_health as ph
from core.templates import PUMP_DEFAULT

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(__file__)), "sample_data")


def assess(name, **over):
    r = ing.ingest(open(os.path.join(SAMPLES, name), "rb").read(), "pump")
    assert r.ok, (name, r.needs)
    return r, ph.assess(r.df, PUMP_DEFAULT, **over)


def test_the_wear_file_is_called_wear_and_keeps_the_two_traps():
    r, a = assess("pump_wear_consistent.csv")
    assert a["status"] == "critical" and a["trend"].iloc[-1]["cause"] == "wear" and "below the pump curve" in a["text"] and "pipeline matches the model" in a["text"]
    assert -17 < float(a["trend"].iloc[-1]["dp_smooth"]) < -11 and abs(float(a["trend"].iloc[-1]["ds_smooth"])) < 2.5
    assert len(r.rejected) == 1 and r.rejected["reason"].iloc[0] == "the head is missing" and a["dq"]["extrapolated"] == 1 and a["dq"]["trusted"] == 28
    flows = a["trend"]["flow_m3_h"]
    assert flows.iloc[:5].mean() > flows.iloc[-5:].mean() + 15                                           # the flow falls with the head, as it must for real wear

def test_the_throttled_file_is_called_extra_resistance_with_the_equivalent_sum_k():
    r, a = assess("pump_throttled_consistent.csv")
    last = a["trend"].iloc[-1]
    assert a["status"] == "critical" and last["cause"] == "resistance" and "above the system curve" in a["text"] and abs(float(last["dp_smooth"])) < 2.5
    assert float(a["trend"]["dk"].tail(5).median()) == pytest.approx(40.0, rel=0.12) and len(r.rejected) == 1 and a["dq"]["extrapolated"] == 1

def test_the_healthy_file_with_power_and_suction_is_healthy_and_has_a_safe_npsh_margin():
    r, a = assess("pump_healthy_with_power_and_suction.csv", npshr_m=4.5)
    assert a["status"] == "ok" and a["alerts"] == [] and r.units["suction_kpa"] == "bar" and r.table_info["unit_source"]["suction_kpa"] == "header"
    assert a["npsh"]["status"] == "ok" and a["npsh"]["npsha_m"] == pytest.approx(8.0, abs=0.15) and a["npsh"]["margin_m"] == pytest.approx(3.5, abs=0.15)
    eff = a["res"]["eff_overall_pct"].median()
    assert eff == pytest.approx(62.0, abs=1.5) and eff < PUMP_DEFAULT["eta_pct"]                          # the generator used a 62% overall efficiency
    assert (a["res"]["spec_energy"] > 0).all()

def test_the_generator_is_reproducible(tmp_path, monkeypatch):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools"))
    import make_sample_data as g
    monkeypatch.setattr(g, "OUT", str(tmp_path))
    g.build("pump_wear_consistent.csv", wear=lambda i: 0.14 * max(0.0, i - 4) / 25, seed=11)
    assert open(tmp_path / "pump_wear_consistent.csv").read() == open(os.path.join(SAMPLES, "pump_wear_consistent.csv")).read()

def test_the_original_test_file_stays_an_instrument_problem():
    raw = open(os.path.join(os.path.dirname(__file__), "data", "user_pump_data.csv"), "rb").read()
    assert ph.assess(ing.ingest(raw, "pump").df, PUMP_DEFAULT)["status"] == "data_quality"
