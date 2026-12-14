"""Charts: build a chart spec with its data inline, and pick one from a result's shape when the model didn't.

    build(df, type, x, y, series=None, title="", source_id="q1")  ->  a chart spec (or raises ValueError)
    auto(df, source_id, title="")                                  ->  a chart spec, or None

Every spec carries {type, query_id | python_id, x, y, series, title, x_title, y_title, auto, data}, where data is
{columns, rows} with at most MAX_ROWS rows. Histograms carry pre-binned [bin, count] rows; a KPI carries one
[label, value] row and an optional unit.
"""
import math
import re

import numpy as np
import pandas as pd

TYPES = ("line", "bar", "scatter", "histogram", "stacked_bar", "kpi")
MAX_ROWS = 500
MAX_BARS = 25
HIST_BINS = 20
SCATTER_MIN_ROWS = 10

WORDS = {"avg": "average", "pct": "percent", "qty": "quantity", "num": "number of", "cnt": "count",
         "n": "number of", "amt": "amount", "dt": "date", "ts": "time", "yr": "year", "mo": "month",
         "qtr": "quarter", "rev": "revenue", "uf": "state", "id": "ID"}
UNITS = {"brl": "R$", "usd": "$", "eur": "€", "gbp": "£", "inr": "₹", "pct": "%", "percent": "%",
         "days": "days", "hours": "hours", "kg": "kg", "g": "g", "cm": "cm", "km": "km"}
TIME_NAME = re.compile(r"(^|_)(date|day|week|month|year|quarter|time|timestamp|period|yr|mo|dt|ts)(_|$)", re.I)
DATE_TEXT = re.compile(r"^\d{4}-\d{2}(-\d{2})?([ T]\d{2}:\d{2}(:\d{2})?)?")


def human(col: str) -> str:
    """revenue_brl -> "Revenue (R$)", avg_review_score -> "Average review score", late_pct -> "Late (%)"."""
    words = [w for w in re.split(r"[_\s]+", str(col).strip()) if w]
    if not words:
        return str(col)
    unit = None
    if len(words) > 1 and words[-1].lower() in UNITS:
        unit = UNITS[words.pop().lower()]
    out = [WORDS.get(w.lower(), w.lower()) if not w.isupper() or len(w) > 3 else w for w in words]
    text = " ".join(out)
    text = text[:1].upper() + text[1:]
    return f"{text} ({unit})" if unit else text


def jsonable(value):
    if value is None:
        return None
    if hasattr(value, "item") and not isinstance(value, pd.Timestamp):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, (int, float, str, bool)):
        return value
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat() if value == value.normalize() else value.isoformat()
    if isinstance(value, pd.Timedelta):
        return value.total_seconds() / 86400
    return str(value)


def rows(df: pd.DataFrame, limit: int = MAX_ROWS) -> list[list]:
    return [[jsonable(v) for v in r] for r in df.head(limit).itertuples(index=False)]


# --------------------------------------------------------------------------- column kinds
def is_numeric(s: pd.Series) -> bool:
    return s.dtype.kind in "iuf" and s.dtype != bool


def is_time(s: pd.Series, name: str = "") -> bool:
    if s.dtype.kind == "M":
        return True
    if s.dtype == object or pd.api.types.is_string_dtype(s):
        vals = s.dropna().head(20)
        if len(vals) and all(hasattr(v, "year") and hasattr(v, "month") for v in vals):
            return True  # datetime.date objects
        if len(vals) and all(isinstance(v, str) and DATE_TEXT.match(v) for v in vals):
            return True
    if s.dtype.kind in "iu" and TIME_NAME.search(name or str(s.name or "")):
        vals = s.dropna()
        return bool(len(vals)) and (vals.between(1900, 2100).all() or re.search(r"month|mo$", str(name), re.I) is not None)
    return False


def kinds(df: pd.DataFrame) -> tuple[list, list, list]:
    """(time columns, category columns, measure columns)."""
    times, cats, measures = [], [], []
    for c in df.columns:
        s = df[c]
        if is_time(s, str(c)):
            times.append(c)
        elif is_numeric(s):
            measures.append(c)
        elif s.dtype.kind == "m":
            measures.append(c)
        else:
            cats.append(c)
    return times, cats, measures


