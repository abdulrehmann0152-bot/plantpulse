"""Package B, pump twin tests: the physical diagnosis (wear, extra resistance, readings that fit neither), untrusted readings, uncertainty,
persistence, efficiency and NPSH. Independent routes: the forward model with a KNOWN wear or a KNOWN extra loss coefficient, Monte Carlo, analytic NPSH."""
import math, os, sys, time
import numpy as np
import pandas as pd
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import ingest as ing, monitor as mon, pump_health as ph, pump_pipe as pp
from calc_engine.heat_exchanger import InputError

P = {"d_mm": 200.0, "length_m": 200.0, "material": "Commercial steel (0.045 mm)", "sum_k": 8.0, "static_m": 10.0, "curve": [[0.0, 30.0], [200.0, 25.0], [300.0, 17.0]], "eta_pct": 70.0}
D, ROUGH, COEFFS = mon._pump_setup(P)
Q_MAX = 450.0 / 3600


def pump_series(n, scale=lambda i: 1.0, dk=lambda i: 0.0, seed=1, noise_h=0.0, noise_q=0.0, temp=30.0, step_h=24.0, start="2026-09-01", with_temp=True):
    """Readings from the forward model: the operating point of a pump whose curve is scaled by scale(i) in a pipeline with sum K raised by dk(i)."""
    rng = np.random.default_rng(seed)
    rho, mu = pp.water_properties(temp)
    rows = []
    for i in range(n):
        op = pp.operating_point(tuple(c * scale(i) for c in COEFFS), P["static_m"], D, P["length_m"], ROUGH, P["sum_k"] + dk(i), rho, mu, Q_MAX)
        rec = {"timestamp": pd.Timestamp(start) + pd.Timedelta(hours=i * step_h), "flow_m3_h": op["q"] * 3600 * (1 + rng.normal(0, noise_q)), "head_m": op["h"] * (1 + rng.normal(0, noise_h))}
        if with_temp:
            rec["water_temp_c"] = temp
        rows.append(rec)
    return pd.DataFrame(rows)


def ramp(final, n, start=20):
    return lambda i: max(0.0, (i - start) / max(1, n - start - 1)) * final


def wear_ramp(final, n, start=20):
    """The pump-curve scale of a pump whose wear grows from 0 to `final` (a fraction)."""
    return lambda i: 1.0 - ramp(final, n, start)(i)


# ====================================================================== the forward model gives back exactly what was put in
@pytest.mark.parametrize("wear", [0.03, 0.12, 0.25])
def test_known_wear_is_recovered_exactly(wear):
    df = pump_series(6, scale=lambda i: 1 - wear)
    r = ph.analyze(df, P, ph.settings())
    assert r["pump_dev_pct"].to_numpy() == pytest.approx(-wear * 100, abs=1e-6)                       # the point lies on the scaled pump curve
    assert r["sys_dev_pct"].abs().max() < 1e-6                                                         # and on the system curve
    assert r["head_deficit_m"].to_numpy() == pytest.approx(r["h_pump_expected"] - r["head_m"])

@pytest.mark.parametrize("extra", [3.0, 12.0, 40.0])
def test_a_known_extra_loss_coefficient_is_recovered_exactly(extra):
    df = pump_series(6, dk=lambda i: extra)
    r = ph.analyze(df, P, ph.settings())
    assert r["dk"].to_numpy() == pytest.approx(extra, rel=1e-6)                                        # the equivalent sum K is the sum K that was added
    assert r["pump_dev_pct"].abs().max() < 1e-6 and (r["sys_dev_pct"] > 0).all()
    assert r["k_eff"].to_numpy() == pytest.approx(r["k_design"] + extra, rel=1e-9)

def test_expected_heads_are_the_ones_of_the_validated_engine():
    df = pump_series(30, scale=wear_ramp(0.15, 30), noise_h=0.01, noise_q=0.01, seed=5)
    r, old = ph.analyze(df, P, ph.settings()), mon.analyze_pump(df, P)
    for new, legacy in (("h_pump_expected", "h_pump_expected"), ("h_sys_expected", "h_sys_expected"), ("pump_dev_pct", "pump_dev_pct"), ("sys_dev_pct", "sys_dev_pct")):
        assert r[new].to_numpy() == pytest.approx(old[legacy].to_numpy(), rel=1e-12, abs=1e-12)

