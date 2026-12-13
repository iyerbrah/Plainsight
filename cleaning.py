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

import re
import unicodedata
from dataclasses import dataclass, field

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
    action: str | None = None  # "dedupe", "drop_empty_rows" or "drop_column"; see the module notes
    examples: list[str] = field(default_factory=list)
    routine: bool = False  # the fix only sets a type: every value already reads cleanly, nothing is lost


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

    def close(self):
        self.con.close()


def detect(df: pd.DataFrame, table: str) -> list[Issue]:
    """Every problem found in one table, in column order with table-level issues first."""
    issues: list[Issue] = []
    original = ["" if c is None else str(c) for c in df.columns]
    names = clean_header(df.columns)
    if names != original:
        renames = [f"{o!r} -> {n}" for o, n in zip(original, names, strict=True) if o != n]
        issues.append(Issue(table, None, "messy_headers",
                            f"{len(renames)} column names were blank, repeated or hard to type, so they were renamed: "
                            + ", ".join(renames[:8]) + (" ..." if len(renames) > 8 else "") + ".",
                            0, examples=renames[:5]))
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
        issues.append(Issue(table, None, "empty_rows", f"{int(empty_rows.sum())} rows have no values at all.",
                            int(empty_rows.sum()), action="drop_empty_rows"))

    # Exact duplicate rows, not counting empty rows (reported above).
    full = df[~empty_rows]
    dup_mask = full.astype(object).where(full.notna(), None).duplicated(keep="first") if len(full) else pd.Series(dtype=bool)
    if dup_mask.any():
        issues.append(Issue(table, None, "duplicate_rows",
                            f"{int(dup_mask.sum())} rows are exact copies of an earlier row.",
                            int(dup_mask.sum()), action="dedupe"))
    distinct_rows = full[~dup_mask] if len(full) else full

    frame = pd.DataFrame({c: raw[c] for c in text_cols}) if text_cols else None
    checker = _Checker(frame) if frame is not None else None
    try:
        for name in names:
            issues.extend(_column_issues(table, name, df[name], cols.get(name), distinct_rows, checker, name == names[0]))
    finally:
        if checker:
            checker.close()
    return issues


def _column_issues(table, name, series, col: _Column | None, distinct_rows, checker, first: bool) -> list[Issue]:
    out: list[Issue] = []
    if col is None:  # typed column (numbers, dates, booleans)
        if series.isna().all():
            out.append(Issue(table, name, "empty_column", f"Column {name} has no values.", len(series), action="drop_column"))
        else:
            out.extend(_duplicate_ids(table, name, distinct_rows, first))
        return out
    if col.values.empty:
        out.append(Issue(table, name, "empty_column",
                         f"Column {name} has no values" + (" except null markers." if len(col.markers) else "."),
                         len(series), action="drop_column"))
        return out

    markers = col.markers
    if len(markers):
        found = sorted(set(markers))
        shown = ", ".join(repr(m) for m in found)
        expr = f"CASE WHEN {_marker_test(quote(name), found)} THEN NULL ELSE {quote(name)} END"
        validate_expr(expr, name)
        out.append(Issue(table, name, "null_markers",
                         f"{len(markers)} values in {name} are placeholders for a missing value ({shown}); "
                         "the fix makes them empty (NULL).",
                         len(markers), Fix(name, expr, "VARCHAR", 0, "null_markers"),
                         examples=_examples(repr(v) for v in col.raw.dropna() if v.strip(WS).lower() in found)))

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
        out.append(Issue(table, name, kind, detail, changed, Fix(name, expr, out_type, failed, kind),
                         examples=_examples(odd if len(odd) else col.values), routine=routine))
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
        out.append(Issue(table, name, "number_as_text", detail, changed,
                         Fix(name, expr, out_type, failed, "number_as_text"), examples=_examples(examples), routine=routine))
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
                             "answers using it need care.", minority, examples=_examples(col.values)))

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
                  failed, examples=bad)]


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
                         examples=_examples(padded.map(repr))))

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
    out.append(Issue(table, name, "case_variants", detail, affected, fix, examples=examples))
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
                  extra, examples=_examples(repeated.astype(str)))]
