"""Small statistics helpers the agent's Python steps can call (they run inside the sandbox, see pysandbox.py).

Each takes a DataFrame and column names and returns a flat dict: the statistic, a p-value or interval where it
makes sense, n, and a plain-English caveat. Flat, so every number can be cited and checked like a query result.

    correlation(df, x, y)                       Pearson and Spearman
    ttest(df, value, group)                     Welch's t-test between two groups
    regression(df, y, xs)                       ordinary least squares
    forecast(df, date_col, value_col, periods)  a straight-line trend carried forward, with a rough interval
    anomalies(df, date_col, value_col)          points far from the median (robust z-score)
"""
import math

import numpy as np
import pandas as pd

LINK_NOT_CAUSE = "This shows a link, not a cause."


def _r(x, digits=4):
    if x is None:
        return None
    x = float(x)
    if math.isnan(x) or math.isinf(x):
        return None
    return round(x, digits)


def _p(p):
    """p-values keep their size even when tiny."""
    if p is None or (isinstance(p, float) and math.isnan(p)):
        return None
    return float(f"{float(p):.3g}")


def _numeric(df, col) -> pd.Series:
    if col not in df.columns:
        raise KeyError(f"No column {col!r}. Columns: {list(df.columns)}")
    s = df[col]
    if s.dtype.kind == "m":
        return s.dt.total_seconds() / 86400
    if s.dtype == bool:
        return s.astype(int)
    return pd.to_numeric(s, errors="coerce")


def correlation(df: pd.DataFrame, x: str, y: str) -> dict:
    from scipy import stats as st

    pair = pd.DataFrame({"x": _numeric(df, x), "y": _numeric(df, y)}).dropna()
    n = len(pair)
    if n < 3:
        raise ValueError("correlation needs at least 3 rows with both values.")
    r, p = st.pearsonr(pair["x"], pair["y"])
    rho, p_s = st.spearmanr(pair["x"], pair["y"])
    strength = "no real" if abs(r) < 0.1 else "a weak" if abs(r) < 0.3 else "a moderate" if abs(r) < 0.6 else "a strong"
    direction = "" if abs(r) < 0.1 else (" positive" if r > 0 else " negative")
    return {"test": "Pearson correlation", "x": x, "y": y, "r": _r(r), "p_value": _p(p), "spearman_rho": _r(rho),
            "spearman_p_value": _p(p_s), "n": n,
            "reading": f"{strength}{direction} link between {x} and {y}",
            "caveat": LINK_NOT_CAUSE + " Correlation only measures a straight-line relationship."}


def ttest(df: pd.DataFrame, value: str, group: str, a=None, b=None) -> dict:
    """Welch's t-test of `value` between two groups of `group` (the two most common, unless a and b are given)."""
    from scipy import stats as st

    vals = _numeric(df, value)
    groups = df[group]
    if a is None or b is None:
        top = groups.value_counts().index[:2].tolist()
        if len(top) < 2:
            raise ValueError(f"{group} needs at least two groups.")
        a, b = (top[0], top[1]) if a is None and b is None else (a if a is not None else top[0], b if b is not None else top[1])
    xa, xb = vals[groups == a].dropna(), vals[groups == b].dropna()
    if len(xa) < 2 or len(xb) < 2:
        raise ValueError("Each group needs at least 2 values.")
    t, p = st.ttest_ind(xa, xb, equal_var=False)
    diff = xa.mean() - xb.mean()
    va, vb = xa.var(ddof=1) / len(xa), xb.var(ddof=1) / len(xb)
    se = math.sqrt(va + vb)
    dof = (va + vb) ** 2 / ((va ** 2) / (len(xa) - 1) + (vb ** 2) / (len(xb) - 1)) if se else 1
    half = st.t.ppf(0.975, dof) * se if se else 0.0
    return {"test": "Welch's t-test", "value": value, "group": group, "group_a": str(a), "group_b": str(b),
            "mean_a": _r(xa.mean()), "mean_b": _r(xb.mean()), "difference": _r(diff),
            "ci_low": _r(diff - half), "ci_high": _r(diff + half), "t": _r(t), "p_value": _p(p),
            "n_a": int(len(xa)), "n_b": int(len(xb)), "n": int(len(xa) + len(xb)),
            "caveat": LINK_NOT_CAUSE + " Groups can differ in other ways too."}


