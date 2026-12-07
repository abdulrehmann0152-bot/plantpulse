"""Fewer points for a chart, never fewer peaks. Analysis always uses every reading; only the drawing is thinned."""
import numpy as np
import pandas as pd


def minmax(df, y_cols, max_points=2000, keep=None):
    """Reduce df to at most max_points rows for plotting.

    Always kept: the first and last row, every row flagged in `keep` (a boolean mask, up to a quarter of the budget), and, in each bucket of consecutive
    rows, the rows holding the smallest and the largest value of every column in y_cols, so no peak or dip disappears. Order is preserved."""
    n = len(df)
    if n <= max_points:
        return df
    y_cols = [c for c in y_cols if c in df.columns]
    flagged = np.flatnonzero(np.asarray(keep, dtype=bool)) if keep is not None else np.array([], dtype=int)
    cap = max_points // 4
    if len(flagged) > cap:
        flagged = flagged[np.linspace(0, len(flagged) - 1, cap).astype(int)]
    per_bucket = 2 * max(len(y_cols), 1)
    buckets = max(1, (max_points - 2 - len(flagged)) // per_bucket)
    bucket = (np.arange(n) * buckets // n)
    picked = {0, n - 1, *map(int, flagged)}
    for c in y_cols:
        s = pd.Series(pd.to_numeric(df[c], errors="coerce").to_numpy())
        picked.update(int(i) for i in s.fillna(np.inf).groupby(bucket).idxmin())          # a bucket with no values at all still has a first row, never an error
        picked.update(int(i) for i in s.fillna(-np.inf).groupby(bucket).idxmax())
    return df.iloc[sorted(picked)]