# ====================================================================== the cause is named from the physics
def test_a_worn_pump_is_called_wear_and_the_deficit_is_quoted():
    df = pump_series(100, scale=wear_ramp(0.15, 100), noise_h=0.005, noise_q=0.005, seed=2)
    a = ph.assess(df, P)
    last = a["trend"].iloc[-1]
    assert a["status"] == "critical" and last["cause"] == "wear" and "below the pump curve" in a["text"] and "pipeline matches the model" in a["text"]
    assert f"{float(a['trend']['head_deficit_m'].tail(5).median()):.1f} m at the measured flow" in a["text"]
    assert set(a["episodes"]["cause"]) == {"wear"} and a["episodes"]["level"].iloc[-1] == "critical"

def test_extra_resistance_is_called_resistance_with_the_equivalent_sum_k():
    df = pump_series(100, dk=lambda i: ramp(30.0, 100)(i), noise_h=0.005, noise_q=0.005, seed=3)
    a = ph.assess(df, P)
    dk = float(a["trend"]["dk"].tail(5).median())
    assert a["status"] == "critical" and a["trend"].iloc[-1]["cause"] == "resistance" and f"ΣK = {dk:.1f}" in a["text"] and "What-if" in a["text"]
    assert dk == pytest.approx(30.0, rel=0.1) and set(a["episodes"]["cause"]) == {"resistance"}

def test_readings_that_fit_neither_curve_are_an_instrument_problem_not_equipment():
    """The pattern of the user's own file: the head falls while the flow stays put, so the readings sit below BOTH curves."""
    n = 60
    rng = np.random.default_rng(4)
    df = pd.DataFrame({"timestamp": pd.date_range("2026-11-01", periods=n), "flow_m3_h": 290 + rng.normal(0, 2, n), "head_m": np.linspace(17.8, 15.5, n), "water_temp_c": 30.0})
    a = ph.assess(df, P)
    last = a["trend"].iloc[-1]
    assert a["status"] == "data_quality" and last["cause"] == "data" and last["dp_smooth"] < -10 and last["ds_smooth"] < -10
    assert "fit neither pump wear nor extra resistance" in a["text"] and "can only run where its curve meets the system curve" in a["text"]
    assert set(a["episodes"]["cause"]) == {"data"} and any("check the instruments" in x["rule"] for x in a["alerts"])

def test_the_users_file_is_called_an_instrument_problem_and_its_spike_is_not_used():
    raw = open(os.path.join(os.path.dirname(__file__), "data", "user_pump_data.csv"), "rb").read()
    df = ing.ingest(raw, "pump").df
    a = ph.assess(df, P)
    r = a["res"]
    assert a["status"] == "data_quality" and a["dq"]["trusted"] == 28 and a["dq"]["extrapolated"] == 1 and a["dq"]["skipped"] == 0
    spike = r[r["flow_m3_h"] == 350.0]
    assert len(spike) == 1 and bool(spike["extrapolated"].iloc[0]) and not bool(spike["trend_ok"].iloc[0]) and np.isnan(spike["dp_smooth"].iloc[0])
    assert any(x["rule"] == "1 reading(s) outside the pump data range (0 to 300 m³/h)" for x in a["alerts"])

def test_a_healthy_pump_has_no_alerts():
    a = ph.assess(pump_series(60, noise_h=0.01, noise_q=0.01, seed=6), P)
    assert a["status"] == "ok" and a["episodes"].empty and a["alerts"] == [] and a["text"] == "Head matches both curves. Pump and pipeline look healthy."

def test_one_bad_reading_cannot_change_the_status():
    df = pump_series(40, noise_h=0.003, noise_q=0.003, seed=7)
    df.loc[30, "head_m"] *= 0.7                                                                         # one reading 30% low, well inside the flow range
    a = ph.assess(df, P)
    assert a["status"] == "ok" and a["episodes"].empty

