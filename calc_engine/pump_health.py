"""Health assessment of a pump and its pipeline from measured flow and head (pure functions, no Streamlit).

A pump and its pipeline can only run where the pump curve meets the system curve, so every real reading (Q, H) must lie on BOTH curves.
That gives a physical test for every reading:
  * below the pump curve, on the system curve  -> the pump delivers less head than its datasheet (wear, internal leakage, speed, suction);
  * above the system curve, on the pump curve  -> the pipeline resists more than the model (a throttled valve, blockage, scaling);
  * off both curves                            -> the readings cannot be true together: an instrument problem, not an equipment problem.
Built on the validated engine (pump_pipe). Adds: explicit temperature handling, untrusted readings (outside the datasheet range, head below the
static head), uncertainty of the deviations, smoothing with persistence and hysteresis, alert episodes, the equivalent extra loss coefficient,
efficiency and specific energy from a power column, and an NPSH check from a suction-pressure column.
"""
import math

import numpy as np
import pandas as pd

from . import heat_exchanger as hx   # InputError lives here
from . import hx_health as hh
from . import monitor as mon
from . import pump_pipe as pp
from .heat_exchanger import InputError

DEFAULTS = {
    "warn_pct": 5.0, "crit_pct": 10.0,        # head deviation from a curve (percent of the curve head) that raises a watch or an alarm
    "sigma_h_pct": 1.0, "sigma_q_pct": 1.0,   # one standard deviation of the head and flow readings, percent of reading
    "window": 5, "persist": 3, "hysteresis_pts": 1.0, "z": 1.28,
    "assumed_temp_c": 30.0,                   # used (and said so) only when the data have no water temperature
    "npshr_m": None, "npsh_margin_m": 0.5,
    "dq_window": 50, "dq_share_pct": 20.0, "eff_margin": 1.10,
}
LEVELS = {0: "ok", 1: "warning", 2: "critical"}
CAUSE_TEXT = {"wear": "Head below the pump curve (pump wear or similar)", "resistance": "Head above the system curve (extra resistance in the line)",
              "data": "Readings fit neither curve (instrument problem)"}


def settings(**over):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in over.items() if v is not None or k == "npshr_m"})
    return s


def check_levels(warn, crit):
    if not (0 < warn < crit < 100):
        raise InputError(f"The warning level ({warn:g}%) must be above 0 and the alarm level ({crit:g}%) must be higher than the warning level and below 100%.")


def _setup(params):
    d, rough, coeffs = mon._pump_setup(params)
    flows = [q / 3600.0 for q, _ in params["curve"]]
    return d, rough, coeffs, float(params["static_m"]), min(flows), max(flows)


