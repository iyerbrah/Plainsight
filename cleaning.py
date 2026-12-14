"""Find problems in an uploaded table and propose fixes, without ever changing the data.

Each uploaded table is stored as ``raw_<table>``. detect() looks at it (as a DataFrame) and returns
Issues. A fixable Issue carries a Fix: one DuckDB expression over the raw column. The user approves
fixes one by one, and build_view_sql() puts the approved ones into the view ``<table>`` that the
agent queries. Everything here is plain code: no model calls.

Wiring notes:
- Read CSVs with ``pd.read_csv(path, **CSV_READ_KWARGS)``: every column as text, exactly as written, so
  "N/A" markers and leading zeros survive. Columns that are only stored as text come back as Issues
  with ``routine=True``: the fix is a plain type cast and can be approved by default.
- Store the raw table with ``df.columns = clean_header(df.columns)``: every column name in an Issue
  or Fix is a clean_header() name.
- Issues with an ``action`` and no fix are approved through build_view_sql's arguments:
  "dedupe" -> dedupe=True, "drop_empty_rows" -> drop_empty_rows=True, "drop_column" -> leave the
  column out of ``columns``. Issues with neither are information for the agent's caveats.
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import duckdb
import pandas as pd
import sqlglot
from sqlglot import exp

# How a CSV should be read so the raw table holds what the file says: every value as text, and only truly
# empty cells as NULL. "N/A", "-", "01310" and "R$ 1.234,50" reach detect() unchanged.
CSV_READ_KWARGS = {"dtype": str, "keep_default_na": False, "na_values": [""]}

# Values that mean "no value", compared after trimming and lower-casing.
NULL_MARKERS = ("", "-", "--", "#n/a", "n/a", "na", "nan", "nat", "nil", "none", "null")

# Whitespace as DuckDB's regex engine (RE2) sees \s, so Python's counts match the SQL's.
WS = " \t\n\f\r"
STRIP_SQL = "regexp_replace({}, '^\\s+|\\s+$', '', 'g')"

CURRENCY_PY = r"R\$|US\$|USD|BRL|EUR|GBP|INR|[$€£¥₹]"
STRIP_NUMBER_PY = CURRENCY_PY + r"|%|\s| "
STRIP_NUMBER_SQL = r"(R\$|US\$|USD|BRL|EUR|GBP|INR|[$€£¥₹%]|\s|\x{00A0})"
US_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)?(?:\.\d+)?"  # 1,234.50
EU_NUMBER = r"[-+]?(?:\d{1,3}(?:\.\d{3})+|\d+)?(?:,\d+)?"  # 1.234,50
DOT_GROUPS = r"[-+]?[1-9]\d{0,2}(?:\.\d{3})+"  # 1.234 or 12.345.678: dots that can only be thousands
CODE_NAME = re.compile(r"(^|_)(id|code|zip|cep|phone|tel|cpf|cnpj|postal|postcode|prefix)(_|$)")
ID_NAME = re.compile(r"(^id$|_id$|^id_|(^|_)(key|uuid|guid)$)")

# Formats the date detector tries; Python and DuckDB read the same codes the same way.
DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d", "%d/%m/%y", "%m/%d/%y",
    "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %Y", "%Y-%m",
)
TYPED_SHARE = 0.8  # share of values that must parse before a text column is called numbers or dates
SAMPLE_VALUES = 20_000  # distinct values used to rank formats; final counts always use the full column
MAX_CASE_ARMS = 300

# Order in which several approved fixes on one column are applied: text clean-ups first, then a type.
STAGES = {"null_markers": 0, "whitespace": 1, "case_variants": 2}
TEXT_KINDS = tuple(STAGES)


@dataclass
class Fix:
    column: str
    sql_expr: str  # a DuckDB expression over the double-quoted raw column
    output_type: str
    failed_after: int = 0  # non-null, non-marker values that still don't convert
    kind: str = ""  # the Issue kind it fixes; sets the order when one column has several fixes


@dataclass
class Issue:
    table: str
    column: str | None  # None for table-level issues
    kind: str
    detail: str  # plain English
    rows_affected: int
    fix: Fix | None = None
    action: str | None = None  # "dedupe", "drop_empty_rows", "drop_column" or "flag"; see the module notes
    samples: list[str] = field(default_factory=list)  # raw values that show the problem
    routine: bool = False  # the fix only sets a type: every value already reads cleanly, nothing is lost
    plain: str = ""  # one plain sentence for people: what the fix does, or what the flag means
    examples: list[dict] = field(default_factory=list)  # up to 3 {"before", "after"} pairs from real values
    flag_only: bool = False  # nothing to fix: the rows are kept and flagged (impossible_value, near_duplicate)


# ---------- headers ----------

def clean_header(names) -> list[str]:
    """snake_case, unique, non-empty column names. Idempotent: cleaning clean names changes nothing.

    Undoes pandas' own renaming of blank ("Unnamed: 3") and duplicate ("price.1") headers first.
    """
    names = ["" if n is None or (isinstance(n, float) and pd.isna(n)) else str(n) for n in names]
    present = set(names)
    out: list[str] = []
    seen: set[str] = set()
    for i, raw in enumerate(names):
        name = raw.strip()
        if re.fullmatch(r"Unnamed: \d+(_level_\d+)?", name):
            name = ""
        dup = re.fullmatch(r"(.+)\.(\d+)", name)
        if dup and dup.group(1) in present:
            name = dup.group(1)
        s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
        s = re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower()[:60]
        if not s:
            s = f"column_{i + 1}"
        elif s[0].isdigit():
            s = f"c_{s}"
        base, n = s, 2
        while s in seen:
            s = f"{base}_{n}"
            n += 1
        seen.add(s)
        out.append(s)
    return out


# ---------- SQL helpers ----------

def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _strip(col_sql: str) -> str:
    return STRIP_SQL.format(col_sql)


def _in_list(values) -> str:
    return "(" + ", ".join(literal(v) for v in values) + ")"


def _marker_test(col_sql: str, markers) -> str:
    return f"lower({_strip(col_sql)}) IN {_in_list(markers)}"


# Statement and table shapes a column expression must never contain.
_BANNED = tuple(
    getattr(exp, name) for name in (
        "Query", "Subquery", "Table", "Star", "Placeholder", "Parameter", "Command", "Insert", "Update",
        "Delete", "Merge", "Create", "Drop", "Alter", "Pragma", "Set", "Use", "Copy", "Into", "Lambda",
        "ReadCSV", "ReadParquet", "Describe", "Transaction", "Commit", "Rollback",
    ) if hasattr(exp, name)
)
_ALLOWED_ANONYMOUS = {"try_strptime", "strptime"}


def validate_expr(sql: str, column: str) -> exp.Expression:
    """Parse one DuckDB column expression and check it: one expression, no subqueries or statements,
    no functions outside the known set, and no column other than ``column``. Raises ValueError."""
    try:
        parsed = [p for p in sqlglot.parse(sql, read="duckdb") if p is not None]
    except sqlglot.errors.SqlglotError as e:
        raise ValueError(f"Fix for {column!r} doesn't parse: {e}") from None
    if len(parsed) != 1:
        raise ValueError(f"Fix for {column!r} must be exactly one expression, found {len(parsed)}.")
    tree = parsed[0]
    for node in tree.walk():
        if isinstance(node, _BANNED):
            raise ValueError(f"Fix for {column!r} may not contain {type(node).__name__}.")
        if isinstance(node, exp.Anonymous) and str(node.name).lower() not in _ALLOWED_ANONYMOUS:
            raise ValueError(f"Fix for {column!r} uses a function that isn't allowed: {node.name}.")
        if isinstance(node, exp.Column) and (node.table or node.name != column):
            raise ValueError(f"Fix for {column!r} may only refer to its own column, not {node.sql('duckdb')}.")
    return tree


def _substitute(outer: exp.Expression, column: str, inner: exp.Expression) -> exp.Expression:
    """outer with every reference to the column replaced by (inner): applies inner first."""
    return outer.transform(
        lambda n: exp.Paren(this=inner.copy()) if isinstance(n, exp.Column) and n.name == column else n
    )


def build_view_sql(table: str, columns: list[str], fixes: list[Fix], dedupe: bool,
                   drop_empty_rows: bool = False) -> str:
    """CREATE OR REPLACE VIEW "<table>" over "raw_<table>" with the approved fixes applied.

    Several fixes on one column are chained: null markers, then whitespace, then case variants, then
    at most one type conversion. dedupe drops exact duplicate raw rows; drop_empty_rows drops rows
    whose listed columns are all empty. Raises ValueError for a fix that fails validation.
    """
    if not columns:
        raise ValueError("A view needs at least one column.")
    if len(set(columns)) != len(columns):
        raise ValueError("Column names must be unique.")
    chains: dict[str, list[tuple[int, exp.Expression]]] = {}
    for fix in fixes:
        if fix.column not in columns:
            raise ValueError(f"Fix for unknown column {fix.column!r}.")
        chains.setdefault(fix.column, []).append((STAGES.get(fix.kind, len(STAGES)), validate_expr(fix.sql_expr, fix.column)))
    select = []
    for col in columns:
        chain = sorted(chains.get(col, []), key=lambda item: item[0])
        if sum(stage == len(STAGES) for stage, _ in chain) > 1:
            raise ValueError(f"Column {col!r} has more than one type conversion.")
        node = None
        for _, tree in chain:
            node = tree if node is None else _substitute(tree, col, node)
        select.append(f"{node.sql(dialect='duckdb')} AS {quote(col)}" if node is not None else quote(col))
    source = quote(f"raw_{table}")
    if dedupe:
        source = f"(SELECT DISTINCT * FROM {source}) AS raw"
    where = ""
    if drop_empty_rows:
        blank = [f"COALESCE({_strip(f'CAST({quote(c)} AS VARCHAR)')}, '') = ''" for c in columns]
        where = f" WHERE NOT ({' AND '.join(blank)})"
    return f"CREATE OR REPLACE VIEW {quote(table)} AS SELECT {', '.join(select)} FROM {source}{where}"


# ---------- detection ----------

def _is_text(s: pd.Series) -> bool:
    """Text and mixed object columns get the text detectors; typed columns only the table-wide ones."""
    t = pd.api.types
    return not (t.is_numeric_dtype(s) or t.is_bool_dtype(s) or t.is_datetime64_any_dtype(s) or t.is_timedelta64_dtype(s))


def _as_text(s: pd.Series) -> pd.Series:
    """The column as Python strings, with None for missing values (mixed object columns included)."""
    if pd.api.types.is_string_dtype(s) and not s.dtype == object:
        return s.astype(object).where(s.notna(), None)
    return s.map(lambda v: None if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)).astype(object)


def _n(count: int, noun: str) -> str:
    """'1 row', '1,204 rows'."""
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _and(items) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _examples(values, n: int = 5) -> list[str]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
        if len(out) == n:
            break
    return out


@dataclass
class _Column:
    name: str
    raw: pd.Series  # str or None, every row
    values: pd.Series  # trimmed, non-null, non-marker values
    markers: pd.Series  # trimmed lower-cased markers found, one per row that has one


def _profile(name: str, raw: pd.Series) -> _Column:
    nn = raw.dropna().astype(str)
    stripped = nn.str.strip(WS)
    low = stripped.str.lower()
    is_marker = low.isin(NULL_MARKERS)
    return _Column(name, raw, stripped[~is_marker], low[is_marker])


def _sample_counts(values: pd.Series) -> pd.Series:
    counts = values.value_counts()
    if len(counts) > SAMPLE_VALUES:
        counts = counts.sample(SAMPLE_VALUES, random_state=0)
    return counts


def _date_plan(values: pd.Series):
    """Pick formats greedily, each the one that parses the most of what's left. Returns (formats, share, ambiguous)."""
    counts = _sample_counts(values)
    keys = pd.Series(counts.index.astype(str))
    if keys.str.contains(r"\d").mean() < 0.5 or keys.str.len().between(6, 32).mean() < 0.5:
        return [], 0.0, False
    probe = keys.head(200)
    if not any(pd.to_datetime(probe, format=f, errors="coerce").notna().mean() >= 0.2 for f in DATE_FORMATS):
        return [], 0.0, False
    weights = counts.to_numpy()
    total = weights.sum()
    parsed = {f: pd.to_datetime(keys, format=f, errors="coerce").notna().to_numpy() for f in DATE_FORMATS}
    chosen: list[str] = []
    left = pd.Series(True, index=keys.index).to_numpy()
    ambiguous = False
    for _ in range(4):
        scores = {f: weights[m & left].sum() for f, m in parsed.items() if not any(_conflict(f, c) for c in chosen)}
        if not scores:
            break
        best = max(scores, key=lambda f: (scores[f], -DATE_FORMATS.index(f)))
        if scores[best] < max(1, 0.002 * total):
            break
        rivals = [f for f in scores if f != best and _conflict(f, best) and scores[f] == scores[best]]
        ambiguous = ambiguous or bool(rivals)
        chosen.append(best)
        left = left & ~parsed[best]
    share = 1 - weights[left].sum() / total if total else 0.0
    return chosen, share, ambiguous


