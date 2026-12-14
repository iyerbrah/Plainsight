"""
The website around the agent.

  GET  /                        the Ask page (?source=<id> for an upload; the Olist example by default)
  POST /api/runs                a question in; the agent's steps streamed back as NDJSON, one event a line
  GET  /r/<id>                  a finished run: its answer, steps and charts, shareable; follow-ups go on from it
  GET  /r/<id>/<query>.csv      one query's result as CSV, re-run from the stored SQL
  GET  /upload                  upload files
  POST /api/sources             the files in; a new source out
  GET  /sources/<id>            review the cleaning fixes and edit the notes
  POST /api/sources/<id>/fixes, /api/sources/<id>/draft-notes, PUT /api/sources/<id>/notes
  POST /api/runs/<id>/correction   a correction in; a proposed edit to the notes out
  POST /api/sources/<id>/first-look   3-5 insight cards streamed as NDJSON (cached per source); GET: the cache
  GET  /ops                     every run's tokens, cost, latency and outcome
  GET  /scorecard               the benchmark results
  GET  /healthz                 liveness, and the model serving

Run locally, from the project folder:  .venv/bin/uvicorn web.main:app --reload --port 8100
"""
import io
import json
import logging
import os
import queue
import re
import secrets
import threading
import time
from functools import lru_cache
from pathlib import Path

import duckdb
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

import agent
import engine
import firstlook
import models
import profiler
import sources
from limits import Limiter
from store import Store
from web import scores

log = logging.getLogger("plainsight")
HERE = Path(__file__).parent
MAX_QUESTION_CHARS = 300
MAX_NOTES_CHARS = 30_000
# The single-call baseline (engine.py) was benchmarked on this model; the Scorecard leads with it.
BASELINE_MODEL = "gpt-5.4-mini"

EXAMPLES = [
    "Why did the number of orders jump in November 2017?",
    "Which 5 categories have the highest revenue?",
    "What share of delivered orders arrived late, by month in 2018?",
    "Do late deliveries get worse reviews?",
    "What is the profit margin for each category?",
]

