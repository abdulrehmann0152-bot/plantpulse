"""Show a worked solution step by step: governing equation, variables, substitution, intermediate calculation and result.

A step is a dict with 'title' and 'formula', and normally 'variables' and 'calc' (see calc_engine.hx_explain). A step that has no 'calc'
(an older kind of step) is shown with its one-line 'working' instead, so nothing is lost. All text comes from the engine, never from a user.
"""
import re

import streamlit as st

_SYMBOL = re.compile(r"(Δ?)([A-Za-zṁ]+)_([A-Za-z0-9]+(?:,[A-Za-z0-9]+)*)")


def math_symbols(text):
    """Turn h_f, ΔP_f, ṁ_c, NPSH_a, ΔT_lm,corr ... into inline LaTeX subscripts. Only used on labels and results, never on text from a user."""
    def sub(m):
        delta, base, subs = m.groups()
        return f"${chr(92) + 'Delta ' if delta else ''}{chr(92) + 'dot m' if base == 'ṁ' else base}_{{{subs}}}$"
    return _SYMBOL.sub(sub, text)


def show_steps(steps):
    for n, s in enumerate(steps, 1):
        with st.container(border=True):
            st.markdown(f"**Step {n}. {s['title']}**")
            st.markdown("**Governing equation**")
            st.latex(s["formula"])
            if s.get("variables"):
                st.markdown("**Where**")
                if all(len(v) == 3 for v in s["variables"]):                         # symbol, meaning and unit: a small table
                    rows = ["| Symbol | Meaning | Unit |", "|:--|:--|:--|"] + [f"| ${sym}$ | {meaning} | {unit} |" for sym, meaning, unit in s["variables"]]
                    st.markdown("\n".join(rows))
                else:
                    st.markdown("\n".join(f"- ${sym}$: {meaning}" for sym, meaning in s["variables"]))
            if s.get("calc"):
                for c in s["calc"]:
                    lines = [f"**{math_symbols(c['label'])}**", f"- Substitution: `{c['substitution']}`"]
                    if c.get("intermediate"):
                        lines.append(f"- Intermediate: `{c['intermediate']}`")
                    lines.append(f"- **Result: {math_symbols(c['result'])}**")
                    st.markdown("\n".join(lines))
            else:
                st.markdown("**Calculation**")
                st.write(s["working"])
            if s.get("interpretation"):
                st.markdown(f"**Interpretation:** {s['interpretation']}")