def _conflict(a: str, b: str) -> bool:
    """Two formats that differ only in day/month order can't both be used on one column."""
    return a != b and a.replace("%d", "%m") == b.replace("%d", "%m")


def _date_expr(col: str, formats: list[str], markers) -> tuple[str, str]:
    out_type = "TIMESTAMP" if any("%H" in f for f in formats) else "DATE"
    stripped = _strip(quote(col))
    parts = [f"try_strptime({stripped}, {literal(f)})" for f in formats]
    parsed = parts[0] if len(parts) == 1 else f"COALESCE({', '.join(parts)})"
    expr = f"CAST({parsed} AS {out_type})"
    if len(markers):
        expr = f"CASE WHEN {_marker_test(quote(col), sorted(set(markers)))} THEN NULL ELSE {expr} END"
    return expr, out_type


def _number_plan(name: str, values: pd.Series):
    """Decide whether a text column holds numbers. Returns None, or (comma_decimal, scale, variants)."""
    if values.empty:
        return None
    core = values.str.replace(STRIP_NUMBER_PY, "", regex=True)
    nonempty = core.str.len() > 0
    us = core.str.fullmatch(US_NUMBER) & nonempty & core.str.contains(r"\d")
    eu = core.str.fullmatch(EU_NUMBER) & nonempty & core.str.contains(r"\d")
    if max(us.sum(), eu.sum()) < TYPED_SHARE * len(values):
        return None
    if eu.sum() != us.sum():
        comma = eu.sum() > us.sum()
    else:
        dotted = core[core.str.contains(".", regex=False)]
        comma = len(dotted) > 0 and dotted.str.fullmatch(DOT_GROUPS).all()
    ok = core[eu if comma else us]
    plain = ok.str.fullmatch(r"[-+]?\d+")
    has_currency = values.str.contains(CURRENCY_PY).any()
    has_percent = values.str.contains("%", regex=False).any()
    if plain.all() and not has_currency and not has_percent:
        # Codes that only look like numbers: zip prefixes, phone numbers, long ids.
        if CODE_NAME.search(name) or ok.str.fullmatch(r"[-+]?0\d+").mean() > 0.01 or ok.str.len().max() > 15:
            return None
    decimals = ok.str.extract(r",(\d+)$" if comma else r"\.(\d+)$")[0].dropna().str.len()
    scale = int(decimals.max()) if len(decimals) else 0
    variants = []
    if has_currency:
        variants.append("currency symbols")
    if has_percent:
        variants.append("percent signs")
    if ok.str.contains("." if comma else ",", regex=False).any():
        variants.append("thousands separators")
    if comma and ok.str.contains(",", regex=False).any():
        variants.append("decimal commas")
    return comma, scale, variants


