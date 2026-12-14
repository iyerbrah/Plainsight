"""Take the analysis home: the thread ending at a run as a re-runnable notebook or a PDF report.

  GET /r/<id>/notebook     a .zip: analysis.ipynb, data/ (Parquet) and README.txt
  GET /r/<id>/report.pdf   the findings, charts, checked numbers and caveats; SQL in an appendix
"""
import duckdb
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

import export

router = APIRouter()


def _main():
    from web import main  # at call time: main includes this router, and tests swap main.store

    return main


@router.get("/r/{run_id}/notebook")
def notebook(run_id: str):
    main = _main()
    try:
        data = export.notebook_zip(main.store, run_id, main.get_source)
    except export.SourceGone:
        return JSONResponse({"error": "The upload this came from has expired, so its data can't be exported. "
                                      "The PDF report still works."}, status_code=410)
    except duckdb.IOException:  # the cleaned views are being rebuilt and hold the file
        return JSONResponse({"error": "The data is being rebuilt. Try again in a moment."}, status_code=409)
    if data is None:
        raise HTTPException(404)
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="plainsight-{run_id}.zip"'})


@router.get("/r/{run_id}/report.pdf")
def report(run_id: str):
    main = _main()
    run = main.store.get_run(run_id)
    if run is None:
        raise HTTPException(404)
    src = main.get_source(run["source_id"])
    data = export.report_pdf(main.store, run_id, source_name=src.name if src else None)
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="plainsight-{run_id}.pdf"'})
