"""Make the messy-file benchmark: slices of Olist made dirty on purpose, with a list of every problem added.

    python bench/make_messy.py          # everything
    python bench/make_messy.py demo     # only bench/messy/demo_shop.xlsx, the demo upload (no olist.duckdb needed)

Reads olist.duckdb read-only and writes bench/messy/*.csv plus bench/messy/manifest.yaml. The output is
the same on every run (fixed seed, every slice ordered by an md5 of its key), so the files are committed.

For each file the manifest gives the clean source query and lists each introduced problem: the column
(as cleaning.clean_header names it), the kind (as cleaning.detect names it), how many rows it touches
and which. Dropping ``inserted_rows`` from a file leaves its rows in the order of ``source_query``.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cleaning import clean_header  # noqa: E402

DB = ROOT / "olist.duckdb"
OUT = ROOT / "bench" / "messy"
SEED = 20261213
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# ---------- formatting ----------

def iso(ts) -> str | None:
    return None if pd.isna(ts) else ts.strftime("%Y-%m-%d %H:%M:%S")


def dmy_time(ts) -> str:
    return ts.strftime("%d/%m/%Y %H:%M:%S")


def dmy(ts) -> str | None:
    return None if pd.isna(ts) else ts.strftime("%d/%m/%Y")


def mdy(ts) -> str:
    return ts.strftime("%m/%d/%Y")


def day_month_name(ts) -> str:  # "05 Jan 2018", without depending on the machine's locale
    return f"{ts.day:02d} {MONTHS[ts.month - 1]} {ts.year}"


def month_name(ts) -> str:  # "Jan 2018"
    return f"{MONTHS[ts.month - 1]} {ts.year}"


def plain(v, decimals: int) -> str | None:
    return None if pd.isna(v) else f"{v:.{decimals}f}"


def us_number(v, decimals: int) -> str:  # 1,234.50
    return f"{v:,.{decimals}f}"


def br_number(v, decimals: int) -> str:  # 1.234,50
    return f"{v:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


# ---------- one messy file ----------

@dataclass
class Sheet:
    """A clean slice as text, the problems added to it, and the rows inserted into it."""

    file: str
    query: str
    data: pd.DataFrame  # every value a string or None; columns named as in the source
    rng: np.random.Generator
    headers: dict[str, str] = field(default_factory=dict)  # source column -> header written to the file
    problems: list[dict] = field(default_factory=list)
    inserts: dict[int, list[tuple]] = field(default_factory=dict)  # after base row -> [(kind, source row, overrides)]
    extra_columns: dict[str, str | None] = field(default_factory=dict)  # header -> constant value
    notes: list[str] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.data)

    def pick(self, share: float, among=None) -> np.ndarray:
        """A boolean mask over the base rows: about share of them (or of the rows in among)."""
        pool = np.arange(self.n) if among is None else np.flatnonzero(among)
        chosen = self.rng.choice(pool, size=max(1, round(len(pool) * share)), replace=False)
        mask = np.zeros(self.n, dtype=bool)
        mask[chosen] = True
        return mask

    def change(self, column: str, mask: np.ndarray, fn) -> None:
        values = self.data[column].tolist()
        for i in np.flatnonzero(mask):
            values[i] = fn(values[i], i)
        self.data[column] = pd.Series(values, dtype=object)

    def problem(self, column: str | None, kind: str, mask=None, **extra) -> None:
        self.problems.append({"column": column, "kind": kind, "mask": mask, **extra})

    def insert_after(self, i: int, kind: str, source: int | None = None, overrides: dict | None = None) -> None:
        self.inserts.setdefault(int(i), []).append((kind, source, overrides or {}))

    def build(self):
        """The final table, which of its rows were inserted, and each problem's rows in it."""
        base = self.data.to_dict("records")
        rows, origin, inserted, kinds = [], [], [], []
        for i in range(self.n):
            rows.append(base[i])
            origin.append(i)
            for kind, source, overrides in self.inserts.get(i, []):
                inserted.append(len(rows))
                kinds.append(kind)
                if kind == "empty":
                    rows.append(dict.fromkeys(self.data.columns))
                    origin.append(None)
                else:
                    rows.append({**base[source], **overrides})
                    origin.append(source)
        frame = pd.DataFrame(rows, columns=self.data.columns, dtype=object)
        for header, value in self.extra_columns.items():
            frame[header] = value
        frame = frame.rename(columns=self.headers)
        clean_names = clean_header(frame.columns)
        to_clean = dict(zip(frame.columns, clean_names, strict=True))
        problems = []
        for p in self.problems:
            entry = {"column": to_clean.get(self.headers.get(p["column"], p["column"])) if p["column"] else None,
                     "kind": p["kind"]}
            mask = p["mask"]
            if p["kind"] in ("duplicate_rows", "duplicate_ids", "empty_rows"):
                kind = {"duplicate_rows": "copy", "duplicate_ids": "new_id", "empty_rows": "empty"}[p["kind"]]
                where = [r for r, k in zip(inserted, kinds, strict=True) if k == kind]
            elif p["kind"] == "empty_column":
                where = list(range(len(frame)))
            elif mask is not None:
                where = [r for r, o in enumerate(origin) if o is not None and mask[o]]
            else:
                where = None
            if where is not None and p.get("count", True):
                entry["rows"] = len(where)
            for key in ("variant", "note", "lossy"):
                if key in p:
                    entry[key] = p[key]
            if where is not None and p.get("count", True):
                entry["row_index"] = "all" if len(where) == len(frame) else where
            problems.append(entry)
        columns = {to_clean[self.headers.get(c, c)]: c for c in self.data.columns}
        return frame, inserted, problems, columns

    def copies(self, count: int, kind: str = "copy") -> None:
        """Insert exact copies of random rows, each right after the row it copies."""
        for i in sorted(self.rng.choice(self.n, size=count, replace=False)):
            self.insert_after(i, kind, int(i))

    def empty_rows(self, count: int) -> None:
        for i in sorted(self.rng.choice(self.n, size=count, replace=False)):
            self.insert_after(i, "empty")