def _number_expr(col: str, comma: bool, scale: int, markers) -> tuple[str, str]:
    out_type = "BIGINT" if scale == 0 else f"DECIMAL(18,{scale})" if scale <= 6 else "DOUBLE"
    core = f"regexp_replace({quote(col)}, {literal(STRIP_NUMBER_SQL)}, '', 'g')"
    core = f"replace(replace({core}, '.', ''), ',', '.')" if comma else f"replace({core}, ',', '')"
    expr = f"TRY_CAST({core} AS {out_type})"
    if len(markers):
        expr = f"CASE WHEN {_marker_test(quote(col), sorted(set(markers)))} THEN NULL ELSE {expr} END"
    return expr, out_type


def _class_shares(values: pd.Series, date_share: float) -> dict[str, float]:
    """Rough share of values of each kind, for a column that didn't convert to one type."""
    core = values.str.replace(STRIP_NUMBER_PY, "", regex=True)
    number = ((core.str.fullmatch(US_NUMBER) | core.str.fullmatch(EU_NUMBER)) & core.str.contains(r"\d")).mean()
    boolean = values.str.lower().isin(["true", "false", "yes", "no"]).mean()
    return {"number": number, "date": date_share, "true/false": boolean,
            "text": max(0.0, 1 - number - boolean - date_share)}


