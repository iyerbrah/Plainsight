"""The data the agent works on: uploaded files, each turned into its own small DuckDB database.

An upload of CSV, TSV, Excel, JSON, Parquet, SQLite or DuckDB files becomes one folder in the state directory:

    sources/<id>/data.duckdb    raw_<table> as loaded, and a view <table> over each, with any
                                cleaning fixes the user approved (cleaning.py)

The agent only ever opens data.duckdb read-only, with external access off (engine.connect), so it
can't change the data or read anything else. Uploads are deleted after UPLOAD_TTL_S.

Olist, the benchmark data, is the built-in example: the same kind of read-only DuckDB file, with
its hand-written notes (schema.md).
"""
import csv
import dataclasses
import datetime
import io
import json
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import pandas as pd

import engine
from store import Store, state_dir

EXAMPLE_ID = "olist"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_FILES = 15
MAX_COLUMNS = 50
UPLOAD_TTL_S = 24 * 3600
EXTENSIONS = {".csv": "csv", ".tsv": "csv", ".txt": "csv", ".parquet": "parquet",
              ".sqlite": "sqlite", ".sqlite3": "sqlite", ".db": "sqlite", ".duckdb": "duckdb",
              ".xlsx": "excel", ".xlsm": "excel", ".json": "json", ".jsonl": "json", ".ndjson": "json"}
FILE_TYPES = "CSV, TSV, Excel (.xlsx), JSON, Parquet, SQLite or DuckDB"


class UploadError(ValueError):
    """Something the user can fix: shown to them as is."""


@dataclass
class Source:
    id: str
    name: str
    path: Path
    notes: str
    tables: list[dict]
    example: bool = False
    issues: list[dict] = field(default_factory=list)
    approved: list[str] = field(default_factory=list)
    dedupe: list[str] = field(default_factory=list)
    expires: float | None = None

    @property
    def hidden(self) -> bool:
        """Questions on someone's own upload are not shown on the public /ops page."""
        return not self.example

    def connect(self):
        return engine.connect(self.path)

    def table_names(self) -> list[str]:
        return [t["name"] for t in self.tables]


def example_source() -> Source:
    con = engine.connect()
    try:
        tables = [{"name": t, "rows": n, "columns": cols} for t, n, cols in con.execute(
            """SELECT t.table_name, t.estimated_size,
                      (SELECT list(column_name ORDER BY ordinal_position) FROM information_schema.columns c
                       WHERE c.table_name = t.table_name)
               FROM duckdb_tables() t ORDER BY t.table_name""").fetchall()]
    finally:
        con.close()
    notes = Path("schema.md").read_text(encoding="utf-8")
    return Source(EXAMPLE_ID, "Olist marketplace (example)", Path(engine.DB_PATH), notes, tables, example=True)


def get(store: Store, source_id: str) -> Source | None:
    if source_id == EXAMPLE_ID:
        return example_source()
    row = store.get_source(source_id)
    if not row:
        return None
    meta = row["meta"]
    path = state_dir() / "sources" / source_id / "data.duckdb"
    if not path.exists() or (row["expires"] and row["expires"] < time.time()):
        return None
    return Source(source_id, row["name"], path, row["notes"], meta["tables"], issues=meta.get("issues", []),
                  approved=meta.get("approved", []), dedupe=meta.get("dedupe", []), expires=row["expires"])


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
def table_name(filename: str, taken: set[str]) -> str:
    stem = Path(filename).stem.lower()
    name = re.sub(r"[^a-z0-9]+", "_", stem).strip("_") or "table"
    if name[0].isdigit():
        name = "t_" + name
    base, n = name, 2
    while name in taken or name.startswith("raw_"):
        name = f"{base}_{n}"
        n += 1
    taken.add(name)
    return name


