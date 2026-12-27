"""
differ.py — the smart diff engine (the core of ShadowTest).

Per request we have THREE responses:

    recorded   – what v1 returned when real traffic went through the proxy
    primary    – what v1 returns when the same request is replayed now
    candidate  – what v2 returns for the same request

Step 1: noise detection (the technique from Twitter's Diffy)
    recorded and primary both come from the SAME code (v1).  Any field whose
    value differs between them changes on its own: a timestamp, a random id,
    and so on.  These fields are marked as NOISE for that endpoint.  Nothing is
    hard-coded: `timestamp` and `request_id` are found because they differ.

Step 2: compare primary against candidate
    Recursively compare the parsed JSON (so key order is irrelevant), ignore the
    noise fields, and report:
      status_changed, field_removed, field_added, type_changed, value_changed,
      order_changed (same list items, new order), list_shifted (items moved by
      1-3 positions, the signature of a pagination off-by-one)
    A rename shows up as removed + added; we also add a "possibly renamed" note
    when the removed and added fields hold the same value.

Step 3: latency check
    latency_regression if candidate > primary * 1.5 AND the gap is over 100 ms.
    (replay.py re-measures suspected regressions several times and stores the
    median, so random network jitter isn't reported as a regression.)

A request with no differences is a PASS; anything else is a FAIL.  Results are
grouped by endpoint pattern: numeric path segments become {id}, so
GET /users/7 and GET /users/12 both count as "GET /users/{id}".
"""
import json
import re
from collections import defaultdict
from urllib.parse import unquote

from . import storage

LATENCY_RATIO = 1.5           # candidate must be 50% slower ...
LATENCY_MIN_DELTA_MS = 100.0  # ... AND at least 100 ms slower