class _Checker:
    """Runs fix expressions over the uploaded data in an in-memory DuckDB, as the view will."""

    def __init__(self, frame: pd.DataFrame):
        self.con = duckdb.connect()
        self.con.execute("SET enable_external_access = false")
        self.con.register("t", frame)

    def conversion_counts(self, col: str, expr: str, out_type: str) -> tuple[int, int, int, list[str]]:
        """(changed, failed, converted, failing examples) for a type conversion."""
        c = quote(col)
        compare = "TIMESTAMP" if out_type in ("DATE", "TIMESTAMP") else "DOUBLE"
        not_marker = f"{c} IS NOT NULL AND NOT ({_marker_test(c, NULL_MARKERS)})"
        source = f"(SELECT {c}, {expr} AS x FROM t)"
        differs = f"TRY_CAST({_strip(c)} AS {compare}) IS DISTINCT FROM CAST(x AS {compare})"
        changed, failed, converted = self.con.execute(
            f"SELECT count(*) FILTER (WHERE x IS NOT NULL AND {differs}),"
            f" count(*) FILTER (WHERE {not_marker} AND x IS NULL), count(x) FROM {source}"
        ).fetchone()
        bad = [r[0] for r in self.con.execute(
            f"SELECT {c} FROM {source} WHERE {not_marker} AND x IS NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 5"
        ).fetchall()]
        return changed, failed, converted, bad

    def before_after(self, col: str, expr: str, n: int = 3) -> list[dict]:
        """Up to n real values the fix changes, as {"before", "after"}, one per way of writing them."""
        c = quote(col)
        rows = self.con.execute(
            f"SELECT b, a FROM (SELECT {c} AS b, {expr} AS a, count(*) AS k FROM t WHERE {c} IS NOT NULL GROUP BY 1, 2)"
            " WHERE b IS DISTINCT FROM CAST(a AS VARCHAR) ORDER BY k DESC, b LIMIT 200").fetchall()
        out, shapes = [], set()
        for pick_new_shape in (True, False):
            for before, after in rows:
                shape = re.sub(r"\d+", "9", re.sub(r"[^\W\d_]+", "a", before))
                pair = {"before": show_value(before), "after": show_value(after)}
                if len(out) == n or pair in out or pair["before"] == pair["after"] or (pick_new_shape and shape in shapes):
                    continue
                shapes.add(shape)
                out.append(pair)
        return out

    def values(self, expr: str) -> pd.Series:
        return self.con.execute(f"SELECT {expr} AS v FROM t").df()["v"]

    def close(self):
        self.con.close()


def detect(df: pd.DataFrame, table: str, today: date | None = None) -> list[Issue]:
    """Every problem found in one table: table-level issues, then each column's, then the flags.

    Flags (``flag_only``) change nothing: impossible values (a negative quantity, a 1-5 rating of 7, a date
    in the future) and near-duplicate rows are kept and explained, so answers can mention them.
    """
    issues: list[Issue] = []
    original = ["" if c is None else str(c) for c in df.columns]
    names = clean_header(df.columns)
    if names != original:
        renames = [f"{o!r} -> {n}" for o, n in zip(original, names, strict=True) if o != n]
        issues.append(Issue(table, None, "messy_headers",
                            f"{len(renames)} column names were blank, repeated or hard to type, so they were renamed: "
                            + ", ".join(renames[:8]) + (" ..." if len(renames) > 8 else "") + ".",
                            0, samples=renames[:5],
                            plain=f"Renamed {_n(len(renames), 'column')} so "
                                  f"{'they are' if len(renames) > 1 else 'it is'} easy to use in questions.",
                            examples=[{"before": o or "(blank)", "after": n} for o, n in zip(original, names, strict=True)
                                      if o != n][:3]))
    df = df.set_axis(names, axis=1)
    n_rows = len(df)
    if n_rows == 0:
        return issues

    text_cols = [c for c in names if _is_text(df[c])]
    raw = {c: _as_text(df[c]) for c in text_cols}
    cols = {c: _profile(c, raw[c]) for c in text_cols}

    # Empty rows: every cell null or blank.
    blank = df.isna()
    for c in text_cols:
        blank[c] = raw[c].isna() | (raw[c].fillna("").str.strip(WS) == "")
    empty_rows = blank.all(axis=1)
    if empty_rows.any():
        n = int(empty_rows.sum())
        issues.append(Issue(table, None, "empty_rows", f"{n} rows have no values at all.", n,
                            action="drop_empty_rows", plain=f"Leaves out {_n(n, 'row')} with no values at all."))

    # Exact duplicate rows, not counting empty rows (reported above).
    full = df[~empty_rows]
    dup_mask = full.astype(object).where(full.notna(), None).duplicated(keep="first") if len(full) else pd.Series(dtype=bool)
    if dup_mask.any():
        issues.append(Issue(table, None, "duplicate_rows",
                            f"{int(dup_mask.sum())} rows are exact copies of an earlier row.",
                            int(dup_mask.sum()), action="dedupe",
                            plain=f"Leaves out {_n(int(dup_mask.sum()), 'row')} that "
                                  f"{'are exact copies' if dup_mask.sum() > 1 else 'is an exact copy'} of an earlier row."))
    distinct_rows = full[~dup_mask] if len(full) else full

    frame = pd.DataFrame({c: raw[c] for c in text_cols}) if text_cols else None
    checker = _Checker(frame) if frame is not None else None
    values: dict[str, pd.Series] = {}
    try:
        for name in names:
            issues.extend(_column_issues(table, name, df[name], cols.get(name), distinct_rows, checker, name == names[0]))
        for issue in issues:
            if issue.fix and checker and not issue.examples:
                issue.examples = checker.before_after(issue.fix.column, issue.fix.sql_expr)
        values = _typed_values(df, names, issues, checker)
    finally:
        if checker:
            checker.close()
    for name, vals in values.items():
        issues.extend(_impossible_values(table, name, vals, df[name], today))
    keep = ~empty_rows
    if dup_mask.any():
        keep[dup_mask[dup_mask].index] = False
    issues.extend(_near_duplicates(table, df[keep], names, raw))
    return issues


