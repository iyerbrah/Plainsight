"""Take the analysis home: a thread of runs as a Jupyter notebook (with its data) or as a PDF report.

  notebook_zip(store, run_id)  a .zip: analysis.ipynb + data/<table>.parquet + README.txt (+ stats.py)
  report_pdf(store, run_id)    a PDF: each finding with its charts, checked claims and caveats; SQL in an appendix

Both cover the whole thread that ends at the run: the run and the ones it followed up on, oldest first.

The notebook re-runs every step: the tables the thread's SQL reads are copied into data/ as Parquet
(only the columns the SQL uses) and registered in an in-memory DuckDB under the same names, so each
stored query runs unchanged. Python steps run with q1, q2... already defined, as they did in the app,
and charts are redrawn with matplotlib by the same helper (CHART_HELPERS) the PDF uses.

The PDF is drawn from the stored events alone (no SQL is re-run), so it works for any stored run, even
one whose upload has expired.
"""
import io
import json
import os
import re
import textwrap
import threading
import time
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import matplotlib

matplotlib.use("Agg")  # no display on the server

import matplotlib.pyplot as plt  # noqa: E402
import nbformat  # noqa: E402
import pandas as pd  # noqa: E402
import sqlglot  # noqa: E402
from sqlglot import exp  # noqa: E402

ROOT = Path(__file__).parent
MAX_THREAD = 20
# Rows per table copied into the notebook's data/: enough for every row of the example (its biggest table,
# order_items, has 112,650), so its notebooks match the app. Bigger uploads are cut and say so.
MAX_TABLE_ROWS = int(os.environ.get("EXPORT_MAX_TABLE_ROWS", "120000"))
MAX_ROWS = 1000  # engine.MAX_ROWS: the app's cap on a query's result
MAX_ZIP_BYTES = 15 * 1024 * 1024
INK = (23, 33, 58)
ACCENT = (47, 91, 211)
MUTED = (92, 100, 121)
HIGHLIGHT = (228, 243, 107)
PAPER_2 = (242, 240, 232)


class SourceGone(LookupError):
    """The upload a run used has expired, so its data can't be exported."""