_ID_SEGMENT = re.compile(r"^(\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_LIST_INDEX = re.compile(r"\[\d+\]")


# --------------------------------------------------------------------------- #
# Small helpers                                                               #
# --------------------------------------------------------------------------- #
def _matches_template(template: str, path: str) -> bool:
    """'/products/category/{slug}' matches '/products/category/laptops'."""
    t_parts, p_parts = template.strip("/").split("/"), path.strip("/").split("/")
    return len(t_parts) == len(p_parts) and all(
        t.startswith("{") or t == p for t, p in zip(t_parts, p_parts))


def endpoint_pattern(method: str, path: str, templates=()) -> str:
    """Group a concrete URL path under its endpoint pattern.

    1. If a route template matches (e.g. '/products/category/{slug}'), use it.
       Templates are needed for TEXT ids, which can't be told apart from
       fixed words like 'search' automatically.
    2. Otherwise numeric / UUID segments become {id}:
       'GET', '/users/12/orders' -> 'GET /users/{id}/orders'.
    """
    for template in templates:
        if _matches_template(template, path):
            return f"{method.upper()} {template}"
    segments = ["{id}" if _ID_SEGMENT.match(s) else s for s in path.split("/")]
    return f"{method.upper()} {'/'.join(segments) or '/'}"


def load_route_templates(filename) -> list:
    """Read route templates (one per line, '#' comments allowed) from a file."""
    if not filename:
        return []
    with open(filename, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]


def is_latency_regression(primary_ms: float, candidate_ms: float) -> bool:
    """Slower by more than 1.5x AND by more than 100 ms (both, so tiny jitter isn't flagged)."""
    return (candidate_ms > primary_ms * LATENCY_RATIO
            and (candidate_ms - primary_ms) > LATENCY_MIN_DELTA_MS)


def generalise_path(field_path: str) -> str:
    """'data[3].total_price' -> 'data[*].total_price', so noise applies to every list item."""
    return _LIST_INDEX.sub("[*]", field_path)


def parse_body(text):
    """Parse a body as JSON; fall back to the raw text if it isn't JSON."""
    if text is None or text == "":
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def _json_type(value) -> str:
    """The JSON type of a value. int and float are both 'number', so 10 vs 10.0 is not a type change."""
    if value is None:
        return "null"
    if isinstance(value, bool):          # must come before int: bool is a subclass of int
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _type_label(value) -> str:
    """Python-style type name for display, e.g. 'int', 'str'."""
    return "null" if value is None else type(value).__name__


def _join(path: str, key) -> str:
    return f"{path}.{key}" if path else str(key)


def _parent(path: str) -> str:
    return path.rsplit(".", 1)[0] if "." in path else ""


def _leaf(path: str) -> str:
    return path.rsplit(".", 1)[-1]


# --------------------------------------------------------------------------- #
# Recursive JSON diff                                                         #
# --------------------------------------------------------------------------- #
def diff_json(a, b, path: str = "") -> list:
    """Recursively compare two parsed JSON values and return a list of differences.

    Dict keys are compared as SETS, so key order never matters.
    """
    diffs = []
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            child = _join(path, key)
            if key not in b:
                diffs.append({"kind": "field_removed", "path": child, "primary": a[key], "candidate": None})
            elif key not in a:
                diffs.append({"kind": "field_added", "path": child, "primary": None, "candidate": b[key]})
            else:
                diffs.extend(diff_json(a[key], b[key], child))
    elif isinstance(a, list) and isinstance(b, list):
        # Smart list checks first: one clear finding instead of dozens of
        # per-item "value changed" lines.
        if a != b and len(a) == len(b) and _canonical(a) == _canonical(b):
            return [{"kind": "order_changed", "path": path, "primary": None, "candidate": None,
                     "detail": f"same {len(a)} items, different order"}]
        shift = _list_shift(a, b)
        if shift:
            return [{"kind": "list_shifted", "path": path, "primary": None, "candidate": None,
                     "detail": f"items moved by {shift} position(s), e.g. a pagination off-by-one"}]
        for i in range(max(len(a), len(b))):
            child = f"{path}[{i}]"
            if i >= len(b):
                diffs.append({"kind": "field_removed", "path": child, "primary": a[i], "candidate": None})
            elif i >= len(a):
                diffs.append({"kind": "field_added", "path": child, "primary": None, "candidate": b[i]})
            else:
                diffs.extend(diff_json(a[i], b[i], child))
    elif _json_type(a) != _json_type(b):
        diffs.append({"kind": "type_changed", "path": path, "primary": a, "candidate": b,
                      "detail": f"{_type_label(a)} → {_type_label(b)}"})
    elif a != b:
        diffs.append({"kind": "value_changed", "path": path, "primary": a, "candidate": b})
    return diffs


def _canonical(items: list) -> list:
    """The list's items as sorted JSON strings, so two lists can be compared ignoring order."""
    return sorted(json.dumps(x, sort_keys=True) for x in items)


def _list_shift(a: list, b: list, max_shift: int = 3) -> int:
    """If b is a with its items moved by k positions (k <= 3), return k, else 0.

    Example: a = [11..20], b = [12..21]: a pagination off-by-one, shift 1.
    """
    if a == b or min(len(a), len(b)) < 4:
        return 0
    for k in range(1, max_shift + 1):
        if a[k:] == b[:len(a) - k] or b[k:] == a[:len(b) - k]:
            return k
    return 0


def _annotate_renames(diffs: list) -> None:
    """If a field was removed and one with the same value was added under the same parent, note a likely rename."""
    removed = [d for d in diffs if d["kind"] == "field_removed"]
    added = [d for d in diffs if d["kind"] == "field_added"]
    for r in removed:
        for a in added:
            if _parent(r["path"]) == _parent(a["path"]) and r["primary"] == a["candidate"]:
                r["note"] = f"possibly renamed to '{_leaf(a['path'])}'"
                a["note"] = f"possibly renamed from '{_leaf(r['path'])}'"


def is_noise(path: str, noise: set) -> bool:
    """True if `path` (or one of its parents) was detected as noise."""
    g = generalise_path(path)
    return any(g == n or g.startswith(n + ".") or g.startswith(n + "[") for n in noise)


# --------------------------------------------------------------------------- #
# Compare one replayed request                                                #
# --------------------------------------------------------------------------- #
def compare_result(row: dict, noise: set) -> list:
    """Return all regressions between primary and candidate for one replayed request."""
    diffs = []

    if row["primary_error"]:
        return [{"kind": "primary_error", "path": "", "primary": row["primary_error"], "candidate": None}]
    if row["candidate_error"]:
        return [{"kind": "candidate_error", "path": "", "primary": None, "candidate": row["candidate_error"]}]

    if row["primary_status"] != row["candidate_status"]:
        # A different status code means a different kind of response. The body
        # diff would only be noise, so the status change alone is reported.
        diffs.append({"kind": "status_changed", "path": "", "primary": row["primary_status"],
                      "candidate": row["candidate_status"]})
    else:
        body_diffs = diff_json(parse_body(row["primary_body"]), parse_body(row["candidate_body"]))
        body_diffs = [d for d in body_diffs if not is_noise(d["path"], noise)]
        _annotate_renames(body_diffs)
        diffs.extend(body_diffs)

    p_ms, c_ms = row["primary_latency_ms"] or 0.0, row["candidate_latency_ms"] or 0.0
    if is_latency_regression(p_ms, c_ms):
        diffs.append({"kind": "latency_regression", "path": "", "primary": round(p_ms, 1),
                      "candidate": round(c_ms, 1)})
    return diffs


# --------------------------------------------------------------------------- #
# Analyse a whole session                                                     #
# --------------------------------------------------------------------------- #
def detect_noise(rows: list) -> dict:
    """Learn the noise fields: endpoint -> {generalised field path: info}.

    Compares the RECORDED v1 response with the REPLAYED v1 response.  Both come
    from the same code, so any difference is noise.
    """
    noise = defaultdict(dict)
    for r in rows:
        if r["primary_error"] or r["recorded_status"] != r["primary_status"]:
            continue  # can't compare responses of different kinds
        for d in diff_json(parse_body(r["recorded_body"]), parse_body(r["primary_body"])):
            field = generalise_path(d["path"])
            info = noise[r["endpoint"]].setdefault(
                field, {"occurrences": 0, "example_a": d["primary"], "example_b": d["candidate"]})
            info["occurrences"] += 1
    return noise


def analyze_session(session: str) -> dict:
    """Run noise detection and diffing over a session's replay results, store the output, return the report."""
    rows = storage.get_replay_results(session)

    noise = detect_noise(rows)                                   # step 1

    verdicts = []
    for r in rows:                                               # steps 2 + 3
        diffs = compare_result(r, set(noise.get(r["endpoint"], {})))
        verdicts.append(("FAIL" if diffs else "PASS", diffs, r["id"]))

    noise_rows = [(endpoint, field, info["occurrences"],
                   json.dumps(info["example_a"]), json.dumps(info["example_b"]))
                  for endpoint, fields in noise.items() for field, info in fields.items()]
    storage.save_analysis(session, verdicts, noise_rows)
    return build_report(session)


# --------------------------------------------------------------------------- #
# Human-readable labels and the report                                        #
# --------------------------------------------------------------------------- #
def short_label(d: dict) -> str:
    """Label for a type of regression, without request-specific values (used for grouping)."""
    path = generalise_path(d["path"])
    kind = d["kind"]
    if kind == "status_changed":
        return f"Status {d['primary']} → {d['candidate']}"
    if kind == "type_changed":
        return f"Type change: {path} ({d['detail']})"
    if kind == "field_removed":
        return f"Field removed: {path}" + (f" ({d['note']})" if d.get("note") else "")
    if kind == "field_added":
        return f"Field added: {path}" + (f" ({d['note']})" if d.get("note") else "")
    if kind == "value_changed":
        return f"Value change: {path}"
    if kind == "order_changed":
        return f"List order changed: {path or '(body)'}"
    if kind == "list_shifted":
        return f"List items shifted: {path or '(body)'}"
    if kind == "latency_regression":
        return "Latency regression"
    if kind == "candidate_error":
        return "Candidate unreachable"
    if kind == "primary_error":
        return "Primary unreachable"
    return kind


def build_report(session: str) -> dict:
    """Collect the stored analysis into one dict, used by the CLI and the dashboard."""
    rows = storage.get_replay_results(session)
    noise_rows = storage.get_noise_fields(session)
    run = storage.get_latest_run(session)

    endpoints = {}
    results = []
    latency_regressions = 0
    for r in rows:
        ep = endpoints.setdefault(r["endpoint"], {"endpoint": r["endpoint"], "total": 0, "passed": 0,
                                                  "failed": 0, "regressions": {}})
        ep["total"] += 1
        passed = r["verdict"] == "PASS"
        ep["passed" if passed else "failed"] += 1
        labels = list(dict.fromkeys(short_label(d) for d in r["diffs"]))  # unique, order kept
        for label in labels:   # count REQUESTS affected, not individual field differences
            ep["regressions"][label] = ep["regressions"].get(label, 0) + 1
        if any(d["kind"] == "latency_regression" for d in r["diffs"]):
            latency_regressions += 1
        results.append({
            "id": r["id"], "method": r["method"],
            "url": r["path"] + (f"?{unquote(r['query'])}" if r["query"] else ""),
            "endpoint": r["endpoint"], "verdict": r["verdict"],
            "primary_status": r["primary_status"], "candidate_status": r["candidate_status"],
            "primary_latency_ms": round(r["primary_latency_ms"] or 0, 1),
            "candidate_latency_ms": round(r["candidate_latency_ms"] or 0, 1),
            "reasons": labels,
        })

    endpoint_list = sorted(endpoints.values(), key=lambda e: (-e["failed"], e["endpoint"]))
    for e in endpoint_list:
        e["regressions"] = [{"label": k, "count": v} for k, v in e["regressions"].items()]

    # Group the noise by field name: one field can be noisy on several endpoints.
    noise_by_field = {}
    for n in noise_rows:
        entry = noise_by_field.setdefault(n["field"], {"field": n["field"], "endpoints": [],
                                                       "occurrences": 0, "example_a": n["example_a"],
                                                       "example_b": n["example_b"]})
        entry["endpoints"].append(n["endpoint"])
        entry["occurrences"] += n["occurrences"]

    passed = sum(1 for r in rows if r["verdict"] == "PASS")
    return {
        "session": session,
        "run": run,
        "summary": {
            "total": len(rows),
            "passed": passed,
            "failed": len(rows) - passed,
            "noise_fields": len(noise_by_field),
            "latency_regressions": latency_regressions,
            "skipped_writes": (run or {}).get("skipped") or 0,
            "endpoints_failing": sum(1 for e in endpoint_list if e["failed"]),
        },
        "endpoints": endpoint_list,
        "results": results,
        "noise": sorted(noise_by_field.values(), key=lambda n: n["field"]),
    }
