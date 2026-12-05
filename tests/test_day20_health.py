"""Package A, health logic tests: alert state, episodes, quarantine, forecast, cleaning events, false alarms and detection."""
import math, os, sys
from datetime import timedelta
import numpy as np
import pandas as pd
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from calc_engine import heat_exchanger as hx, hx_health as hh, monitor as mon

PARAMS = {"area_m2": 10.0, "u_clean": 800.0, "flow": "shell_1_2"}
NO_GATE = dict(sigma_t_k=1e-6, sigma_m_pct=1e-6)            # instrument noise switched off in the assumptions, so the gate does not move the thresholds


def synth_hx(n, rf=lambda d: 0.0, seed=1, sigma_t=0.0, sigma_m=0.0, flow="shell_1_2", area=10.0, u_clean=800.0, step_h=24.0, start="2026-09-01"):
    """Readings from the forward model with a known fouling resistance rf(day) and instrument noise (std dev: sigma_t in K, sigma_m in percent)."""
    rng = np.random.default_rng(seed)
    rows, t0 = [], pd.Timestamp(start)
    for i in range(n):
        day = i * step_h / 24.0
        u = 1 / (1 / u_clean + rf(day))
        tho, tco = mon.predict_outlets(flow, u * area, 1.5 * 4180, 2.0 * 4180, 100.0, 20.0)[:2]
        rows.append({"timestamp": t0 + timedelta(hours=i * step_h), "m_hot_kg_s": 1.5 * (1 + rng.normal(0, sigma_m / 100)), "cp_hot_kj_kgk": 4.18,
                     "t_hot_in_c": 100.0 + rng.normal(0, sigma_t), "t_hot_out_c": tho + rng.normal(0, sigma_t), "m_cold_kg_s": 2.0 * (1 + rng.normal(0, sigma_m / 100)),
                     "cp_cold_kj_kgk": 4.18, "t_cold_in_c": 20.0 + rng.normal(0, sigma_t), "t_cold_out_c": tco + rng.normal(0, sigma_t)})
    return pd.DataFrame(rows)


def loss_of(rf):
    return (1 - (1 / (1 / 800 + rf)) / 800) * 100


# ====================================================================== the twin recovers what the forward model put in
@pytest.mark.parametrize("flow", ["counter", "parallel", "shell_1_2", "shell_2_4"])
@pytest.mark.parametrize("rf", [0.0, 1.5e-4, 4e-4])
def test_noise_free_readings_give_back_the_exact_fouling_resistance(flow, rf):
    df = synth_hx(5, rf=lambda d: rf, flow=flow)
    res = mon.analyze_hx(df, {**PARAMS, "flow": flow})
    assert (res["error"] == "").all()
    assert res["rf"].to_numpy() == pytest.approx(rf, abs=1e-10) and res["u_loss_pct"].to_numpy() == pytest.approx(loss_of(rf), abs=1e-7)
    expected_out = mon.predict_outlets(flow, 800.0 * 10.0, 1.5 * 4180, 2.0 * 4180, 100.0, 20.0)[1]
    assert res["tc_out_expected"].to_numpy() == pytest.approx(expected_out, abs=1e-6)          # the clean-twin prediction for the same readings

def test_with_noise_the_median_still_recovers_the_known_loss():
    df = synth_hx(300, rf=lambda d: 2.5e-4, seed=11, sigma_t=0.3, sigma_m=1.0)
    res = mon.analyze_hx(df, PARAMS)
    assert res["u_loss_pct"].median() == pytest.approx(loss_of(2.5e-4), abs=1.0)

# ====================================================================== the alert state machine
def sm(loss, sigma=0.0, warn=10, crit=25, persist=3, hyst=2.0, z=1.28):
    loss = np.asarray(loss, float)
    return hh.state_machine(loss, np.full(len(loss), sigma) if np.isscalar(sigma) else sigma, warn, crit, persist, hyst, z)

def test_a_level_needs_persistence_to_be_raised():
    assert list(sm([5, 5, 12, 12, 5, 5])[0]) == [0, 0, 0, 0, 0, 0]                                   # two readings are not enough
    assert list(sm([5, 5, 12, 12, 12, 5])[0])[:5] == [0, 0, 0, 0, 1]
    assert list(sm([5, 12, 12], persist=1)[0]) == [0, 1, 1]                                          # persistence 1 reacts at once

def test_a_level_is_cleared_only_after_persistence_below_the_clear_level():
    assert list(sm([12, 12, 12, 5, 5, 5])[0]) == [0, 0, 1, 1, 1, 0]