def _column_issues(table, name, series, col: _Column | None, distinct_rows, checker, first: bool) -> list[Issue]:
    out: list[Issue] = []
    if col is None:  # typed column (numbers, dates, booleans)
        if series.isna().all():
            out.append(Issue(table, name, "empty_column", f"Column {name} has no values.", len(series), action="drop_column",
                             plain=f"Leaves out {name}, which has no values."))
        else:
            out.extend(_duplicate_ids(table, name, distinct_rows, first))
        return out
    if col.values.empty:
        out.append(Issue(table, name, "empty_column",
                         f"Column {name} has no values" + (" except null markers." if len(col.markers) else "."),
                         len(series), action="drop_column", plain=f"Leaves out {name}, which has no values."))
        return out

    markers = col.markers
    if len(markers):
        found = sorted(set(markers))
        shown = ", ".join(repr(m) for m in found)
        expr = f"CASE WHEN {_marker_test(quote(name), found)} THEN NULL ELSE {quote(name)} END"
        spelled = ", ".join(sorted({v.strip(WS) for v in col.raw.dropna() if v.strip(WS).lower() in found})[:4])
        validate_expr(expr, name)
        out.append(Issue(table, name, "null_markers",
                         f"{len(markers)} values in {name} are placeholders for a missing value ({shown}); "
                         "the fix makes them empty (NULL).",
                         len(markers), Fix(name, expr, "VARCHAR", 0, "null_markers"),
                         samples=_examples(repr(v) for v in col.raw.dropna() if v.strip(WS).lower() in found),
                         plain=f"Treats {_n(len(markers), 'placeholder value')} in {name} ({spelled}) as empty."))

    converted = False
    formats, date_share, ambiguous = _date_plan(col.values)
    number = None if date_share >= TYPED_SHARE else _number_plan(name, col.values)
    if date_share >= TYPED_SHARE:
        expr, out_type = _date_expr(name, formats, markers)
        validate_expr(expr, name)
        changed, failed, done, bad = checker.conversion_counts(name, expr, out_type)
        kind = "mixed_date_formats" if len(formats) > 1 else "date_as_text"
        shown = " and ".join(f"'{f}'" for f in formats)
        routine = changed == 0 and failed == 0 and not len(markers)
        if routine:
            detail = f"{name} is stored as text, but all {done} values read as dates; the fix only sets the type to {out_type}."
        elif len(formats) > 1:
            detail = f"{name} holds dates written as text in {len(formats)} formats ({shown}); the fix reads them as {out_type}."
        else:
            detail = f"{name} holds dates written as text in the format '{formats[0]}'; the fix reads them as {out_type}."
        if ambiguous:
            detail += " Day and month order is ambiguous in every value; day first was assumed."
        if failed:
            detail += f" {failed} values still don't read as dates."
        odd = col.values[~col.values.str.fullmatch(r"\d{4}-\d{2}-\d{2}([ T][\d:.]+)?")]
        if routine:
            plain = f"Reads {name} as dates; every value already reads cleanly."
        else:
            plain = (f"Reads {_n(changed, 'date')} in {name} written as text"
                     + (f" in {len(formats)} different formats." if len(formats) > 1 else "."))
            if ambiguous:
                plain += " Day and month could be either way round; day first was assumed."
            if failed:
                plain += f" {_n(failed, 'value')} still {'don' if failed > 1 else 'doesn'}'t read as a date and become empty."
        out.append(Issue(table, name, kind, detail, changed, Fix(name, expr, out_type, failed, kind),
                         samples=_examples(odd if len(odd) else col.values), routine=routine, plain=plain))
        converted = True
        out.extend(_leftovers(table, name, failed, bad, "dates"))
    elif number is not None:
        comma, scale, variants = number
        expr, out_type = _number_expr(name, comma, scale, markers)
        validate_expr(expr, name)
        changed, failed, done, bad = checker.conversion_counts(name, expr, out_type)
        routine = changed == 0 and failed == 0 and not len(markers)
        if routine:
            detail = f"{name} is stored as text, but all {done} values read as numbers; the fix only sets the type to {out_type}."
        else:
            how = ", ".join(variants) if variants else "plain numbers"
            detail = f"{name} holds numbers stored as text ({how}); the fix reads them as {out_type}."
        if "percent signs" in variants:
            detail += " Percent signs are dropped, so 12.5% becomes 12.5."
        if failed:
            detail += f" {failed} values still don't read as numbers."
        examples = col.values[col.values.str.contains(r"[^\d.\-+]", regex=True)] if variants else col.values
        if routine:
            plain = f"Reads {name} as numbers; every value already reads cleanly."
        else:
            plain = f"Reads {_n(changed, 'number')} in {name} written as text" + (
                f" with {_and(variants)}." if variants else ".")
            if failed:
                plain += f" {_n(failed, 'value')} still {'don' if failed > 1 else 'doesn'}'t read as a number and become empty."
        out.append(Issue(table, name, "number_as_text", detail, changed,
                         Fix(name, expr, out_type, failed, "number_as_text"), samples=_examples(examples), routine=routine,
                         plain=plain))
        converted = True
        out.extend(_leftovers(table, name, failed, bad, "numbers"))
    else:
        shares = _class_shares(col.values, date_share)
        ranked = sorted(shares.items(), key=lambda kv: -kv[1])
        if ranked[1][1] >= 0.10:
            mix = ", ".join(f"{share:.0%} {kind}" for kind, share in ranked if share >= 0.05)
            minority = int(round(len(col.values) * (1 - ranked[0][1])))
            out.append(Issue(table, name, "mixed_types",
                             f"{name} mixes kinds of values ({mix}), so it can't be read as one type; "
                             "answers using it need care.", minority, samples=_examples(col.values),
                             plain=f"{name} mixes kinds of values ({mix}), so it can't be read as one type. "
                                   "Kept as text; answers using it need care."))

    if not converted:
        out.extend(_text_issues(table, name, col))
    out.extend(_duplicate_ids(table, name, distinct_rows, first))
    return out


