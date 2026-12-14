"""Take the analysis home: the thread ending at a run as a re-runnable notebook or a PDF report.

  GET /r/<id>/notebook     a .zip: analysis.ipynb, data/ (Parquet) and README.txt
  GET /r/<id>/report.pdf   the findings, charts, checked numbers and caveats; SQL in an appendix

Both cost CPU, not model spend, so they have their own per-visitor hourly bucket (EXPORTS_PER_HOUR) in
the same store as the ask limit, and never count against the daily $ cap. At most EXPORTS_AT_ONCE are
built at once per process; a caller beyond that gets a 503.
"""
import os
import tempfile
import threading
from pathlib import Path

import duckdb
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException

import export
from limits import Limiter
from store import state_dir

router = APIRouter()
EXPORTS_PER_HOUR = int(os.environ.get("EXPORTS_PER_HOUR", "10"))
# The server is shared: at most this many exports are built at once in this process. A caller beyond
# that doesn't wait: it gets a 503 and tries again later.
BUILDING = threading.BoundedSemaphore(int(os.environ.get("EXPORTS_AT_ONCE", "2")))
BUSY = {"error": "Exports are busy, try again in a minute."}


def _main():
    from web import main  # at call time: main includes this router, and tests swap main.store

    return main


def _limited(main, request: Request) -> JSONResponse | None:
    """A 429 if this visitor has used up this hour's exports, else None (and one export is counted)."""
    limiter = Limiter(main.store, per_hour=EXPORTS_PER_HOUR, daily_usd=float("inf"))
    if limiter.take("export:" + main.visitor(request)):
        return JSONResponse({"error": f"You can download {EXPORTS_PER_HOUR} exports an hour. Please try again later."},
                            status_code=429)
    return None


@router.get("/r/{run_id}/notebook")
def notebook(run_id: str, request: Request):
    main = _main()
    if main.store.get_run(run_id) is None:
        raise HTTPException(404)
    if not BUILDING.acquire(blocking=False):  # busy: say so before using up one of the visitor's exports
        return JSONResponse(BUSY, status_code=503, headers={"Retry-After": "60"})
    try:
        return _limited(main, request) or _build_notebook(main, run_id)
    finally:
        BUILDING.release()


def _build_notebook(main, run_id: str):
    fd, name = tempfile.mkstemp(prefix="notebook-", suffix=".zip", dir=state_dir())
    os.close(fd)
    path = Path(name)
    try:
        if not export.write_notebook_zip(main.store, run_id, main.get_source, path):
            raise HTTPException(404)
    except export.SourceGone:
        path.unlink(missing_ok=True)
        return JSONResponse({"error": "The upload this came from has expired, so its data can't be exported. "
                                      "The PDF report still works."}, status_code=410)
    except duckdb.IOException:  # the cleaned views are being rebuilt and hold the file
        path.unlink(missing_ok=True)
        return JSONResponse({"error": "The data is being rebuilt. Try again in a moment."}, status_code=409)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return FileResponse(path, media_type="application/zip", filename=f"plainsight-{run_id}.zip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@router.get("/r/{run_id}/report.pdf")
def report(run_id: str, request: Request):
    main = _main()
    run = main.store.get_run(run_id)
    if run is None:
        raise HTTPException(404)
    if not BUILDING.acquire(blocking=False):
        return JSONResponse(BUSY, status_code=503, headers={"Retry-After": "60"})
    try:
        hit = _limited(main, request)
        if hit:
            return hit
        src = main.get_source(run["source_id"])
        data = export.report_pdf(main.store, run_id, source_name=src.name if src else None)
    finally:
        BUILDING.release()
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="plainsight-{run_id}.pdf"'})