def as_text(v) -> str | None:
    """Clean text for a value with no special format; whole floats are integers that met a NULL on the way."""
    if v is None or pd.isna(v):
        return None
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def text_frame(df: pd.DataFrame, formats: dict) -> pd.DataFrame:
    """The source rows as clean text: formats maps a column to a function; other columns use str()."""
    out = {}
    for col in df.columns:
        fn = formats.get(col, as_text)
        out[col] = pd.Series([fn(v) for v in df[col]], dtype=object)
    return pd.DataFrame(out)


def respell(sheet: Sheet, column: str, share: float, styles) -> np.ndarray:
    """Change the capitalisation of some values; only in values common enough that the usual spelling stays the most common."""
    counts = sheet.data[column].value_counts()
    common = sheet.data[column].isin(counts[counts >= 10].index).to_numpy()
    mask = sheet.pick(share, among=common)
    sheet.change(column, mask, lambda v, i: styles[i % len(styles)](v))
    return mask


# ---------- the files ----------

def payments(con, rng) -> Sheet:
    query = """WITH picked AS (SELECT order_id FROM orders ORDER BY md5('payments' || order_id) LIMIT 1500)
SELECT p.order_id, p.payment_sequential, p.payment_type, p.payment_installments, p.payment_value
FROM order_payments p JOIN picked USING (order_id)
ORDER BY md5('payments' || p.order_id), p.payment_sequential"""
    df = con.execute(query).df()
    s = Sheet("payments.csv", query, text_frame(df, {"payment_value": lambda v: plain(v, 2)}), rng)
    s.data["payment_value"] = [f"R$ {br_number(v, 2)}" for v in df["payment_value"]]
    s.problem("payment_value", "number_as_text", np.ones(s.n, bool), variant="currency, thousands_separator, decimal_comma")
    case = respell(s, "payment_type", 0.10, [str.upper, str.title])
    s.problem("payment_type", "case_variants", case)
    pad = s.pick(0.06)
    s.change("payment_type", pad, lambda v, i: v + " " if i % 2 else " " + v)
    s.problem("payment_type", "whitespace", pad)
    return s