# ---------------------------------------------------------------------------
# The chart helper: written into the notebook as is, and run here for the PDF, so both draw alike.
# ---------------------------------------------------------------------------
CHART_HELPERS = r'''
SERIES = ["#2f5bd3", "#d0682a", "#2a9d78", "#9b4fc4", "#c43d5a", "#7a8699"]
plt.rcParams.update({"axes.prop_cycle": plt.cycler(color=SERIES), "axes.spines.top": False,
                     "axes.spines.right": False, "axes.titleweight": "bold", "axes.titlecolor": "#17213a",
                     "figure.dpi": 110})


def _flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flat(v, key + "_"))
        elif isinstance(v, (list, tuple)) and len(v) <= 20 and all(not isinstance(x, (dict, list)) for x in v):
            for i, x in enumerate(v):
                out[f"{key}_{i + 1}"] = x
        else:
            out[key] = v
    return out


def as_frame(value):
    """A Python step's `result` as the table the app showed: a DataFrame as is, a dict or a single value
    as name/value rows."""
    if value is None:
        return None
    if isinstance(value, pd.Series):
        value = value.reset_index() if value.index.name or not isinstance(value.index, pd.RangeIndex) \
            else value.to_frame()
    if isinstance(value, pd.DataFrame):
        if not isinstance(value.index, pd.RangeIndex) or value.index.name:
            value = value.reset_index()
        return value.set_axis([str(c) for c in value.columns], axis=1)
    if isinstance(value, dict):
        return pd.DataFrame([[str(k), v] for k, v in _flat(value).items()], columns=["name", "value"])
    return pd.DataFrame([["result", value]], columns=["name", "value"])


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"


def _texty(s):
    return not pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_datetime64_any_dtype(s)


def draw_chart(spec, df, ax=None):
    """Draw one chart spec (line, bar, scatter, histogram, stacked_bar, kpi) from a result table."""
    kind = spec.get("type") or "bar"
    x, series = spec.get("x"), spec.get("series")
    ys = [y for y in (spec.get("y") or []) if y in df.columns]
    if ax is None:
        fig, ax = plt.subplots(figsize=(8, 4.2) if kind != "kpi" else (6, 2.2))
    if kind == "kpi":
        ax.axis("off")
        if ys:
            value, label = df[ys[0]].iloc[0], spec.get("title") or ys[0]
        elif df.shape[1] >= 2:
            label, value = df.iloc[0, 0], df.iloc[0, 1]
        else:
            value, label = df.iloc[0, 0], spec.get("title") or df.columns[0]
        unit = spec.get("unit") or ""
        ax.text(0.5, 0.58, f"{_num(value)}{(' ' + unit) if unit else ''}", ha="center", va="center",
                fontsize=34, color="#17213a", family="monospace")
        ax.text(0.5, 0.12, str(label), ha="center", va="center", fontsize=12, color="#5c6479")
        return ax
    binned = (kind == "histogram" and df.shape[1] == 2 and pd.api.types.is_numeric_dtype(df.iloc[:, 1])
              and (x not in df.columns or x == df.columns[0]) and not pd.api.types.is_numeric_dtype(df.iloc[:, 0]))
    if x not in df.columns:
        x = df.columns[0]
    if binned:
        ys = [df.columns[1]]
    if not ys and kind != "histogram":
        ys = [c for c in df.columns if c != x and c != series and pd.api.types.is_numeric_dtype(df[c])][:1]
    if _texty(df[x]) and df[x].notna().all():  # dates stored as text in the app's JSON: back to dates
        dates = pd.to_datetime(df[x], errors="coerce", format="ISO8601")
        if dates.notna().all() and len(dates):
            df = df.assign(**{x: dates if kind in ("line", "scatter") else dates.dt.strftime(
                "%Y-%m-%d" if (dates.dt.normalize() == dates).all() else "%Y-%m-%d %H:%M")})
    if kind == "histogram":
        if ys:  # already binned: [bin, count]
            ax.bar(df[x].astype(str), df[ys[0]], color=SERIES[0])
        else:
            ax.hist(pd.to_numeric(df[x], errors="coerce").dropna(), bins=30, color=SERIES[0])
    elif series and series in df.columns and ys:
        wide = df.pivot_table(index=x, columns=series, values=ys[0], aggfunc="sum", sort=False)
        if kind == "line":
            wide.plot(ax=ax, marker="o" if len(wide) < 20 else None)
        elif kind == "scatter":
            for name, part in df.groupby(series, sort=False):
                ax.scatter(part[x], part[ys[0]], label=str(name), s=18)
            ax.legend(title=series)
        else:
            wide.fillna(0).plot.bar(ax=ax, stacked=kind == "stacked_bar", width=0.8)
    elif kind == "line":
        for y in ys:
            ax.plot(df[x].astype(str) if _texty(df[x]) else df[x], df[y], label=y,
                    marker="o" if len(df) < 20 else None)
    elif kind == "scatter":
        ax.scatter(df[x], df[ys[0]], s=18)
    else:
        df.set_index(x)[ys].plot.bar(ax=ax, stacked=kind == "stacked_bar", width=0.8, legend=len(ys) > 1)
    if kind in ("bar", "stacked_bar", "histogram") or (kind == "line" and _texty(df[x])):
        labels = ax.get_xticklabels()
        if len(labels) > 30:  # too many to read: show every nth
            step = len(labels) // 15 + 1
            for i, label in enumerate(labels):
                label.set_visible(i % step == 0)
        plt.setp(labels, rotation=45 if len(labels) > 6 else 0, ha="right" if len(labels) > 6 else "center")
    if len(ys) > 1 and kind == "line":
        ax.legend()
    plain = plt.FuncFormatter(lambda v, _: f"{v:,.0f}" if abs(v) >= 1000 else f"{v:g}")
    ax.yaxis.set_major_formatter(plain)  # 1,200,000 rather than 1.2 with "1e6" in the corner
    if kind == "scatter" and pd.api.types.is_numeric_dtype(df[x]):
        ax.xaxis.set_major_formatter(plain)
    ax.set_title(spec.get("title") or "", loc="left")
    ax.set_xlabel(spec.get("x_title") or x or "")
    ax.set_ylabel(spec.get("y_title") or (", ".join(ys) if kind != "histogram" else "count"))
    ax.figure.tight_layout()
    return ax
'''

_helpers: dict = {"plt": plt, "pd": pd}
exec(CHART_HELPERS, _helpers)  # noqa: S102 (our own source, defined just above)
draw_chart = _helpers["draw_chart"]
as_frame = _helpers["as_frame"]


# ---------------------------------------------------------------------------
# The thread, read from the stored events
# ---------------------------------------------------------------------------
@dataclass
class Finding:
    run: dict
    queries: list[dict] = field(default_factory=list)
    pythons: list[dict] = field(default_factory=list)
    charts: list[dict] = field(default_factory=list)
    answer: dict | None = None
    clarify: dict | None = None
    error: str | None = None

    @property
    def question(self) -> str:
        return self.run.get("question") or ""

    @property
    def outcome(self) -> str | None:
        """Why this finding has no plain answer, in a sentence, or None if it has one."""
        if self.error:
            return "It stopped with an error before an answer."
        if self.clarify:
            return "Plainsight asked a clarifying question instead of answering."
        if self.answer is None:
            return "It didn't finish with an answer."
        if self.answer.get("cannot_answer"):
            return "Plainsight said this data can't answer it."
        return None

    def label(self, step_id: str) -> str:
        """'Query 2 · revenue by category' for q2, 'Python 1 · t-test' for p1."""
        for kind, items in (("Query", self.queries), ("Python", self.pythons)):
            for n, item in enumerate(items, 1):
                if item.get("id") == step_id:
                    name = item.get("title") or item.get("purpose") or ""
                    return f"{kind} {n} · {name}" if name else f"{kind} {n}"
        return step_id or ""

    def table_for(self, step_id: str) -> pd.DataFrame | None:
        """The stored result of a query or Python step, as the app kept it (up to 200 rows)."""
        for item in self.queries + self.pythons:
            if item.get("id") != step_id:
                continue
            data = item.get("result") if item in self.pythons else item
            if data and data.get("columns") and not item.get("error"):
                return pd.DataFrame(data.get("rows") or [], columns=data["columns"])
        return None

    def chart_frame(self, spec: dict) -> pd.DataFrame | None:
        data = spec.get("data")
        if data and data.get("columns"):
            return pd.DataFrame(data.get("rows") or [], columns=data["columns"])
        return self.table_for(spec.get("query_id") or spec.get("python_id"))

    def all_charts(self) -> list[dict]:
        """Every chart the run drew, then any of the answer's that weren't drawn as their own event."""
        def key(c):
            return (c.get("query_id") or c.get("python_id"), c.get("type"), c.get("x"), str(c.get("y")), c.get("title"))
        seen = {key(c) for c in self.charts}
        return self.charts + [c for c in self.answer_charts() if key(c) not in seen]

    def answer_charts(self) -> list[dict]:
        """The charts to show: the answer's, else every chart the run drew."""
        if self.answer and self.answer.get("charts"):
            return [chart_spec(c) for c in self.answer["charts"] if c]
        if self.charts:
            return self.charts
        return [chart_spec(self.answer["chart"])] if self.answer and self.answer.get("chart") else []


