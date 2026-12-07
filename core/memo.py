"""A small per-session memory for expensive analyses: the same readings and settings are never analysed twice in one session."""
import json

import pandas as pd
import streamlit as st

MAX_ENTRIES = 8


def fingerprint(df):
    """A key that changes when any reading or value changes (every row is hashed)."""
    if df is None or not len(df):
        return (0, 0)
    return (len(df), int(pd.util.hash_pandas_object(df, index=False).sum()))


def memo(name, df, settings, fn):
    """fn() evaluated once per (name, data, settings) in this session."""
    cache = st.session_state.setdefault("_memo", {})
    key = (name, fingerprint(df), json.dumps(settings, sort_keys=True, default=str))
    if key in cache:
        cache[key] = cache.pop(key)                      # most recently used goes last
        return cache[key]
    value = fn()
    cache[key] = value
    while len(cache) > MAX_ENTRIES:
        cache.pop(next(iter(cache)))
    return value