def _read_file(kind: str, filename: str, data: bytes, tmp: Path) -> list[tuple[str, pd.DataFrame]]:
    """[(table name hint, DataFrame)] for one uploaded file. Types are inferred; messy columns stay text."""
    import cleaning

    if kind == "csv":
        # Every value stays text exactly as written (cleaning.CSV_READ_KWARGS), and only truly empty cells
        # become NULL, so "N/A", leading zeros and "R$ 1.234,50" reach cleaning.detect(). Clean columns come
        # back as routine type fixes, applied on upload; dates wait for the user, since "05/01/2018" can be
        # January or May.
        text = data[:65536].decode("utf-8", errors="replace")
        try:
            sep = csv.Sniffer().sniff(text, delimiters=",;\t|").delimiter
        except csv.Error:
            sep = "\t" if filename.lower().endswith(".tsv") else ","
        # Title lines above the header ("Sales report, March") are skipped, as in a spreadsheet.
        lines = text.lstrip("\ufeff").splitlines()[:20]
        skip = header_row(list(csv.reader(lines, delimiter=sep))) if lines else 0
        for encoding in ("utf-8-sig", "latin-1"):
            try:
                df = pd.read_csv(io.BytesIO(data), sep=sep, encoding=encoding, low_memory=False, skiprows=skip,
                                 **cleaning.CSV_READ_KWARGS)
                break
            except UnicodeDecodeError:
                continue
        return [(filename, df)]
    if kind == "parquet":
        path = tmp / "upload.parquet"
        path.write_bytes(data)
        con = duckdb.connect()
        try:
            return [(filename, con.execute("SELECT * FROM read_parquet(?)", [str(path)]).df())]
        finally:
            con.close()
    if kind == "sqlite":
        path = tmp / "upload.sqlite"
        path.write_bytes(data)
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                               "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return [(n, pd.read_sql_query(f'SELECT * FROM "{n.replace(chr(34), "")}"', con)) for n in names]
        except sqlite3.DatabaseError as e:
            raise UploadError(f"{filename} isn't a readable SQLite database.") from e
        finally:
            con.close()
    if kind == "duckdb":
        path = tmp / "upload.duckdb"
        path.write_bytes(data)
        try:
            con = duckdb.connect(str(path), read_only=True, config={"enable_external_access": False})
        except duckdb.Error as e:
            raise UploadError(f"{filename} isn't a readable DuckDB database.") from e
        try:
            names = [r[0] for r in con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE NOT temporary ORDER BY table_name").fetchall()]
            return [(n, con.execute(f'SELECT * FROM "{n.replace(chr(34), "")}"').df()) for n in names]
        finally:
            con.close()
    if kind == "excel":
        return _read_excel(filename, data)
    if kind == "json":
        return _read_json(filename, data)
    raise UploadError(f"{filename}: unsupported file type.")


def _text(v) -> str | None:
    """One spreadsheet or JSON value as the text a CSV would hold: dates as 2026-01-03, 12.0 as 12."""
    if v is None or (isinstance(v, float) and v != v):
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d") if v.time() == datetime.time(0) else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    text = str(v)
    return text if text.strip() else (None if text == "" else text)


DATE_HEADER = re.compile(r"date|day|time|_at$|_on$|^when|dob|birth|signup|joined|created|updated|month")
EXCEL_SERIALS = (20_000, 80_000)  # Excel day numbers for 1954 to 2119


def header_row(rows: list[list]) -> int:
    """Where the header is, skipping titles and notes above it ("Sales report: March"): leading rows that are
    empty or fill at most half as many cells as a typical row of the first 20. A header with a blank name or
    two still counts as the header."""
    filled = [sum(v is not None and str(v).strip() != "" for v in r) for r in rows[:20]]
    counts = [f for f in filled if f]
    if not counts or max(counts) < 2:
        return 0
    typical = max(set(counts), key=lambda f: (counts.count(f), f))
    return next((i for i, f in enumerate(filled) if f and not (f < typical and f <= max(1, typical // 2))), 0)


def _serials_to_dates(body: list[list], j: int):
    """A date column whose cells weren't formatted as dates holds Excel day numbers (46025 = 2 Jan 2026)."""
    from openpyxl.utils.datetime import from_excel

    numbers = [r[j] for r in body if isinstance(r[j], (int, float)) and not isinstance(r[j], bool)]
    if not numbers or sum(EXCEL_SERIALS[0] <= n <= EXCEL_SERIALS[1] for n in numbers) < 0.8 * len(numbers):
        return
    for r in body:
        v = r[j]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and EXCEL_SERIALS[0] <= v <= EXCEL_SERIALS[1]:
            r[j] = from_excel(v)


def _read_excel(filename: str, data: bytes) -> list[tuple[str, pd.DataFrame]]:
    """Each sheet with data becomes a table "<file>_<sheet>". Every value is read as text, the way a CSV is,
    so cleaning sees what the cells show. Title rows above the header are skipped."""
    import openpyxl

    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        raise UploadError(f"{filename} isn't a readable Excel file.") from e
    stem = Path(filename).stem
    out = []
    try:
        for sheet in book.worksheets:
            rows = [[None if _text(v) is None else v for v in row] for row in sheet.iter_rows(values_only=True)]
            while rows and not any(v is not None for v in rows[-1]):
                rows.pop()
            if not rows:
                continue
            width = max(max((i + 1 for i, v in enumerate(r) if v is not None), default=0) for r in rows)
            rows = [(list(r) + [None] * width)[:width] for r in rows]
            start = header_row([[_text(v) for v in r] for r in rows[:20]])
            header = [_text(h) or "" for h in rows[start]]
            body = rows[start + 1:]
            for j, name in enumerate(header):
                if DATE_HEADER.search(name.lower()):
                    _serials_to_dates(body, j)
            df = pd.DataFrame([[_text(v) for v in r] for r in body], columns=header, dtype=object)
            out.append((sheet.title, df))
    finally:
        book.close()
    if not out:
        raise UploadError(f"{filename} has no sheets with data.")
    if len(out) == 1:
        return [(filename, out[0][1])]
    # "<file>_<sheet>"; the · label is what the page shows under "From".
    return [(re.sub(r"[./\\]", "_", f"{stem}_{title}") + f"\x00{filename} · {title}", df) for title, df in out]


def _flatten(record) -> dict:
    """One level of nesting becomes columns ({"a": {"b": 1}} -> a_b); anything deeper stays as JSON text."""
    if not isinstance(record, dict):
        return {"value": record}
    flat = {}
    for k, v in record.items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                flat[f"{k}_{k2}"] = v2
        else:
            flat[str(k)] = v
    return flat


def _frame(records: list) -> pd.DataFrame:
    df = pd.DataFrame([_flatten(r) for r in records], dtype=object)
    for col in df.columns:
        df[col] = df[col].map(_text)
    return df


def _read_json(filename: str, data: bytes) -> list[tuple[str, pd.DataFrame]]:
    """A list of records; {"name": [records], ...} with one table per name; or JSON Lines, one record a line."""
    text = data.decode("utf-8-sig", errors="replace")
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        try:
            doc = [json.loads(line) for line in text.splitlines() if line.strip()]
        except json.JSONDecodeError as e:
            raise UploadError(f"{filename} isn't valid JSON or JSON Lines (line {e.lineno}: {e.msg}).") from e
    if isinstance(doc, list):
        if not doc:
            raise UploadError(f"{filename} holds an empty list.")
        return [(filename, _frame(doc))]
    if isinstance(doc, dict):
        lists = {k: v for k, v in doc.items() if isinstance(v, list) and v and all(isinstance(r, dict) for r in v)}
        if lists:
            stem = Path(filename).stem
            return [(re.sub(r"[./\\]", "_", f"{stem}_{k}") + f"\x00{filename} · {k}", _frame(v)) for k, v in lists.items()]
        return [(filename, _frame([doc]))]
    raise UploadError(f"{filename} should hold a list of records, like [{{\"id\": 1, \"city\": \"Delhi\"}}].")


def ingest(store: Store, files: list[tuple[str, bytes]], name: str | None = None, now: float | None = None) -> Source:
    """Turn uploaded files into a new source, detect what needs cleaning, and save it."""
    import cleaning

    now = now or time.time()
    if not files:
        raise UploadError("Choose at least one file.")
    if len(files) > MAX_FILES:
        raise UploadError(f"Upload at most {MAX_FILES} files at a time.")
    if sum(len(d) for _, d in files) > MAX_UPLOAD_BYTES:
        raise UploadError("Files can add up to 20 MB at most.")

    source_id = secrets.token_urlsafe(9)
    folder = state_dir() / "sources" / source_id
    folder.mkdir(parents=True)
    try:
        frames: list[tuple[str, pd.DataFrame]] = []
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            for filename, data in files:
                kind = EXTENSIONS.get(Path(filename).suffix.lower())
                if not kind:
                    if Path(filename).suffix.lower() == ".xls":
                        raise UploadError(f"{filename} is an old-style Excel file. Save it as .xlsx and upload that.")
                    raise UploadError(f"{filename}: upload {FILE_TYPES} files.")
                if not data:
                    raise UploadError(f"{filename} is empty.")
                try:
                    frames += _read_file(kind, filename, data, Path(tmp))
                except (UploadError, MemoryError):
                    raise
                except Exception as e:
                    raise UploadError(f"Couldn't read {filename}: {str(e).splitlines()[0][:200]}") from e
        if not frames:
            raise UploadError("No tables found in those files.")

        taken: set[str] = set()
        tables, issues = [], []
        con = duckdb.connect(str(folder / "data.duckdb"))
        try:
            for hint, df in frames:
                if df.shape[1] > MAX_COLUMNS:
                    raise UploadError(f"{hint} has {df.shape[1]} columns; the limit is {MAX_COLUMNS}.")
                if df.shape[1] == 0:
                    continue
                hint, _, label = hint.partition("\x00")  # a sheet or JSON key: table name hint, then its label
                t = table_name(hint, taken)
                original = [str(c) for c in df.columns]
                df.columns = cleaning.clean_header(original)
                # A column holding several Python types (SQLite allows that) is stored as text, so the
                # cleaning fixes, which are written over text, apply to it.
                for col in df.select_dtypes(include="object", exclude="str").columns:
                    if df[col].dropna().map(type).nunique() > 1:
                        df[col] = df[col].map(lambda v: v if v is None or pd.isna(v) else str(v))
                con.register("upload_df", df)
                con.execute(f'CREATE TABLE "raw_{t}" AS SELECT * FROM upload_df')
                con.unregister("upload_df")
                raw = con.execute(f'SELECT * FROM "raw_{t}"').df()
                found = cleaning.detect(raw.set_axis(original, axis=1), t)  # reports renamed headers too
                for i, issue in enumerate(found):
                    issues.append(dataclasses.asdict(issue) | {"id": f"{t}:{i}"})
                con.execute(f'CREATE VIEW "{t}" AS SELECT * FROM "raw_{t}"')
                tables.append({"name": t, "rows": len(raw), "columns": list(df.columns), "file": label or hint})
        finally:
            con.close()
        if not tables:
            raise UploadError("No tables with columns found in those files.")
        source_name = name or ", ".join(dict.fromkeys(t["file"].split(" · ")[0] for t in tables))[:120]
        meta = {"tables": tables, "issues": issues, "approved": [], "dedupe": []}
        store.save_source(source_id, source_name, meta, expires=now + UPLOAD_TTL_S)
        # Plain type conversions lose nothing (every value already reads cleanly), so they're applied
        # straight away; the user can still untick them. Everything else waits for their approval.
        routine = [i["id"] for i in issues if i.get("routine") and i.get("fix")]
        src = get(store, source_id)
        if routine:
            src = apply_fixes(store, src, routine)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        store.delete_source(source_id)
        raise
    return src


def apply_fixes(store: Store, source: Source, approved: list[str]) -> Source:
    """Rebuild each table's view with the approved fixes and actions. The raw tables never change.

    An approved issue either carries a Fix (one expression on its column) or an action: "dedupe" drops
    exact duplicate rows, "drop_empty_rows" drops rows with every column empty, "drop_column" leaves
    an empty column out of the view.
    """
    import cleaning

    if source.example:
        raise UploadError("The example data is already clean.")
    by_id = {i["id"]: i for i in source.issues}
    approved = [a for a in dict.fromkeys(approved) if a in by_id and not by_id[a].get("flag_only")
                and (by_id[a].get("fix") or by_id[a].get("action"))]
    dedupe = []
    con = duckdb.connect(str(source.path))
    try:
        for table in source.tables:
            t = table["name"]
            mine = [by_id[a] for a in approved if by_id[a]["table"] == t]
            fixes = [cleaning.Fix(**i["fix"]) for i in mine if i.get("fix")]
            actions = {i.get("action") for i in mine}
            dropped = {i["column"] for i in mine if i.get("action") == "drop_column"}
            raw_columns = table.setdefault("raw_columns", list(table["columns"]))
            columns = [c for c in raw_columns if c not in dropped] or raw_columns
            fixes = [f for f in fixes if f.column in columns]
            if "dedupe" in actions:
                dedupe.append(t)
            con.execute(cleaning.build_view_sql(t, columns, fixes, "dedupe" in actions,
                                                drop_empty_rows="drop_empty_rows" in actions))
            table["columns"] = columns  # what the agent sees: the view's columns
            table["rows"] = con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
    finally:
        con.close()
    meta = {"tables": source.tables, "issues": source.issues, "approved": approved, "dedupe": dedupe}
    store.update_source(source.id, meta=meta)
    return get(store, source.id)


def cleanup(store: Store, now: float | None = None):
    """Delete uploads older than a day."""
    for source_id in store.expired_sources(now):
        shutil.rmtree(state_dir() / "sources" / source_id, ignore_errors=True)
        store.delete_source(source_id)