# ---------------------------------------------------------------------------- per-reading analysis
def analyze(df, params, s):
    """One row per reading: expected heads, deviations and their uncertainty, untrusted flags, the equivalent extra loss coefficient,
    and (when the columns exist) efficiency, specific energy and NPSH."""
    d, rough, coeffs, static, q_lo, q_hi = _setup(params)
    area = math.pi * d * d / 4.0
    length, sum_k = params["length_m"], params["sum_k"]
    a_c, b_c, c_c = coeffs
    sh, sq = s["sigma_h_pct"] / 100.0, s["sigma_q_pct"] / 100.0
    has_t, has_p, has_s = (c in df.columns for c in ("water_temp_c", "power_kw", "suction_kpa"))
    props, rows = {}, []
    for i, r in enumerate(df.itertuples(index=False)):
        rec = {"timestamp": r.timestamp, "error": "", "flow_m3_h": r.flow_m3_h, "head_m": r.head_m}
        try:
            t_raw = getattr(r, "water_temp_c", float("nan")) if has_t else float("nan")
            assumed = bool(pd.isna(t_raw))
            t = s["assumed_temp_c"] if assumed else float(t_raw)
            if t not in props:
                props[t] = pp.water_properties(t)
            rho, mu = props[t]
            pp.check_positive("Measured flow", r.flow_m3_h, " m³/h")
            pp.check_positive("Measured head", r.head_m, " m")
            q, h = r.flow_m3_h / 3600.0, float(r.head_m)
            h_p = pp.pump_head(coeffs, q)
            h_s = pp.system_head(q, static, d, length, rough, sum_k, rho, mu)
            if h_p <= 0:
                raise InputError(f"The pump curve gives {h_p:.2f} m at {r.flow_m3_h:g} m³/h, which is beyond the pump data, so the comparison would not be meaningful.")
            if h_s <= 0:
                raise InputError("The system curve gives zero head at this flow, so the comparison is not meaningful.")
            dq = q * 1e-4
            dhs = (pp.system_head(q + dq, static, d, length, rough, sum_k, rho, mu) - h_s) / dq
            dhp = b_c + 2 * c_c * q
            vh = (q / area) ** 2 / (2 * pp.G)
            k_eff = (h - static) / vh if h > static and vh > 0 else float("nan")
            k_des = (h_s - static) / vh if vh > 0 else float("nan")
            rec.update(temp_c=t, temp_assumed=assumed, h_pump_expected=h_p, h_sys_expected=h_s, pump_dev_pct=(h - h_p) / h_p * 100, sys_dev_pct=(h - h_s) / h_s * 100,
                       sigma_p_pts=abs(h / h_p) * math.sqrt(sh ** 2 + (q * dhp / h_p * sq) ** 2) * 100, sigma_s_pts=abs(h / h_s) * math.sqrt(sh ** 2 + (q * dhs / h_s * sq) ** 2) * 100,
                       extrapolated=bool(q < q_lo * (1 - 1e-9) or q > q_hi * (1 + 1e-9)), below_static=bool(h <= static), head_deficit_m=h_p - h,
                       k_eff=k_eff, k_design=k_des, dk=k_eff - k_des)
            p_hyd = rho * pp.G * q * h / 1000.0
            rec["p_hyd_kw"] = p_hyd
            if has_p and not pd.isna(r.power_kw):
                rec.update(power_kw=float(r.power_kw), eff_overall_pct=p_hyd / float(r.power_kw) * 100, spec_energy=float(r.power_kw) / r.flow_m3_h)
            if has_s and not pd.isna(r.suction_kpa):
                try:
                    pv = pp.water_vapor_pressure_kpa(t)
                    npsha = (float(r.suction_kpa) - pv) * 1000.0 / (rho * pp.G) + (q / area) ** 2 / (2 * pp.G)
                    rec.update(suction_kpa=float(r.suction_kpa), npsha_m=npsha)
                except InputError:
                    pass
        except (InputError, ValueError, ZeroDivisionError) as e:
            rec["error"] = str(e)
        rows.append(rec)
    out = pd.DataFrame(rows)
    for c in ("temp_assumed", "extrapolated", "below_static"):
        out[c] = out[c].fillna(False).astype(bool) if c in out else False
    out["valid"] = out["error"] == ""
    out["trend_ok"] = out["valid"] & ~out["extrapolated"] & ~out["below_static"]
    return out


def add_states(r, s):
    """Smooth the deviations over the trusted readings and decide, with persistence and hysteresis, which cause (if any) is confirmed."""
    r = r.copy()
    for c in ("dp_smooth", "ds_smooth", "sp_smooth", "ss_smooth", "wear_state", "res_state", "inc_state", "state"):
        r[c] = np.nan
    r["cause"], r["pending"] = "", False
    idx = r.index[r["trend_ok"]]
    if not len(idx):
        return r
    t = r.loc[idx]
    w = s["window"]
    roll_p, roll_s = t["pump_dev_pct"].rolling(w, min_periods=1), t["sys_dev_pct"].rolling(w, min_periods=1)
    dp, ds = roll_p.median(), roll_s.median()
    n = roll_p.count()
    sp = t["sigma_p_pts"].rolling(w, min_periods=1).mean() * 1.2533 / np.sqrt(n)
    ss = t["sigma_s_pts"].rolling(w, min_periods=1).mean() * 1.2533 / np.sqrt(n)
    warn, crit, persist, hyst, z = s["warn_pct"], s["crit_pct"], s["persist"], s["hysteresis_pts"], s["z"]
    dpv, dsv, spv, ssv = dp.to_numpy(), ds.to_numpy(), sp.to_numpy(), ss.to_numpy()
    wear = np.where(np.abs(dsv) <= warn, -dpv, 0.0)             # wear needs the pipeline to match its model
    resist = np.where(np.abs(dpv) <= warn, dsv, 0.0)            # extra resistance needs the pump to match its curve
    wear_state, wear_pend = hh.state_machine(wear, spv, warn, crit, persist, hyst, z)
    res_state, res_pend = hh.state_machine(resist, ssv, warn, crit, persist, hyst, z)
    neither = (np.maximum(np.abs(dpv), np.abs(dsv)) > warn) & (wear <= warn) & (resist <= warn)
    inc_state, inc_pend = hh.state_machine(np.where(neither, np.maximum(np.abs(dpv), np.abs(dsv)), 0.0), np.maximum(spv, ssv), warn, 1e9, persist, hyst, z)
    level = np.maximum(wear_state, res_state)
    cause = np.where(level == 0, np.where(inc_state > 0, "data", "ok"), np.where(wear_state >= res_state, "wear", "resistance"))
    r.loc[idx, ["dp_smooth", "ds_smooth", "sp_smooth", "ss_smooth"]] = np.column_stack([dpv, dsv, spv, ssv])
    r.loc[idx, "wear_state"], r.loc[idx, "res_state"], r.loc[idx, "inc_state"] = wear_state, res_state, inc_state
    r.loc[idx, "state"], r.loc[idx, "cause"] = level, cause
    r.loc[idx, "pending"] = (wear_pend | res_pend | inc_pend) & (level == 0) & (inc_state == 0)
    return r