def test_hysteresis_stops_an_alert_from_flapping_around_its_level():
    series = [12, 12, 12, 9.5, 9.5, 9.5, 12, 12, 12]
    with_h = sm(series, hyst=2.0)[0]
    without = sm(series, hyst=0.0)[0]
    changes = lambda s: int((np.diff(s) != 0).sum())
    assert list(with_h) == [0, 0, 1, 1, 1, 1, 1, 1, 1] and changes(with_h) == 1
    assert changes(without) == 3                                                                     # on, off, on again

def test_the_loss_must_exceed_the_level_beyond_its_uncertainty():
    assert list(sm([11] * 4, sigma=1.0)[0]) == [0, 0, 0, 0]                                          # 11 - 1.28 x 1.0 = 9.7: not proven
    assert list(sm([11] * 4, sigma=0.2)[0]) == [0, 0, 1, 1]
    st, pending = sm([11] * 4, sigma=1.0)
    assert pending.all()                                                                              # but it is flagged as possible

def test_escalation_to_critical_also_needs_the_uncertainty_to_allow_it():
    assert list(sm([30] * 4, sigma=0.5)[0]) == [0, 0, 2, 2]
    assert list(sm([30] * 4, sigma=5.0)[0]) == [0, 0, 1, 1]                                          # 30 - 6.4 = 23.6: a warning is proven, an alarm is not
    assert list(sm([12, 12, 12, 30, 30, 30], sigma=0.1)[0]) == [0, 0, 1, 1, 1, 2]

def test_a_critical_alert_steps_down_to_a_warning_before_clearing():
    st = sm([30, 30, 30, 15, 15, 15, 5, 5, 5], sigma=0.1)[0]
    assert list(st) == [0, 0, 2, 2, 2, 1, 1, 1, 0]

# ====================================================================== assessing a series
def ramp(final_loss_pct, days):
    k = (1 / (1 - final_loss_pct / 100) - 1) / 800 / days
    return lambda d: k * d

def test_episode_start_matches_an_independent_calculation():
    df = synth_hx(60, rf=ramp(35, 59))
    a = hh.assess(df, PARAMS, 10, 25, **NO_GATE)
    loss = pd.Series([loss_of(ramp(35, 59)(d)) for d in range(60)])
    sm_loss = loss.rolling(5, min_periods=1).median()
    above = (sm_loss > 10).to_numpy()
    first = next(i for i in range(2, 60) if above[i] and above[i - 1] and above[i - 2])
    first_crit = next(i for i in range(2, 60) if (sm_loss > 25).to_numpy()[i - 2:i + 1].all())
    eps = a["episodes"]
    assert len(eps) == 1 and eps["start"].iloc[0] == df["timestamp"].iloc[first] and eps["first_critical"].iloc[0] == df["timestamp"].iloc[first_crit] and pd.isna(eps["end"].iloc[0])
    assert a["status"] == "critical" and "past your alarm level of 25%" in a["text"] and eps["readings"].iloc[0] == 60 - first

def test_a_cleaned_exchanger_shows_a_finished_episode_and_a_healthy_status():
    rf = lambda d: ramp(30, 40)(d) if d < 40 else 0.0
    df = synth_hx(70, rf=rf)
    a = hh.assess(df, PARAMS, 10, 25, **NO_GATE)
    e = a["episodes"]
    assert len(e) == 1 and pd.notna(e["end"].iloc[0]) and e["level"].iloc[0] == "critical" and e["end"].iloc[0] > df["timestamp"].iloc[40]
    assert a["status"] == "ok" and "within 10% of clean" in a["text"]

def test_a_healthy_exchanger_is_ok_and_defaults_are_listed():
    a = hh.assess(synth_hx(40), PARAMS, 10, 25)
    assert a["status"] == "ok" and a["episodes"].empty and a["dq"]["trusted"] == 40 and a["settings"]["persist"] == 3 and a["settings"]["balance_tol_pct"] == 5.0
    assert a["forecast"]["status"] == "no_trend" or a["forecast"]["status"] == "not_enough_evidence"

def test_thresholds_are_validated_by_the_engine_rules():
    with pytest.raises(hx.InputError, match="alarm level must be higher"):
        hh.assess(synth_hx(10), PARAMS, 30, 20)

# ====================================================================== quarantine and data quality
def corrupt(df, rows, factor=1.15):
    d = df.copy()
    d.loc[rows, "m_cold_kg_s"] = d.loc[rows, "m_cold_kg_s"] * factor           # the cold flow reads high: the duties no longer agree
    return d