def _leftovers(table, name, failed, bad, what) -> list[Issue]:
    if not failed:
        return []
    shown = ", ".join(repr(b) for b in bad)
    return [Issue(table, name, "mixed_types",
                  f"{failed} values in {name} aren't {what} (such as {shown}); after the fix they are empty (NULL).",
                  failed, samples=bad,
                  plain=f"{_n(failed, 'value')} in {name} {'are' if failed > 1 else 'is'}n't {what} "
                        f"(such as {', '.join(bad[:2])}); the fix leaves {'them' if failed > 1 else 'it'} empty.",
                  examples=[{"before": b, "after": "empty"} for b in bad[:3]])]


def _text_issues(table, name, col: _Column) -> list[Issue]:
    out: list[Issue] = []
    nn = col.raw.dropna()
    stripped = nn.str.strip(WS)
    keep = ~stripped.str.lower().isin(NULL_MARKERS)
    padded = nn[keep & (nn != stripped)]
    if len(padded):
        expr = _strip(quote(name))
        out.append(Issue(table, name, "whitespace",
                         f"{len(padded)} values in {name} have spaces before or after them; the fix trims them.",
                         len(padded), Fix(name, expr, "VARCHAR", 0, "whitespace"),
                         samples=_examples(padded.map(repr)),
                         plain=f"Trims stray spaces around {_n(len(padded), 'value')} in {name}."))

    values = col.values
    if values.str.len().mean() > 40:
        return out  # free text, not categories
    keys = values.str.lower()
    spellings = pd.DataFrame({"key": keys, "value": values}).value_counts().reset_index(name="n")
    groups = spellings.groupby("key")["value"].nunique()
    if len(groups) > 0.5 * len(values) + 1:
        return out  # mostly unique values: not a category column
    multi = groups[groups > 1].index
    if len(multi) == 0:
        return out
    variants = spellings[spellings["key"].isin(multi)].sort_values(["key", "n", "value"], ascending=[True, False, True])
    canonical = variants.drop_duplicates("key").set_index("key")["value"]
    affected = int((keys.isin(multi) & (values != keys.map(canonical))).sum())
    examples = [" / ".join(repr(v) for v in variants[variants["key"] == k]["value"].head(3)) for k in list(canonical.index)[:5]]
    detail = (f"{len(multi)} values in {name} are written with different capitalisation "
              f"({'; '.join(examples[:3])}); {affected} rows use a less common spelling.")
    fix = None
    if len(canonical) <= MAX_CASE_ARMS:
        arms = " ".join(f"WHEN {literal(k)} THEN {literal(v)}" for k, v in canonical.items())
        expr = f"CASE lower({_strip(quote(name))}) {arms} ELSE {quote(name)} END"
        validate_expr(expr, name)
        fix = Fix(name, expr, "VARCHAR", 0, "case_variants")
        detail += " The fix uses the most common spelling of each."
    else:
        detail += " There are too many to fix one by one."
    if fix:
        plain = (f"Writes {name} one way: {_n(affected, 'value')} with different capitals"
                 " change to the most common spelling.")
    else:
        plain = (f"{_n(affected, 'value')} in {name} use a less common capitalisation; "
                 "there are too many to fix one by one.")
    out.append(Issue(table, name, "case_variants", detail, affected, fix, samples=examples, plain=plain))
    return out


def _looks_like_key(table: str, name: str) -> bool:
    """The table's own id: "id", or "<thing>_id" in a table named after the thing ("review_id" in "order_reviews")."""
    if name == "id":
        return True
    stem = re.sub(r"(_id|_key|_uuid|_guid)$", "", name)
    t = clean_header([table])[0]
    return stem != name and any(t == s or t.endswith("_" + s) for s in (stem, stem + "s", stem + "es"))


def _duplicate_ids(table, name, distinct_rows, first: bool) -> list[Issue]:
    """Repeats in the table's own id: "id", an id named after the table, or an id in the first column.

    Other ids (an order id in a table of payments, a person id in a table of accounts) repeat by design.
    """
    if not ID_NAME.search(name) or name not in distinct_rows:
        return []
    if _looks_like_key(table, name):
        least_unique = 0.9
    elif first:
        least_unique = 0.98
    else:
        return []
    ids = distinct_rows[name].dropna()
    if len(ids) < 10:
        return []
    if pd.api.types.is_string_dtype(ids) or ids.dtype == object:
        ids = ids.astype(str).str.strip(WS)
    extra = int(len(ids) - ids.nunique())
    if extra == 0 or ids.nunique() < least_unique * len(ids):
        return []
    repeated = ids[ids.duplicated(keep=False)]
    return [Issue(table, name, "duplicate_ids",
                  f"{name} looks like an id but {extra} rows repeat an id used by a different row; "
                  "counts should use COUNT(DISTINCT ...) or the duplicates need checking.",
                  extra, samples=_examples(repeated.astype(str)),
                  plain=f"{_n(extra, 'row')} reuse an {name} that another row already has. Kept as is; "
                        "counts should count distinct ids.")]