def test_a_level_needs_persistence_and_clears_with_hysteresis():
    scale = lambda i: 1.0 if i < 15 else (0.93 if i < 30 else 1.0)
    a = ph.assess(pump_series(60, scale=scale), P, **{"sigma_h_pct": 0.01, "sigma_q_pct": 0.01})
    e = a["episodes"]
    assert len(e) == 1 and e["cause"].iloc[0] == "wear" and e["level"].iloc[0] == "warning"
    start = a["res"]["timestamp"].iloc[15 + 4]                                                           # the median of 5 turns low at the 3rd low reading (17), and 3 medians in a row confirm it (19)
    assert e["start"].iloc[0] == start and pd.notna(e["end"].iloc[0]) and e["end"].iloc[0] > a["res"]["timestamp"].iloc[30]
    assert a["status"] == "ok"

# ====================================================================== readings that cannot be trusted
def test_flows_outside_the_datasheet_range_are_not_used():
    df = pump_series(20)
    df.loc[5, "flow_m3_h"] = 340.0
    a = ph.assess(df, P)
    r = a["res"]
    assert bool(r.loc[5, "extrapolated"]) and not bool(r.loc[5, "trend_ok"]) and a["dq"]["trusted"] == 19
    assert r.loc[[i for i in range(20) if i != 5], "extrapolated"].sum() == 0

def test_a_head_at_or_below_the_static_head_is_refused_with_a_reason():
    df = pump_series(20)
    df.loc[7, "head_m"] = 9.5
    a = ph.assess(df, P)
    assert bool(a["res"].loc[7, "below_static"]) and not bool(a["res"].loc[7, "trend_ok"]) and np.isnan(a["res"].loc[7, "k_eff"])
    assert any("at or below the static head" in x["rule"] and "pressure gauge zero" in x["detail"] for x in a["alerts"])

def test_an_unknown_water_temperature_is_assumed_openly_never_silently():
    df = pump_series(10, with_temp=False)
    a = ph.assess(df, P)
    r = a["res"]
    assert r["temp_assumed"].all() and (r["temp_c"] == 30.0).all() and a["dq"]["temp_assumed"] == 10
    al = [x for x in a["alerts"] if x["rule"].startswith("Water temperature assumed for 10")]
    assert len(al) == 1 and "30 °C was used" in al[0]["detail"] and al[0]["severity"] == "info"
    hot = ph.assess(df, P, assumed_temp_c=80.0)["res"]
    rho, mu = pp.water_properties(80.0)
    q = df["flow_m3_h"].iloc[0] / 3600
    assert hot["h_sys_expected"].iloc[0] == pytest.approx(pp.system_head(q, P["static_m"], D, P["length_m"], ROUGH, P["sum_k"], rho, mu), rel=1e-12)
    assert hot["h_sys_expected"].iloc[0] != pytest.approx(r["h_sys_expected"].iloc[0], rel=1e-6) and (hot["temp_c"] == 80.0).all()

def test_only_the_missing_temperatures_are_assumed():
    df = pump_series(10)
    df.loc[[2, 3], "water_temp_c"] = np.nan
    r = ph.assess(df, P)["res"]
    assert list(np.flatnonzero(r["temp_assumed"])) == [2, 3] and (r.loc[[0, 1, 4], "temp_c"] == 30.0).all()
    assert ph.assess(pump_series(10), P)["dq"]["temp_assumed"] == 0

def test_impossible_readings_are_skipped_with_the_engine_message():
    df = pump_series(10)
    df.loc[3, "flow_m3_h"] = -5.0
    df.loc[4, "water_temp_c"] = 130.0
    r = ph.assess(df, P)["res"]
    assert not r.loc[3, "valid"] and "greater than zero" in r.loc[3, "error"] and not r.loc[4, "valid"] and r.loc[4, "error"] != ""

