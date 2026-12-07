"""Reading a CSV of plant readings safely. Pure functions (no Streamlit), tested one rule at a time.

Order of work: read_table -> suggest_mapping -> analyze_dates -> ingest.
Rules: never guess silently (an ambiguous column name or date asks for a choice), never drop a row without saying why, never mix
date formats in one file, and let the validated engines (heat_exchanger, pump_pipe) decide what is physically possible.
Units follow the header ('Flow (m3/h)', 'Temperature_C', 'flow_gpm'); when the header says nothing the engine unit is ASSUMED and said so.
"""
import csv
import io
import math
import re
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from . import heat_exchanger as hx
from . import monitor as mon

MAX_BYTES = 20 * 1024 * 1024
MAX_ROWS = 100_000
CONST = "__const__"                               # a column mapped to a fixed value typed by the user (for example Cp)
REJECT_PCT_ALARM = 20.0                           # this share of rejected rows is a data problem in its own right


class IngestError(ValueError):
    """The file cannot be read at all: the message says why and what to do."""


# ---------------------------------------------------------------------------- headers
def normalize(text):
    t = str(text).strip()
    for a, b in (("°", "deg"), ("³", "3"), ("²", "2"), ("µ", "u"), ("·", "_"), ("%", "pct")):
        t = t.replace(a, b)
    t = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", t)               # FlowRate -> Flow_Rate
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")