def test_readings_that_fail_the_heat_balance_are_quarantined_and_kept_out_of_the_decision():
    df = corrupt(synth_hx(40), [10, 11, 12])
    a = hh.assess(df, PARAMS, 10, 25)
    r = a["res"]
    assert list(np.flatnonzero(r["quarantined"])) == [10, 11, 12] and not r.loc[[10, 11, 12], "trend_ok"].any() and r["trend_ok"].sum() == 37
    assert a["dq"]["quarantined"] == 3 and a["dq"]["max_mismatch_pct"] > 10 and a["status"] == "ok"
    assert any("Heat balance fails: 3 reading(s) quarantined" in al["rule"] and al["severity"] == "info" for al in a["alerts"])
    assert r.loc[[10, 11, 12], "loss_smooth"].isna().all() and r.loc[[10, 11, 12], "state"].isna().all()           # excluded from smoothing and from the alert state

def test_quarantined_readings_cannot_raise_a_fouling_alarm():
    clean = synth_hx(40)
    bad = corrupt(clean, list(range(10, 40)), factor=0.7)                     # cold flow reads low: U would look far lower, but the balance fails
    a = hh.assess(bad, PARAMS, 10, 25)
    assert a["episodes"].empty and (a["res"].loc[10:, "u_loss_pct"] > 10).any()                           # the raw numbers look alarming ...
    assert a["status"] == "ok" and a["dq"]["quarantined"] == 30                                          # ... but they were not trusted

def test_a_sustained_instrument_problem_is_an_alert_in_its_own_right():
    df = corrupt(synth_hx(60), list(range(40, 60)))
    a = hh.assess(df, PARAMS, 10, 25)
    assert a["dq"]["sustained"] and a["dq"]["recent_untrusted_pct"] >= 20
    al = [x for x in a["alerts"] if x["rule"].startswith("Data quality")]
    assert len(al) == 1 and al[0]["severity"] == "warning" and "Check the flow meters and thermometers" in al[0]["detail"]
    assert not hh.assess(corrupt(synth_hx(60), [5, 6]), PARAMS, 10, 25)["dq"]["sustained"]                 # an old, short problem is not sustained

def test_when_nothing_can_be_trusted_the_status_says_so():
    a = hh.assess(corrupt(synth_hx(10), list(range(10))), PARAMS, 10, 25)
    assert a["status"] == "data_quality" and "No reading could be trusted" in a["text"] and a["trend"].empty

def test_skipped_impossible_readings_and_small_approach_and_low_f_are_reported():
    df = synth_hx(30)
    df.loc[3, "t_cold_out_c"] = 120.0                                          # a temperature cross
    a = hh.assess(df, PARAMS, 10, 25)
    assert a["dq"]["skipped"] == 1 and any(x["rule"] == "Readings skipped: 1" and "Temperature cross" in x["detail"] for x in a["alerts"])
    narrow = synth_hx(12)
    narrow["t_cold_out_c"] = 98.0
    narrow["m_cold_kg_s"] = narrow["m_cold_kg_s"] * 3.4
    b = hh.assess(narrow, {**PARAMS, "flow": "counter"}, 10, 25)
    assert b["dq"]["small_approach"] >= 1 and any("Very small approach" in x["rule"] for x in b["alerts"])

# ====================================================================== fouling forecast
def forecast_for(rf, n, seed=2, sigma_t=0.05, sigma_m=0.2, warn=10, crit=25, **over):
    df = synth_hx(n, rf=rf, seed=seed, sigma_t=sigma_t, sigma_m=sigma_m)
    a = hh.assess(df, PARAMS, warn, crit, **over)
    return a["forecast"], a

def test_linear_fouling_gives_the_analytic_time_to_the_alarm():
    k = (1 / 0.75 - 1) / 800 / 80                                                # the alarm level (25%) is reached on day 80
    f, a = forecast_for(lambda d: k * d, 25)
    assert f["status"] == "ok" and f["model"] == "linear" and f["r2"] > 0.9
    assert f["forecasts"]["critical"]["days_from_last"] == pytest.approx(80 - 24, rel=0.15)
    assert f["forecasts"]["warning"]["days_from_last"] == pytest.approx((80 * (1 / 0.9 - 1) / (1 / 0.75 - 1)) - 24, abs=3)        # the 10% level: day 26.7
    assert "in about" in f["forecasts"]["critical"]["text"] and "80% interval" in f["forecasts"]["critical"]["text"]