def episodes(r):
    """Alert episodes for each cause, with start, end (NaT while ongoing), highest level, peak deviation, readings and days."""
    t = r[r["trend_ok"]].reset_index(drop=True)
    out = []
    for cause, col, sign in (("wear", "wear_state", -1.0), ("resistance", "res_state", 1.0), ("data", "inc_state", 1.0)):
        if not len(t):
            break
        dev = sign * t["dp_smooth"] if cause == "wear" else (t["ds_smooth"] if cause == "resistance" else np.maximum(t["dp_smooth"].abs(), t["ds_smooth"].abs()))
        e = hh.episodes(pd.DataFrame({"timestamp": t["timestamp"], "trend_ok": True, "state": t[col], "loss_smooth": dev}))
        if len(e):
            e.insert(0, "cause", cause)
            out.append(e)
    cols = ["cause", "start", "end", "level", "first_critical", "peak_loss_pct", "readings", "duration_days"]
    return (pd.concat(out, ignore_index=True)[cols].sort_values("start").reset_index(drop=True) if out else pd.DataFrame(columns=cols))


# ---------------------------------------------------------------------------- data quality, alerts and status
def data_quality(r, s, has_power=False):
    last = r.tail(s["dq_window"])
    bad = int((~last["trend_ok"]).sum())
    return {"readings": len(r), "valid": int(r["valid"].sum()), "skipped": int((~r["valid"]).sum()), "extrapolated": int(r["extrapolated"].sum()), "below_static": int(r["below_static"].sum()),
            "temp_assumed": int((r["temp_assumed"] & r["valid"]).sum()), "trusted": int(r["trend_ok"].sum()), "recent_untrusted_pct": bad / max(len(last), 1) * 100, "recent_n": len(last),
            "sustained": bad / max(len(last), 1) * 100 >= s["dq_share_pct"] and len(last) >= 5}


def npsh_summary(r, s):
    """The NPSH picture of the latest readings, or None when the data or the NPSH required are missing."""
    if "npsha_m" not in r or r["npsha_m"].notna().sum() == 0 or s.get("npshr_m") in (None, 0):
        return None
    t = r[r["valid"] & r["npsha_m"].notna()]
    recent = float(t["npsha_m"].tail(s["window"]).median())
    need, margin = float(s["npshr_m"]), float(s["npsh_margin_m"])
    status = "ok" if recent >= need + margin else ("cavitation" if recent < need else "risk")
    return {"npsha_m": recent, "npshr_m": need, "margin_required_m": margin, "margin_m": recent - need, "status": status,
            "text": {"ok": f"NPSH available {recent:.1f} m is above the {need:g} m required plus the {margin:g} m margin.",
                     "risk": f"NPSH available {recent:.1f} m is above the {need:g} m required but within the {margin:g} m margin: cavitation risk.",
                     "cavitation": f"NPSH available {recent:.1f} m is BELOW the {need:g} m required: the pump is likely cavitating."}[status]}


