"""Health assessment of a heat exchanger from its readings (pure functions, no Streamlit).

It builds on the validated engine (calc_engine.monitor.analyze_hx, which calls heat_exchanger.analyze) and adds:
  * quarantine of readings whose hot and cold duties disagree by more than a tolerance (they are shown, not trusted),
  * the uncertainty of U from instrument errors (first-order propagation through Q and the LMTD),
  * a robust alert state: rolling median, loss judged beyond its uncertainty, persistence and hysteresis, and alert episodes,
  * a fouling forecast that is only given when the evidence supports it,
  * cleaning events: recovery of U and an optional as-cleaned baseline.
"""
import math

import numpy as np
import pandas as pd
from scipy.optimize import curve_fit

from . import heat_exchanger as hx
from . import monitor as mon

DEFAULTS = {
    "balance_tol_pct": 5.0,      # about 2.2 times the scatter that the instrument uncertainties below produce (see balance_sigma_pct): about 3 good readings in 100 are quarantined
    "sigma_t_k": 0.3,            # temperature measurement uncertainty, one standard deviation, in K (a good RTD)
    "sigma_m_pct": 1.0,          # flow measurement uncertainty, one standard deviation, in percent of reading (a magnetic or vortex meter)
    "window": 5,                 # readings in the rolling median
    "persist": 3,                # consecutive readings needed to raise or clear an alert
    "hysteresis_pts": 2.0,       # an alert clears only when the loss falls this many points below its level
    "z": 1.28,                   # the loss must exceed the level by z standard deviations (90% one-sided)
    "min_points": 10, "min_days": 5.0, "min_r2": 0.6, "bootstrap": 300, "seed": 20260101, "horizon_factor": 5.0,
    "dq_window": 50, "dq_share_pct": 20.0, "clean_window_days": 7, "min_clean_points": 3, "permanent_loss_pct": 5.0,
}
LEVELS = {0: "ok", 1: "warning", 2: "critical"}


def settings(**over):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in over.items() if v is not None})
    return s


