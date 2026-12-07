"""Builds the sample CSV files in sample_data/ from the validated model, so they obey the physics of a pump and its pipeline.

Run from the project folder:  python tools/make_sample_data.py
The pump is the default pump of My Equipment (200 mm, 200 m of commercial steel, sum K 8, static head 10 m, curve 30 m / 25 m / 17 m at 0 / 200 / 300 m3/h).
Dates are written DD/MM/YYYY, like the file that was used to test the import."""
import math
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from calc_engine import monitor as mon
from calc_engine import pump_pipe as pp
from core.templates import PUMP_DEFAULT

P = PUMP_DEFAULT
D, ROUGH, COEFFS = mon._pump_setup(P)
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_data")


def operating(scale, extra_k, temp=30.0):
    rho, mu = pp.water_properties(temp)
    return pp.operating_point(tuple(c * scale for c in COEFFS), P["static_m"], D, P["length_m"], ROUGH, P["sum_k"] + extra_k, rho, mu, 450.0 / 3600)


def build(name, wear=lambda i: 0.0, extra_k=lambda i: 0.0, seed=1, days=30, traps=True, extras=None):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(days):
        op = operating(1 - wear(i), extra_k(i))
        q, h = op["q"] * 3600 * (1 + rng.normal(0, 0.004)), op["h"] * (1 + rng.normal(0, 0.004))
        rec = {"Date": (pd.Timestamp("2026-11-01") + pd.Timedelta(days=i)).strftime("%d/%m/%Y"), "Flow_m3h": round(q, 1), "Head_m": round(h, 2), "Temperature_C": round(30 + rng.normal(0, 0.15), 1)}
        if extras:
            rec.update(extras(i, q, h, rng))
        rows.append(rec)
    df = pd.DataFrame(rows)
    if traps:
        df.loc[9, "Flow_m3h"] = 350.0                       # the same two traps as the original test file: a flow spike beyond the datasheet ...
        df.loc[14, "Head_m"] = np.nan                       # ... and a missing head
    df.to_csv(os.path.join(OUT, name), index=False)
    return df


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    build("pump_wear_consistent.csv", wear=lambda i: 0.14 * max(0.0, i - 4) / 25, seed=11)
    build("pump_throttled_consistent.csv", extra_k=lambda i: 40.0 * max(0.0, i - 4) / 25, seed=12)
    rho = pp.water_properties(30.0)[0]

    def power_and_suction(i, q, h, rng):
        p_hyd = rho * pp.G * (q / 3600) * h / 1000
        v = (q / 3600) / (math.pi * D ** 2 / 4)
        npsha = 8.0 + rng.normal(0, 0.05)
        ps = pp.water_vapor_pressure_kpa(30.0) + rho * pp.G * (npsha - v ** 2 / (2 * pp.G)) / 1000
        return {"Motor power (kW)": round(p_hyd / 0.62, 2), "Suction pressure (bar abs)": round(ps / 100, 3)}
    build("pump_healthy_with_power_and_suction.csv", seed=13, traps=False, extras=power_and_suction)
    print("written to", OUT)