def _numeric(s: pd.Series) -> pd.Series:
    if s.dtype.kind == "m":
        return s.dt.total_seconds() / 86400
    return pd.to_numeric(s, errors="coerce")


# --------------------------------------------------------------------------- building
def flag_labels(col: str) -> dict:
    """A 0/1 column as words: late -> {1: "Late", 0: "Not late"}, is_weekend -> {1: "Weekend", 0: "Not weekend"}."""
    name = re.sub(r"^(is|has|was)_|_(flag|bool)$", "", str(col), flags=re.I)
    yes = human(name)
    return {1: yes, 0: f"Not {yes[:1].lower()}{yes[1:]}"}


def _label_flags(type_, data, cols) -> None:
    """Bars over a 0/1 column read "Late" and "Not late", not 1 and 0."""
    if type_ not in ("bar", "stacked_bar") or not data or not data.get("rows"):
        return
    for col in cols:
        if col not in data["columns"]:
            continue
        i = data["columns"].index(col)
        values = {r[i] for r in data["rows"] if r[i] is not None}
        if not values or not values <= {0, 1}:  # True/False compare equal to 1/0
            continue
        labels = flag_labels(col)
        for r in data["rows"]:
            if r[i] is not None:
                r[i] = labels[int(r[i])]


def _spec(type_, source_id, x, y, series, title, data, auto, x_title=None, y_title=None, **extra) -> dict:
    key = "python_id" if str(source_id).startswith("p") else "query_id"
    y = list(y)
    if y_title is None:
        y_title = human(y[0]) if len(y) == 1 else ", ".join(human(c) for c in y[:3])
    _label_flags(type_, data, [c for c in (x, series) if c])
    spec = {"type": type_, key: source_id, "x": x, "y": y, "series": series, "title": str(title or "")[:120],
            "x_title": x_title if x_title is not None else (human(x) if x else ""), "y_title": y_title,
            "auto": auto, "data": data}
    spec.update(extra)
    if not spec["title"]:
        spec["title"] = default_title(spec)
    return spec


def default_title(spec) -> str:
    y = spec["y_title"] or "Value"
    if spec["type"] == "kpi":
        return spec["x_title"] or y
    if spec["type"] == "histogram":
        return f"How {spec['x_title'].lower()} is spread"
    if spec["type"] == "scatter":
        return f"{spec['y_title']} against {spec['x_title'].lower()}"
    if spec["x_title"]:
        return f"{y} by {spec['x_title'].lower()}"
    return y


def histogram(df: pd.DataFrame, col, source_id, title="", auto=False) -> dict:
    values = _numeric(df[col]).dropna()
    if values.empty:
        raise ValueError(f"{col} has no numbers to bin.")
    lo, hi = float(values.min()), float(values.max())
    if values.dtype.kind in "iu" and hi - lo + 1 <= HIST_BINS:
        counts = values.value_counts().sort_index()
        data_rows = [[jsonable(k), int(v)] for k, v in counts.items()]
    else:
        counts, edges = np.histogram(values, bins=HIST_BINS if hi > lo else 1)
        digits = 0 if hi - lo >= HIST_BINS else 2
        data_rows = [[f"{edges[i]:,.{digits}f}–{edges[i + 1]:,.{digits}f}", int(counts[i])] for i in range(len(counts))]
    data = {"columns": [str(col), "count"], "rows": data_rows}
    return _spec("histogram", source_id, str(col), ["count"], None, title, data, auto,
                 x_title=human(col), y_title="Rows", n=int(len(values)))


def kpi(df: pd.DataFrame, col, source_id, title="", auto=False, label=None) -> dict:
    value = jsonable(_numeric(df[col]).iloc[0]) if is_numeric(df[col]) or df[col].dtype.kind == "m" else jsonable(df[col].iloc[0])
    unit = None
    name = human(col)
    m = re.search(r"\(([^)]+)\)$", name)
    if m:
        unit = m.group(1)
    label = label or name
    data = {"columns": ["label", "value"], "rows": [[label, value]]}
    return _spec("kpi", source_id, None, [str(col)], None, title or label, data, auto, x_title="",
                 y_title=name, unit=unit)


