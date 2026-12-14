"""Pages that explain and prove: "How it's built" (/how).

The templates object lives in web.main; it is looked up at request time, so this module can be
included from main without a circular import.
"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

import agent
import engine
import limits
import models

router = APIRouter()


@router.api_route("/how", methods=["GET", "HEAD"], response_class=HTMLResponse)
def how(request: Request):
    from web import main

    agent_runs = main.scorecard_data()[4]
    return main.templates.TemplateResponse(request, "how.html", {
        "active": "how",
        "model": models.MODEL,
        "pinned": models.PINNED_MODEL,
        "max_tool_calls": agent.MAX_TOOL_CALLS,
        "max_seconds": agent.MAX_SECONDS,
        "query_timeout_s": engine.QUERY_TIMEOUT_S,
        "max_rows": engine.MAX_ROWS,
        "per_hour": limits.PER_HOUR,
        "daily_cap": limits.DAILY_SPEND_CAP_USD,
        "bars": (agent_runs or {}).get("bars"),
        "final": ((agent_runs or {}).get("finals") or {}).get(models.PINNED_MODEL),
    })