# ---------------------------------------------------------------------------- uncertainty of U
def terminal_arrays(df, flow):
    """The two terminal temperature differences of each reading (counter-flow equivalent for shell exchangers)."""
    thi, tho, tci, tco = (df[c].to_numpy(dtype=float) for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
    return (thi - tco, tho - tci) if hx.shell_count(flow) or flow == "counter" else (thi - tci, tho - tco)


def lmtd_partials(d1, d2):
    """d(LMTD)/d(d1) and d(LMTD)/d(d2); both tend to 1/2 as the two differences become equal."""
    with np.errstate(divide="ignore", invalid="ignore"):
        ln = np.log(d1 / d2)
        near = np.abs(ln) < 1e-6
        p1 = np.where(near, 0.5, (ln - (d1 - d2) / d1) / ln ** 2)
        p2 = np.where(near, 0.5, (-ln + (d1 - d2) / d2) / ln ** 2)
    return p1, p2


def u_relative_sigma(df, flow, sigma_t_k, sigma_m_pct):
    """Relative standard uncertainty of U = Q / (A F LMTD) from independent instrument errors (first order, full gradient).

    The same temperature errors enter both Q and the LMTD, so their effects are combined per temperature (d ln U / dT = d ln Q / dT - d ln LMTD / dT)
    and not added as if independent. The F factor of a multi-pass exchanger is treated as exact.
    """
    thi, tho, tci, tco = (df[c].to_numpy(dtype=float) for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
    mh, mc = df["m_hot_kg_s"].to_numpy(dtype=float), df["m_cold_kg_s"].to_numpy(dtype=float)
    cph, cpc = df["cp_hot_kj_kgk"].to_numpy(dtype=float), df["cp_cold_kj_kgk"].to_numpy(dtype=float)
    rel_m, st = sigma_m_pct / 100.0, sigma_t_k
    counter = bool(hx.shell_count(flow)) or flow == "counter"
    with np.errstate(divide="ignore", invalid="ignore"):
        qh, qc = mh * cph * (thi - tho), mc * cpc * (tco - tci)
        q = (qh + qc) / 2
        d1, d2 = terminal_arrays(df, flow)
        ln = np.log(d1 / d2)
        lm = np.where(np.abs(ln) < 1e-9, d1, (d1 - d2) / ln)
        p1, p2 = lmtd_partials(d1, d2)
        gq = {"thi": mh * cph / (2 * q), "tho": -mh * cph / (2 * q), "tco": mc * cpc / (2 * q), "tci": -mc * cpc / (2 * q)}
        gl = ({"thi": p1 / lm, "tco": -p1 / lm, "tho": p2 / lm, "tci": -p2 / lm} if counter else {"thi": p1 / lm, "tci": -p1 / lm, "tho": p2 / lm, "tco": -p2 / lm})
        var_t = st ** 2 * sum((gq[k] - gl[k]) ** 2 for k in gq)
        var_m = rel_m ** 2 * ((0.5 * qh / q) ** 2 + (0.5 * qc / q) ** 2)
    return np.sqrt(var_t + var_m)


def balance_sigma_pct(df, sigma_t_k, sigma_m_pct):
    """The scatter (one standard deviation, in percent of the mean duty) that the instrument errors alone give to the hot-minus-cold duty difference.
    A heat-balance tolerance should be about twice this, otherwise good readings are quarantined; a much larger one hides bad readings."""
    thi, tho, tci, tco = (df[c].to_numpy(dtype=float) for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
    qh = df["m_hot_kg_s"].to_numpy(dtype=float) * df["cp_hot_kj_kgk"].to_numpy(dtype=float) * (thi - tho)
    qc = df["m_cold_kg_s"].to_numpy(dtype=float) * df["cp_cold_kj_kgk"].to_numpy(dtype=float) * (tco - tci)
    rel_m = sigma_m_pct / 100.0
    with np.errstate(divide="ignore", invalid="ignore"):
        sd = np.sqrt((qh * np.sqrt(rel_m ** 2 + 2 * sigma_t_k ** 2 / (thi - tho) ** 2)) ** 2 + (qc * np.sqrt(rel_m ** 2 + 2 * sigma_t_k ** 2 / (tco - tci) ** 2)) ** 2)
        return 100.0 * sd / ((qh + qc) / 2)


# ---------------------------------------------------------------------------- the alert state machine
def state_machine(loss, sigma, warn, crit, persist, hyst, z):
    """Alert level (0 ok, 1 warning, 2 critical) after each reading.

    A level is raised when the loss minus z standard deviations stays above it for `persist` consecutive readings, and cleared when
    the loss stays below the level minus the hysteresis for `persist` consecutive readings. Returns (states, pending), where pending marks
    readings whose raw loss is above a level that is not (yet) confirmed.
    """
    loss, sigma = np.asarray(loss, dtype=float), np.asarray(sigma, dtype=float)
    lower = loss - z * sigma
    raise_c = np.where(lower > crit, 2, np.where(lower > warn, 1, 0))
    keep_crit, keep_warn = max(crit - hyst, warn), max(warn - hyst, 0.0)
    keep_c = np.where(lower > keep_crit, 2, np.where(lower > keep_warn, 1, 0))
    raw_c = np.where(loss > crit, 2, np.where(loss > warn, 1, 0))
    state, states = 0, np.zeros(len(loss), dtype=int)
    for t in range(len(loss)):
        if t + 1 >= persist:
            w = slice(t - persist + 1, t + 1)
            up = int(raise_c[w].min())
            if up > state:
                state = up
            else:
                keep = int(keep_c[w].max())
                if keep < state:
                    state = keep
        states[t] = state
    return states, raw_c > states


# ---------------------------------------------------------------------------- augmenting the analysis
def augment(res, df, params, s):
    """Add the health columns to the frame returned by monitor.analyze_hx (one row per reading, same order as df)."""
    r = res.reset_index(drop=True).copy()
    df = df.reset_index(drop=True)
    flow, ub = params.get("flow", "counter"), float(params["u_clean"])
    valid = (r["error"] == "").to_numpy()
    mism = r["mismatch_pct"].to_numpy(dtype=float)
    r["valid"] = valid
    r["quarantined"] = valid & (mism > s["balance_tol_pct"])
    r["trend_ok"] = valid & ~r["quarantined"].to_numpy()
    with np.errstate(all="ignore"):
        ur = np.where(valid, u_relative_sigma(df, flow, s["sigma_t_k"], s["sigma_m_pct"]), np.nan)
        d1, d2 = terminal_arrays(df, flow)
        r["u_rel_sigma"] = ur
        r["approach_k"] = np.where(valid, np.fmin(d1, d2), np.nan)
        r["small_approach"] = valid & (r["approach_k"] < hx.MIN_APPROACH_K)
        r["f_low"] = valid & (r["f"] < hx.F_MIN)
        r["loss_sigma_pts"] = 100.0 * (r["u"] / ub) * r["u_rel_sigma"]
    r["loss_smooth"], r["sigma_smooth"], r["state"], r["pending"] = np.nan, np.nan, np.nan, False
    idx = r.index[r["trend_ok"]]
    if len(idx):
        loss, sig = r.loc[idx, "u_loss_pct"], r.loc[idx, "loss_sigma_pts"]
        roll = loss.rolling(s["window"], min_periods=1)
        sm = roll.median()
        sg = sig.rolling(s["window"], min_periods=1).mean() * 1.2533 / np.sqrt(roll.count())
        states, pending = state_machine(sm.to_numpy(), sg.to_numpy(), s["warn"], s["crit"], s["persist"], s["hysteresis_pts"], s["z"])
        r.loc[idx, "loss_smooth"], r.loc[idx, "sigma_smooth"] = sm.to_numpy(), sg.to_numpy()
        r.loc[idx, "state"], r.loc[idx, "pending"] = states, pending
    return r


def episodes(r):
    """Alert episodes: each run of readings with an active alert level (start, end or None while ongoing, peak, readings, duration)."""
    t = r[r["trend_ok"]].reset_index(drop=True)
    rows, i, n = [], 0, len(t)
    while i < n:
        if t.loc[i, "state"] > 0:
            j = i
            while j + 1 < n and t.loc[j + 1, "state"] > 0:
                j += 1
            run = t.loc[i:j]
            ended = t.loc[j + 1, "timestamp"] if j + 1 < n else None
            crit_rows = run[run["state"] == 2]
            rows.append({"start": t.loc[i, "timestamp"], "end": ended, "level": LEVELS[int(run["state"].max())],
                         "first_critical": crit_rows["timestamp"].iloc[0] if len(crit_rows) else None,
                         "peak_loss_pct": float(run["loss_smooth"].max()), "readings": int(len(run)),
                         "duration_days": float((run["timestamp"].iloc[-1] - run["timestamp"].iloc[0]).total_seconds() / 86400)})
            i = j + 1
        else:
            i += 1
    return pd.DataFrame(rows, columns=["start", "end", "level", "first_critical", "peak_loss_pct", "readings", "duration_days"])


# ---------------------------------------------------------------------------- cleaning events and the baseline
def cleaning_effects(r, events, u_design, s):
    """For each cleaning event: median U before and after, the recovery of the lost U, and the permanent loss against the design U."""
    t = r[r["trend_ok"]]
    rows = []
    w = pd.Timedelta(days=s["clean_window_days"])
    for ev in sorted(pd.Timestamp(e) for e in events):
        before = t[(t["timestamp"] >= ev - w) & (t["timestamp"] < ev)]["u"]
        after = t[(t["timestamp"] >= ev) & (t["timestamp"] <= ev + w)]["u"]
        row = {"event": ev, "n_before": int(len(before)), "n_after": int(len(after)), "u_before": None, "u_after": None, "recovery_pct": None, "permanent_loss_pct": None, "note": ""}
        if len(before) >= s["min_clean_points"] and len(after) >= s["min_clean_points"]:
            ub_, ua_ = float(before.median()), float(after.median())
            row.update(u_before=ub_, u_after=ua_, permanent_loss_pct=(1 - ua_ / u_design) * 100)
            if u_design - ub_ > 0.02 * u_design:
                row["recovery_pct"] = (ua_ - ub_) / (u_design - ub_) * 100
            else:
                row["note"] = "U was already close to the design value before cleaning, so a recovery cannot be calculated."
            if row["permanent_loss_pct"] > s["permanent_loss_pct"]:
                row["note"] = (row["note"] + " " if row["note"] else "") + (f"After cleaning U is still {row['permanent_loss_pct']:.1f}% below the design value: a permanent loss "
                                                                              "(for example plugged tubes) or a design U that is too high.")
        else:
            row["note"] = f"Not enough valid readings around this date (need {s['min_clean_points']} before and after, within {s['clean_window_days']} days)."
        rows.append(row)
    return pd.DataFrame(rows, columns=["event", "n_before", "n_after", "u_before", "u_after", "recovery_pct", "permanent_loss_pct", "note"])


def post_cleaning_baseline(r, events, s):
    """The as-cleaned U: median U in the window after the latest cleaning event that has enough readings, or None."""
    t = r[r["trend_ok"]]
    w = pd.Timedelta(days=s["clean_window_days"])
    for ev in sorted((pd.Timestamp(e) for e in events), reverse=True):
        after = t[(t["timestamp"] >= ev) & (t["timestamp"] <= ev + w)]["u"]
        if len(after) >= s["min_clean_points"]:
            return float(after.median()), ev
    return None, None


# ---------------------------------------------------------------------------- fouling forecast
def _aicc(rss, n, k):
    return n * math.log(max(rss, 1e-300) / n) + 2 * k + (2 * k * (k + 1) / (n - k - 1) if n - k - 1 > 0 else math.inf)


def _asym(t, a, rinf, tau):
    return a + rinf * (1 - np.exp(-t / tau))


def _fit(t, y, model):
    if model == "linear":
        b, a = np.polyfit(t, y, 1)
        return (a, b), lambda x: a + b * x
    span = max(t.max() - t.min(), 1e-9)
    p, _ = curve_fit(_asym, t, y, p0=(float(y.min()), max(float(y.max() - y.min()), 1e-9), span / 2),
                     bounds=((-np.inf, 1e-12, span / 50), (np.inf, np.inf, span * 50)), maxfev=5000)
    return tuple(p), lambda x: _asym(x, *p)


def _cross(model, p, rf_level):
    """Days since the start of the segment when the fouling resistance reaches rf_level, or None if it never does."""
    if model == "linear":
        a, b = p
        return (rf_level - a) / b if b > 0 else None
    a, rinf, tau = p
    frac = (rf_level - a) / rinf
    return -tau * math.log(1 - frac) if frac < 1 else None


def fouling_forecast(r, u_base, warn, crit, s, segment_start=None):
    """Fit the fouling resistance Rf(t) with a straight line and with an asymptotic (Kern-Seaton type) curve, choose by AICc and, only if the
    evidence supports it, give the time to the warning and alarm levels with an 80% interval from a seeded residual bootstrap."""
    t_ok = r[r["trend_ok"]]
    if segment_start is not None:
        t_ok = t_ok[t_ok["timestamp"] >= pd.Timestamp(segment_start)]
    out = {"status": "not_enough_evidence", "reason": "", "n": int(len(t_ok)), "span_days": 0.0}
    if len(t_ok) < s["min_points"]:
        out["reason"] = f"Only {len(t_ok)} valid readings in this period; at least {s['min_points']} are needed."
        return out
    t0 = t_ok["timestamp"].iloc[0]
    days = ((t_ok["timestamp"] - t0).dt.total_seconds() / 86400).to_numpy()
    rf = (1.0 / t_ok["u"].to_numpy(dtype=float) - 1.0 / u_base)
    out["span_days"] = float(days.max())
    if days.max() < s["min_days"]:
        out["reason"] = f"The valid readings cover only {days.max():.1f} days; at least {s['min_days']:g} are needed."
        return out
    tss = float(((rf - rf.mean()) ** 2).sum())
    fits = {}
    for model in ("linear", "asymptotic"):
        try:
            p, fn = _fit(days, rf, model)
            rss = float(((rf - fn(days)) ** 2).sum())
            fits[model] = {"p": p, "rss": rss, "aicc": _aicc(rss, len(days), 2 if model == "linear" else 3), "r2": 1 - rss / tss if tss > 0 else 0.0}
        except (RuntimeError, ValueError):
            continue
    if not fits:
        out["reason"] = "The fouling curve could not be fitted to these readings."
        return out
    model = min(fits, key=lambda m: fits[m]["aicc"])
    f = fits[model]
    out.update(model=model, params=f["p"], r2=f["r2"])
    if f["r2"] < s["min_r2"]:
        out["reason"] = f"The best fit explains only {f['r2'] * 100:.0f}% of the variation (R² below {s['min_r2']:g}): the readings are too noisy or do not follow a fouling trend."
        return out
    if model == "linear" and f["p"][1] <= 0:
        out.update(status="no_trend", reason="Fouling is not increasing in this period.")
        return out
    levels = {name: (1.0 / u_base) * (1.0 / (1 - lv / 100.0) - 1.0) for name, lv in (("warning", warn), ("critical", crit))}
    t_last, rng = float(days.max()), np.random.default_rng(s["seed"])
    resid = rf - (fits[model]["p"][0] + fits[model]["p"][1] * days if model == "linear" else _asym(days, *f["p"]))
    boots = []
    for _ in range(int(s["bootstrap"])):
        try:
            boots.append(_fit(days, (rf - resid) + rng.choice(resid, len(resid)), model)[0])
        except (RuntimeError, ValueError):
            continue
    forecasts = {}
    for name, lv in levels.items():
        tc = _cross(model, f["p"], lv)
        rem = None if tc is None else tc - t_last
        times = [x for x in (_cross(model, bp, lv) for bp in boots) if x is not None]
        share = len(times) / max(len(boots), 1)
        lo = hi = None
        if times and share >= 0.5:
            rems = np.array(times) - t_last
            lo, hi = float(np.percentile(rems, 10)), float(np.percentile(rems, 90))
        entry = {"level_pct": warn if name == "warning" else crit, "days_from_last": rem, "p10": lo, "p90": hi, "reach_share": share}
        if rem is None or share < 0.5:
            entry["text"] = "The fouling curve levels off below this level, so it may never be reached."
        elif rem <= 0:
            entry["text"] = "Already reached."
        elif rem > s["horizon_factor"] * max(t_last, 1e-9):
            entry["text"] = f"More than {s['horizon_factor']:g} times the {t_last:.0f} days observed: too far ahead for these data to say."
        else:
            entry["text"] = (f"in about {rem:.0f} days" + (f" (80% interval {max(lo, 0):.0f} to {hi:.0f} days)" if lo is not None and hi is not None else ""))
        forecasts[name] = entry
    out.update(status="ok", forecasts=forecasts, t_last_days=t_last, segment_start=t0, bootstrap_used=len(boots))
    return out


# ---------------------------------------------------------------------------- data quality, alerts and status
def data_quality(r, s):
    n = len(r)
    last = r.tail(s["dq_window"])
    bad_last = int((~last["trend_ok"]).sum())
    return {"readings": n, "valid": int(r["valid"].sum()), "skipped": int((~r["valid"]).sum()), "quarantined": int(r["quarantined"].sum()),
            "trusted": int(r["trend_ok"].sum()), "small_approach": int(r["small_approach"].sum()), "f_low": int(r["f_low"].sum()),
            "max_mismatch_pct": float(np.nanmax(r["mismatch_pct"])) if r["valid"].any() else 0.0,
            "recent_untrusted_pct": bad_last / max(len(last), 1) * 100, "recent_n": len(last),
            "sustained": bad_last / max(len(last), 1) * 100 >= s["dq_share_pct"] and len(last) >= 5}


def build_alerts(r, eps, dq, s):
    fmt = mon._fmt
    alerts = []
    for _, e in eps.iterrows():
        lvl = e["level"]
        threshold = s["crit"] if lvl == "critical" else s["warn"]
        alerts.append({"first_seen": fmt(e["start"]), "severity": lvl, "rule": f"U loss confirmed above {threshold:g}% (episode)",
                       "detail": f"Peak {e['peak_loss_pct']:.1f}% (smoothed), {e['readings']} readings over {e['duration_days']:.1f} days, "
                                 + ("still active." if pd.isna(e["end"]) else f"cleared on {fmt(e['end'])}.")})
    t = r[r["trend_ok"]]
    if len(t) and bool(t["pending"].iloc[-1]):
        alerts.append({"first_seen": fmt(t["timestamp"].iloc[-1]), "severity": "info", "rule": "Possible loss of U, not confirmed yet",
                       "detail": f"The latest smoothed loss is {t['loss_smooth'].iloc[-1]:.1f}%, above a level, but it is within the measurement uncertainty or has not lasted {s['persist']} readings."})
    if dq["quarantined"]:
        q = r[r["quarantined"]]
        alerts.append({"first_seen": fmt(q["timestamp"].iloc[0]), "severity": "warning" if dq["sustained"] else "info", "rule": f"Heat balance fails: {dq['quarantined']} reading(s) quarantined",
                       "detail": f"Hot and cold duties differ by more than {s['balance_tol_pct']:g}% (largest {dq['max_mismatch_pct']:.1f}%). These readings are shown but not used for the health decision."})
    if dq["sustained"]:
        alerts.append({"first_seen": fmt(r["timestamp"].iloc[-1]), "severity": "warning", "rule": "Data quality: a sustained instrument problem",
                       "detail": f"{dq['recent_untrusted_pct']:.0f}% of the last {dq['recent_n']} readings were skipped or quarantined. Check the flow meters and thermometers before trusting any trend."})
    if dq["skipped"]:
        bad = r[~r["valid"]]
        alerts.append({"first_seen": fmt(bad["timestamp"].iloc[0]), "severity": "info", "rule": f"Readings skipped: {dq['skipped']}",
                       "detail": "Physically impossible readings (for example a temperature cross) are not analysed. First problem: " + str(bad["error"].iloc[0])})
    if dq["small_approach"]:
        alerts.append({"first_seen": fmt(r[r["small_approach"]]["timestamp"].iloc[0]), "severity": "info", "rule": f"Very small approach temperature in {dq['small_approach']} reading(s)",
                       "detail": f"Below {hx.MIN_APPROACH_K:g} K, U and the loss are very sensitive to reading errors."})
    if dq["f_low"]:
        alerts.append({"first_seen": fmt(r[r["f_low"]]["timestamp"].iloc[0]), "severity": "info", "rule": f"Correction factor F below {hx.F_MIN} in {dq['f_low']} reading(s)",
                       "detail": "The operating temperatures are a poor match for this arrangement (uneconomical, and F changes steeply)."})
    order = {"critical": 0, "warning": 1, "info": 2}
    return sorted(alerts, key=lambda a: order[a["severity"]])


def status(r, dq, s):
    """(status, text): ok, warning, critical, pending, nodata or data_quality."""
    t = r[r["trend_ok"]]
    if t.empty:
        if len(r) == 0:
            return "nodata", "No readings yet."
        return "data_quality", ("No reading could be trusted: " + (f"{dq['quarantined']} fail the heat balance and " if dq["quarantined"] else "")
                                + f"{dq['skipped']} were skipped as impossible. Check the instruments.")
    last = t.iloc[-1]
    loss, state, w = float(last["loss_smooth"]), int(last["state"]), min(s["window"], len(t))
    warn, crit = s["warn"], s["crit"]
    if state == 2:
        return "critical", f"U is {loss:.0f}% below clean (median of the last {w} trusted readings), past your alarm level of {crit:g}%. Cleaning is needed."
    if state == 1:
        return "warning", f"U is {loss:.0f}% below clean (median of the last {w} trusted readings), past your warning level of {warn:g}%. Watch the trend and plan cleaning."
    if bool(last["pending"]):
        return "pending", (f"U is {loss:.0f}% below clean, above a level, but this is not confirmed yet: it is within the measurement uncertainty "
                           f"(±{last['sigma_smooth']:.1f} points) or has not lasted {s['persist']} readings.")
    return "ok", f"U is within {warn:g}% of clean. Exchanger looks healthy."


def assess(df, params, warn, crit, events=(), baseline="design", **over):
    """The whole health picture for one exchanger. Returns a dict (res, trend, status, text, alerts, episodes, forecast, cleaning, dq, baseline, settings)."""
    mon.check_thresholds(warn, crit)
    s = settings(**over)
    s.update(warn=warn, crit=crit)
    res0 = mon.analyze_hx(df, params)
    design = float(params["u_clean"])
    base_u, base_date = post_cleaning_baseline(augment(res0, df, params, s), events, s) if len(events) else (None, None)
    used, u_used = "design", design
    if baseline == "post_cleaning" and base_u:
        used, u_used = "post_cleaning", base_u
    res = res0 if used == "design" else mon.analyze_hx(df, {**params, "u_clean": u_used})
    r = augment(res, df, {**params, "u_clean": u_used}, s)
    dq = data_quality(r, s)
    eps = episodes(r)
    st_code, text = status(r, dq, s)
    last_event = max((pd.Timestamp(e) for e in events if pd.Timestamp(e) <= r["timestamp"].max()), default=None) if len(r) else None
    return {"res": r, "trend": r[r["trend_ok"]], "status": st_code, "text": text, "alerts": build_alerts(r, eps, dq, s), "episodes": eps,
            "forecast": fouling_forecast(r, u_used, warn, crit, s, last_event), "cleaning": cleaning_effects(r, events, design, s) if len(events) else pd.DataFrame(),
            "dq": dq, "baseline": {"design": design, "post_cleaning": base_u, "post_cleaning_from": base_date, "used": used, "u_used": u_used}, "settings": s}
