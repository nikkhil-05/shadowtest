"""
replay.py — the replay engine.

For every recorded request in a session, the engine sends the request:
  * once more to the PRIMARY (v1). Comparing this response with the
    recorded one shows which fields change by themselves (noise);
  * to the CANDIDATE (v2), the version under test.

Requests run concurrently, with at most `concurrency` in flight at once
(asyncio.Semaphore).

Latency confirmation: a single timing over the internet can be slow by
chance.  Any request that LOOKS like a latency regression is measured
LATENCY_CONFIRM_ROUNDS more times against both services, and the MEDIAN
timings are stored.  Random spikes disappear; real slowness stays.  By default only safe, read-only methods (GET/HEAD) are
replayed, because replaying POST/PUT/DELETE would change data in both services.
"""
import asyncio
import statistics
import time

import httpx

from . import differ, storage

SAFE_METHODS = {"GET", "HEAD"}
LATENCY_CONFIRM_ROUNDS = 3
RATE_LIMIT_RETRIES = 4
# Headers that describe the original connection, not the request itself.
SKIP_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "accept-encoding"}


class ReplayError(Exception):
    """Raised when replay cannot start (e.g. a service is down)."""


async def _send(client: httpx.AsyncClient, base_url: str, rec: dict) -> dict:
    """Send one recorded request to `base_url`, returning status, body, latency and any error.

    Real APIs rate-limit clients (HTTP 429 Too Many Requests).  A 429 says
    nothing about the code being tested, so we wait for the rate-limit window
    to reset and try again (up to RATE_LIMIT_RETRIES times).  Only the
    successful attempt is timed.
    """
    url = base_url.rstrip("/") + rec["path"] + (f"?{rec['query']}" if rec["query"] else "")
    headers = {k: v for k, v in rec["request_headers"].items() if k.lower() not in SKIP_HEADERS}
    body = rec["request_body"].encode() if rec["request_body"] else None
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        start = time.perf_counter()
        try:
            resp = await client.request(rec["method"], url, headers=headers, content=body)
        except httpx.RequestError as exc:
            return {"status": None, "body": None,
                    "latency_ms": (time.perf_counter() - start) * 1000,
                    "error": f"{type(exc).__name__}: {exc}"}
        latency_ms = (time.perf_counter() - start) * 1000
        if resp.status_code != 429 or attempt == RATE_LIMIT_RETRIES:
            return {"status": resp.status_code, "body": resp.text, "latency_ms": latency_ms, "error": None}
        await asyncio.sleep(_rate_limit_wait(resp, attempt))


def _rate_limit_wait(resp: httpx.Response, attempt: int) -> float:
    """Seconds to wait after a 429: Retry-After, else X-RateLimit-Reset, else 1, 2, 4... seconds."""
    try:
        if "retry-after" in resp.headers:
            return min(float(resp.headers["retry-after"]), 15.0)
        if "x-ratelimit-reset" in resp.headers:
            return min(max(float(resp.headers["x-ratelimit-reset"]) - time.time(), 0) + 0.5, 15.0)
    except ValueError:
        pass
    return float(2 ** attempt)


async def _preflight(client: httpx.AsyncClient, name: str, url: str):
    """Fail fast with a clear message if a service isn't running."""
    try:
        await client.get(url, timeout=3.0)
    except httpx.RequestError as exc:
        raise ReplayError(f"{name} service at {url} is not reachable ({type(exc).__name__}). "
                          f"Is it running?") from exc


async def replay_session(session: str, primary: str, candidate: str, concurrency: int = 10,
                         include_writes: bool = False, on_progress=None, route_templates=()) -> dict:
    """Replay every recording in `session` against primary and candidate, then run the differ."""
    recordings = storage.get_recordings(session)
    if not recordings:
        raise ReplayError(f"No recordings found for session '{session}'. Record some traffic first.")

    to_replay = [r for r in recordings if include_writes or r["method"].upper() in SAFE_METHODS]
    skipped = len(recordings) - len(to_replay)

    storage.clear_replay(session)
    run_id = storage.start_run(session, primary, candidate, concurrency, include_writes)

    semaphore = asyncio.Semaphore(concurrency)
    done = 0
    # Two clients: each keeps its own connection pool to one service.
    async with httpx.AsyncClient(timeout=30.0) as p_client, httpx.AsyncClient(timeout=30.0) as c_client:
        await _preflight(p_client, "Primary", primary)
        await _preflight(c_client, "Candidate", candidate)

        async def replay_one(rec: dict) -> dict:
            nonlocal done
            async with semaphore:              # at most `concurrency` requests in flight
                p = await _send(p_client, primary, rec)
                c = await _send(c_client, candidate, rec)
            done += 1
            if on_progress:
                on_progress(done, len(to_replay))
            return {
                "recording_id": rec["id"],
                "endpoint": differ.endpoint_pattern(rec["method"], rec["path"], route_templates),
                "primary_status": p["status"], "primary_body": p["body"],
                "primary_latency_ms": p["latency_ms"], "primary_error": p["error"],
                "candidate_status": c["status"], "candidate_body": c["body"],
                "candidate_latency_ms": c["latency_ms"], "candidate_error": c["error"],
            }

        results = await asyncio.gather(*(replay_one(r) for r in to_replay))

        # ---- latency confirmation: re-measure only the suspicious requests ----
        async def confirm(rec: dict, res: dict):
            p_samples, c_samples = [res["primary_latency_ms"]], [res["candidate_latency_ms"]]
            for _ in range(LATENCY_CONFIRM_ROUNDS):
                async with semaphore:
                    p = await _send(p_client, primary, rec)
                    c = await _send(c_client, candidate, rec)
                p_samples.append(p["latency_ms"])
                c_samples.append(c["latency_ms"])
            res["primary_latency_ms"] = statistics.median(p_samples)
            res["candidate_latency_ms"] = statistics.median(c_samples)

        suspects = [(rec, res) for rec, res in zip(to_replay, results)
                    if not res["primary_error"] and not res["candidate_error"]
                    and differ.is_latency_regression(res["primary_latency_ms"], res["candidate_latency_ms"])]
        await asyncio.gather(*(confirm(rec, res) for rec, res in suspects))
        confirmed = sum(1 for _, res in suspects
                        if differ.is_latency_regression(res["primary_latency_ms"], res["candidate_latency_ms"]))

    storage.save_replay_results(session, results)
    storage.finish_run(run_id, len(results), skipped)

    # Compare the responses: learn the noise, then diff v1 against v2.
    differ.analyze_session(session)
    return {"replayed": len(results), "skipped": skipped, "total_recorded": len(recordings),
            "latency_rechecked": len(suspects), "latency_confirmed": confirmed}
