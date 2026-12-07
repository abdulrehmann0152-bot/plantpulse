"""The Monitor's data-entry panel: upload a CSV (with a column mapping you can check and a preview), enter one reading, or load demo data.

Nothing is saved until the file passes the checks of calc_engine.ingest, and every rejected row is shown with its reason."""
import hashlib
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st

from calc_engine import ingest as ing
from calc_engine import monitor as mon
from core import db, importer, units
from core.equipment_export import safe
from core.unit_ui import unit_input as ui

LABELS = {"timestamp": "Date and time", "flow_m3_h": "Flow", "head_m": "Head", "water_temp_c": "Water temperature (optional)",
          "power_kw": "Electrical power (optional)", "suction_kpa": "Suction pressure, absolute (optional)",
          "m_hot_kg_s": "Hot flow", "cp_hot_kj_kgk": "Hot Cp", "t_hot_in_c": "Hot inlet temperature", "t_hot_out_c": "Hot outlet temperature",
          "m_cold_kg_s": "Cold flow", "cp_cold_kj_kgk": "Cold Cp", "t_cold_in_c": "Cold inlet temperature", "t_cold_out_c": "Cold outlet temperature"}
HOW = {"exact": "✓ exact name", "name": "✓ recognised name", "guess": "⚠ guessed from its words: please check"}
NONE_OPT, CHOOSE_OPT, FIXED_OPT = "(not in my file)", "(choose a column)", "A fixed value (type it)"
DAY_FIRST, MONTH_FIRST = "Day first: 03/04/2026 means 3 April", "Month first: 03/04/2026 means 4 March"


@st.cache_data(show_spinner=False, max_entries=6)
def _read(raw):
    return ing.read_table(raw)


@st.cache_data(show_spinner=False, max_entries=6)
def _ingest(raw, kind, arrangement, mapping_items, units_items, order, const_items):
    return ing.ingest(raw, kind, arrangement=arrangement, mapping=dict(mapping_items), units=dict(units_items), date_order=order, constants=dict(const_items), table=_read(raw))


def csv_bytes(df):
    """A table as CSV for Excel (UTF-8 with a byte-order mark). Text that starts with = + - @ is made safe against spreadsheet formulas."""
    out = df.copy()
    for c in out.columns:
        if not pd.api.types.is_numeric_dtype(out[c]) and not pd.api.types.is_datetime64_any_dtype(out[c]):      # text columns (object or the newer str dtype)
            out[c] = out[c].map(lambda v: safe(v) if isinstance(v, str) else v)
    return ("\ufeff" + out.to_csv(index=False)).encode("utf-8")


def need_text(need):
    key, _, col = need.partition(":")
    if key == "gauge":
        return ("The suction pressure column is a gauge pressure. NPSH needs ABSOLUTE pressure: add the atmospheric pressure (about 101.3 kPa at sea level, less at altitude) "
                "to your readings, or choose '(not in my file)' for this column.")
    if key in ("map", "constant"):
        return (f"Choose the column for '{LABELS.get(col, col)}'." if key == "map" else f"Type the fixed value for '{LABELS.get(col, col)}'.")
    return {"date_order": "Choose the date format below. The file cannot tell by itself.", "date_format": "The date column mixes formats (see the message above).",
            "no_valid_rows": "No row passed the checks, so there is nothing to import.", "no_data_rows": "The file has a header but no data rows."}.get(need, need)