# ---------- examples for people ----------

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def show_value(v) -> str:
    """A value the way a person would write it: 3 Jan 2026, 1200, 12.5, "delhi " (spaces made visible), empty."""
    if v is None or (isinstance(v, float) and math.isnan(v)) or v is pd.NaT:
        return "empty"
    if isinstance(v, (datetime, pd.Timestamp)):
        day = f"{v.day} {MONTHS[v.month - 1]} {v.year}"
        if (v.hour, v.minute, v.second) == (0, 0, 0):
            return day
        return day + (f" {v:%H:%M}" if v.second == 0 else f" {v:%H:%M:%S}")
    if isinstance(v, date):
        return f"{v.day} {MONTHS[v.month - 1]} {v.year}"
    if isinstance(v, (float, Decimal)):
        text = f"{v:f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text.replace("-", "−")
    if isinstance(v, int):
        return str(v).replace("-", "−")
    text = str(v)
    if text != text.strip(WS) or text == "":
        return f"“{text}”"
    return text


# ---------- flags: impossible values and near-duplicate rows ----------

# Columns that can't go below zero, unless they're a change, balance or the like.
NEVER_NEGATIVE = re.compile(r"(^|_)(units?|qty|quantity|quantities|count|counts|price|prices|amount|amounts|sold|"
                            r"cost|costs|stock|items?|pieces|age|weight|height|length|duration)(_|$)")
CAN_BE_NEGATIVE = re.compile(r"(^|_)(change|delta|diff|difference|balance|net|profit|loss|margin|adjust\w*|"
                             r"return\w*|refund\w*|discount\w*|growth|variance|temp\w*|lat|lng|lon|latitude|longitude)(_|$)")
SCORE_NAME = re.compile(r"(^|_)(rating|ratings|score|scores|stars|grade|nps)(_|$)")
SCALES = ((1, 5), (0, 5), (1, 10), (0, 10), (0, 100))
PERCENT_NAME = re.compile(r"(^|_)(pct|percent|percentage|share)(_|$)|_pct$|pct_")
FUTURE_OK = re.compile(r"(due|expir|estimat|planned|scheduled|deadline|forecast|target|until|end|valid|next|renew)")
NUMBER_FIX_KINDS = ("number_as_text",)
DATE_FIX_KINDS = ("date_as_text", "mixed_date_formats")


def _typed_values(df: pd.DataFrame, names, issues: list[Issue], checker) -> dict[str, pd.Series]:
    """Each number or date column as the cleaned view will read it (floats or Timestamps), row for row."""
    fixes = {i.fix.column: i.fix for i in issues if i.fix and i.kind in NUMBER_FIX_KINDS + DATE_FIX_KINDS}
    out = {}
    for name in names:
        s = df[name]
        t = pd.api.types
        if name in fixes and checker is not None:
            v = checker.values(fixes[name].sql_expr)
            if fixes[name].kind in DATE_FIX_KINDS:
                out[name] = pd.to_datetime(v, errors="coerce")
            else:
                out[name] = pd.to_numeric(v.astype(object).map(lambda x: None if x is None or pd.isna(x) else float(x)),
                                          errors="coerce")
        elif t.is_bool_dtype(s):
            continue
        elif t.is_numeric_dtype(s):
            out[name] = s.astype(float).reset_index(drop=True)
        elif t.is_datetime64_any_dtype(s):
            out[name] = pd.to_datetime(s, errors="coerce").reset_index(drop=True)
    return out


def _label(name: str) -> str:
    return name.replace("_", " ")


def _flag(table, name, kind, plain, rows, raw_values, after="kept, flagged") -> Issue:
    shown = _examples(show_value(v) if not isinstance(v, str) else show_value(v) for v in raw_values)
    return Issue(table, name, kind, plain, rows, action="flag", flag_only=True, plain=plain,
                 samples=shown, examples=[{"before": v, "after": after} for v in shown[:3]])


def _impossible_values(table, name, vals: pd.Series, raw: pd.Series, today: date | None) -> list[Issue]:
    """At most one flag per column: values its name or its other values say can't be right."""
    raw = raw.reset_index(drop=True)
    v = vals.dropna()
    if len(v) < 5:
        return []
    label = _label(name)
    if pd.api.types.is_datetime64_any_dtype(vals):
        today = pd.Timestamp(today or date.today())
        parts, mask = [], pd.Series(False, index=vals.index)
        old = vals < pd.Timestamp(1900, 1, 1)
        if old.any():
            parts.append(f"{_n(int(old.sum()), 'row')} {'have' if old.sum() > 1 else 'has'} a {label} before 1900 "
                         f"(earliest: {show_value(vals[old].min())}).")
            mask |= old
        future = vals > today + pd.Timedelta(days=1)
        if future.any() and not FUTURE_OK.search(name) and future.sum() <= 0.1 * len(v):
            parts.append(f"{_n(int(future.sum()), 'row')} {'have' if future.sum() > 1 else 'has'} a {label} in the future "
                         f"(latest: {show_value(vals[future].max())}).")
            mask |= future
        if not parts:
            return []
        return [_flag(table, name, "impossible_value", " ".join(parts) + " Kept, but flagged.", int(mask.sum()),
                      raw[mask.fillna(False)].dropna())]
    if NEVER_NEGATIVE.search(name) and not CAN_BE_NEGATIVE.search(name):
        neg = vals < 0
        if neg.any() and neg.sum() <= 0.25 * len(v):
            n = int(neg.sum())
            return [_flag(table, name, "impossible_value",
                          f"{_n(n, 'row')} {'have' if n > 1 else 'has'} a negative {label} "
                          f"(lowest: {show_value(vals[neg].min())}). Kept, but flagged.", n, raw[neg])]
    if SCORE_NAME.search(name) and len(v) >= 20:
        for lo, hi in SCALES:
            inside = v.between(lo, hi)
            if inside.mean() >= 0.97:
                break
        else:
            return []
        if inside.all() or not ((v[inside] % 1 == 0).mean() > 0.95 or hi == 100):
            return []
        out = (vals < lo) | (vals > hi)
        n = int(out.sum())
        odd = sorted(set(vals[out].tolist()))
        return [_flag(table, name, "impossible_value",
                      f"{_n(n, 'row')} {'have' if n > 1 else 'has'} a {label} outside its {lo}–{hi} range "
                      f"({', '.join(show_value(x) for x in odd[:3])}). Kept, but flagged.", n, raw[out])]
    if PERCENT_NAME.search(name):
        bad = (vals > 100) | (vals < 0)
        if bad.any() and bad.sum() <= 0.05 * len(v):
            n = int(bad.sum())
            worst = vals[bad].max() if (vals[bad] > 100).any() else vals[bad].min()
            return [_flag(table, name, "impossible_value",
                          f"{_n(n, 'row')} {'have' if n > 1 else 'has'} a {label} outside 0–100% "
                          f"(such as {show_value(worst)}). Kept, but flagged.", n, raw[bad])]
    return []


