"""The data the agent works on: uploaded files, each turned into its own small DuckDB database.

An upload of CSV, TSV, Parquet, SQLite or DuckDB files becomes one folder in the state directory:

    sources/<id>/data.duckdb    raw_<table> as loaded, and a view <table> over each, with any
                                cleaning fixes the user approved (cleaning.py)

The agent only ever opens data.duckdb read-only, with external access off (engine.connect), so it
can't change the data or read anything else. Uploads are deleted after UPLOAD_TTL_S.

Olist, the benchmark data, is the built-in example: the same kind of read-only DuckDB file, with
its hand-written notes (schema.md).
"""
import csv
import dataclasses
import io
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
              ".sqlite": "sqlite", ".sqlite3": "sqlite", ".db": "sqlite", ".duckdb": "duckdb"}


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
        for encoding in ("utf-8-sig", "latin-1"):
            try:
                df = pd.read_csv(io.BytesIO(data), sep=sep, encoding=encoding, low_memory=False,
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
    raise UploadError(f"{filename}: unsupported file type.")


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
                    raise UploadError(f"{filename}: upload CSV, TSV, Parquet, SQLite or DuckDB files.")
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
                tables.append({"name": t, "rows": len(raw), "columns": list(df.columns), "file": hint})
        finally:
            con.close()
        if not tables:
            raise UploadError("No tables with columns found in those files.")
        source_name = name or ", ".join(t["file"] for t in tables)[:120]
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
    approved = [a for a in dict.fromkeys(approved) if a in by_id and (by_id[a].get("fix") or by_id[a].get("action"))]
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