def thread_title(fs: list[Finding]) -> str:
    """The newest finding's title, else the first question."""
    titled = [f.answer["title"] for f in fs if f.answer and f.answer.get("title") and not f.answer.get("cannot_answer")]
    return titled[-1] if titled else fs[0].question


def thread(store, run: dict, limit: int = MAX_THREAD) -> list[dict]:
    """This run and the ones it followed up on, oldest first (as web.main.run_chain)."""
    chain = [run]
    while chain[0].get("parent_id") and len(chain) < limit:
        parent = store.get_run(chain[0]["parent_id"])
        if parent is None:
            break
        chain.insert(0, parent)
    return chain


CHART_KINDS = {"line", "bar", "scatter", "histogram", "stacked_bar", "kpi"}
DATE_NAME = re.compile(r"date|day|week|month|quarter|year|time|period", re.I)


def chart_spec(e: dict | None) -> dict | None:
    """A chart event or spec in one shape, with `type` the chart kind.

    Chart events are {"type": "chart", "chart_type": kind, "chart": {spec}, ...the spec flattened}; specs
    inside answer.charts use "type" for the kind. Old stored runs lost the kind (the event's "type" and the
    chart's collided), so those are drawn as a line when x looks like a date, else as bars.
    """
    if not isinstance(e, dict):
        return None
    for key in ("chart", "spec"):
        if isinstance(e.get(key), dict):
            e = {k: v for k, v in e.items() if k != key} | e[key]
    kind = e.get("chart_type") or e.get("type")
    if kind not in CHART_KINDS:
        kind = "line" if DATE_NAME.search(str(e.get("x") or "")) else "bar"
    return e | {"type": kind}


def _is_chart(e: dict) -> bool:
    return e.get("type") == "chart" or (e.get("type") in CHART_KINDS and "x" in e
                                         and ("query_id" in e or "python_id" in e))


def findings(runs: list[dict]) -> list[Finding]:
    out = []
    for run in runs:
        f = Finding(run)
        for e in run.get("events") or []:
            kind = e.get("type")
            if kind == "query":
                f.queries.append(e)
            elif kind == "python":
                f.pythons.append(e)
            elif _is_chart(e):
                f.charts.append(chart_spec(e))
            elif kind == "answer":
                f.answer = e
            elif kind == "clarify":
                f.clarify = e
            elif kind == "error":
                f.error = e.get("message") or "error"
        if f.error is None and run.get("status") == "error" and f.answer is None:
            f.error = "error"
        out.append(f)
    return out


# ---------------------------------------------------------------------------
# Which tables and columns the SQL reads
# ---------------------------------------------------------------------------
def tables_used(sqls: list[str], available: dict[str, list[str]]) -> dict[str, list[str]]:
    """{table: [columns to keep]} for the source tables the queries read, in the source's own spelling.

    Columns are kept when any query names them (identifiers compared case-insensitively, as DuckDB
    does); a table read with * keeps every column; a table none of whose columns are named (count(*))
    keeps its first, so its row count survives.
    """
    by_lower = {t.lower(): t for t in available}
    needed: dict[str, set[str] | None] = {}  # None = every column
    for sql in sqls:
        try:
            tree = sqlglot.parse_one(sql, read="duckdb")
        except Exception:
            tree = None
        if tree is None:  # sqlglot can't read it: keep whole tables whose names appear in the text
            for low, name in by_lower.items():
                if re.search(rf'(?<![\w"]){re.escape(low)}(?![\w"])|"{re.escape(low)}"', sql.lower()):
                    needed[name] = None
            continue
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        here = []
        for t in tree.find_all(exp.Table):
            low = (t.name or "").lower()
            if low in by_lower and not (low in ctes and not t.db):
                here.append(by_lower[low])
                needed.setdefault(by_lower[low], set())
        star = any(isinstance(s.parent, (exp.Select, exp.Column)) for s in tree.find_all(exp.Star))
        idents = {i.name.lower() for i in tree.find_all(exp.Identifier)}
        for name in here:
            if star:
                needed[name] = None
            elif needed[name] is not None:
                needed[name] |= {c for c in available[name] if c.lower() in idents}
    out = {}
    for name, cols in needed.items():
        if cols is None:
            out[name] = list(available[name])
        else:
            out[name] = [c for c in available[name] if c in cols] or list(available[name][:1])
    return out


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _file_name(table: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_]+", "_", table).strip("_") or "table"
    name, n = base, 2
    while name.lower() in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name.lower())
    return f"{name}.parquet"