# No auto-generated /docs or /openapi.json: a public demo doesn't need an API browser.
app = FastAPI(title="Plainsight", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["pct"] = lambda x, digits=0: f"{x * 100:.{digits}f}%"
templates.env.filters["model_name"] = scores.model_name
templates.env.filters["usd"] = lambda x: "–" if x is None else "$0" if not x else f"${x:.2g}" if x < 0.01 else f"${x:,.3f}"
templates.env.filters["when"] = lambda t: time.strftime("%d %b %H:%M", time.gmtime(t)) + " UTC"
# The public address, for link previews: Open Graph needs absolute URLs.
templates.env.globals["site_url"] = os.environ.get("SITE_URL", "https://plainsight.ramiyer.tech").rstrip("/")
# Changes whenever a CSS or JS file does, so browsers fetch the new one after a deploy.
templates.env.globals["asset_version"] = str(max(int(p.stat().st_mtime) for p in (HERE / "static").iterdir()))

store = Store()
limiter = Limiter(store)


def visitor(request: Request) -> str:
    """The visitor's address. nginx overwrites X-Real-IP with the real one, so it can't be faked."""
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def normalise(question: str) -> str:
    return re.sub(r"\s+", " ", question).strip()


def format_value(value) -> str:
    """One number or word, the way the big answer shows it."""
    value = value.item() if hasattr(value, "item") else value  # numpy number -> plain Python
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")  # 8.10 -> 8.1, 12.00 -> 12
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def safe_json(value) -> str:
    """JSON to put inside a <script> tag: "<" is escaped so user text can't close the tag."""
    return json.dumps(value, default=str).replace("<", "\\u003c")


def get_source(source_id: str | None):
    sources.cleanup(store)
    return sources.get(store, source_id or sources.EXAMPLE_ID)


def limit_message(hit: str) -> str:
    if hit == "hour":
        return "You've asked a lot of questions this hour. Please try again later."
    return "The site has spent its budget for today. Please come back tomorrow."


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def scorecard_data():
    """The benchmark results only change with a deploy, so read them once."""
    runs, main_model, ladders = scores.load_runs(preferred=BASELINE_MODEL)
    agent_runs = scores.load_agent_runs()
    return runs, main_model, ladders, scores.headline(runs, main_model) if runs else None, agent_runs


def benchmarked_model():
    return scores.benchmarked_agent_model(scorecard_data()[4])


# HEAD as well as GET everywhere a page or check lives, for uptime monitors.
@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    """The app is up and can open its database. No model call."""
    con = engine.connect()
    try:
        con.execute("SELECT 1").fetchone()
    finally:
        con.close()
    return {"status": "ok", "model": models.MODEL, "pinned_model": models.PINNED_MODEL,
            "benchmarked_model": benchmarked_model()}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index(request: Request, source: str | None = None):
    src = get_source(source)
    if src is None:
        return templates.TemplateResponse(request, "gone.html", {"what": "upload"}, status_code=404)
    return templates.TemplateResponse(request, "index.html", {
        "active": "ask",
        "source": src,
        "examples": EXAMPLES if src.example else [],
        "model": models.MODEL,
        "left": limiter.left(visitor(request)),
        "per_hour": limiter.per_hour,
        "max_chars": MAX_QUESTION_CHARS,
    })


@app.api_route("/r/{run_id}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def show_run(request: Request, run_id: str):
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404)
    chain = run_chain(run, limit=8)
    src = get_source(run["source_id"])
    return templates.TemplateResponse(request, "run.html", {
        "active": "ask",
        "run": run,
        "runs_json": safe_json([r["events"] for r in chain]),
        "source": src,
        "source_id": run["source_id"],
        "model": models.MODEL,
        "left": limiter.left(visitor(request)),
        "max_chars": MAX_QUESTION_CHARS,
    })


@app.api_route("/upload", methods=["GET", "HEAD"], response_class=HTMLResponse)
def upload_page(request: Request):
    return templates.TemplateResponse(request, "upload.html", {
        "active": "upload", "max_mb": sources.MAX_UPLOAD_BYTES // (1024 * 1024), "max_files": sources.MAX_FILES,
    })


@app.api_route("/sources/{source_id}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def source_page(request: Request, source_id: str):
    src = get_source(source_id)
    if src is None or src.example:
        return templates.TemplateResponse(request, "gone.html", {"what": "upload"}, status_code=404)
    return templates.TemplateResponse(request, "source.html", {
        "active": "upload", "source": src, "max_notes": MAX_NOTES_CHARS,
        "issues_json": safe_json(src.issues), "preview_rows": PREVIEW_ROWS,
    })


@app.api_route("/ops", methods=["GET", "HEAD"], response_class=HTMLResponse)
def ops(request: Request):
    return templates.TemplateResponse(request, "ops.html", {
        "active": "ops",
        "runs": store.recent_runs(100),
        "days": store.daily_totals(14),
        "model": models.MODEL,
        "cap": limiter.daily_usd,
        "spent": store.spent_today(),
        "prices_as_of": models.PRICES_AS_OF,
    })


@app.api_route("/scorecard", methods=["GET", "HEAD"], response_class=HTMLResponse)
def scorecard(request: Request, run: str | None = None):
    runs, main_model, ladders, headline, agent_runs = scorecard_data()
    chosen = next((r for r in runs if r["key"] == run), runs[0] if runs else None)
    return templates.TemplateResponse(request, "scorecard.html", {
        "active": "scorecard",
        "runs": runs,
        "main_model": main_model,
        "headline": headline,
        "ladders": ladders,
        "chosen": chosen,
        "model": models.MODEL,
        "agent": agent_runs,
        "benchmarked_model": benchmarked_model(),
    })


# ---------------------------------------------------------------------------
# Asking: the agent's steps, streamed
# ---------------------------------------------------------------------------
class RunRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    source_id: str = Field(default=sources.EXAMPLE_ID, max_length=40)
    parent_id: str | None = Field(default=None, max_length=40)


def run_chain(run: dict, limit: int) -> list[dict]:
    """This run and the ones it followed up on, oldest first."""
    chain = [run]
    while chain[0].get("parent_id") and len(chain) < limit:
        parent = store.get_run(chain[0]["parent_id"])
        if parent is None:
            break
        chain.insert(0, parent)
    return chain


def history_for(parent: dict) -> list[dict]:
    turns = []
    for r in run_chain(parent, limit=4):
        answer = next((e for e in r["events"] if e["type"] == "answer"), None)
        clarify = next((e for e in r["events"] if e["type"] == "clarify"), None)
        turn = {"question": r["question"]}
        if answer:
            turn["summary"] = answer.get("summary", "")
            turn["title"] = answer.get("title", "")
            turn["python"] = [{"title": e.get("title"), "code": e.get("code"),
                               "result": {"columns": (e.get("result") or {}).get("columns"),
                                          "rows": (e.get("result") or {}).get("rows", [])[:8]}}
                              for e in r["events"] if e["type"] == "python" and not e.get("error")]
            qid = answer.get("answer_query_id")
            query = next((e for e in r["events"] if e["type"] == "query" and e.get("id") == qid), None)
            if query:
                turn["sql"] = query["sql"]
                turn["preview"] = [query["columns"], *query.get("rows", [])[:5]]
        elif clarify:
            turn["summary"] = f"I asked: {clarify['question']} Options: {', '.join(clarify['options'])}"
        turns.append(turn)
    return turns


def ndjson(event: dict) -> bytes:
    return (json.dumps(event, default=str) + "\n").encode()


STREAM_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-store"}


@app.post("/api/runs")
def start_run(body: RunRequest, request: Request):
    src = get_source(body.source_id)
    if src is None:
        return error(404, "That upload has expired or doesn't exist. Please upload the files again.")
    parent = store.get_run(body.parent_id) if body.parent_id else None
    if body.parent_id and (parent is None or parent["source_id"] != src.id):
        return error(404, "The conversation this follows on from wasn't found.")
    question = normalise(body.question)
    who = visitor(request)

    # The same first question on the example data is answered from the stored run, with no model call.
    cache_key = f"{src.id}|{question.lower()}" if src.example and parent is None else None
    cached = store.cached_run(cache_key) if cache_key else None
    if cached:
        def replay():
            for event in cached["events"]:
                yield ndjson(event | ({"cached": True, "run_id": cached["id"]} if event["type"] == "start" else {}))
            yield ndjson({"type": "left", "left": limiter.left(who)})
        return StreamingResponse(replay(), media_type="application/x-ndjson", headers=STREAM_HEADERS)

    hit = limiter.take(who)
    if hit:
        return error(429, limit_message(hit))

    events: queue.Queue = queue.Queue()
    run_id = secrets.token_urlsafe(9)
    history = history_for(parent) if parent else None

    def work():
        created = time.time()
        try:
            result = agent.run_agent(question, src, history=history, emit=events.put, run_id=run_id, stream=True)
            store.save_run({
                "id": run_id, "created": created, "source_id": src.id, "parent_id": body.parent_id,
                "question": question, "cache_key": cache_key, "hidden": int(src.hidden), "model": result["model"],
                "status": result["status"], "steps": result["steps"], "input_tokens": result["input_tokens"],
                "cached_tokens": result["cached_tokens"], "output_tokens": result["output_tokens"],
                "cost_usd": result["cost_usd"], "latency_ms": result["latency_ms"], "grounded": result["grounded"],
                "claims": result["claims"], "events": result["events"],
            })
        except Exception:
            log.exception("Run %s failed", run_id)
            events.put({"type": "error", "message": "Something went wrong on our side. Please try again."})
        finally:
            events.put(None)

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                event = events.get(timeout=20)
            except queue.Empty:
                yield ndjson({"type": "ping"})  # keeps proxies from closing a quiet connection
                continue
            if event is None:
                break
            yield ndjson(event)
        yield ndjson({"type": "left", "left": limiter.left(who)})

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers=STREAM_HEADERS)


@app.get("/r/{run_id}/{query_id}.csv")
def export_csv(run_id: str, query_id: str):
    run = store.get_run(run_id)
    query = next((e for e in (run or {}).get("events", []) if e["type"] == "query" and e.get("id") == query_id), None)
    if run is None or query is None or query.get("error"):
        raise HTTPException(404)
    src = get_source(run["source_id"])
    if src is None:
        return error(410, "The upload this came from has expired.")
    engine.check(query["sql"])
    con = src.connect()
    try:
        df = engine.run(query["sql"], con=con)
    finally:
        con.close()
    buffer = io.StringIO()
    df.to_csv(buffer, index=False)
    return Response(buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="plainsight-{run_id}-{query_id}.csv"'})


# ---------------------------------------------------------------------------
# Uploads, cleaning and notes
# ---------------------------------------------------------------------------
@app.post("/api/sources")
async def upload(request: Request, files: list[UploadFile] = File(...)):  # noqa: B008 (FastAPI's own pattern)
    hit = limiter.take(visitor(request))
    if hit:
        return error(429, limit_message(hit))
    payload, total = [], 0
    for f in files[: sources.MAX_FILES + 1]:
        data = await f.read(sources.MAX_UPLOAD_BYTES + 1 - total)
        total += len(data)
        if total > sources.MAX_UPLOAD_BYTES:
            return error(413, "Files can add up to 20 MB at most.")
        payload.append((f.filename or "upload.csv", data))
    try:
        src = sources.ingest(store, payload)
    except sources.UploadError as e:
        return error(400, str(e))
    except Exception:
        log.exception("Upload failed")
        return error(400, "Couldn't read those files. Check they're CSV, Excel, JSON, Parquet, SQLite or DuckDB.")
    return {"id": src.id, "url": f"/sources/{src.id}"}


class FixesRequest(BaseModel):
    approved: list[str] = Field(default_factory=list, max_length=500)


@app.post("/api/sources/{source_id}/fixes")
def save_fixes(source_id: str, body: FixesRequest):
    src = get_source(source_id)
    if src is None or src.example:
        return error(404, "That upload has expired or doesn't exist.")
    try:
        src = sources.apply_fixes(store, src, body.approved)
    except (sources.UploadError, ValueError) as e:
        return error(400, str(e))
    except duckdb.IOException:
        # Rebuilding the views needs the file to itself; a question running on it holds it open.
        return error(409, "A question is still running on this data. Try again when it has finished.")
    return {"approved": src.approved, "dedupe": src.dedupe, "tables": src.tables}


PREVIEW_ROWS = 20


@app.get("/api/sources/{source_id}/preview")
def preview(source_id: str, table: str, raw: bool = False):
    """The first rows of one table: the cleaned view the agent reads, or the rows as uploaded."""
    src = get_source(source_id)
    if src is None or src.example:
        return error(404, "That upload has expired or doesn't exist.")
    if table not in src.table_names():
        return error(404, "No table by that name in this upload.")
    name = f"raw_{table}" if raw else table
    try:
        con = src.connect()
    except duckdb.IOException:
        return error(409, "The cleaned views are being rebuilt. Try again in a moment.")
    try:
        cur = con.execute(f'SELECT * FROM "{name}" LIMIT {PREVIEW_ROWS}')
        columns = [d[0] for d in cur.description]
        rows = [[None if v is None else format_value(v) for v in row] for row in cur.fetchall()]
        total = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
    finally:
        con.close()
    return {"table": table, "raw": raw, "columns": columns, "rows": rows, "total": total}


def record_side_call(src, kind: str, usage: dict, created: float):
    """Notes drafts and corrections cost money too, so they go in the store and on /ops."""
    store.save_run({"id": secrets.token_urlsafe(9), "created": created, "source_id": src.id, "question": kind,
                    "hidden": 1, "model": usage["model"], "status": kind, "input_tokens": usage["input_tokens"],
                    "output_tokens": usage["output_tokens"], "cost_usd": usage["cost_usd"],
                    "latency_ms": int((time.time() - created) * 1000), "events": []})


@app.post("/api/sources/{source_id}/draft-notes")
def draft_notes(source_id: str, request: Request):
    src = get_source(source_id)
    if src is None or src.example:
        return error(404, "That upload has expired or doesn't exist.")
    hit = limiter.take(visitor(request))
    if hit:
        return error(429, limit_message(hit))
    created = time.time()
    try:
        notes, usage = profiler.draft_notes(src)
    except Exception:
        log.exception("Drafting notes failed")
        return error(502, "The model could not be reached. Please try again in a moment.")
    record_side_call(src, "notes", usage, created)
    return {"notes": notes[:MAX_NOTES_CHARS]}


class NotesRequest(BaseModel):
    notes: str = Field(max_length=MAX_NOTES_CHARS)


@app.put("/api/sources/{source_id}/notes")
def save_notes(source_id: str, body: NotesRequest):
    src = get_source(source_id)
    if src is None or src.example:
        return error(404, "That upload has expired or doesn't exist.")
    store.update_source(source_id, notes=body.notes)
    return {"ok": True}


class CorrectionRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    correction: str = Field(min_length=3, max_length=500)


# --------------------------------------------------------------------------- first look
FIRST_LOOKS_RUNNING: dict[str, threading.Event] = {}  # source id -> set when its paid run has finished
FIRST_LOOK_LOCK = threading.Lock()
FIRST_LOOK_WAIT_S = 120


def cached_first_look(src) -> dict | None:
    """The stored first look: the committed file for the example (never a paid run), the store for uploads."""
    if src.example:
        path = Path(firstlook.EXAMPLE_FILE)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    cached = store.get_first_look(src.id)
    return cached if cached and cached["insights"] is not None else None


def replay_first_look(src, cached: dict):
    yield ndjson({"type": "start", "source": src.id, "cached": True})
    for insight in cached["insights"]:
        yield ndjson({"type": "insight", **insight})
    yield ndjson({"type": "done", "status": "answered", "cached": True})


def save_agent_run(result: dict, src, question: str, created: float, parent_id=None, cache_key=None, hidden=None):
    store.save_run({
        "id": result["id"], "created": created, "source_id": src.id, "parent_id": parent_id,
        "question": question, "cache_key": cache_key, "hidden": int(src.hidden if hidden is None else hidden),
        "model": result["model"], "status": result["status"], "steps": result["steps"],
        "input_tokens": result["input_tokens"], "cached_tokens": result["cached_tokens"],
        "output_tokens": result["output_tokens"], "cost_usd": result["cost_usd"], "latency_ms": result["latency_ms"],
        "grounded": result["grounded"], "claims": result["claims"], "events": result["events"],
    })


def draft_notes_in_background(src):
    """Uploads with no notes get a draft (for the user to review); it never replaces their notes."""
    def work():
        created = time.time()
        try:
            notes, usage = profiler.draft_notes(src)
            store.save_draft_notes(src.id, notes[:MAX_NOTES_CHARS])
            record_side_call(src, "notes", usage, created)
        except Exception:
            log.exception("Drafting notes for %s failed", src.id)
    threading.Thread(target=work, daemon=True).start()


@app.get("/api/sources/{source_id}/first-look")
def get_first_look(source_id: str):
    src = get_source(source_id)
    cached = cached_first_look(src) if src else None
    if not cached:
        return error(404, "No first look for this data yet.")
    return {"insights": cached["insights"], "draft_notes": cached.get("draft_notes")}


@app.post("/api/sources/{source_id}/first-look")
def first_look(source_id: str, request: Request):
    src = get_source(source_id)
    if src is None:
        return error(404, "That upload has expired or doesn't exist. Please upload the files again.")
    cached = cached_first_look(src)
    if cached:
        return StreamingResponse(replay_first_look(src, cached), media_type="application/x-ndjson",
                                 headers=STREAM_HEADERS)
    if src.example:  # the example's first look is precomputed; visitors never pay for one
        return error(404, "No first look for the example data yet.")
    with FIRST_LOOK_LOCK:
        running = FIRST_LOOKS_RUNNING.get(src.id)
        if running is None:
            hit = limiter.take(visitor(request))
            if hit:
                return error(429, limit_message(hit))
            finished = FIRST_LOOKS_RUNNING[src.id] = threading.Event()
    if running is not None:  # someone else's run is under way: wait for it, then serve what it stored
        def wait_then_replay():
            yield ndjson({"type": "progress", "text": "Taking a first look…"})
            while not running.wait(15):
                yield ndjson({"type": "ping"})
            stored = cached_first_look(src)
            if stored:
                yield from replay_first_look(src, stored)
            else:
                yield ndjson({"type": "error", "message": "The first look didn't finish. Please try again."})
        return StreamingResponse(wait_then_replay(), media_type="application/x-ndjson", headers=STREAM_HEADERS)
    events: queue.Queue = queue.Queue()

    def work():
        created = time.time()
        try:
            events.put({"type": "progress", "text": f"Profiling {len(src.tables)} tables, "
                                                    f"{sum(t['rows'] for t in src.tables):,} rows"})
            profile = profiler.profile(src)
            if not src.notes.strip() and not (store.get_first_look(src.id) or {}).get("draft_notes"):
                draft_notes_in_background(src)
            out = firstlook.run_first_look(src, emit=events.put, profile=profile)
            save_agent_run(out["run"], src, "first look", created, hidden=1)
            if out["insights"]:
                store.save_first_look(src.id, out["insights"])
        except Exception:
            log.exception("First look at %s failed", src.id)
            events.put({"type": "error", "message": "Something went wrong on our side. Please try again."})
        finally:
            with FIRST_LOOK_LOCK:
                FIRST_LOOKS_RUNNING.pop(src.id, None)
            finished.set()
            events.put(None)

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                event = events.get(timeout=20)
            except queue.Empty:
                yield ndjson({"type": "ping"})
                continue
            if event is None:
                break
            yield ndjson(event)

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers=STREAM_HEADERS)


@app.post("/api/runs/{run_id}/correction")
def correction(run_id: str, body: CorrectionRequest, request: Request):
    run = store.get_run(run_id)
    src = get_source(run["source_id"]) if run else None
    if run is None or src is None:
        return error(404, "That answer wasn't found.")
    if src.example:
        return error(400, "The example's notes are fixed. Upload your own files to teach Plainsight your rules.")
    hit = limiter.take(visitor(request))
    if hit:
        return error(429, limit_message(hit))
    answer = next((e for e in run["events"] if e["type"] == "answer"), {})
    created = time.time()
    try:
        proposal, usage = profiler.propose_correction(src, run["question"], answer.get("summary", ""), body.correction)
    except Exception:
        log.exception("Correction failed")
        return error(502, "The model could not be reached. Please try again in a moment.")
    record_side_call(src, "correction", usage, created)
    return {"proposal": proposal}


# "How it's built" (web/pages.py)
from web import pages  # noqa: E402

app.include_router(pages.router)


@app.exception_handler(404)
def not_found(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/"):
        return error(404, "Not found.")
    return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)


# Notebook and PDF exports (web/export_routes.py)
from web.export_routes import router as export_router  # noqa: E402

app.include_router(export_router)