def orders(con, rng) -> Sheet:
    query = """SELECT order_id, customer_id, order_status, order_purchase_timestamp, order_approved_at,
       order_delivered_customer_date, order_estimated_delivery_date
FROM orders ORDER BY md5('orders' || order_id) LIMIT 3000"""
    df = con.execute(query).df()
    stamps = ("order_purchase_timestamp", "order_approved_at")
    s = Sheet("orders.csv", query, text_frame(df, dict.fromkeys(stamps, iso)), rng)
    mixed = s.pick(0.35)
    s.change("order_purchase_timestamp", mixed, lambda v, i: dmy_time(df["order_purchase_timestamp"][i]))
    s.problem("order_purchase_timestamp", "mixed_date_formats", mixed, variant="'%Y-%m-%d %H:%M:%S' and '%d/%m/%Y %H:%M:%S'")
    missing = df["order_approved_at"].isna().to_numpy()
    markers = ["null", "N/A", "-", "none"]
    s.change("order_approved_at", missing, lambda v, i: markers[i % len(markers)])
    s.problem("order_approved_at", "null_markers", missing)
    s.problem("order_approved_at", "date_as_text", None, note="needs the null markers handled before it reads as dates")
    s.data["order_delivered_customer_date"] = [dmy(v) for v in df["order_delivered_customer_date"]]
    delivered = df["order_delivered_customer_date"].notna().to_numpy()
    s.problem("order_delivered_customer_date", "date_as_text", delivered, variant="%d/%m/%Y",
              note="day precision only: compare as DATE")
    s.data["order_estimated_delivery_date"] = [mdy(v) for v in df["order_estimated_delivery_date"]]
    s.problem("order_estimated_delivery_date", "date_as_text", np.ones(s.n, bool), variant="%m/%d/%Y")
    case = respell(s, "order_status", 0.08, [str.title, str.upper])
    s.problem("order_status", "case_variants", case)
    s.copies(30)
    s.problem(None, "duplicate_rows")
    return s


def order_items(con, rng) -> Sheet:
    query = """WITH picked AS (SELECT order_id FROM orders ORDER BY md5('items' || order_id) LIMIT 1500)
SELECT i.order_id, i.order_item_id, i.product_id, i.seller_id, i.shipping_limit_date, i.price, i.freight_value
FROM order_items i JOIN picked USING (order_id)
ORDER BY md5('items' || i.order_id), i.order_item_id"""
    df = con.execute(query).df()
    s = Sheet("order_items.csv", query, text_frame(df, {"shipping_limit_date": iso, "freight_value": lambda v: plain(v, 2)}), rng)
    s.data["price"] = [f"${us_number(v, 2)}" for v in df["price"]]
    s.problem("price", "number_as_text", np.ones(s.n, bool), variant="currency, thousands_separator")
    stray = s.pick(0.025)
    words = ["free", "unknown", "see invoice", "TBD"]
    s.change("freight_value", stray, lambda v, i: words[i % len(words)])
    s.problem("freight_value", "mixed_types", stray, lossy=True, note="the true freight is lost; these rows compare as NULL")
    s.problem("freight_value", "number_as_text", None, note="numbers stored as text because of the stray words")
    s.copies(40)
    s.problem(None, "duplicate_rows")
    s.empty_rows(10)
    s.problem(None, "empty_rows")
    return s