NEAR_DUP_MAX_ROWS = 200_000
CHANCE_PAIRS = 0.05  # expected number of row pairs that would match by chance


def _near_duplicates(table, rows: pd.DataFrame, names, raw: dict[str, pd.Series]) -> list[Issue]:
    """Rows that copy an earlier row once spaces and capitals are ignored and a unique id is set aside, or
    that match an earlier row in every column but one. Exact copies are reported as duplicate_rows instead."""
    n = len(rows)
    if n < 4 or n > NEAR_DUP_MAX_ROWS or len(names) < 3:
        return []
    codes = {}
    for c in names:
        if c in raw:
            s = raw[c].loc[rows.index].map(lambda x: None if x is None else x.strip(WS).lower() or None)
            s = s.where(~s.isin(NULL_MARKERS), None)
        else:
            s = rows[c]
        codes[c] = pd.Series(pd.factorize(s, use_na_sentinel=True)[0], index=rows.index)
    frame = pd.DataFrame(codes)
    unique = {c: frame[c].nunique() for c in names}
    # The table's own id, which a re-entered row gets anew: "id", an id named after the table, or a unique first column.
    ids = [c for c in names if unique[c] >= 0.95 * n and (_looks_like_key(table, c) or c == names[0])][:1]
    rest = [c for c in names if c not in ids]
    if len(rest) < 2:
        return []
    key = frame[rest]
    # Chance that two different records agree on a column: the sum of squared value shares. Matches are only
    # called copies when the columns compared would almost never all agree by chance.
    agree = {c: float(((frame[c].value_counts() / n) ** 2).sum()) for c in rest}

    def by_chance(cols) -> float:
        return n * (n - 1) / 2 * math.prod(agree[c] for c in cols)

    copies = key.duplicated(keep="first")
    if copies.sum() > 0.05 * n or by_chance(rest) > CHANCE_PAIRS:
        copies[:] = False
    parts, flagged, pairs, differs = [], copies.copy(), [], None
    if copies.any():
        first = key.duplicated(keep=False) & ~copies
        k = int(copies.sum())
        aside = f" and {_and(ids)} {'is' if len(ids) == 1 else 'are'} set aside" if ids else ""
        parts.append(f"{_n(k, 'row')} {'look' if k > 1 else 'looks'} like a copy of an earlier row once spaces and "
                     f"capitals are ignored{aside}.")
        pairs += _pairs(key, copies, first)
    if ids and len(rest) >= 4:  # a re-entered record with one value changed: only when rows have their own id
        counts = {}
        for c in rest:
            if ID_NAME.search(c) or by_chance([o for o in rest if o != c]) > CHANCE_PAIRS:
                continue  # a different customer or order is a different record; common values match by chance
            others = key.drop(columns=c)
            m = others.duplicated(keep="first") & ~flagged
            if m.any() and m.sum() <= 0.02 * n:
                counts[c] = m
        if counts:
            differs = max(counts, key=lambda c: int(counts[c].sum()))
            m = counts[differs]
            for c in counts:
                m = m | counts[c]
            k = int(m.sum())
            parts.append(f"{_n(k, 'row')} {'match' if k > 1 else 'matches'} an earlier row in every column but one "
                         f"(most often {differs}).")
            m_first = key.drop(columns=differs).duplicated(keep=False) & ~counts[differs]
            pairs += _pairs(key.drop(columns=differs), counts[differs], m_first)
            flagged = flagged | m
    if not parts:
        return []
    column = differs or (ids[0] if ids else None)
    examples = []
    positions = {ix: i for i, ix in enumerate(rows.index)}
    for dup_ix, orig_ix in pairs[:3]:
        examples.append({"before": f"row {positions[dup_ix] + 1}: " + _row_text(rows, names, dup_ix),
                         "after": f"like row {positions[orig_ix] + 1}; kept, flagged"})
    plain = " ".join(parts) + " Kept, but flagged."
    return [Issue(table, column, "near_duplicate", plain, int(flagged.sum()), action="flag", flag_only=True,
                  plain=plain, examples=examples, samples=[e["before"] for e in examples])]


def _pairs(key: pd.DataFrame, copies: pd.Series, firsts: pd.Series) -> list[tuple]:
    """(copy's index, earlier row's index) for the first few copies."""
    tuples = key.apply(tuple, axis=1) if len(key) <= 20_000 else None
    out = []
    for ix in copies[copies].index[:3]:
        if tuples is None:
            break
        match = tuples[(tuples == tuples[ix]) & firsts]
        if len(match):
            out.append((ix, match.index[0]))
    return out


def _row_text(rows: pd.DataFrame, names, ix) -> str:
    text = " · ".join("empty" if v is None or (not isinstance(v, str) and pd.isna(v)) else show_value(v)
                      for v in rows.loc[ix, names].tolist())
    return text if len(text) <= 90 else text[:89] + "…"