def _attach(path: Path) -> duckdb.DuckDBPyConnection:
    """An in-memory DuckDB with the source attached read-only, able to write Parquet."""
    con = duckdb.connect()
    con.execute(f"ATTACH {_literal(str(path))} AS src (READ_ONLY)")
    return con


def source_tables(con) -> dict[str, list[str]]:
    rows = con.execute(
        "SELECT table_name, list(column_name ORDER BY column_index) FROM duckdb_columns() "
        "WHERE database_name = 'src' AND schema_name = 'main' GROUP BY table_name").fetchall()
    return {name: list(cols) for name, cols in rows}


def write_tables(con, needed: dict[str, list[str]], folder: Path, max_rows: int | None = None,
                 cache: Path | None = None, cache_tag: str = "") -> list[dict]:
    """Copy each needed table's columns into a Parquet file, at most max_rows rows (the first ones, in the
    table's own order) of each. Returns what was written; "cut" marks a table that lost rows, "path" is the file.

    With a cache folder (the example source only: it never changes), a file built once for the same table,
    columns and cap is reused; cache_tag should change whenever the data does.
    """
    import hashlib

    max_rows = MAX_TABLE_ROWS if max_rows is None else max_rows
    folder.mkdir(parents=True, exist_ok=True)
    written, taken = [], set()
    for table, cols in needed.items():
        file = _file_name(table, taken)
        path = folder / file
        if cache is not None:
            key = hashlib.sha256(json.dumps([cache_tag, table, cols, max_rows]).encode()).hexdigest()[:24]
            path = cache / f"{key}.parquet"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.partial")
            select = ", ".join(_quote(c) for c in cols)
            con.execute(f"COPY (SELECT {select} FROM src.main.{_quote(table)} LIMIT {int(max_rows)}) TO "
                        f"{_literal(str(partial))} (FORMAT parquet, COMPRESSION zstd)")
            os.replace(partial, path)  # whole files only, even with two exports building the same one
        elif cache is not None:
            os.utime(path)  # recently used: kept by prune_cache
        rows = con.execute(f"SELECT count(*) FROM src.main.{_quote(table)}").fetchone()[0]
        written.append({"table": table, "file": file, "path": path, "columns": cols, "rows": min(rows, max_rows),
                        "total_rows": rows, "cut": rows > max_rows, "bytes": path.stat().st_size})
    return written


MAX_CACHE_BYTES = 300 * 1024 * 1024