def customers(con, rng) -> Sheet:
    query = """SELECT customer_id, customer_unique_id, customer_zip_code_prefix, customer_city, customer_state,
       customer_city AS customer_city_again
FROM customers ORDER BY md5('customers' || customer_id) LIMIT 4000"""
    df = con.execute(query).df()
    s = Sheet("customers.csv", query, text_frame(df, {}), rng)
    s.headers = {"customer_id": "Customer ID", "customer_unique_id": "customer unique id ",
                 "customer_zip_code_prefix": "Zip Code Prefix", "customer_city": "City", "customer_state": "",
                 "customer_city_again": "city"}
    s.problem(None, "messy_headers", note="blank, repeated ('City' and 'city') and spaced headers")
    styles = [str.upper, str.title]
    case = respell(s, "customer_city", 0.08, styles)
    s.problem("customer_city", "case_variants", case)
    pad = s.pick(0.05)
    s.change("customer_city", pad, lambda v, i: "  " + v if i % 2 else v + "\t")
    s.problem("customer_city", "whitespace", pad)
    state = respell(s, "customer_state", 0.08, [str.lower, str.title])
    s.problem("customer_state", "case_variants", state)
    s.notes.append("Zip code prefixes keep their leading zeros (as in the source); they are codes, not numbers.")
    return s


def products(con, rng) -> Sheet:
    query = """SELECT product_id, product_category_name, product_photos_qty, product_weight_g, product_length_cm
FROM products ORDER BY md5('products' || product_id) LIMIT 3000"""
    df = con.execute(query).df()
    s = Sheet("products.csv", query, text_frame(df, {}), rng)
    missing = df["product_category_name"].isna().to_numpy()
    markers = ["N/A", "null", "-", "none", "NA"]
    s.change("product_category_name", missing, lambda v, i: markers[i % len(markers)])
    s.problem("product_category_name", "null_markers", missing)
    heavy = (df["product_weight_g"] >= 1000).fillna(False).to_numpy()
    s.change("product_weight_g", heavy, lambda v, i: br_number(float(v), 0))
    s.problem("product_weight_g", "number_as_text", heavy, variant="thousands_separator ('.')",
              note="values under 1000 have no separator, so only the dot-as-thousands rows change")
    s.extra_columns["notes"] = None
    s.problem("notes", "empty_column")
    s.empty_rows(15)
    s.problem(None, "empty_rows")
    return s


def reviews(con, rng) -> Sheet:
    query = """SELECT review_id, order_id, review_score, review_comment_title, review_creation_date, review_answer_timestamp
FROM order_reviews
QUALIFY row_number() OVER (PARTITION BY review_id ORDER BY order_id) = 1
ORDER BY md5('reviews' || review_id) LIMIT 2500"""
    df = con.execute(query).df()
    s = Sheet("reviews.csv", query, text_frame(df, {"review_answer_timestamp": iso}), rng)
    words = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}
    stray = s.pick(0.03)
    s.change("review_score", stray, lambda v, i: words[int(v)])
    s.problem("review_score", "mixed_types", stray, lossy=True, note="scores written as words; these rows compare as NULL")
    s.problem("review_score", "number_as_text", None, note="numbers stored as text because of the words")
    missing = df["review_comment_title"].isna().to_numpy()
    marked = missing & s.pick(0.6, among=missing)  # the rest stay as blank cells
    markers = ["NA", "N/A", "null"]
    s.change("review_comment_title", marked, lambda v, i: markers[i % len(markers)])
    s.problem("review_comment_title", "null_markers", marked)
    s.data["review_creation_date"] = [day_month_name(v) for v in df["review_creation_date"]]
    s.problem("review_creation_date", "date_as_text", np.ones(s.n, bool), variant="%d %b %Y")
    # Rows that reuse another row's review id, each right after the row whose id it takes.
    for i in sorted(rng.choice(s.n, size=25, replace=False)):
        j = int((i + 1 + rng.integers(s.n - 1)) % s.n)
        s.insert_after(i, "new_id", j, {"review_id": s.data["review_id"][i]})
    s.problem("review_id", "duplicate_ids", note="rows copied from other reviews under an existing review_id")
    return s