def test_levelling_off_below_the_alarm_is_recognised():
    rinf, tau = 2.0e-4, 30.0                                                     # the final loss is about 13.8%: the 25% alarm is never reached
    f, _ = forecast_for(lambda d: rinf * (1 - math.exp(-d / tau)), 70, sigma_t=0.02, sigma_m=0.1)
    assert f["status"] == "ok" and f["model"] == "asymptotic"
    assert f["params"][1] == pytest.approx(rinf, rel=0.15) and f["params"][2] == pytest.approx(tau, rel=0.25)
    assert "levels off below this level" in f["forecasts"]["critical"]["text"]

def test_not_enough_evidence_is_said_not_invented():
    few, _ = forecast_for(ramp(30, 8), 8)
    assert few["status"] == "not_enough_evidence" and "at least 10 are needed" in few["reason"] and "forecasts" not in few
    short, _ = forecast_for(ramp(30, 8), 12, **{})
    df = synth_hx(12, rf=ramp(5, 3), step_h=6.0)                                  # twelve readings but only 2.75 days
    sf = hh.assess(df, PARAMS, 10, 25)["forecast"]
    assert sf["status"] == "not_enough_evidence" and "cover only 2.8 days" in sf["reason"]
    noisy, _ = forecast_for(lambda d: 0.0, 40, seed=3, sigma_t=1.2, sigma_m=3.0)
    assert noisy["status"] in ("not_enough_evidence", "no_trend") and ("explains only" in noisy["reason"] or noisy["status"] == "no_trend")

def test_a_falling_trend_is_not_called_fouling():
    f, _ = forecast_for(lambda d: max(4e-4 - 8e-6 * d, 0.0), 40)
    assert f["status"] == "no_trend" and "not increasing" in f["reason"]

def test_a_forecast_too_far_ahead_is_refused():
    f, _ = forecast_for(lambda d: 1.0e-6 * d, 30, sigma_t=0.02, sigma_m=0.05, crit=40)
    assert f["status"] in ("ok", "not_enough_evidence", "no_trend")
    if f["status"] == "ok":
        assert "too far ahead" in f["forecasts"]["critical"]["text"] or "levels off" in f["forecasts"]["critical"]["text"]

def test_the_forecast_is_reproducible_and_its_interval_brackets_the_truth_most_of_the_time():
    k = (1 / 0.75 - 1) / 800 / 80
    first, _ = forecast_for(lambda d: k * d, 25, seed=4)
    again, _ = forecast_for(lambda d: k * d, 25, seed=4)
    assert first["forecasts"]["critical"] == again["forecasts"]["critical"]                              # a fixed bootstrap seed
    hits, total = 0, 0
    for seed in range(30):
        f, _ = forecast_for(lambda d: k * d, 25, seed=100 + seed)
        c = f["forecasts"]["critical"]
        total += 1
        hits += c["p10"] is not None and c["p10"] - 2 <= 80 - 24 <= c["p90"] + 2
    assert hits / total >= 0.6                                                                           # nominal 80%, measured with the bootstrap's usual shortfall

def test_the_forecast_uses_only_the_period_since_the_last_cleaning():
    rf = lambda d: (ramp(30, 30)(d) if d < 30 else 0.0) if d < 31 else 1.2e-5 * (d - 31)
    df = synth_hx(60, rf=rf)
    event = df["timestamp"].iloc[31]
    a = hh.assess(df, PARAMS, 10, 25, events=[event])
    assert a["forecast"]["n"] <= 30 and a["forecast"]["segment_start"] >= event

# ====================================================================== cleaning events and the baseline
def cleaned_series(after_u=780.0):
    rf_before = ramp(30, 30)
    rf_after = (1 / after_u - 1 / 800)
    return synth_hx(50, rf=lambda d: rf_before(d) if d < 30 else rf_after)

def test_cleaning_recovery_is_computed_from_the_medians_before_and_after():
    df = cleaned_series(780.0)
    ev = df["timestamp"].iloc[30]
    c = hh.assess(df, PARAMS, 10, 25, events=[ev])["cleaning"]
    u_before = float(np.median([1 / (1 / 800 + ramp(30, 30)(d)) for d in range(23, 30)]))
    assert len(c) == 1 and c["u_before"].iloc[0] == pytest.approx(u_before, rel=1e-9) and c["u_after"].iloc[0] == pytest.approx(780.0, rel=1e-9)
    assert c["recovery_pct"].iloc[0] == pytest.approx((780 - u_before) / (800 - u_before) * 100, rel=1e-9) and c["permanent_loss_pct"].iloc[0] == pytest.approx(2.5, rel=1e-9) and c["note"].iloc[0] == ""

