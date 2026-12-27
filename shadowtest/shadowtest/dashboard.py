"""
dashboard.py — web dashboard for ShadowTest reports (port 8080).

    python -m shadowtest.cli dashboard --session demo
    # or:  python -m shadowtest.dashboard

The page is one static HTML file (static/dashboard.html) with plain JS and
CSS, and no CDN, so it works offline during a presentation.  It reads these
JSON endpoints:

    GET /api/sessions          list of recorded sessions
    GET /api/report/{session}  summary cards, endpoint table, results, noise fields
    GET /api/result/{id}       one replayed request: both bodies plus the diffs
"""
import json
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from . import differ, storage

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_SESSION = None   # set by `cli dashboard --session ...`

app = FastAPI(title="ShadowTest dashboard", docs_url="/api/docs")


@app.get("/", response_class=HTMLResponse)
def index():
    html = (STATIC_DIR / "dashboard.html").read_text(encoding="utf-8")
    return html.replace("__DEFAULT_SESSION__", json.dumps(DEFAULT_SESSION))


@app.get("/api/sessions")
def sessions():
    return storage.list_sessions()


@app.get("/api/report/{session}")
def report(session: str):
    return differ.build_report(session)


@app.get("/api/result/{result_id}")
def result(result_id: int):
    r = storage.get_replay_result(result_id)
    if r is None:
        raise HTTPException(404, "result not found")
    noise = [n["field"] for n in storage.get_noise_fields(r["session"], r["endpoint"])]
    return {
        "id": r["id"],
        "endpoint": r["endpoint"],
        "method": r["method"],
        "url": r["path"] + (f"?{unquote(r['query'])}" if r["query"] else ""),
        "request_headers": r["request_headers"],
        "request_body": r["request_body"],
        "verdict": r["verdict"],
        "diffs": r["diffs"],
        "noise_fields": noise,
        "primary": {"status": r["primary_status"], "body": r["primary_body"],
                    "latency_ms": r["primary_latency_ms"], "error": r["primary_error"]},
        "candidate": {"status": r["candidate_status"], "body": r["candidate_body"],
                      "latency_ms": r["candidate_latency_ms"], "error": r["candidate_error"]},
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)