def _csv_tab(user, eid, kind, params, flash):
    st.markdown("**Upload a CSV file**")
    st.download_button("Download CSV template", mon.template_csv(kind), file_name=f"PlantPulse_{kind}_template.csv", mime="text/csv", key=f"mon_tpl_{kind}")
    st.caption("Your column names do not have to match the template. PlantPulse recognises common names (Date, Flow_m3h, Head (m), T_hot_in ...) and shows how it understood each one before anything is saved."
               + (" For a pump you can also add water temperature, electrical power and the ABSOLUTE suction pressure: they give the efficiency, the energy per cubic metre and a cavitation check." if kind == "pump" else ""))
    up = st.file_uploader("Choose a CSV file", type=["csv"], key=f"mon_file_{eid}")
    res, confirm = None, True
    if up is not None:
        raw = up.getvalue()
        try:
            table = _read(raw)
        except ing.IngestError as e:
            st.error(str(e))
            table = None
        if table is not None:
            res, confirm = _mapping_and_checks(raw, hashlib.md5(raw).hexdigest()[:8], table, kind, params)
    n1, n2 = st.columns([1, 2])
    note_date = n1.date_input("Date of the note", value=date.today(), min_value=date(1990, 1, 1), max_value=date.today() + timedelta(days=366),
                              format="DD/MM/YYYY", key=f"mon_nd_{eid}",
                              help="The date the note is about, for example the day the tubes were cleaned. It is marked on the trend charts.")
    note_txt = n2.text_input("Note for this dataset (optional)", max_chars=200, key=f"mon_nt_{eid}", placeholder="e.g. After chemical cleaning",
                             help="Tags this dataset with a note. It is saved in the equipment's maintenance history, drawn on the charts, and printed in the PDF report.")
    ready = res is not None and res.ok and confirm
    label = f"Import {len(res.df):,} valid reading(s)" if res is not None and len(res.df) else "Import this file"
    if st.button(label, key="mon_import", disabled=not ready):
        n, msg = importer.save_import(user["id"], eid, res.df, note_date, note_txt)
        extra = f" {len(res.rejected)} row(s) were rejected and not saved." if len(res.rejected) else ""
        flash("success", msg + f" {len(res.df) - n} were already stored." + extra)