def prune_cache(cache: Path, max_bytes: int = MAX_CACHE_BYTES, min_age_s: float = 3600):
    """Keep the example's Parquet cache under max_bytes: drop the least recently used files, never one used
    in the last hour (an export may be zipping it)."""
    files = sorted(cache.glob("*.parquet"), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= max_bytes or time.time() - p.stat().st_mtime < min_age_s:
            break
        total -= p.stat().st_size
        p.unlink(missing_ok=True)


OLIST_KAGGLE = "https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce"


def cut_note(tables: list[dict], example: bool) -> str | None:
    """Plain text saying which tables were cut to MAX_TABLE_ROWS rows and how to get all of them."""
    cut = [t for t in tables if t.get("cut")]
    if not cut:
        return None
    names = ", ".join(f"{t['table']} ({t['rows']:,} of {t['total_rows']:,} rows)" for t in cut)
    text = (f"To keep the download small, each table holds at most {MAX_TABLE_ROWS:,} rows. These were cut: {names}. "
            "Results that read them may differ from the app's. ")
    if example:
        return text + ('For every row, download "Brazilian E-Commerce Public Dataset by Olist" from Kaggle '
                       f"({OLIST_KAGGLE}) and load each table from its CSV in place of its Parquet file "
                       "(olist_<table>_dataset.csv; product_category_name_translation.csv for that one).")
    return text + "For every row, load the file you uploaded in place of its Parquet file."


# ---------------------------------------------------------------------------
# The notebook
# ---------------------------------------------------------------------------
def _md(text: str):
    return nbformat.v4.new_markdown_cell(text.strip())


def _code(text: str):
    return nbformat.v4.new_code_cell(text.strip())


def _py_string(text: str) -> str:
    """A Python literal for text: a raw triple-quoted string when that's safe, else repr()."""
    if '"""' not in text and not text.endswith(("\\", '"')) and "\r" not in text:
        return 'r"""\n' + text.strip("\n") + '\n"""'
    return repr(text)


def _bullets(items) -> str:
    return "\n".join(f"- {_md_text(i)}" for i in items if i)


def _md_text(text) -> str:
    """Plain text for a markdown cell: no accidental headings, HTML or emphasis."""
    text = str(text or "").replace("\r", "")
    return re.sub(r"([\\`*_{}\[\]<>#|])", r"\\\1", text)


def _fence(code: str, lang: str = "") -> str:
    ticks = "````" if "```" in code else "```"
    return f"{ticks}{lang}\n{code.strip()}\n{ticks}"


CLAIM_STATUS = {"checked": "checked", "unchecked": "not checked", "not checked": "not checked",
                "unmatched": "couldn't be matched to its query", "no numbers": "no number to check"}


def _answer_md(f: Finding) -> str:
    a = f.answer or {}
    parts = [f"### {_md_text(a.get('title') or 'Answer')}", _md_text(a.get("summary") or "")]
    claims = a.get("claims") or []
    if claims:
        checked = sum(c.get("status") == "checked" for c in claims)
        n = sum(c.get("status") != "no numbers" for c in claims)
        lines = [f"- {_md_text(c.get('text'))} ({CLAIM_STATUS.get(c.get('status'), 'not checked')}, "
                 f"{_md_text(f.label(c.get('query_id')))})" for c in claims]
        parts.append(f"**Numbers:** {checked} of {n} checked against their query.\n\n" + "\n".join(lines))
    if a.get("assumptions"):
        parts.append("**Assumptions**\n\n" + _bullets(a["assumptions"]))
    if a.get("caveats"):
        parts.append("**Caveats**\n\n" + _bullets(a["caveats"]))
    return "\n\n".join(p for p in parts if p)


def stats_names(path: Path) -> list[str]:
    """The public functions in stats.py, which Python steps can call by bare name, as in the app."""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")]


def _python_imports(code: str, stats_file: Path | None) -> list[str]:
    """What the app's Python sandbox gives every step: numpy, pandas, scipy.stats and the stats helpers."""
    if not code.strip():
        return []
    lines = ["import scipy\nimport scipy.stats"]
    if "statsmodels" in code or re.search(r"\bsm\.|\bsmf\.", code):
        lines.append("import statsmodels.api as sm\nimport statsmodels.formula.api as smf")
    if stats_file:
        names = stats_names(stats_file)
        lines.append("import stats  # Plainsight's statistics helpers, in stats.py beside this notebook"
                     + (f"\nfrom stats import {', '.join(names)}" if names else ""))
    return lines


def build_notebook(fs: list[Finding], source_name: str, tables: list[dict], stats_file: Path | None,
                   exported: str, example: bool = True) -> nbformat.NotebookNode:
    nb = nbformat.v4.new_notebook()
    nb.metadata["kernelspec"] = {"name": "python3", "display_name": "Python 3", "language": "python"}
    nb.metadata["language_info"] = {"name": "python"}
    cells = nb.cells

    questions = "\n".join(f"{i}. {_md_text(f.question)}" for i, f in enumerate(fs, 1))
    notes = [f"- Question {i}: {f.outcome}" + (" What it ran is included." if f.queries or f.pythons else "")
             for i, f in enumerate(fs, 1) if f.outcome]
    intro = [f"# {_md_text(thread_title(fs))}",
             f"A Plainsight analysis of **{_md_text(source_name)}**, exported {exported}.",
             "**Questions**\n\n" + questions]
    if notes:
        intro.append("**Not every question has an answer**\n\n" + "\n".join(notes))
    cut = cut_note(tables, example)
    if cut:
        intro.append("**Some tables were cut**\n\n" + _md_text(cut))
    intro.append("Every step re-runs from the data in `data/`: run all cells from the top "
                 "(Kernel → Restart & Run All). Each number the app checked is marked *checked* below.")
    cells.append(_md("\n\n".join(intro)))

    all_code = "\n".join(p.get("code") or "" for f in fs for p in f.pythons)
    setup = ["import duckdb", "import matplotlib.pyplot as plt", "import numpy as np", "import pandas as pd",
             "from pathlib import Path", *_python_imports(all_code, stats_file)]
    cells.append(_md("## Setup"))
    cells.append(_code("\n".join(setup)))
    cells.append(_md("Chart helpers: the same code Plainsight uses to draw its PDF charts."))
    cells.append(_code(CHART_HELPERS))

    cells.append(_md("## Data\n\n" + (
        "The tables the queries read, copied from the source into `data/` as Parquet (only the columns the "
        "queries use), and registered in an in-memory DuckDB under their original names, so each query below "
        "runs exactly as it did in Plainsight.\n\n" + "\n".join(
            f"- `{t['table']}`: {t['rows']:,} rows" + (f" of {t['total_rows']:,}" if t.get("cut") else "")
            + f", {len(t['columns'])} columns" for t in tables)
        if tables else "None of these questions read a table, so there is no data to load.")))
    mapping = ",\n".join(f"    {json.dumps(t['table'])}: {json.dumps(t['file'])}" for t in tables)
    cells.append(_code(
        "DATA = Path(\"data\")\nTABLES = {\n" + mapping + ("\n" if mapping else "") + "}\n\n"
        "con = duckdb.connect()  # in memory\n"
        "for name, file in TABLES.items():\n"
        "    quoted = '\"' + name.replace('\"', '\"\"') + '\"'\n"
        "    path = str(DATA / file).replace(\"'\", \"''\")\n"
        "    con.execute(f\"CREATE TABLE {quoted} AS SELECT * FROM read_parquet('{path}')\")\n"
        "con.sql(\"SHOW TABLES\").df()"))

    for i, f in enumerate(fs, 1):
        cells.append(_md(f"## {i}. {_md_text(f.question)}" + (
            "\n\nQuery and Python names (q1, p1…) restart with each question." if i > 1 and len(fs) > 1 else "")
            + (f"\n\n*{f.outcome}*" if f.outcome else "")))
        drawn = set()
        steps = sorted(f.queries + f.pythons, key=lambda e: e.get("t_ms", 0))
        charts = f.all_charts()
        for step in steps:
            sid = step.get("id") or ""
            is_py = step in f.pythons
            heading = f"### {_md_text(f.label(sid))}"
            purpose = step.get("purpose") if step.get("title") and step.get("purpose") != step.get("title") else ""
            if step.get("error"):
                body = step.get("code") if is_py else step.get("sql")
                cells.append(_md(f"{heading}\n\n{_md_text(purpose)}\n\nThis step failed in the original run, so it "
                                 f"isn't re-run here: {_md_text(step['error'])}\n\n"
                                 f"{_fence(body or '', 'python' if is_py else 'sql')}"))
                continue
            cells.append(_md(f"{heading}\n\n{_md_text(purpose)}"))
            if is_py:
                inputs = ", ".join(step.get("inputs") or [])
                code = (step.get("code") or "").strip()
                cells.append(_code(
                    (f"# Runs with {inputs} defined above; sets `result`.\n" if inputs else "")
                    + "result = None\n" + code + f"\n{sid} = as_frame(result)\n{sid}"))
            else:
                capped = (step.get("diagnostics") or {}).get("truncated")
                cells.append(_code(
                    (f"# Plainsight read the first {MAX_ROWS:,} rows of this result, so this does too, for the same "
                     "numbers.\n# Drop .head() for every row.\n" if capped else "")
                    + f"{sid} = con.sql({_py_string(step.get('sql') or '')}).df()"
                    + (f".head({MAX_ROWS})" if capped else "") + f"\n{sid}"))
            for n, spec in enumerate(charts):
                if (spec.get("query_id") or spec.get("python_id")) == sid and n not in drawn:
                    drawn.add(n)
                    cells.append(_code(f"draw_chart({_spec_literal(spec)}, {sid})\nplt.show()"))
        for n, spec in enumerate(charts):  # charts drawn from a step that isn't in this run: from their own data
            if n not in drawn and spec.get("data"):
                cells.append(_code(f"chart_data = pd.DataFrame({spec['data'].get('rows')!r}, "
                                   f"columns={spec['data'].get('columns')!r})\n"
                                   f"draw_chart({_spec_literal(spec)}, chart_data)\nplt.show()"))
        if f.answer:
            cells.append(_md(_answer_md(f)))
        elif f.clarify:
            opts = _bullets(f.clarify.get("options") or [])
            cells.append(_md(f"Plainsight asked: {_md_text(f.clarify.get('question'))}\n\n{opts}"))
        elif f.error:
            cells.append(_md(f"This run stopped with an error: {_md_text(f.error)}"))
    return nb


def _spec_literal(spec: dict) -> str:
    keep = {k: spec.get(k) for k in ("type", "x", "y", "series", "title", "x_title", "y_title", "unit") if spec.get(k)}
    return repr(keep)


README = """Plainsight analysis: {title}
Source: {source}
Exported: {exported}

What's here
  analysis.ipynb   every question in this thread, with each query, Python step and chart as a cell
  data/            the tables the queries read, as Parquet (only the columns they use){stats_line}

Run it
  python -m pip install duckdb pandas matplotlib jupyter{extra}
  jupyter lab analysis.ipynb        (or: jupyter notebook analysis.ipynb)
  Then run all cells from the top. The notebook reads data/ relative to its own folder.

Notes
  - The SQL is exactly what Plainsight ran. The app reads at most 1,000 rows of a result; where a
    query hit that, the notebook keeps the same first 1,000 rows (.head(1000)) so the numbers match.
{data_note}{status_note}"""


def write_notebook_zip(store, run_id: str, get_source, dest: Path) -> bool:
    """Write the thread ending at run_id to dest as a zip. False if there's no such run.

    get_source(source_id) returns a sources.Source or None (expired upload: raises SourceGone). Everything
    goes through files in the state folder, never one big buffer in memory.
    """
    import tempfile

    from store import state_dir

    run = store.get_run(run_id)
    if run is None:
        return False
    src = get_source(run["source_id"])
    if src is None:
        raise SourceGone(run["source_id"])
    fs = findings(thread(store, run))
    sqls = [q["sql"] for f in fs for q in f.queries if q.get("sql") and not q.get("error")]
    stats_file = ROOT / "stats.py"
    code = "\n".join(p.get("code") or "" for f in fs for p in f.pythons)
    has_stats = stats_file.exists() and bool(code.strip())
    exported = time.strftime("%d %b %Y", time.gmtime())

    with tempfile.TemporaryDirectory(prefix="export-", dir=state_dir()) as tmp:
        folder = Path(tmp) / "data"
        con = _attach(src.path)
        try:
            needed = tables_used(sqls, source_tables(con))
            cache = state_dir() / "export-cache" if src.example else None
            tag = f"{Path(src.path).stat().st_mtime_ns}:{Path(src.path).stat().st_size}" if src.example else ""
            tables = write_tables(con, needed, folder, cache=cache, cache_tag=tag)
            if cache is not None:
                prune_cache(cache)
        finally:
            con.close()
        nb = build_notebook(fs, src.name, tables, stats_file if has_stats else None, exported, example=src.example)
        data_note = ("  - The data is the cleaned version of your upload: the views Plainsight queried, with the "
                     "fixes you approved.\n" if not src.example else
                     "  - The data is the public Olist e-commerce dataset, published on Kaggle under the terms shown "
                     f"there:\n    {OLIST_KAGGLE}\n")
        cut = cut_note(tables, src.example)
        if cut:
            data_note += "  - " + textwrap.fill(cut, 100, subsequent_indent="    ") + "\n"
        status = [f"  - Question {i}: {f.outcome}\n" for i, f in enumerate(fs, 1) if f.outcome]
        readme = README.format(
            title=thread_title(fs), source=src.name, exported=exported, data_note=data_note,
            status_note="".join(status),
            stats_line="\n  stats.py         the statistics helpers the Python steps call" if has_stats else "",
            extra=" scipy statsmodels" if code.strip() else "")
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("analysis.ipynb", nbformat.writes(nb))
            z.writestr("README.txt", readme)
            for t in tables:
                z.write(t["path"], f"data/{t['file']}", compress_type=zipfile.ZIP_STORED)
            if has_stats:
                z.write(stats_file, "stats.py")
    return True


def notebook_zip(store, run_id: str, get_source) -> bytes | None:
    """The zip as bytes, or None if there's no such run (for tests and scripts; the site streams a file)."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "notebook.zip"
        return dest.read_bytes() if write_notebook_zip(store, run_id, get_source, dest) else None


# ---------------------------------------------------------------------------
# The PDF report
# ---------------------------------------------------------------------------
FONT_DIR = Path(matplotlib.get_data_path()) / "fonts" / "ttf"


def _chart_png(spec: dict, df: pd.DataFrame) -> bytes | None:
    """One chart as a PNG. A Figure of its own, not pyplot's shared state, so requests can draw at once."""
    from matplotlib.figure import Figure

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fig = Figure(figsize=(8, 4.2) if spec.get("type") != "kpi" else (6, 2.0), dpi=150)
            draw_chart(spec, df, ax=fig.subplots())
            out = io.BytesIO()
            fig.savefig(out, format="png", facecolor="white")
            return out.getvalue()
    except Exception:
        return None


def report_pdf(store, run_id: str, source_name: str | None = None, text_out: list | None = None) -> bytes | None:
    """The thread ending at run_id as a PDF, or None if there's no such run.

    text_out, if given, collects every string written (fpdf2 subsets fonts, so the PDF bytes don't hold
    plain text a test could search).
    """
    from fpdf import FPDF

    run = store.get_run(run_id)
    if run is None:
        return None
    fs = findings(thread(store, run))

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_margins(18, 18, 18)
    unicode = (FONT_DIR / "DejaVuSans.ttf").exists()
    if unicode:
        pdf.add_font("Sans", "", FONT_DIR / "DejaVuSans.ttf")
        pdf.add_font("Sans", "B", FONT_DIR / "DejaVuSans-Bold.ttf")
        pdf.add_font("Sans", "I", FONT_DIR / "DejaVuSans-Oblique.ttf")
        pdf.add_font("Serif", "B", FONT_DIR / "DejaVuSerif-Bold.ttf")
        pdf.add_font("Mono", "", FONT_DIR / "DejaVuSansMono.ttf")
        sans, serif, mono = "Sans", "Serif", "Mono"
    else:
        sans, serif, mono = "helvetica", "times", "courier"

    def text(value) -> str:
        value = str(value or "")
        if text_out is not None:
            text_out.append(value)
        if unicode:
            return value
        swaps = {"–": "-", "—": "-", "−": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "…": "...", "·": "-",
                 "→": "->", "≥": ">=", "≤": "<="}
        for a, b in swaps.items():
            value = value.replace(a, b)
        return value.encode("latin-1", "replace").decode("latin-1")

    width = pdf.w - pdf.l_margin - pdf.r_margin

    def heading(value, size, family=None, color=INK, top=2):
        pdf.ln(top)
        pdf.set_font(family or serif, "B", size)
        pdf.set_text_color(*color)
        pdf.multi_cell(width, size * 0.5, text(value), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    def para(value, size=10.5, style="", color=INK, family=None, fill=None, height=5.2):
        pdf.set_font(family or sans, style, size)
        pdf.set_text_color(*color)
        if fill:
            pdf.set_fill_color(*fill)
        pdf.multi_cell(width, height, text(value), new_x="LMARGIN", new_y="NEXT", fill=bool(fill))

    def bullets(title, items):
        if not items:
            return
        para(title, 10, "B", MUTED)
        for item in items:
            para(f"•  {item}" if unicode else f"-  {item}", 10)
        pdf.ln(1.5)

    def chart(f: Finding, spec: dict):
        df = f.chart_frame(spec)
        png = _chart_png(spec, df) if df is not None and len(df.columns) else None
        if not png:
            return
        w = width * (0.6 if spec.get("type") == "kpi" else 0.85)
        h = w * (2.0 / 6 if spec.get("type") == "kpi" else 4.2 / 8)
        if pdf.get_y() + h > pdf.h - pdf.b_margin:
            pdf.add_page()
        pdf.image(io.BytesIO(png), x=pdf.l_margin, w=w)
        pdf.ln(3)

    source = source_name or run["source_id"]
    pdf.set_title(text(thread_title(fs))[:200])
    pdf.set_author("Plainsight")
    pdf.add_page()
    pdf.set_font(sans, "B", 9)
    pdf.set_text_color(*ACCENT)
    pdf.cell(width, 5, "PLAINSIGHT REPORT", new_x="LMARGIN", new_y="NEXT")
    heading(thread_title(fs), 20, color=ACCENT, top=1)
    created = min(r["created"] for r in (f.run for f in fs) if r.get("created")) if any(
        f.run.get("created") for f in fs) else time.time()
    para(f"Source: {source}", 10, color=MUTED)
    para(f"Asked {time.strftime('%d %b %Y', time.gmtime(created))}; exported "
         f"{time.strftime('%d %b %Y', time.gmtime())}. {len(fs)} question{'s' if len(fs) != 1 else ''}.",
         10, color=MUTED)
    para("Every number marked checked was matched against the query that produced it.", 10, color=MUTED)

    for i, f in enumerate(fs, 1):
        if i > 1 and pdf.get_y() > pdf.h * 0.62:  # don't strand a question's heading at the foot of a page
            pdf.add_page()
        pdf.ln(4)
        pdf.set_draw_color(227, 224, 214)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + width, pdf.get_y())
        pdf.ln(3)
        para(f"Question {i}", 9, "B", MUTED)
        heading(f.question, 13, family=sans, top=0)
        if f.outcome:
            para(f.outcome, 10, "I", MUTED)
        a = f.answer or {}
        if a.get("title") and len(fs) > 1:
            heading(a["title"], 15, color=ACCENT)
        charts = f.answer_charts()
        for spec in charts[:1]:  # the main chart on top, the rest after the text
            chart(f, spec)
        if a.get("summary"):
            para(a["summary"], 11)
            pdf.ln(1.5)
        claims = a.get("claims") or []
        if claims:
            checked = sum(c.get("status") == "checked" for c in claims)
            n = sum(c.get("status") != "no numbers" for c in claims)
            para(f"{checked} of {n} number{'s' if n != 1 else ''} checked", 10, "B", MUTED)
            for c in claims:
                status = CLAIM_STATUS.get(c.get("status"), "not checked")
                line = f"{c.get('text')}  ({status}; {f.label(c.get('query_id'))})"
                para(line, 10, fill=HIGHLIGHT if c.get("status") == "checked" else None)
                pdf.ln(0.8)
            pdf.ln(1)
        bullets("Assumptions", a.get("assumptions"))
        bullets("Caveats", a.get("caveats"))
        for spec in charts[1:]:
            chart(f, spec)
        if f.clarify:
            para(f"Plainsight asked: {f.clarify.get('question')}", 10.5)
            bullets("Options", f.clarify.get("options"))
        if f.error:
            para(f"The run stopped with an error: {f.error}", 10, color=(163, 48, 42))

    if any(f.queries or f.pythons for f in fs):
        pdf.add_page()
        heading("Appendix: every query and Python step", 16, color=ACCENT, top=0)
        for i, f in enumerate(fs, 1):
            if not (f.queries or f.pythons):
                continue
            para(f"Question {i}: {f.question}", 10.5, "B")
            pdf.ln(1)
            for step in sorted(f.queries + f.pythons, key=lambda e: e.get("t_ms", 0)):
                para(f.label(step.get("id")), 10, "B", ACCENT)
                body = step.get("code") if step in f.pythons else step.get("sql")
                para((body or "").strip(), 8, family=mono, fill=PAPER_2, height=3.9)
                if step.get("error"):
                    para(f"Failed: {step['error']}", 8.5, "I", (163, 48, 42))
                elif step.get("ms") is not None:
                    para(f"Ran in {step['ms']:,} ms", 8.5, color=MUTED)
                pdf.ln(2.5)
    with warnings.catch_warnings():  # glyphs the fonts lack (CJK, emoji) are left out, not fatal
        warnings.simplefilter("ignore")
        return bytes(pdf.output())