def sellers(con, rng) -> Sheet:
    query = """SELECT seller_id, seller_zip_code_prefix, seller_city, seller_state
FROM sellers ORDER BY md5('sellers' || seller_id)"""
    df = con.execute(query).df()
    s = Sheet("sellers.csv", query, text_frame(df, {}), rng)
    pad = s.pick(0.12)
    s.change("seller_city", pad, lambda v, i: [" " + v, v + "  ", "\t" + v + " "][i % 3])
    s.problem("seller_city", "whitespace", pad)
    case = respell(s, "seller_state", 0.10, [str.lower])
    s.problem("seller_state", "case_variants", case)
    s.copies(20)
    s.problem(None, "duplicate_rows")
    return s


def seller_monthly(con, rng) -> Sheet:
    query = """SELECT seller_id, month, items, revenue, freight_share FROM (
  SELECT i.seller_id, CAST(date_trunc('month', o.order_purchase_timestamp) AS DATE) AS month, count(*) AS items,
         round(sum(i.price), 2) AS revenue,
         round(100 * sum(i.freight_value) / sum(i.price + i.freight_value), 1) AS freight_share
  FROM order_items i JOIN orders o USING (order_id)
  GROUP BY 1, 2
) ORDER BY md5('monthly' || seller_id || CAST(month AS VARCHAR)) LIMIT 3000"""
    df = con.execute(query).df()
    s = Sheet("seller_monthly.csv", query, text_frame(df, {}), rng)
    s.data["month"] = [month_name(v) for v in df["month"]]
    s.problem("month", "date_as_text", np.ones(s.n, bool), variant="%b %Y", note="first day of the month")
    s.data["revenue"] = [f"BRL {br_number(v, 2)}" for v in df["revenue"]]
    s.problem("revenue", "number_as_text", np.ones(s.n, bool), variant="currency code, thousands_separator, decimal_comma")
    s.data["freight_share"] = [f"{br_number(v, 1)}%" for v in df["freight_share"]]
    s.problem("freight_share", "number_as_text", np.ones(s.n, bool), variant="percent, decimal_comma",
              note="12,5% means 12.5 (percentage points), as in the source")
    return s


def _block_strings(dumper, value: str):
    """Write multi-line strings (the source queries) as readable YAML blocks."""
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


yaml.add_representer(str, _block_strings, Dumper=yaml.SafeDumper)

BUILDERS = [payments, orders, order_items, customers, products, reviews, sellers, seller_monthly]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(DB), read_only=True)
    files = []
    for k, builder in enumerate(BUILDERS):
        sheet = builder(con, np.random.default_rng(SEED + k))
        frame, inserted, problems, columns = sheet.build()
        path = OUT / sheet.file
        frame.to_csv(path, index=False, lineterminator="\n")
        size = path.stat().st_size
        assert size < 1_000_000, f"{sheet.file} is {size} bytes"
        entry = {"file": sheet.file, "table": path.stem, "rows": len(frame), "bytes": size,
                 "source_query": sheet.query, "columns": columns}
        if inserted:
            entry["inserted_rows"] = inserted
        if sheet.notes:
            entry["notes"] = sheet.notes
        entry["problems"] = problems
        files.append(entry)
        print(f"{sheet.file}: {len(frame)} rows, {size / 1000:.0f} KB, {len(problems)} problems")
    manifest = {
        "generator": "bench/make_messy.py",
        "seed": SEED,
        "database": "olist.duckdb",
        "read_with": "pd.read_csv(path, dtype=str, keep_default_na=False, na_values=['']) (cleaning.CSV_READ_KWARGS)",
        "how_to_check": (
            "Columns are named as cleaning.clean_header names them; 'columns' maps each to the source query's column. "
            "Kinds are cleaning.detect kinds. row_index counts data rows from 0. Drop inserted_rows to get the source "
            "rows in source_query order. Problems marked lossy replace a real value, so after the fix those cells are NULL. "
            "Columns written as text without any problem (ISO timestamps, plain numbers) come back as routine type fixes."
        ),
        "files": files,
    }
    with open(OUT / "manifest.yaml", "w") as f:
        yaml.safe_dump(manifest, f, sort_keys=False, allow_unicode=True, width=120, default_flow_style=None)