def _mapping_and_checks(raw, sig, table, kind, params):
    required, optional = ing.canonical_columns(kind)
    suggestion = ing.suggest_mapping(table.headers, kind)
    t = table.info
    st.caption(f"{t['data_rows']:,} data rows and {len(table.headers)} columns. Separator: {t['delimiter']}. Text encoding: {t['encoding']}.")
    st.markdown("**How your columns were understood**")
    categories = mon.COLUMN_CATEGORIES[kind]
    mapping, consts = {}, {}
    for canon in required + optional:
        sug = suggestion[canon]
        opts = ([NONE_OPT] if canon in optional else [CHOOSE_OPT]) + table.headers + ([FIXED_OPT] if canon.startswith("cp_") else [])
        default = sug["header"] if sug["header"] in opts else opts[0]
        c1, c2 = st.columns([3, 2])
        choice = c1.selectbox(LABELS[canon], opts, index=opts.index(default), key=f"mon_map_{sig}_{canon}",
                              help="Pick the column of your file that holds this quantity. A wrong match is the most common reason for strange results, so check each one.")
        if sug["how"]:
            c2.caption(HOW[sug["how"]])
        elif canon in required:
            c2.caption("Several columns could fit: please choose one" if sug["candidates"] else "Not found: please choose the column")
        if choice == FIXED_OPT:
            consts[canon] = c2.number_input("Fixed value, kJ/kg·K", 0.0, 100.0, 4.18, 0.01, key=f"mon_const_{sig}_{canon}", help="Used for every row. Water is about 4.18 kJ/kg·K.")
        mapping[canon] = ing.CONST if choice == FIXED_OPT else (None if choice in (NONE_OPT, CHOOSE_OPT) else choice)
    guessed = [c for c in mapping if mapping[c] and suggestion[c]["how"] == "guess" and mapping[c] == suggestion[c]["header"]]
    confirm = st.checkbox("I have checked that these columns are the right ones", key=f"mon_conf_{sig}") if guessed else True

    units_map = {}
    numeric = [c for c in mapping if c != "timestamp" and mapping[c] not in (None, ing.CONST)]
    if numeric:
        with st.expander("My file uses other units: units found in the headers"):
            st.caption("The unit is read from the header ('Flow (L/s)', 'Temp_F'). If the header gives none, the engine unit is assumed. Change it here if that is wrong.")
            for canon in numeric:
                cat = categories[canon]
                detected = ing.detect_unit(mapping[canon], cat)
                names = units.unit_names(cat)
                units_map[canon] = st.selectbox(f"{mapping[canon]}", names, index=names.index(detected or ing.SI_DEFAULT[cat]), key=f"mon_un_{sig}_{canon}",
                                                help="The header names this unit." if detected else "The header gives no unit: this one is assumed.")
                st.caption("from the header" if detected else "assumed: the header gives no unit")

    order = None
    if mapping.get("timestamp") in table.headers:
        d = ing.analyze_dates(list(table.df[mapping["timestamp"]]))
        if d["mixed"]:
            st.error(d["mixed"])
            return None, False
        if d["needs_choice"]:
            pick = st.radio("Which date format does your file use?", [DAY_FIRST, MONTH_FIRST], index=None, key=f"mon_dord_{sig}",
                            help="Dates such as 03/04/2026 can mean 3 April or 4 March. No date in your file settles it, so you have to say. A wrong choice shifts every reading in time.")
            order = None if pick is None else ("dayfirst" if pick == DAY_FIRST else "monthfirst")
        elif d["order"] in ("dayfirst", "monthfirst"):
            st.caption(f"Date format: {'day first' if d['order'] == 'dayfirst' else 'month first'} (certain: the file contains a date that can only be read that way).")
    arrangement = params.get("flow", "counter") if kind == "heat_exchanger" else "counter"
    res = _ingest(raw, kind, arrangement, tuple(sorted(mapping.items(), key=lambda kv: kv[0])), tuple(sorted(units_map.items())), order, tuple(sorted(consts.items())))
    for n in res.needs:
        st.info(need_text(n))
    q = res.quality
    if q["rows_in_file"] and (len(res.df) or len(res.rejected)):
        c = st.columns(4)
        c[0].metric("Rows in the file", f"{q['rows_in_file']:,}", help="Data rows, not counting the header and blank lines.")
        c[1].metric("Valid", f"{q['valid']:,}", help="Rows that passed every check.")
        c[2].metric("Rejected", f"{q['rejected']:,} ({q['rejected_pct']:.0f}%)", help="Rows with a problem. Each one is listed below with its reason.")
        di = res.date_info
        c[3].metric("Dates", f"{di['first']:%d %b %Y} to {di['last']:%d %b %Y}" if di.get("first") else "n/a", help="The first and last date PlantPulse read. Check that they are right.")
    for w in res.warnings:
        {"error": st.error, "warning": st.warning}.get(w["level"], st.info)(w["text"])
    if len(res.rejected):
        with st.expander(f"Rejected rows ({len(res.rejected)}): not saved, with the reason"):
            st.dataframe(res.rejected, hide_index=True, width="stretch")
            st.download_button("Download the rejected rows (CSV)", csv_bytes(res.rejected), file_name="PlantPulse_rejected_rows.csv", mime="text/csv", key=f"mon_rej_{sig}")
    if len(res.df):
        st.caption("The first valid readings, in engine units:")
        st.dataframe(res.df.head(5), hide_index=True, width="stretch")
    return res, confirm