def build_alerts(r, eps, dq, npsh, s):
    fmt = mon._fmt
    alerts = []
    for _, e in eps.iterrows():
        sev = {"critical": "critical", "warning": "warning"}.get(e["level"], "warning")
        thr = s["crit_pct"] if e["level"] == "critical" else s["warn_pct"]
        rule = {"wear": f"Head more than {thr:g}% below the pump curve (episode)", "resistance": f"Head more than {thr:g}% above the system curve (episode)",
                "data": f"Readings fit neither curve beyond {s['warn_pct']:g}% (episode): check the instruments"}[e["cause"]]
        alerts.append({"first_seen": fmt(e["start"]), "severity": sev if e["cause"] != "data" else "warning", "rule": rule,
                       "detail": f"Peak {e['peak_loss_pct']:.1f}% (smoothed), {e['readings']} readings over {e['duration_days']:.1f} days, " + ("still active." if pd.isna(e["end"]) else f"cleared on {fmt(e['end'])}.")})
    t = r[r["trend_ok"]]
    if len(t) and bool(t["pending"].iloc[-1]):
        alerts.append({"first_seen": fmt(t["timestamp"].iloc[-1]), "severity": "info", "rule": "A deviation is possible but not confirmed yet",
                       "detail": f"The smoothed head is {t['dp_smooth'].iloc[-1]:+.1f}% from the pump curve and {t['ds_smooth'].iloc[-1]:+.1f}% from the system curve, but it is within the measurement uncertainty or has not lasted {s['persist']} readings."})
    if npsh and npsh["status"] != "ok":
        alerts.append({"first_seen": fmt(r["timestamp"].iloc[-1]), "severity": "critical" if npsh["status"] == "cavitation" else "warning", "rule": "Cavitation risk" if npsh["status"] == "risk" else "Cavitation likely", "detail": npsh["text"]})
    if dq["extrapolated"]:
        bad = r[r["extrapolated"]]
        lo, hi = s["q_range_m3h"]
        alerts.append({"first_seen": fmt(bad["timestamp"].iloc[0]), "severity": "warning" if dq["sustained"] else "info", "rule": f"{dq['extrapolated']} reading(s) outside the pump data range ({lo:g} to {hi:g} m³/h)",
                       "detail": "The datasheet curve does not cover these flows, so they are shown but not used for the health decision. Add a datasheet point beyond them, or check the flow meter."})
    if dq["below_static"]:
        bad = r[r["below_static"]]
        alerts.append({"first_seen": fmt(bad["timestamp"].iloc[0]), "severity": "warning", "rule": f"{dq['below_static']} reading(s) with a head at or below the static head",
                       "detail": "A pump cannot deliver flow against a head that is not above the static head. Check the pressure gauge zero and the static head. These readings are not used."})
    if dq["temp_assumed"]:
        alerts.append({"first_seen": fmt(r[r["temp_assumed"]]["timestamp"].iloc[0]), "severity": "info", "rule": f"Water temperature assumed for {dq['temp_assumed']} reading(s)",
                       "detail": f"The data have no water temperature, so {s['assumed_temp_c']:g} °C was used for the density and viscosity. Add a temperature column, or set the assumed value in the settings."})
    if dq["sustained"]:
        alerts.append({"first_seen": fmt(r["timestamp"].iloc[-1]), "severity": "warning", "rule": "Data quality: a sustained instrument problem",
                       "detail": f"{dq['recent_untrusted_pct']:.0f}% of the last {dq['recent_n']} readings were skipped or not used. Check the flow meter, the pressure gauge and the datasheet curve before trusting any trend."})
    if dq["skipped"]:
        bad = r[~r["valid"]]
        alerts.append({"first_seen": fmt(bad["timestamp"].iloc[0]), "severity": "info", "rule": f"Readings skipped: {dq['skipped']}", "detail": "These readings could not be analysed. First problem: " + str(bad["error"].iloc[0])})
    if "eff_overall_pct" in r:
        hi = r[r["eff_overall_pct"].notna()]
        if len(hi) and s.get("eta_design_pct"):
            n_hi = int((hi["eff_overall_pct"] > s["eta_design_pct"] * s["eff_margin"]).sum())
            if n_hi:
                alerts.append({"first_seen": fmt(hi[hi["eff_overall_pct"] > s["eta_design_pct"] * s["eff_margin"]]["timestamp"].iloc[0]), "severity": "info", "rule": f"{n_hi} reading(s) with an overall efficiency above the pump's design efficiency",
                               "detail": "Hydraulic power divided by electrical power cannot exceed the pump efficiency. Check the power meter, the head and the flow."})
    order = {"critical": 0, "warning": 1, "info": 2}
    return sorted(alerts, key=lambda a: order[a["severity"]])