def norm_flat(text):
    """Lower-case first, then separators to underscores: for UNITS, where kPa, MPa and kW must not be split at the capital letter."""
    t = str(text).strip()
    for a, b in (("°", "deg"), ("³", "3"), ("²", "2"), ("µ", "u"), ("·", "_"), ("%", "pct")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")


UNIT_ALIASES = {
    "temp": {"c": "°C", "degc": "°C", "deg_c": "°C", "celsius": "°C", "f": "°F", "degf": "°F", "deg_f": "°F", "fahrenheit": "°F", "k": "K", "kelvin": "K"},
    "vol_flow": {"m3_h": "m³/h", "m3h": "m³/h", "m3_hr": "m³/h", "m3hr": "m³/h", "cmh": "m³/h", "m3_s": "m³/s", "m3s": "m³/s", "m3_min": "m³/min",
                 "l_s": "L/s", "lps": "L/s", "ls": "L/s", "l_min": "L/min", "lpm": "L/min", "l_h": "L/h", "gpm": "gpm (US)", "us_gpm": "gpm (US)"},
    "mass_flow": {"kg_s": "kg/s", "kgs": "kg/s", "kg_min": "kg/min", "kg_h": "kg/h", "kgh": "kg/h", "kg_hr": "kg/h", "g_s": "g/s", "t_h": "t/h", "tph": "t/h",
                  "lb_s": "lb/s", "lb_min": "lb/min", "lb_h": "lb/h"},
    "cp": {"kj_kgk": "kJ/kg·K", "kj_kg_k": "kJ/kg·K", "j_kgk": "J/kg·K", "j_kg_k": "J/kg·K", "kcal_kgc": "kcal/kg·°C", "btu_lbf": "BTU/lb·°F"},
    "head": {"m": "m", "meter": "m", "meters": "m", "metre": "m", "metres": "m", "ft": "ft", "feet": "ft", "cm": "cm", "in": "in", "mm": "mm"},
    "power": {"kw": "kW", "w": "W", "mw": "MW", "hp": "hp"},
    "pressure": {"kpa": "kPa", "pa": "Pa", "mpa": "MPa", "bar": "bar", "mbar": "mbar", "atm": "atm", "psi": "psi", "kgf_cm2": "kgf/cm²",
                 "kpa_abs": "kPa", "kpaa": "kPa", "kpa_a": "kPa", "bar_abs": "bar", "bara": "bar", "bar_a": "bar", "psia": "psi", "psi_abs": "psi", "psi_a": "psi",
                 "pa_abs": "Pa", "mpa_abs": "MPa", "kpa_absolute": "kPa", "bar_absolute": "bar", "atm_abs": "atm"},
}
GAUGE_MARKS = {"barg", "bar_g", "bar_gauge", "bar_gage", "kpag", "kpa_g", "kpa_gauge", "psig", "psi_g", "psi_gauge", "pag", "pa_g", "mpag", "mpa_g", "gauge", "gage"}


def is_gauge(header):
    """True when the header says the pressure is a gauge pressure (barg, kPag, psig, 'gauge')."""
    _, unit = header_parts(header)
    marks = {norm_flat(unit)} if unit else set()
    return bool((marks | set(norm_flat(header).split("_")) | {norm_flat(header)}) & GAUGE_MARKS)
SI_DEFAULT = {"temp": "°C", "vol_flow": "m³/h", "mass_flow": "kg/s", "cp": "kJ/kg·K", "head": "m", "power": "kW", "pressure": "kPa"}


def header_parts(header):
    """(name without the unit, unit text or None): 'Flow (m3/h)' -> ('Flow', 'm3/h'); 'Flow_m3h' -> ('flow', 'm3h')."""
    h = str(header).strip()
    m = re.search(r"[\(\[]([^\)\]]+)[\)\]]\s*$", h)
    if m:
        return h[:m.start()].strip(), m.group(1).strip()
    toks = norm_flat(h).split("_")
    known = {a for table in UNIT_ALIASES.values() for a in table}
    for n in (2, 1):
        if len(toks) > n and "_".join(toks[-n:]) in known:
            return "_".join(toks[:-n]), "_".join(toks[-n:])
    return h, None


def detect_unit(header, category):
    """The unit named in the header for this category, or None."""
    _, unit = header_parts(header)
    return UNIT_ALIASES[category].get(norm_flat(unit)) if unit else None


# ---------------------------------------------------------------------------- column mapping
def _syn(*names):
    return {normalize(n) for n in names}


SYNONYMS = {
    "timestamp": _syn("timestamp", "date", "datetime", "date_time", "time", "date and time", "date/time", "recorded at", "log time", "reading time", "time stamp", "dt", "day"),
    "flow_m3_h": _syn("flow", "flow rate", "flowrate", "q", "discharge", "discharge flow", "capacity", "volumetric flow", "pump flow", "flow_m3h", "flow m3/h"),
    "head_m": _syn("head", "pump head", "total head", "tdh", "total dynamic head", "differential head"),
    "water_temp_c": _syn("temperature", "temp", "water temp", "water temperature", "fluid temp", "fluid temperature", "t water", "temp c"),
    "power_kw": _syn("power", "motor power", "electrical power", "input power", "pump power", "kw", "power kw", "absorbed power"),
    "suction_kpa": _syn("suction pressure", "suction", "inlet pressure", "ps", "p suction", "suction abs", "suction pressure abs", "pump inlet pressure"),
    "m_hot_kg_s": _syn("m hot", "mh", "m h", "mdot hot", "mdot h", "hot flow", "flow hot", "hot mass flow", "mass flow hot", "hot side flow", "hot flow rate"),
    "m_cold_kg_s": _syn("m cold", "mc", "m c", "mdot cold", "mdot c", "cold flow", "flow cold", "cold mass flow", "mass flow cold", "cold side flow", "cold flow rate"),
    "cp_hot_kj_kgk": _syn("cp hot", "hot cp", "cp h", "specific heat hot", "hot specific heat", "cph"),
    "cp_cold_kj_kgk": _syn("cp cold", "cold cp", "cp c", "specific heat cold", "cold specific heat", "cpc"),
    "t_hot_in_c": _syn("hot in", "thi", "th in", "t hot in", "t h in", "hot inlet", "hot inlet temp", "hot inlet temperature", "hot in temp", "hot side in"),
    "t_hot_out_c": _syn("hot out", "tho", "th out", "t hot out", "t h out", "hot outlet", "hot outlet temp", "hot outlet temperature", "hot out temp", "hot side out"),
    "t_cold_in_c": _syn("cold in", "tci", "tc in", "t cold in", "t c in", "cold inlet", "cold inlet temp", "cold inlet temperature", "cold in temp", "cold side in"),
    "t_cold_out_c": _syn("cold out", "tco", "tc out", "t cold out", "t c out", "cold outlet", "cold outlet temp", "cold outlet temperature", "cold out temp", "cold side out"),
}
FORBID_WATER_TEMP = {"hot", "cold", "in", "inlet", "out", "outlet"}


def _tokens(name):
    return set(normalize(name).split("_")) - {""}


def _guess(canon, toks):
    """Match by the words in the header: only a guess, so the user must confirm it."""
    has = lambda *w: bool(toks & set(w))
    if canon == "timestamp":
        return has("date", "time", "datetime", "timestamp", "day")
    if canon == "flow_m3_h":
        return has("flow", "q", "discharge") and not has("hot", "cold")
    if canon == "head_m":
        return has("head", "tdh")
    if canon == "water_temp_c":
        return has("temp", "temperature", "water") and not has(*FORBID_WATER_TEMP)
    if canon == "power_kw":
        return has("power", "kw") and not has("hot", "cold")
    if canon == "suction_kpa":
        return has("suction") or (has("inlet") and has("pressure"))
    side = "hot" if "hot" in canon else "cold"
    if not has(side):
        return False
    if canon.startswith("m_"):
        return has("flow", "mass", "mdot") and not has("cp", "temp", "temperature")
    if canon.startswith("cp_"):
        return has("cp", "specific", "heat")
    inlet, outlet = has("in", "inlet"), has("out", "outlet")
    return ((canon.endswith("_in_c") and inlet and not outlet) or (canon.endswith("_out_c") and outlet and not inlet)) and not has("flow", "mass", "cp")


def canonical_columns(kind):
    required = list(mon.HX_COLUMNS if kind == "heat_exchanger" else mon.PUMP_COLUMNS)
    optional = [] if kind == "heat_exchanger" else list(mon.PUMP_OPTIONAL)
    return required, optional


def suggest_mapping(headers, kind):
    """For each wanted column: {'header', 'how', 'candidates'}. how is 'exact' (the engine's own name), 'name' (a recognised name),
    'guess' (matched by its words: please check) or None (nothing safe found, or two equally good headers: the user must choose)."""
    required, optional = canonical_columns(kind)
    cands = {c: [] for c in required + optional}
    for h in headers:
        base, _ = header_parts(h)
        variants = {normalize(h), normalize(base)}
        toks = _tokens(h)
        for c in cands:
            if normalize(h) == c or normalize(base) == c:
                cands[c].append((100, "exact", h))
            elif variants & SYNONYMS.get(c, set()):
                cands[c].append((90, "name", h))
            elif _guess(c, toks):
                cands[c].append((70, "guess", h))
    result, used = {}, set()
    for c in sorted(cands, key=lambda c: -max([s for s, _, _ in cands[c]] or [0])):
        options = sorted([x for x in cands[c] if x[2] not in used], key=lambda x: -x[0])
        listed = [x[2] for x in sorted(cands[c], key=lambda x: -x[0])]
        if options and (len(options) == 1 or options[0][0] > options[1][0]):
            result[c] = {"header": options[0][2], "how": options[0][1], "candidates": listed}
            used.add(options[0][2])
        else:
            result[c] = {"header": None, "how": None, "candidates": listed}
    return {c: result[c] for c in required + optional}


# ---------------------------------------------------------------------------- reading the file
def decode(raw):
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "latin-1"


def sniff_delimiter(text):
    lines = [l for l in text.splitlines()[:25] if l.strip()]
    best, best_score = ",", -1
    for d in (",", ";", "\t", "|"):
        counts = [len(r) for r in csv.reader(lines, delimiter=d)]
        if not counts or counts[0] < 2:
            continue
        score = sum(c == counts[0] for c in counts) * 10 + counts[0]
        if score > best_score:
            best, best_score = d, score
    return best


@dataclass
class Table:
    df: pd.DataFrame                          # all cells as text, one row per data line
    rows: list                                # the file line number of each data row (the header is line 1)
    headers: list
    info: dict = field(default_factory=dict)
    ragged: list = field(default_factory=list)


def read_table(raw, max_rows=MAX_ROWS, max_bytes=MAX_BYTES):
    if len(raw) > max_bytes:
        raise IngestError(f"The file is {len(raw) / 1e6:.1f} MB. The limit is {max_bytes / 1e6:.0f} MB. Split it, or keep only the columns you need.")
    if not raw.strip():
        raise IngestError("The file is empty.")
    text, enc = decode(raw)
    delim = sniff_delimiter(text)
    lines = list(csv.reader(io.StringIO(text), delimiter=delim))
    if len(lines) - 1 > max_rows:
        raise IngestError(f"The file has {len(lines) - 1:,} data rows. The limit is {max_rows:,}. Split it, or keep the recent period.")
    headers = [h.strip() or f"column {i + 1}" for i, h in enumerate(lines[0])]
    dup = sorted({h for h in headers if headers.count(h) > 1})
    if dup:
        raise IngestError(f"These column names appear more than once: {', '.join(dup)}. Rename them so each is unique.")
    data, rows, ragged, blank = [], [], [], 0
    for i, rec in enumerate(lines[1:], start=2):
        if not any(c.strip() for c in rec):
            blank += 1
            continue
        if len(rec) != len(headers):
            ragged.append((i, len(rec)))
            continue
        data.append([c.strip() for c in rec])
        rows.append(i)
    df = pd.DataFrame(data, columns=headers, dtype=object)
    decimal_comma = False
    if delim != "," and len(df):
        like = df.apply(lambda s: s.astype(str).str.fullmatch(r"-?\d+,\d+").mean())
        decimal_comma = bool((like > 0.5).any())
    return Table(df=df, rows=rows, headers=headers, ragged=ragged,
                 info={"encoding": enc, "delimiter": {"\t": "tab"}.get(delim, delim), "decimal_comma": decimal_comma, "blank_rows": blank, "data_rows": len(data)})


def to_number(series, decimal_comma=False):
    """Text -> numbers. Returns (numbers, bad) where bad flags non-empty cells that are not numbers."""
    s = series.astype(object).map(lambda v: "" if v is None else str(v).replace("\u00a0", " ").strip())
    if decimal_comma:
        s = s.str.replace(",", ".", regex=False)
    num = pd.to_numeric(s, errors="coerce")
    return num, (s != "") & num.isna()


# ---------------------------------------------------------------------------- dates
_YMD = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ,]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*([AaPp][Mm])?)?\s*(Z|[+-]\d{2}:?\d{2})?$")
_DMY = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})(?:[T ,]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?$")
_NAMED = re.compile(r"^(\d{1,2})[ -]([A-Za-z]{3,9})\.?[ -,]*(\d{4}|\d{2})(?:[T ,]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?$")
_MONTHS = {m: i for i, names in enumerate(("jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july", "aug august", "sep sept september",
                                          "oct october", "nov november", "dec december"), 1) for m in names.split()}


def _year(text):
    return int(text) + (2000 if int(text) < 70 else 1900) if len(text) == 2 else int(text)


def _classify(s):
    """(kind, (year, month, day, hour, minute, second, ampm), has_tz). kind: ymd, named, dayfirst, monthfirst, ambiguous, bad.
    For 'ambiguous' the tuple holds (year, first number, second number, ...) and the order decides which is the month."""
    s = s.strip()
    m = _YMD.match(s)
    if m:
        return "ymd", (int(m[1]), int(m[2]), int(m[3])) + m.groups()[3:7], bool(m[8])
    m = _NAMED.match(s)
    if m and m[2].lower() in _MONTHS:
        return "named", (_year(m[3]), _MONTHS[m[2].lower()], int(m[1])) + m.groups()[3:7], False
    m = _DMY.match(s)
    if m:
        a, b, y, rest = int(m[1]), int(m[2]), _year(m[3]), m.groups()[3:7]
        if a > 12 and b > 12:
            return "bad", None, False
        if a > 12:
            return "dayfirst", (y, b, a) + rest, False
        if b > 12:
            return "monthfirst", (y, a, b) + rest, False
        return "ambiguous", (y, a, b) + rest, False
    return "bad", None, False


def _build(p):
    y, mo, d, hh, mi, ss, ap = p
    hh, mi, ss = int(hh) if hh is not None else 0, int(mi) if mi is not None else 0, int(ss) if ss is not None else 0
    if ap:
        hh = hh % 12 + (12 if ap.lower() == "pm" else 0)
    return datetime(y, mo, d, hh, mi, ss)


def analyze_dates(values, order=None):
    """Decide the date order of a column of date texts.

    Returns a dict: order ('iso', 'dayfirst', 'monthfirst' or None when the file cannot tell), certain (True when a date such as 13/04/2026
    proves it), needs_choice, mixed (an error text, or None), parsed (datetimes or None), reasons (per row), first, last.
    """
    n = len(values)
    ks, parts, tzs = [], [], []
    for v in values:
        k, p, tz = _classify(str(v)) if str(v).strip() else ("missing", None, False)
        ks.append(k), parts.append(p), tzs.append(tz)
    count = {k: ks.count(k) for k in ("ymd", "named", "dayfirst", "monthfirst", "ambiguous", "bad", "missing")}
    info = {"order": None, "certain": False, "needs_choice": False, "mixed": None, "tz_ignored": any(tzs), "counts": count}
    numeric_dmy = count["dayfirst"] + count["monthfirst"] + count["ambiguous"]
    year_first = count["ymd"] + count["named"]
    if numeric_dmy and year_first:
        info["mixed"] = "The date column mixes year-first dates (2026-11-05) with day/month dates (05/11/2026). Use one format for the whole file."
    elif count["dayfirst"] and count["monthfirst"]:
        info["mixed"] = (f"The date column mixes day-first dates (for example {values[ks.index('dayfirst')]}) with month-first dates "
                         f"(for example {values[ks.index('monthfirst')]}). Use one format for the whole file, then upload it again.")
    elif year_first:
        info.update(order="iso", certain=True)
    elif count["dayfirst"]:
        info.update(order="dayfirst", certain=True)
    elif count["monthfirst"]:
        info.update(order="monthfirst", certain=True)
    elif count["ambiguous"]:
        if order in ("dayfirst", "monthfirst"):
            info["order"] = order
        else:
            info["needs_choice"] = True
    if info["order"] in ("dayfirst", "monthfirst") and info["certain"] and order in ("dayfirst", "monthfirst") and order != info["order"]:
        info["mixed"] = f"You chose '{order}', but the file contains dates that can only be '{info['order']}'."
    parsed, reasons = [None] * n, [""] * n
    if not info["mixed"]:
        eff = info["order"]
        for i, (k, p) in enumerate(zip(ks, parts)):
            if k == "missing":
                reasons[i] = "the date is missing"
            elif k == "bad":
                reasons[i] = f"the date '{values[i]}' is not a recognised date format"
            else:
                try:
                    if k == "ambiguous":
                        if eff not in ("dayfirst", "monthfirst"):
                            continue
                        y, a, b = p[:3]
                        p = (y, b, a) + p[3:] if eff == "dayfirst" else (y, a, b) + p[3:]
                    parsed[i] = _build(p)
                except ValueError:
                    reasons[i] = f"'{values[i]}' is not a real calendar date"
    good = [d for d in parsed if d is not None]
    info.update(parsed=parsed, reasons=reasons, first=min(good) if good else None, last=max(good) if good else None,
                has_time=any(d.hour or d.minute or d.second for d in good))
    return info


# ---------------------------------------------------------------------------- the result
@dataclass
class IngestResult:
    ok: bool
    df: pd.DataFrame
    rejected: pd.DataFrame
    warnings: list
    needs: list
    quality: dict
    mapping: dict
    units: dict
    date_info: dict
    table_info: dict


def _warn(level, text, rows=None):
    return {"level": level, "text": text, "rows": [int(r) for r in (list(rows) if rows is not None else [])[:50]]}


def _rows_text(rows, n=6):
    rows = list(rows)
    return ", ".join(str(r) for r in rows[:n]) + (f" and {len(rows) - n} more" if len(rows) > n else "")


HX_LABELS = {"m_hot_kg_s": "hot flow", "m_cold_kg_s": "cold flow", "cp_hot_kj_kgk": "hot Cp", "cp_cold_kj_kgk": "cold Cp",
             "t_hot_in_c": "hot inlet temperature", "t_hot_out_c": "hot outlet temperature", "t_cold_in_c": "cold inlet temperature", "t_cold_out_c": "cold outlet temperature"}


def validate_rows(df, kind, arrangement="counter"):
    """Physical rules on a frame of readings in engine units. Returns one reason text per row ('' when the row is fine)."""
    reasons = [[] for _ in range(len(df))]

    def flag(mask, text):
        for i in np.flatnonzero(np.asarray(mask)):
            reasons[i].append(text(i) if callable(text) else text)
    col = lambda c: df[c].to_numpy(dtype=float)
    if kind == "pump":
        q, h = col("flow_m3_h"), col("head_m")
        flag(np.isnan(q), "the flow is missing"), flag(np.isnan(h), "the head is missing")
        flag(~np.isnan(q) & (q <= 0), lambda i: f"the flow must be greater than zero (it is {q[i]:g} m³/h)")
        flag(~np.isnan(h) & (h <= 0), lambda i: f"the head must be greater than zero (it is {h[i]:g} m)")
        if "water_temp_c" in df:
            t = col("water_temp_c")
            flag(~np.isnan(t) & ((t < 0) | (t > 100)), lambda i: f"the water temperature {t[i]:g} °C is outside 0 to 100 °C (liquid water)")
        if "power_kw" in df:
            p = col("power_kw")
            flag(~np.isnan(p) & (p <= 0), lambda i: f"the power must be greater than zero while the pump delivers flow (it is {p[i]:g} kW)")
        if "suction_kpa" in df:
            ps = col("suction_kpa")
            flag(~np.isnan(ps) & (ps <= 0), lambda i: f"the absolute suction pressure must be greater than zero (it is {ps[i]:g} kPa); a gauge reading needs the atmospheric pressure added")
        return ["; ".join(r) for r in reasons]
    base = "counter" if arrangement.startswith("shell") else arrangement
    vals = {c: col(c) for c in HX_LABELS}
    for c, label in HX_LABELS.items():
        flag(np.isnan(vals[c]), f"the {label} is missing")
    for c in ("m_hot_kg_s", "m_cold_kg_s", "cp_hot_kj_kgk", "cp_cold_kj_kgk"):
        flag(~np.isnan(vals[c]) & (vals[c] <= 0), lambda i, c=c: f"the {HX_LABELS[c]} must be greater than zero (it is {vals[c][i]:g})")
    for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"):
        flag(~np.isnan(vals[c]) & (vals[c] <= -273.15), lambda i, c=c: f"the {HX_LABELS[c]} {vals[c][i]:g} °C is below absolute zero")
    for i in range(len(df)):
        if reasons[i]:
            continue
        thi, tho, tci, tco = (vals[c][i] for c in ("t_hot_in_c", "t_hot_out_c", "t_cold_in_c", "t_cold_out_c"))
        try:
            hx.terminal_differences(thi, tho, tci, tco, base)           # the validated engine decides: ordering and temperature crossover
        except hx.InputError as e:
            reasons[i].append(str(e))
    return ["; ".join(r) for r in reasons]


def spike_positions(series, window=7, z=6.0):
    """Positions whose value is far from the running median of their neighbours (robust MAD score)."""
    s = pd.Series(series, dtype=float)
    med = s.rolling(window, center=True, min_periods=3).median()
    resid = s - med
    mad = (resid - resid.median()).abs().median()
    if not math.isfinite(mad) or mad == 0:
        return []
    score = resid.abs() / (1.4826 * mad)
    return [int(i) for i in np.flatnonzero(((score > z) & (resid.abs() > 0.02 * med.abs().clip(lower=1e-9))).to_numpy())]


def longest_run(values):
    """(length, start position) of the longest run of identical values."""
    best, best_start, cur, start = 1, 0, 1, 0
    for i in range(1, len(values)):
        if values[i] == values[i - 1]:
            cur += 1
            if cur > best:
                best, best_start = cur, start
        else:
            cur, start = 1, i
    return best, best_start


def ingest(raw, kind, *, arrangement="counter", mapping=None, units=None, date_order=None, constants=None, table=None):
    """Read, map, convert, validate and judge a CSV. Only an unreadable file raises (IngestError); bad rows are rejected with their reason.

    mapping: wanted column -> header, CONST (a fixed value from `constants`) or None. Left out = the automatic suggestion.
    units: wanted column -> unit name from core.units. Left out = the unit named in the header, else the engine unit (said so in the warnings).
    """
    from core import units as U
    table = table or read_table(raw)
    required, optional = canonical_columns(kind)
    wanted = required + optional
    suggestion = suggest_mapping(table.headers, kind)
    final_map = {c: (suggestion[c]["header"] if mapping is None or c not in mapping else mapping[c]) for c in wanted}
    constants = constants or {}
    needs, warns = [], []
    for c in required:
        src = final_map[c]
        if src is None or (src != CONST and src not in table.headers):
            needs.append(f"map:{c}")
        elif src == CONST and c not in constants:
            needs.append(f"constant:{c}")
    if mapping is None and any(suggestion[c]["how"] == "guess" for c in wanted if final_map.get(c)):
        needs.append("confirm_mapping")
    if kind == "pump" and final_map.get("suction_kpa") in table.headers and is_gauge(final_map["suction_kpa"]):
        needs.append("gauge:suction_kpa")                      # NPSH needs ABSOLUTE pressure: a gauge column must not be used as if it were
    n = len(table.df)
    if n == 0:
        needs.append("no_data_rows")
    dinfo = {"order": None, "certain": False, "needs_choice": False, "mixed": None, "parsed": [], "first": None, "last": None, "reasons": [], "tz_ignored": False}
    if n and final_map.get("timestamp") in table.headers:
        dinfo = analyze_dates(list(table.df[final_map["timestamp"]]), order=date_order)
        if dinfo["mixed"]:
            needs.append("date_format")
        elif dinfo["needs_choice"]:
            needs.append("date_order")
    categories = mon.COLUMN_CATEGORIES[kind]
    used_units, unit_source = {}, {}
    reasons = [[] for _ in range(n)]
    out = pd.DataFrame(index=range(n))
    for c in wanted:
        if c == "timestamp":
            continue
        src, cat = final_map.get(c), categories[c]
        if src == CONST:
            out[c] = float(constants.get(c, np.nan))
            used_units[c], unit_source[c] = SI_DEFAULT[cat], "fixed value"
            continue
        if src not in table.headers:
            continue
        num, bad = to_number(table.df[src], table.info["decimal_comma"])
        for i in np.flatnonzero(bad.to_numpy()):
            reasons[i].append(f"{c} is not a number ('{table.df[src].iloc[i]}')")
        header_unit = detect_unit(src, cat)
        unit = (units or {}).get(c) or header_unit or SI_DEFAULT[cat]
        used_units[c] = unit
        unit_source[c] = "chosen" if (units or {}).get(c) else ("header" if header_unit else "assumed")
        out[c] = U.to_si_series(cat, unit, num) if unit != SI_DEFAULT[cat] else num
    if dinfo["parsed"]:
        out["timestamp"] = pd.to_datetime(pd.Series(dinfo["parsed"], dtype=object))
        for i, r in enumerate(dinfo["reasons"]):
            if r:
                reasons[i].append(r)
    can_judge = bool(n and not needs and "timestamp" in out and all(c in out for c in required))
    if can_judge and kind == "heat_exchanger" and (out["t_hot_in_c"] < out["t_hot_out_c"]).mean() > 0.5:
        warns.append(_warn("warning", "The hot inlet is lower than the hot outlet in most rows: are the inlet and outlet columns swapped?"))
    if can_judge:
        phys = validate_rows(out.drop(columns=["timestamp"]), kind, arrangement)
        for i in range(n):
            if phys[i]:
                reasons[i].append(phys[i])
        seen = {}
        for i in range(n):
            ts = out["timestamp"].iloc[i]
            if reasons[i] or pd.isna(ts):
                continue
            if ts in seen:
                reasons[i].append(f"duplicate timestamp (same as row {table.rows[seen[ts]]})")
            else:
                seen[ts] = i
        keep = np.array([not r for r in reasons])
    else:
        keep = np.zeros(n, dtype=bool)
    rename = {h: (h if h not in ("row", "reason") else h + "_in_file") for h in table.headers}
    rejected = pd.DataFrame([{"row": table.rows[i], "reason": "; ".join(reasons[i]), **{rename[h]: table.df[h].iloc[i] for h in table.headers}}
                             for i in range(n) if can_judge and reasons[i]], columns=["row", "reason"] + list(rename.values()))
    cols = ["timestamp"] + [c for c in wanted if c != "timestamp" and c in out]
    clean = out[keep][cols].copy() if can_judge else pd.DataFrame(columns=cols)
    row_of = np.array(table.rows, dtype=int)[keep] if can_judge else np.array([], dtype=int)
    q = {"rows_in_file": n, "blank_rows": table.info["blank_rows"], "ragged": len(table.ragged), "ragged_rows": [r for r, _ in table.ragged], "valid": int(keep.sum()),
         "rejected": len(rejected), "duplicates": int(rejected["reason"].str.contains("duplicate timestamp").sum()) if len(rejected) else 0,
         "out_of_order": 0, "gaps": 0, "largest_gap": "", "flatline": [], "spikes": 0}
    q["rejected_pct"] = q["rejected"] / n * 100 if n else 0.0
    if table.ragged:
        warns.append(_warn("error", f"{len(table.ragged)} line(s) have the wrong number of fields and were not read: line {_rows_text(q['ragged_rows'])}. Check for a missing or extra separator.", q["ragged_rows"]))
    if table.info["blank_rows"]:
        warns.append(_warn("info", f"{table.info['blank_rows']} blank line(s) were ignored."))
    if table.info["decimal_comma"]:
        warns.append(_warn("info", "Decimal commas were detected (12,5 is read as 12.5)."))
    if dinfo.get("tz_ignored"):
        warns.append(_warn("info", "The dates carry a time-zone code (Z or +05:00). It is ignored: the times are used as written."))
    for c, src in unit_source.items():
        if src == "assumed":
            warns.append(_warn("info", f"No unit in the header of '{final_map[c]}': {used_units[c]} is assumed. Change it under 'My file uses other units' if that is wrong."))
    if can_judge and len(clean):
        clean = clean.sort_values("timestamp", kind="stable")                # the index still holds each row's original position in the file
        row_of = np.array(table.rows, dtype=int)[clean.index.to_numpy()]
        q["out_of_order"] = int((np.diff(clean.index.to_numpy()) < 0).sum())
        clean = clean.reset_index(drop=True)
        if q["out_of_order"]:
            warns.append(_warn("warning", f"The rows were not in time order ({q['out_of_order']} out of place). They were sorted by time."))
        ts = clean["timestamp"]
        if len(ts) >= 4:
            dt = ts.diff().dt.total_seconds().to_numpy()
            med = float(np.nanmedian(dt))
            if med > 0:
                big = np.flatnonzero(dt > max(3 * med, 60))
                q["gaps"] = int(len(big))
                if len(big):
                    j = int(big[np.argmax(dt[big])])
                    q["largest_gap"] = f"{ts.iloc[j - 1]:%d %b %Y %H:%M} to {ts.iloc[j]:%d %b %Y %H:%M}"
                    warns.append(_warn("warning", f"{len(big)} gap(s) in the readings, longer than 3 times the usual interval. The largest is from {q['largest_gap']}."))
        values = clean.drop(columns=["timestamp"])
        if len(values) >= 10:
            for c in values:
                if c.startswith("cp_"):
                    continue
                col = values[c].to_numpy(dtype=float)
                if np.nanmax(col) == np.nanmin(col):
                    q["flatline"].append(c)
                    warns.append(_warn("info" if c == "water_temp_c" else "warning", f"{c} is the same value ({col[0]:g}) in all {len(col)} readings. That is normal for a fixed setting, but it can also mean a stuck sensor."))
                    continue
                run, start = longest_run(col)
                if run >= max(10, 0.25 * len(col)):
                    q["flatline"].append(c)
                    warns.append(_warn("warning", f"{c} did not change for {run} consecutive readings (rows {row_of[start]} to {row_of[start + run - 1]}): a possible stuck sensor.", row_of[start:start + run]))
                spikes = spike_positions(col)
                if spikes:
                    q["spikes"] += len(spikes)
                    i0 = spikes[0]
                    near = float(np.nanmedian(col[max(0, i0 - 3):i0 + 4]))
                    warns.append(_warn("warning", f"{c}: {len(spikes)} suspected spike(s), for example {col[i0]:g} in row {row_of[i0]} while its neighbours are about {near:g}. They were kept.", row_of[spikes]))
        for c in values:
            if (c.startswith("t_") or c == "water_temp_c") and values[c].min() >= 250 and unit_source.get(c) != "header" and used_units.get(c) == "°C":
                warns.append(_warn("warning", f"{c} values are all above 250: are they in Kelvin? Choose K under 'My file uses other units' if so."))
    if can_judge and q["rejected_pct"] >= REJECT_PCT_ALARM:
        warns.insert(0, _warn("error", f"{q['rejected']} of {n} rows ({q['rejected_pct']:.0f}%) were rejected. That is a data problem in its own right: check the instruments, the columns and the units."))
    if can_judge and len(clean) == 0:
        needs.append("no_valid_rows")
    ok = bool(can_judge and len(clean) > 0 and not needs and not table.ragged)
    return IngestResult(ok=ok, df=clean, rejected=rejected, warnings=warns, needs=needs, quality=q, mapping=final_map, units=used_units,
                        date_info={k: v for k, v in dinfo.items() if k not in ("parsed", "reasons")},
                        table_info={**table.info, "headers": table.headers, "suggestion": suggestion, "unit_source": unit_source})


def ingest_single(values, kind, arrangement="counter"):
    """One reading typed into the form (engine units, plus a 'timestamp'). Returns (row dict or None, reason text or '')."""
    df = pd.DataFrame([{k: v for k, v in values.items() if k != "timestamp"}])
    reason = validate_rows(df, kind, arrangement)[0]
    return (None, reason) if reason else (dict(values), "")
