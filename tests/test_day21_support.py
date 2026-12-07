"""Package B, support modules: chart downsampling, the fleet summary with stale detection, and the session memo."""
import os, sys, time
import numpy as np
import pandas as pd
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import fleet, hx_health as hh, monitor as mon, pump_health as ph
from core import downsample

sys.path.insert(0, os.path.dirname(__file__))
from test_day20_health import synth_hx
from test_day21 import P, pump_series, wear_ramp

HXP = {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_1_2"}
CFG = {"u_warn_pct": 10.0, "u_crit_pct": 25.0}
NOW = pd.Timestamp("2026-12-06 09:00")


def logs_of(df, demo=False):
    return [{"logged_at": ts, "data": d} for ts, d in mon.rows_for_db(df, demo=demo)]


def eq(kind, eid=1, tag="E-1", params=None):
    return {"id": eid, "tag": tag, "eq_type": kind, "params": params or (HXP if kind == "heat_exchanger" else P)}


# ====================================================================== downsampling
def wave(n):
    x = np.arange(n)
    return pd.DataFrame({"t": pd.date_range("2026-01-01", periods=n, freq="min"), "a": np.sin(x / 40.0) + np.random.default_rng(1).normal(0, 0.05, n), "b": np.cos(x / 70.0)})

def test_small_frames_are_returned_unchanged():
    df = wave(500)
    assert downsample.minmax(df, ["a"], 2000) is df

@pytest.mark.parametrize("n", [2500, 20_000, 100_000])
@pytest.mark.parametrize("cols", [["a"], ["a", "b"]])
def test_the_budget_is_respected_and_no_peak_or_dip_disappears(n, cols):
    df = wave(n)
    df.loc[n // 3, "a"] = 9.0                                                                           # a single spike
    df.loc[2 * n // 3, "a"] = -9.0                                                                      # and a single dip
    out = downsample.minmax(df, cols, 2000)
    assert len(out) <= 2000 and out.index.is_monotonic_increasing and out.index[0] == 0 and out.index[-1] == n - 1
    for c in cols:
        assert out[c].max() == df[c].max() and out[c].min() == df[c].min()

def test_flagged_rows_are_always_kept_up_to_a_quarter_of_the_budget():
    df = wave(20_000)
    flagged = np.zeros(len(df), dtype=bool)
    flagged[[10, 777, 15_000]] = True
    out = downsample.minmax(df, ["a"], 2000, keep=flagged)
    assert {10, 777, 15_000} <= set(out.index) and len(out) <= 2000
    many = np.ones(len(df), dtype=bool)
    assert len(downsample.minmax(df, ["a"], 2000, keep=many)) <= 2000                                   # a flood of flags cannot blow the budget

def test_missing_values_and_unknown_columns_do_not_break_it():
    df = wave(5000)
    df.loc[100:900, "a"] = np.nan
    out = downsample.minmax(df, ["a", "nothing"], 1000)
    assert len(out) <= 1000 and out["a"].max() == df["a"].max()

def test_downsampling_a_hundred_thousand_rows_is_fast():
    df = wave(100_000)
    t = time.time()
    downsample.minmax(df, ["a", "b"], 2000)
    assert time.time() - t < 1.0

# ====================================================================== fleet summary
def test_each_status_path():
    sick = hh.assess  # noqa
    ramp_df = synth_hx(60, rf=lambda d: (1 / 0.65 - 1) / 800 / 59 * d)
    assert fleet.summarize(eq("heat_exchanger"), logs_of(ramp_df), CFG, ramp_df["timestamp"].max() + pd.Timedelta(hours=5))["status"] == "critical"
    healthy = synth_hx(40)
    r = fleet.summarize(eq("heat_exchanger"), logs_of(healthy), CFG, healthy["timestamp"].max() + pd.Timedelta(hours=5))
    assert r["status"] == "ok" and r["why"] == ["U is within 10% of clean. Exchanger looks healthy."] and r["n"] == 40 and not r["stale"]
    assert fleet.summarize(eq("heat_exchanger"), [], CFG, NOW)["status"] == "nodata"
    worn = pump_series(100, scale=wear_ramp(0.15, 100), noise_h=0.005, noise_q=0.005, seed=2)
    rp = fleet.summarize(eq("pump"), logs_of(worn), CFG, worn["timestamp"].max() + pd.Timedelta(hours=2))
    assert rp["status"] == "critical" and "below the pump curve" in rp["why"][0]
    odd = pump_series(60); odd["head_m"] = np.linspace(17.8, 14.5, 60); odd["flow_m3_h"] = 290.0
    assert fleet.summarize(eq("pump"), logs_of(odd), CFG, odd["timestamp"].max() + pd.Timedelta(hours=2))["status"] == "data_quality"

def test_old_data_are_stale_with_a_threshold_of_three_usual_intervals_but_at_least_two_days():
    df = pump_series(30)                                                                                # one reading a day
    last = df["timestamp"].max()
    assert not fleet.summarize(eq("pump"), logs_of(df), CFG, last + pd.Timedelta(days=2.9))["stale"]
    old = fleet.summarize(eq("pump"), logs_of(df), CFG, last + pd.Timedelta(days=4))
    assert old["stale"] and old["status"] == "stale" and old["last_known"] == "ok" and old["why"][0].startswith("No reading for 4 days (usually every 1.0 days)") and "last known status was HEALTHY" in old["why"][-1]
    hourly = pump_series(60, step_h=1.0)                                                                # hourly data: the floor of two days applies
    lh = hourly["timestamp"].max()
    assert not fleet.summarize(eq("pump"), logs_of(hourly), CFG, lh + pd.Timedelta(hours=40))["stale"]
    assert fleet.summarize(eq("pump"), logs_of(hourly), CFG, lh + pd.Timedelta(hours=50))["stale"]
    weekly = pump_series(12, step_h=24 * 7)
    assert not fleet.summarize(eq("pump"), logs_of(weekly), CFG, weekly["timestamp"].max() + pd.Timedelta(days=20))["stale"]   # weekly readings: three weeks is the limit
    assert fleet.summarize(eq("pump"), logs_of(weekly), CFG, weekly["timestamp"].max() + pd.Timedelta(days=22))["stale"]

def test_demo_data_are_never_stale():
    df = pump_series(30)
    assert not fleet.summarize(eq("pump"), logs_of(df, demo=True), CFG, df["timestamp"].max() + pd.Timedelta(days=400))["stale"]
    assert fleet.summarize(eq("pump"), logs_of(df, demo=True), CFG, NOW)["demo"]

def test_an_old_alarm_stays_an_alarm_and_says_it_is_old():
    ramp_df = synth_hx(60, rf=lambda d: (1 / 0.65 - 1) / 800 / 59 * d)
    r = fleet.summarize(eq("heat_exchanger"), logs_of(ramp_df), CFG, ramp_df["timestamp"].max() + pd.Timedelta(days=30))
    assert r["status"] == "critical" and r["stale"] and r["why"][0].startswith("No reading for 30 days")

def test_the_fleet_is_sorted_worst_first_and_counted():
    rows = [{"status": s, "tag": t} for s, t in (("ok", "B"), ("stale", "A"), ("critical", "Z"), ("warning", "M"), ("nodata", "C"), ("data_quality", "D"), ("critical", "A"), ("pending", "P"))]
    order = [(r["status"], r["tag"]) for r in fleet.sort_fleet(rows)]
    assert order == [("critical", "A"), ("critical", "Z"), ("warning", "M"), ("data_quality", "D"), ("stale", "A"), ("nodata", "C"), ("pending", "P"), ("ok", "B")]
    c = fleet.counts(rows)
    assert c["critical"] == 2 and c["ok"] == 1 and sum(c.values()) == 8

def test_unassessable_data_become_a_data_quality_line_not_a_crash():
    bad = {"id": 1, "tag": "X", "eq_type": "heat_exchanger", "params": {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_1_2"}}
    five = synth_hx(5)
    r = fleet.summarize(bad, logs_of(five), {"u_warn_pct": 30.0, "u_crit_pct": 20.0}, five["timestamp"].max() + pd.Timedelta(hours=1))
    assert r["status"] == "data_quality" and "could not be assessed" in r["why"][0]

def test_labels_and_icons_cover_every_status():
    assert set(fleet.RANK) == set(fleet.LABEL) == set(fleet.ICON) and fleet.LABEL["critical"] == "ACTION NEEDED" and fleet.LABEL["ok"] == "HEALTHY"