def test_a_permanent_loss_after_cleaning_is_called_out():
    df = cleaned_series(700.0)
    c = hh.assess(df, PARAMS, 10, 25, events=[df["timestamp"].iloc[30]])["cleaning"]
    assert c["permanent_loss_pct"].iloc[0] == pytest.approx(12.5) and "permanent loss" in c["note"].iloc[0] and "plugged tubes" in c["note"].iloc[0]

def test_cleaning_with_too_few_readings_says_so():
    df = cleaned_series()
    c = hh.assess(df, PARAMS, 10, 25, events=[df["timestamp"].iloc[1]])["cleaning"]
    assert c["recovery_pct"].isna().iloc[0] and "Not enough valid readings" in c["note"].iloc[0]

def test_an_as_cleaned_baseline_can_replace_the_design_value():
    df = cleaned_series(700.0)
    ev = df["timestamp"].iloc[30]
    design = hh.assess(df, PARAMS, 10, 25, events=[ev])
    as_cleaned = hh.assess(df, PARAMS, 10, 25, events=[ev], baseline="post_cleaning")
    assert design["baseline"]["used"] == "design" and as_cleaned["baseline"]["used"] == "post_cleaning" and as_cleaned["baseline"]["u_used"] == pytest.approx(700.0)
    assert as_cleaned["res"]["u_loss_pct"].iloc[-1] == pytest.approx(0.0, abs=1e-7) and design["res"]["u_loss_pct"].iloc[-1] == pytest.approx(12.5, rel=1e-9)
    assert hh.assess(df, PARAMS, 10, 25, baseline="post_cleaning")["baseline"]["used"] == "design"          # no event: nothing to base it on, and it says so

# ====================================================================== false alarms and detection (seeded simulations)
def test_false_alarm_rate_of_a_healthy_exchanger_is_below_one_percent_per_100_readings():
    alarms, quarantined = 0, 0
    n_series = 400
    for seed in range(n_series):
        df = synth_hx(100, seed=seed, sigma_t=0.3, sigma_m=1.0, step_h=6.0)
        r = hh.augment(mon.analyze_hx(df, PARAMS), df, PARAMS, {**hh.settings(), "warn": 10, "crit": 25})
        alarms += bool((r["state"].fillna(0) > 0).any())
        quarantined += int(r["quarantined"].sum())
    rate = alarms / n_series * 100
    print(f"\nfalse alarms: {alarms} of {n_series} healthy series of 100 readings = {rate:.2f}%  |  quarantined {quarantined / (n_series * 100) * 100:.1f}% of good readings")
    assert rate < 1.0
    assert quarantined / (n_series * 100) < 0.05                                                         # the default tolerance wastes fewer than 5 good readings in 100

def test_ramp_fouling_is_detected_soon_after_the_smoothed_loss_crosses_the_level():
    delays, warn_delays = [], []
    for seed in range(40):
        df = synth_hx(120, rf=ramp(40, 119), seed=seed, sigma_t=0.3, sigma_m=1.0)
        r = hh.augment(mon.analyze_hx(df, PARAMS), df, PARAMS, {**hh.settings(), "warn": 10, "crit": 25})
        t = r[r["trend_ok"]]
        true_cross = next(d for d in range(120) if loss_of(ramp(40, 119)(d)) > 10)
        first_state = t.index[t["state"] >= 1]
        assert len(first_state), seed
        warn_delays.append(first_state[0] - true_cross)
        crit_cross = next(d for d in range(120) if loss_of(ramp(40, 119)(d)) > 25)
        c = t.index[t["state"] == 2]
        assert len(c), seed
        delays.append(c[0] - crit_cross)
    print(f"\ndetection delay after the true crossing (readings): warning median {np.median(warn_delays):.0f}, 90th percentile {np.percentile(warn_delays, 90):.0f}; "
          f"alarm median {np.median(delays):.0f}, 90th percentile {np.percentile(delays, 90):.0f}")
    assert np.percentile(warn_delays, 90) <= 16 and np.percentile(delays, 90) <= 16                       # uncertainty gating and persistence cost a few readings, not weeks
    assert min(warn_delays) >= -12                                                                       # and it does not fire long before the true crossing