# ---------- the demo upload: a small messy shop workbook ----------

DEMO = OUT / "demo_shop.xlsx"
CITIES = ["Delhi", "Mumbai", "Bengaluru", "Chennai", "Pune", "Kolkata"]
FIRST = ["Asha", "Ravi", "Meera", "Arjun", "Priya", "Kabir", "Nisha", "Vikram", "Anil", "Sara", "Rohan", "Divya"]
LAST = ["Sharma", "Iyer", "Patel", "Khan", "Reddy", "Das", "Nair", "Gupta", "Singh", "Menon"]


def demo_shop(path: Path = DEMO) -> Path:
    """bench/messy/demo_shop.xlsx: two sheets that join on customer_id, messy the way a real export is.

    orders (180 rows, under a title row): order dates in three text formats, plus real date cells and bare
    Excel day numbers, cities in mixed case with stray
    spaces, prices with rupee signs and thousands separators, one units_sold of -5, and one order entered
    twice under a new order_id. customers (60 rows): one rating of 7 on a 1-5 scale.
    """
    import datetime as dt

    import openpyxl

    rng = np.random.default_rng(SEED)
    book = openpyxl.Workbook()
    orders = book.active
    orders.title = "orders"
    orders.append(["Demo Shop: orders export, Jan to Nov 2026"])
    orders.append([])
    orders.append(["Order ID", "Customer ID", "Order Date", "City", "Units Sold", "Price"])
    customers = [f"C{i:03d}" for i in range(1, 61)]
    home = {c: CITIES[int(rng.integers(len(CITIES)))] for c in customers}
    rows = []
    for i in range(179):
        day = dt.date(2026, 1, 1) + dt.timedelta(days=int(rng.integers(0, 330)))
        style = i % 3
        when = day.isoformat() if style == 0 else day.strftime("%d/%m/%Y") if style == 1 else (
            f"{day.day} {MONTHS[day.month - 1]} {day.year}")
        if i % 20 == 7:
            when = (day - dt.date(1899, 12, 30)).days  # an Excel day number in a cell not formatted as a date
        elif i % 20 == 13:
            when = dt.datetime(day.year, day.month, day.day)  # a real date cell
        customer = customers[int(rng.integers(len(customers)))]
        city = home[customer]
        spelling = rng.random()
        city = city.upper() if spelling < 0.1 else city.lower() + " " if spelling < 0.2 else city
        units = int(rng.integers(1, 13))
        rupees = int(rng.integers(2, 120)) * 50
        price = f"₹{rupees:,}" if rng.random() < 0.6 else rupees
        rows.append([1001 + i, customer, when, city, units, price])
    rows[41][4] = -5  # a return typed as a sale
    copy = list(rows[17])
    copy[0] = 1001 + len(rows)
    copy[3] = copy[3].strip().lower() + " " if isinstance(copy[3], str) else copy[3]
    rows.append(copy)  # the same order entered twice, under a new id
    for r in rows:
        orders.append(r)
    sheet = book.create_sheet("customers")
    sheet.append(["customer_id", "name", "city", "signup_date", "rating"])
    for c in customers:
        name = f"{FIRST[int(rng.integers(len(FIRST)))]} {LAST[int(rng.integers(len(LAST)))]}"
        signup = dt.datetime(2025, 1, 1) + dt.timedelta(days=int(rng.integers(0, 330)))
        rating = int(rng.choice([3, 4, 4, 5, 5, 2, 1]))
        sheet.append([c, name, home[c], signup, rating])
    sheet.cell(row=1 + 23, column=5, value=7)  # a 1-5 rating of 7
    stamp = dt.datetime(2026, 12, 1)
    book.properties.created = book.properties.modified = stamp
    book.save(path)
    return path


if __name__ == "__main__":
    if sys.argv[1:] == ["demo"]:
        print(demo_shop())
    else:
        main()
        print(demo_shop())
