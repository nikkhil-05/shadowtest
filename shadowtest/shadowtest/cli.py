"""
cli.py — command-line entry point.

    python -m shadowtest.cli record    --target http://localhost:8001 --session demo
    python -m shadowtest.cli replay    --session demo --primary http://localhost:8001 --candidate http://localhost:8002
    python -m shadowtest.cli report    --session demo
    python -m shadowtest.cli check     --session demo      # exit code 1 if any regression (CI gate)
    python -m shadowtest.cli dashboard --session demo      # web dashboard on port 8080
    python -m shadowtest.cli sessions                      # list recorded sessions
"""
import argparse
import asyncio
import os
import sys

from . import differ, storage


# --------------------------------------------------------------------------- #
# Terminal colours (plain ANSI codes, no extra dependency)                    #
# --------------------------------------------------------------------------- #
_USE_COLOUR = (sys.stdout.isatty() or os.environ.get("FORCE_COLOR")) and not os.environ.get("NO_COLOR")


def _c(code):
    return lambda text: f"\033[{code}m{text}\033[0m" if _USE_COLOUR else str(text)


red, green, yellow, cyan, bold, dim = _c("31"), _c("32"), _c("33"), _c("36"), _c("1"), _c("2")


# --------------------------------------------------------------------------- #
# Commands                                                                    #
# --------------------------------------------------------------------------- #
def cmd_record(args):
    import uvicorn
    from .proxy import create_app

    print(bold(cyan("ShadowTest recording proxy")))
    print(f"  listening on  http://{args.host}:{args.port}")
    print(f"  forwarding to {args.target}")
    print(f"  session       {args.session}   (db: {storage.db_path()})")
    print(dim("  Send traffic to the proxy; press Ctrl+C to stop recording."))
    uvicorn.run(create_app(args.target, args.session), host=args.host, port=args.port,
                log_level="warning")


def cmd_replay(args):
    from .replay import LATENCY_CONFIRM_ROUNDS, ReplayError, replay_session

    if args.include_writes:
        print(yellow("WARNING: --include-writes replays POST/PUT/PATCH/DELETE requests. They will "
                     "CHANGE DATA on both the primary and the candidate. Only use this against "
                     "disposable test environments."))

    def progress(done, total):
        if done == total or done % 20 == 0:
            print(f"\r  replayed {done}/{total}", end="", flush=True)

    print(bold(cyan(f"Replaying session '{args.session}'")))
    print(f"  primary   (current) : {args.primary}")
    print(f"  candidate (new)     : {args.candidate}")
    print(f"  concurrency         : {args.concurrency}")
    try:
        templates = differ.load_route_templates(args.routes)
        stats = asyncio.run(replay_session(args.session, args.primary, args.candidate,
                                           concurrency=args.concurrency,
                                           include_writes=args.include_writes,
                                           on_progress=progress, route_templates=templates))
    except ReplayError as exc:
        print(red(f"\nERROR: {exc}"))
        return 2
    print()
    print(green(f"  done: {stats['replayed']} replayed, {stats['skipped']} write requests skipped"))
    if stats["latency_rechecked"]:
        print(f"  latency: {stats['latency_rechecked']} slow-looking requests re-measured "
              f"{LATENCY_CONFIRM_ROUNDS}x more; {stats['latency_confirmed']} confirmed as real regressions")
    print(dim(f"  Next: python -m shadowtest.cli report --session {args.session}"))
    return 0


def _load_report(session):
    report = differ.build_report(session)
    if report["summary"]["total"] == 0:
        print(red(f"No replay results for session '{session}'. Run `replay` first."))
        return None
    return report