def regression(df: pd.DataFrame, y: str, xs) -> dict:
    import statsmodels.api as sm

    xs = [xs] if isinstance(xs, str) else list(xs)
    data = pd.DataFrame({c: _numeric(df, c) for c in [y, *xs]}).dropna()
    if len(data) < len(xs) + 3:
        raise ValueError("Not enough rows for this regression.")
    model = sm.OLS(data[y], sm.add_constant(data[xs], has_constant="add")).fit()
    out = {"test": "Linear regression (OLS)", "y": y, "n": int(len(data)), "r_squared": _r(model.rsquared),
           "intercept": _r(model.params.get("const"))}
    ci = model.conf_int()
    for c in xs:
        out[f"coef_{c}"] = _r(model.params[c])
        out[f"p_value_{c}"] = _p(model.pvalues[c])
        out[f"ci_low_{c}"], out[f"ci_high_{c}"] = _r(ci.loc[c, 0]), _r(ci.loc[c, 1])
    out["caveat"] = LINK_NOT_CAUSE + " Coefficients hold other included columns fixed, not ones left out."
    return out


def _series(df, date_col, value_col) -> pd.DataFrame:
    data = pd.DataFrame({"date": pd.to_datetime(df[date_col], errors="coerce"), "value": _numeric(df, value_col)})
    return data.dropna().sort_values("date").reset_index(drop=True)


def forecast(df: pd.DataFrame, date_col: str, value_col: str, periods: int = 3) -> pd.DataFrame:
    """A straight-line trend fitted to the history and carried `periods` steps forward, with a rough 95% band.

    Returns the history and the forecast as rows: date, value, kind (actual | forecast), low, high.
    """
    data = _series(df, date_col, value_col)
    if len(data) < 4:
        raise ValueError("forecast needs at least 4 points.")
    periods = max(1, min(int(periods), 24))
    t = np.arange(len(data))
    slope, intercept = np.polyfit(t, data["value"], 1)
    resid = data["value"] - (slope * t + intercept)
    sd = float(np.std(resid, ddof=2)) if len(data) > 2 else 0.0
    step = data["date"].diff().median()
    future_t = np.arange(len(data), len(data) + periods)
    future = pd.DataFrame({"date": [data["date"].iloc[-1] + step * (i + 1) for i in range(periods)],
                           "value": slope * future_t + intercept})
    future["low"], future["high"] = future["value"] - 1.96 * sd, future["value"] + 1.96 * sd
    future["kind"] = "forecast"
    hist = data.assign(kind="actual", low=np.nan, high=np.nan)
    out = pd.concat([hist, future], ignore_index=True)[["date", "value", "kind", "low", "high"]]
    out["value"] = out["value"].round(4)
    out.attrs["caveat"] = ("A straight-line trend carried forward: it ignores seasonality and anything that "
                           "changes from here on.")
    return out


def anomalies(df: pd.DataFrame, date_col: str, value_col: str, threshold: float = 3.5) -> pd.DataFrame:
    """Points whose robust z-score (distance from the median in MADs) is above `threshold`."""
    data = _series(df, date_col, value_col)
    if data.empty:
        raise ValueError("No rows with both a date and a value.")
    median = data["value"].median()
    mad = (data["value"] - median).abs().median()
    scale = 1.4826 * mad if mad else data["value"].std() or 1.0
    data["robust_z"] = ((data["value"] - median) / scale).round(2)
    data["median"] = median
    out = data[data["robust_z"].abs() > threshold].reset_index(drop=True)
    out.attrs["caveat"] = "Unusual against this series' own median; check whether the data is incomplete first."
    return out