def status(r, dq, s):
    """(status, text): ok, warning, critical, pending, data_quality or nodata."""
    t = r[r["trend_ok"]]
    if t.empty:
        if not len(r):
            return "nodata", "No readings yet."
        return "data_quality", "No reading could be used: " + (f"{dq['extrapolated']} are outside the pump data range, " if dq["extrapolated"] else "") + (f"{dq['below_static']} have a head at or below the static head, " if dq["below_static"] else "") + f"{dq['skipped']} were skipped as impossible. Check the instruments and the datasheet curve."
    last = t.iloc[-1]
    w = min(s["window"], len(t))
    dp, ds, level, cause = float(last["dp_smooth"]), float(last["ds_smooth"]), int(last["state"]), last["cause"]
    where = f"(median of the last {w} trusted readings)"
    if level and cause == "wear":
        lv = "alarm" if level == 2 else "warning"
        ref = s["crit_pct"] if level == 2 else s["warn_pct"]
        return LEVELS[level], (f"Head is {abs(dp):.0f}% below the pump curve {where} while the pipeline matches the model, past your {lv} level of {ref:g}%: possible impeller wear, internal leakage, "
                               f"wrong speed or a suction problem. The head deficit is about {float(t['head_deficit_m'].tail(w).median()):.1f} m at the measured flow.")
    if level and cause == "resistance":
        lv = "alarm" if level == 2 else "warning"
        ref = s["crit_pct"] if level == 2 else s["warn_pct"]
        dk = float(t["dk"].tail(w).median())
        return LEVELS[level], (f"Head is {ds:.0f}% above the system curve {where} while the pump matches its curve, past your {lv} level of {ref:g}%: extra resistance in the line, such as a throttled valve, "
                               f"blockage or scaling. It equals adding about ΣK = {dk:.1f} of fittings (test it with the What-if tab on the Pump & Pipeline page).")
    if cause == "data":
        return "data_quality", (f"Readings fit neither pump wear nor extra resistance: the head is {dp:+.0f}% from the pump curve and {ds:+.0f}% from the system curve {where}. "
                                "A pump can only run where its curve meets the system curve, so these readings cannot all be true. Check the flow meter, the pressure gauge and the water temperature before suspecting the equipment.")
    if bool(last["pending"]):
        return "pending", (f"The head is {dp:+.0f}% from the pump curve and {ds:+.0f}% from the system curve, past a level, but this is not confirmed yet: it is within the measurement uncertainty "
                           f"(±{max(float(last['sp_smooth']), float(last['ss_smooth'])):.1f} points) or has not lasted {s['persist']} readings.")
    return "ok", "Head matches both curves. Pump and pipeline look healthy."


def assess(df, params, warn=None, crit=None, **over):
    """The whole health picture for one pump. warn/crit: head deviation (percent) that raises a watch or an alarm."""
    s = settings(**over)
    s["warn_pct"] = float(warn if warn is not None else s["warn_pct"])
    s["crit_pct"] = float(crit if crit is not None else s["crit_pct"])
    check_levels(s["warn_pct"], s["crit_pct"])
    s["eta_design_pct"] = float(params.get("eta_pct") or 0) or None
    s["q_range_m3h"] = (min(q for q, _ in params["curve"]), max(q for q, _ in params["curve"]))
    r = add_states(analyze(df, params, s), s)
    dq = data_quality(r, s)
    eps = episodes(r)
    npsh = npsh_summary(r, s)
    st_code, text = status(r, dq, s)
    return {"res": r, "trend": r[r["trend_ok"]], "status": st_code, "text": text, "alerts": build_alerts(r, eps, dq, npsh, s), "episodes": eps, "dq": dq, "npsh": npsh, "settings": s,
            "last_window": r[r["trend_ok"]].tail(s["window"])}