def cmd_report(args):
    report = _load_report(args.session)
    if report is None:
        return 2
    s = report["summary"]
    run = report["run"] or {}

    print()
    print(bold(cyan(f"ShadowTest report: session '{report['session']}'")))
    print(dim(f"  primary {run.get('primary_url')}  vs  candidate {run.get('candidate_url')}"))
    print()
    print(f"  Requests replayed   : {bold(s['total'])}   ({s['skipped_writes']} write requests skipped)")
    print(f"  Passed              : {green(s['passed'])}")
    print(f"  Failed              : {red(s['failed']) if s['failed'] else green(0)}")
    print(f"  Noise fields        : {yellow(s['noise_fields'])}  (auto-detected and ignored)")
    print(f"  Latency regressions : {red(s['latency_regressions']) if s['latency_regressions'] else green(0)}")

    print()
    print(bold("  Endpoints"))
    print(dim(f"  {'ENDPOINT':<30} {'TOTAL':>5} {'PASS':>5} {'FAIL':>5}  REGRESSIONS"))
    for e in report["endpoints"]:
        status = red("FAIL") if e["failed"] else green("PASS")
        print(f"  {e['endpoint']:<30} {e['total']:>5} {e['passed']:>5} {e['failed']:>5}  {status}")
        for reg in e["regressions"]:
            print(f"      {red('-')} {reg['label']}  {dim('x' + str(reg['count']))}")

    print()
    print(bold("  Auto-detected noise fields (ignored when comparing)"))
    for n in report["noise"]:
        print(f"    {yellow(n['field']):<20} on {len(n['endpoints'])} endpoint(s)   "
              f"{dim('e.g. ' + str(n['example_a'])[:40] + ' vs ' + str(n['example_b'])[:40])}")

    failures = [r for r in report["results"] if r["verdict"] == "FAIL"]
    if failures:
        print()
        print(bold("  Example failures (one per endpoint)"))
        seen = set()
        for r in failures:
            if r["endpoint"] in seen:
                continue
            seen.add(r["endpoint"])
            print(f"    #{r['id']:<4} {r['method']} {r['url']:<28} {red('; '.join(r['reasons']))}")
    print()
    verdict = red(bold("REGRESSIONS FOUND")) if s["failed"] else green(bold("NO REGRESSIONS"))
    print(f"  Verdict: {verdict}")
    print()
    return 0


def cmd_check(args):
    """CI gate: exit 0 if clean, exit 1 if any regression was found."""
    report = _load_report(args.session)
    if report is None:
        return 2
    s = report["summary"]
    if s["failed"] == 0:
        print(green(f"ShadowTest check PASSED: {s['total']} requests replayed, no regressions."))
        return 0
    print(red(f"ShadowTest check FAILED: {s['failed']}/{s['total']} requests regressed "
              f"across {s['endpoints_failing']} endpoint(s):"))
    for e in report["endpoints"]:
        if e["failed"]:
            labels = ", ".join(r["label"] for r in e["regressions"])
            print(red(f"  x {e['endpoint']}: {labels}"))
    return 1


def cmd_dashboard(args):
    import uvicorn
    from . import dashboard

    dashboard.DEFAULT_SESSION = args.session
    print(bold(cyan(f"ShadowTest dashboard: http://localhost:{args.port}")))
    uvicorn.run(dashboard.app, host=args.host, port=args.port, log_level="warning")


def cmd_sessions(args):
    sessions = storage.list_sessions()
    if not sessions:
        print("No sessions recorded yet.")
    for s in sessions:
        print(f"  {s['session']:<20} {s['recordings']:>5} recorded  {s['replayed']:>5} replayed")
    return 0


# --------------------------------------------------------------------------- #
# Argument parsing                                                            #
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(prog="shadowtest",
                                description="Catch API regressions by replaying real traffic.")
    p.add_argument("--db", help="SQLite file to use (default: ./shadowtest.db or $SHADOWTEST_DB)")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("record", help="run the recording reverse proxy")
    r.add_argument("--target", default="http://localhost:8001", help="service to forward to (v1)")
    r.add_argument("--session", default="demo", help="name to record traffic under")
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=8000)
    r.set_defaults(func=cmd_record)

    rp = sub.add_parser("replay", help="replay recorded traffic against primary and candidate")
    rp.add_argument("--session", default="demo")
    rp.add_argument("--primary", default="http://localhost:8001", help="current version (v1)")
    rp.add_argument("--candidate", default="http://localhost:8002", help="new version (v2)")
    rp.add_argument("--concurrency", type=int, default=10)
    rp.add_argument("--routes", help="file of route templates, e.g. /products/category/{slug}")
    rp.add_argument("--include-writes", action="store_true",
                    help="also replay POST/PUT/PATCH/DELETE (changes data!)")
    rp.set_defaults(func=cmd_replay)

    rep = sub.add_parser("report", help="print a coloured summary")
    rep.add_argument("--session", default="demo")
    rep.set_defaults(func=cmd_report)

    ch = sub.add_parser("check", help="exit 1 if any regression found (for CI)")
    ch.add_argument("--session", default="demo")
    ch.set_defaults(func=cmd_check)

    d = sub.add_parser("dashboard", help="start the web dashboard")
    d.add_argument("--session", default=None, help="session to show first")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8080)
    d.set_defaults(func=cmd_dashboard)

    s = sub.add_parser("sessions", help="list recorded sessions")
    s.set_defaults(func=cmd_sessions)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.db:
        os.environ["SHADOWTEST_DB"] = os.path.abspath(args.db)
    code = args.func(args)
    sys.exit(code or 0)


if __name__ == "__main__":
    main()