def _one_tab(user, eid, kind, params, flash):
    st.markdown("**Enter one reading**")
    st.caption("For the latest reading from the plant log or the control room. It goes through the same checks as a file. PlantPulse does not receive live data from instruments: a reading is what you type or upload.")
    with st.form(f"mon_one_form_{eid}"):
        c1, c2 = st.columns(2)
        d = c1.date_input("Date", value=date.today(), format="DD/MM/YYYY", key=f"mon1_d_{eid}", help="The day the reading was taken.")
        t = c2.time_input("Time", value=datetime.now().replace(second=0, microsecond=0).time(), key=f"mon1_t_{eid}", help="The time the reading was taken, on a 24-hour clock.")
        vals = {}
        if kind == "pump":
            a, b, c = st.columns(3)
            vals["flow_m3_h"] = ui("Flow", "vol_flow", 100.0, f"mon1_flow_{eid}", min_value=0.0, step=5.0, container=a, help="Measured flow. Must be greater than 0.")
            vals["head_m"] = ui("Head", "head", 20.0, f"mon1_head_{eid}", min_value=0.0, step=0.5, container=b, help="Measured pump head. Must be greater than 0.")
            vals["water_temp_c"] = ui("Water temperature", "temp", 30.0, f"mon1_wt_{eid}", step=1.0, container=c, help="Water temperature, 0 to 100 °C. It sets the density and viscosity.")
        else:
            a, b = st.columns(2)
            with a:
                st.markdown("Hot side")
                vals["m_hot_kg_s"] = ui("Hot flow", "mass_flow", 1.5, f"mon1_mh_{eid}", min_value=0.0, step=0.1, help="Mass flow of the hot stream. Must be greater than 0.")
                vals["cp_hot_kj_kgk"] = ui("Hot Cp", "cp", 4.18, f"mon1_cph_{eid}", min_value=0.0, step=0.01, help="Specific heat of the hot stream. Water is about 4.18 kJ/kg·K.")
                vals["t_hot_in_c"] = ui("Hot inlet temperature", "temp", 100.0, f"mon1_thi_{eid}", help="Must be above the hot outlet temperature.")
                vals["t_hot_out_c"] = ui("Hot outlet temperature", "temp", 60.0, f"mon1_tho_{eid}", help="Must be below the hot inlet temperature.")
            with b:
                st.markdown("Cold side")
                vals["m_cold_kg_s"] = ui("Cold flow", "mass_flow", 2.0, f"mon1_mc_{eid}", min_value=0.0, step=0.1, help="Mass flow of the cold stream. Must be greater than 0.")
                vals["cp_cold_kj_kgk"] = ui("Cold Cp", "cp", 4.18, f"mon1_cpc_{eid}", min_value=0.0, step=0.01, help="Specific heat of the cold stream. Water is about 4.18 kJ/kg·K.")
                vals["t_cold_in_c"] = ui("Cold inlet temperature", "temp", 20.0, f"mon1_tci_{eid}", help="Must be below the cold outlet temperature.")
                vals["t_cold_out_c"] = ui("Cold outlet temperature", "temp", 50.0, f"mon1_tco_{eid}", help="Must be above the cold inlet temperature.")
        submitted = st.form_submit_button("Save this reading", key=f"mon1_save_{eid}")
    if submitted:
        stamp = datetime.combine(d, t)
        row, why = ing.ingest_single({"timestamp": stamp, **vals}, kind, params.get("flow", "counter") if kind == "heat_exchanger" else "counter")
        if why:
            st.error(f"This reading was not saved: {why}.")
        elif db.add_logs_bulk(user["id"], eid, mon.rows_for_db(pd.DataFrame([row]))) == 0:
            st.warning(f"A reading at {stamp:%d %b %Y %H:%M} is already stored, so nothing was added.")
        else:
            flash("success", f"Reading saved for {stamp:%d %b %Y %H:%M}.")


def _demo_tab(user, eid, kind, params, logs, flash):
    st.markdown("**Or try demo data** (synthetic, generated from the physical model)")
    scn_map = ({"Fouling builds up over 60 days": "fouling", "Clean exchanger (healthy)": "clean"} if kind == "heat_exchanger"
               else {"Healthy pump": "healthy", "Valve throttled / line blocked": "throttled", "Worn pump": "worn"})
    scn = st.selectbox("Scenario", list(scn_map), key="mon_scn")
    if st.button("Load demo data", key="mon_demo"):
        df = (mon.demo_hx(params, scenario=scn_map[scn]) if kind == "heat_exchanger" else mon.demo_pump(params, scenario=scn_map[scn]))
        n = db.add_logs_bulk(user["id"], eid, mon.rows_for_db(df, demo=True))
        flash("success", f"Loaded {n} demo reading(s).")
    if logs and st.button("Delete all readings for this equipment", key="mon_delete"):
        flash("success", f"Deleted {db.delete_logs(user['id'], eid)} reading(s).")


def import_panel(user, eid, kind, params, logs, flash):
    with st.expander("Add readings: upload a CSV, enter one reading, or load demo data", expanded=not logs):
        tab_csv, tab_one, tab_demo = st.tabs(["Upload a CSV file", "Enter one reading", "Demo data"])
        with tab_csv:
            _csv_tab(user, eid, kind, params, flash)
        with tab_one:
            _one_tab(user, eid, kind, params, flash)
        with tab_demo:
            _demo_tab(user, eid, kind, params, logs, flash)