def test_a_sustained_instrument_problem_is_an_alert():
    df = pump_series(60)
    df.loc[40:, "flow_m3_h"] = 340.0                                                                     # the last 20 readings are outside the datasheet range
    a = ph.assess(df, P)
    assert a["dq"]["sustained"] and any(x["rule"].startswith("Data quality: a sustained instrument problem") for x in a["alerts"])
    assert not ph.assess(pump_series(60), P)["dq"]["sustained"]

def test_nothing_usable_says_so():
    df = pump_series(8)
    df["flow_m3_h"] = 340.0
    a = ph.assess(df, P)
    assert a["status"] == "data_quality" and "No reading could be used" in a["text"] and "outside the pump data range" in a["text"] and a["trend"].empty

# ====================================================================== uncertainty
@pytest.mark.parametrize("flow,head", [(150.0, 20.0), (260.0, 17.5), (290.0, 15.0)])
def test_deviation_uncertainty_matches_a_monte_carlo_simulation(flow, head):
    sh, sq = 0.01, 0.01
    df = pd.DataFrame({"timestamp": [pd.Timestamp("2026-11-01")], "flow_m3_h": [flow], "head_m": [head], "water_temp_c": [30.0]})
    r = ph.analyze(df, P, ph.settings(sigma_h_pct=1.0, sigma_q_pct=1.0))
    rng, n = np.random.default_rng(9), 80000
    rho, mu = pp.water_properties(30.0)
    q = flow / 3600 * (1 + rng.normal(0, sq, n))
    h = head * (1 + rng.normal(0, sh, n))
    hp = COEFFS[0] + COEFFS[1] * q + COEFFS[2] * q ** 2
    k = (P["length_m"] / D)
    # the system head by the same engine, vectorised over the draws
    hs = np.array([pp.system_head(x, P["static_m"], D, P["length_m"], ROUGH, P["sum_k"], rho, mu) for x in q[:4000]])
    dp, ds = (h - hp) / hp * 100, (h[:4000] - hs) / hs * 100
    assert float(r["sigma_p_pts"].iloc[0]) == pytest.approx(dp.std(), rel=0.04)
    assert float(r["sigma_s_pts"].iloc[0]) == pytest.approx(ds.std(), rel=0.08)

# ====================================================================== false alarms and detection (seeded simulations)
def test_false_alarm_rate_of_a_healthy_pump_is_below_one_percent():
    alarms, n_series = 0, 300
    for seed in range(n_series):
        df = pump_series(100, seed=seed, noise_h=0.01, noise_q=0.01, step_h=6.0)
        r = ph.add_states(ph.analyze(df, P, ph.settings()), ph.settings())
        alarms += bool(((r["state"].fillna(0) > 0) | (r["inc_state"].fillna(0) > 0)).any())
    rate = alarms / n_series * 100
    print(f"\npump false alarms: {alarms} of {n_series} healthy series of 100 readings = {rate:.2f}%")
    assert rate < 1.0

def test_wear_is_confirmed_when_the_true_wear_is_a_few_points_past_the_level():
    """Measured in true wear (percentage points past the 5% level) at the reading where the watch level is raised; 90% confidence has a price."""
    excess = []
    for seed in range(40):
        df = pump_series(120, scale=lambda i: 1 - 0.15 * i / 119, seed=seed, noise_h=0.01, noise_q=0.01)
        r = ph.add_states(ph.analyze(df, P, ph.settings()), ph.settings())
        first = r.index[r["wear_state"] >= 1]
        assert len(first), seed
        excess.append(15.0 * first[0] / 119 - 5.0)
    print(f"\ntrue wear past the 5% level when the watch is raised: median {np.median(excess):.1f} points, 90th percentile {np.percentile(excess, 90):.1f} points, earliest {min(excess):.1f}")
    assert np.percentile(excess, 90) <= 3.5 and min(excess) >= -1.5                                       # not before the level, and within a few points after it