def build(df: pd.DataFrame, type_, x, y, series=None, title="", source_id="q1", auto=False,
          x_title=None, y_title=None) -> dict:
    """A chart the model asked for, checked against the result, with its data inline."""
    if type_ not in TYPES:
        raise ValueError(f"type must be one of {', '.join(TYPES)}.")
    cols = [str(c) for c in df.columns]
    df = df.copy()
    df.columns = cols
    if isinstance(y, str):
        y = [y]
    y = [str(c) for c in (y or [])]
    if (type_ == "bar" and x in cols and not series and (is_numeric(df[x]) or df[x].dtype.kind == "m")
            and not is_time(df[x], x) and df[x].nunique() > MAX_BARS):
        type_ = "histogram"  # a bar per distinct price is a spread: bin it
    if type_ == "histogram":
        col = x or (y[0] if y else None)
        if col not in cols:
            raise ValueError(f"Column {col!r} isn't in the result: {cols}")
        return histogram(df, col, source_id, title, auto)
    if type_ == "kpi":
        col = (y[0] if y else None) or x
        if col not in cols:
            raise ValueError(f"Column {col!r} isn't in the result: {cols}")
        return kpi(df, col, source_id, title, auto)
    needed = [x, *y] + ([series] if series else [])
    missing = [c for c in needed if c not in cols]
    if missing or not y:
        raise ValueError(f"Columns {missing or 'y'} aren't in the result: {cols}")
    if not all(is_numeric(df[c]) or df[c].dtype.kind == "m" for c in y):
        raise ValueError("Every y column must be numeric.")
    if type_ == "stacked_bar" and not series:
        if len(y) < 2:
            raise ValueError("stacked_bar needs a series column, or several y columns to stack.")
    keep = [x, *y] + ([series] if series else [])
    frame = df[keep]
    for c in y:
        if frame[c].dtype.kind == "m":
            frame = frame.assign(**{c: _numeric(frame[c])})
    if type_ == "bar" and not series and not is_time(df[x], x):
        if not (is_numeric(df[x]) and len(df) <= 30):  # ordinal x (review score 1-5) keeps its order
            frame = frame.sort_values(y[0], ascending=False)
        frame = frame.head(MAX_BARS)
    if type_ == "line" and is_time(df[x], x):
        frame = frame.sort_values(x)
    data = {"columns": keep, "rows": rows(frame)}
    return _spec(type_, source_id, x, y, series or None, title, data, auto, x_title=x_title, y_title=y_title,
                 truncated=len(frame) > MAX_ROWS)


def auto(df: pd.DataFrame | None, source_id: str, title: str = "") -> dict | None:
    """Pick a chart from the result's shape. None when nothing sensible fits."""
    if df is None or len(df) == 0 or len(df.columns) == 0:
        return None
    df = df.copy()
    df.columns = [str(c) for c in df.columns]
    times, cats, measures = kinds(df)
    measures = [m for m in measures if not re.search(r"(^|_)id$", m, re.I)]
    try:
        if len(df) == 1:
            if measures:
                label = None
                if cats:
                    label = f"{human(measures[0])} · {df[cats[0]].iloc[0]}"
                return kpi(df, measures[0], source_id, title, auto=True, label=label)
            return None
        if times and measures:
            x = times[0]
            series = cats[0] if cats and df[cats[0]].nunique() <= 8 else None
            y = measures[:1] if series else measures[:3]
            return build(df, "line", x, y, series=series, title=title, source_id=source_id, auto=True)
        if len(cats) >= 2 and measures:
            a, b = cats[0], cats[1]
            x, series = (a, b) if df[a].nunique() >= df[b].nunique() else (b, a)
            if df[series].nunique() <= 8:
                return build(df, "stacked_bar", x, measures[:1], series=series, title=title, source_id=source_id,
                             auto=True)
        if cats and measures:
            return build(df, "bar", cats[0], measures[:1], title=title, source_id=source_id, auto=True)
        if not cats and len(measures) >= 2:
            first = df[measures[0]]
            ordinal = first.dtype.kind in "iu" and first.is_unique and len(df) <= 30
            if ordinal:
                return build(df, "bar", measures[0], measures[1:2], title=title, source_id=source_id, auto=True)
            if len(df) >= SCATTER_MIN_ROWS:
                return build(df, "scatter", measures[0], measures[1:2], title=title, source_id=source_id, auto=True)
        if len(measures) == 1 and not cats and len(df) >= SCATTER_MIN_ROWS:
            return histogram(df, measures[0], source_id, title, auto=True)
    except (ValueError, TypeError):
        return None
    return None