# ====================================================================== efficiency and energy
def test_efficiency_and_specific_energy_follow_the_definitions():
    df = pump_series(5)
    df["power_kw"] = 31.0
    r = ph.analyze(df, P, ph.settings())
    rho = pp.water_properties(30.0)[0]
    p_hyd = rho * pp.G * (df["flow_m3_h"] / 3600) * df["head_m"] / 1000
    assert r["p_hyd_kw"].to_numpy() == pytest.approx(p_hyd.to_numpy(), rel=1e-12)
    assert r["eff_overall_pct"].to_numpy() == pytest.approx((p_hyd / 31.0 * 100).to_numpy(), rel=1e-12) and r["spec_energy"].to_numpy() == pytest.approx((31.0 / df["flow_m3_h"]).to_numpy(), rel=1e-12)

def test_an_efficiency_above_the_pumps_own_is_questioned():
    df = pump_series(10)
    df["power_kw"] = 12.0                                                                                # far too little power for this flow and head
    a = ph.assess(df, P)
    assert (a["res"]["eff_overall_pct"] > 77).all() and any("overall efficiency above the pump's design efficiency" in x["rule"] for x in a["alerts"])
    ok = pump_series(10)
    ok["power_kw"] = 31.0
    assert not any("overall efficiency" in x["rule"] for x in ph.assess(ok, P)["alerts"])

# ====================================================================== NPSH from the suction pressure
def suction_for(npsha, temp=30.0, flow=290.0):
    rho = pp.water_properties(temp)[0]
    v = flow / 3600 / (math.pi * D ** 2 / 4)
    return pp.water_vapor_pressure_kpa(temp) + rho * pp.G * (npsha - v ** 2 / (2 * pp.G)) / 1000


@pytest.mark.parametrize("npsha,expected", [(9.0, "ok"), (5.2, "risk"), (4.0, "cavitation")])
def test_npsh_available_matches_the_analytic_value_and_its_verdict(npsha, expected):
    df = pump_series(8)
    df["suction_kpa"] = [suction_for(npsha, flow=f) for f in df["flow_m3_h"]]
    r = ph.analyze(df, P, ph.settings())
    assert r["npsha_m"].to_numpy() == pytest.approx(npsha, abs=1e-9)
    a = ph.assess(df, P, npshr_m=4.5, npsh_margin_m=1.0)
    assert a["npsh"]["status"] == expected and a["npsh"]["margin_m"] == pytest.approx(npsha - 4.5, abs=1e-9)
    al = [x for x in a["alerts"] if x["rule"].startswith("Cavitation")]
    assert (not al) if expected == "ok" else (al[0]["severity"] == ("critical" if expected == "cavitation" else "warning"))

def test_npsh_is_not_evaluated_without_the_data_or_the_requirement():
    df = pump_series(8)
    assert ph.assess(df, P, npshr_m=4.5)["npsh"] is None
    df["suction_kpa"] = [suction_for(9.0)] * 8
    assert ph.assess(df, P)["npsh"] is None and ph.assess(df, P, npshr_m=0)["npsh"] is None

# ====================================================================== settings and speed
@pytest.mark.parametrize("warn,crit", [(10, 5), (5, 5), (0, 10), (5, 100), (-1, 10)])
def test_nonsense_levels_are_refused(warn, crit):
    with pytest.raises(InputError, match="alarm level"):
        ph.assess(pump_series(5), P, warn, crit)

def test_the_levels_move_the_status():
    df = pump_series(100, scale=wear_ramp(0.08, 100), noise_h=0.002, noise_q=0.002, seed=8)
    assert ph.assess(df, P, 5, 10)["status"] == "warning"
    assert ph.assess(df, P, 3, 6)["status"] == "critical"
    assert ph.assess(df, P, 12, 20)["status"] == "ok"

def test_twenty_thousand_readings_are_assessed_in_under_three_seconds():
    base = pump_series(60, scale=wear_ramp(0.15, 60), noise_h=0.01, noise_q=0.01)
    big = pd.concat([base] * 334, ignore_index=True)
    big["timestamp"] = pd.date_range("2026-01-01", periods=len(big), freq="1h")
    t = time.time()
    a = ph.assess(big, P)
    took = time.time() - t
    print(f"\n{len(big):,} pump readings assessed in {took:.2f} s")
    assert len(big) > 20000 and took < 3.0 and a["dq"]["readings"] == len(big)
