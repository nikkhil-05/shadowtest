#!/usr/bin/env bash
# run_demo.sh — run the whole ShadowTest demo end to end.
#
#   ./scripts/run_demo.sh          # "real" scenario (default)
#   ./scripts/run_demo.sh real     # v1 = the REAL public shop API https://dummyjson.com
#                                  # v2 = our rewrite (sample_services/real_v2_service.py)
#   ./scripts/run_demo.sh local    # offline: v1/v2 = small local sample services
#
# If the internet is not reachable, "real" automatically falls back to "local".
#
#   1. start the service(s): v2 always, v1 too in the local scenario
#   2. start the recording proxy in front of v1
#   3. send ~200 simulated user requests through the proxy
#   4. stop recording, then replay the traffic against v1 and v2
#   5. print the report, run the CI check, start the dashboard (port 8080)
#
# Ctrl+C stops everything.  Set NO_DASHBOARD=1 to exit after the check.
# Ports can be overridden if something else is using them, e.g.
#   V1_PORT=9001 V2_PORT=9002 PROXY_PORT=9000 DASH_PORT=9080 ./scripts/run_demo.sh

set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
SCENARIO="${1:-real}"
V1_PORT="${V1_PORT:-9001}"; V2_PORT="${V2_PORT:-9002}"
PROXY_PORT="${PROXY_PORT:-9000}"; DASH_PORT="${DASH_PORT:-9080}"
V2="http://localhost:$V2_PORT"; PROXY="http://localhost:$PROXY_PORT"
REAL_API="https://dummyjson.com"
export SHADOWTEST_DB="${SHADOWTEST_DB:-$ROOT/shadowtest.db}"
export FORCE_COLOR=1

bold() { printf "\n\033[1;36m==> %s\033[0m\n" "$*"; }

# ---------------------------------------------------------------- python / venv
if [ ! -x .venv/bin/python ]; then
  PY=""
  for c in python3.13 python3.12 python3.11 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
      PY="$c"; break
    fi
  done
  [ -z "$PY" ] && { echo "Python 3.11+ is required"; exit 1; }
  bold "Creating virtualenv with $PY"
  "$PY" -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
PY="$ROOT/.venv/bin/python"

# ---------------------------------------------------------------- process cleanup
PIDS=()
cleanup() {
  echo
  bold "Stopping background services"
  for pid in "${PIDS[@]:-}"; do [ -n "$pid" ] && kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
}
trap cleanup EXIT
trap "exit 130" INT TERM

# ---------------------------------------------------------------- scenario
if [ "$SCENARIO" = "real" ]; then
  if ! curl -s -m 8 -o /dev/null "$REAL_API/test"; then
    printf "\n\033[1;33mCannot reach %s (no internet?). Falling back to the offline 'local' scenario.\033[0m\n" "$REAL_API"
    SCENARIO="local"
  fi
fi
case "$SCENARIO" in
  real)  SESSION="shop";  V1="$REAL_API"; CONCURRENCY=5   # be gentle with a public API
         V2_APP="sample_services.real_v2_service:app"; ROUTES=(--routes scripts/dummyjson_routes.txt)
         PORTS=("$PROXY_PORT" "$V2_PORT" "$DASH_PORT") ;;
  local) SESSION="demo";  V1="http://localhost:$V1_PORT"; CONCURRENCY=10
         V2_APP="sample_services.v2_service:app"; ROUTES=()
         PORTS=("$PROXY_PORT" "$V1_PORT" "$V2_PORT" "$DASH_PORT") ;;
  *) echo "Unknown scenario '$SCENARIO' (use: real | local)"; exit 1 ;;
esac

for port in "${PORTS[@]}"; do
  if lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Port $port is already in use. Stop whatever is using it (lsof -i :$port) or pick other ports (see top of this script)."
    exit 1
  fi
done

wait_for() {  # wait_for <url> <name>
  for _ in $(seq 1 50); do
    curl -s -o /dev/null "$1" && return 0
    sleep 0.2
  done
  echo "$2 did not start; see logs/"; exit 1
}

mkdir -p logs
rm -f "$SHADOWTEST_DB" "$SHADOWTEST_DB-wal" "$SHADOWTEST_DB-shm"   # fresh demo every time

# ---------------------------------------------------------------- 1. services
if [ "$SCENARIO" = "local" ]; then
  bold "Scenario LOCAL: v1 (current) on :$V1_PORT, v2 (candidate, with planted bugs) on :$V2_PORT"
  "$PY" -m uvicorn sample_services.v1_service:app --port "$V1_PORT" --log-level warning > logs/v1.log 2>&1 &
  PIDS+=($!)
  wait_for "$V1/health" "v1"
else
  bold "Scenario REAL: v1 = live public API $REAL_API, v2 = our rewrite on :$V2_PORT"
fi
"$PY" -m uvicorn "$V2_APP" --port "$V2_PORT" --log-level warning > logs/v2.log 2>&1 &
PIDS+=($!)
wait_for "$V2/docs" "v2"

# ---------------------------------------------------------------- 2. proxy
bold "Starting recording proxy on :$PROXY_PORT -> v1 (session '$SESSION')"
"$PY" -m shadowtest.cli record --target "$V1" --session "$SESSION" --port "$PROXY_PORT" > logs/proxy.log 2>&1 &
PROXY_PID=$!
PIDS+=($PROXY_PID)
wait_for "$PROXY/__shadowtest__/status" "proxy"

# ---------------------------------------------------------------- 3. traffic
bold "Generating 200 realistic user requests through the proxy"
"$PY" scripts/generate_traffic.py --scenario "$SCENARIO" --proxy "$PROXY" --count 200
sleep 1                          # let the last background DB writes finish
kill "$PROXY_PID" 2>/dev/null || true
echo "Recording stopped."

# ---------------------------------------------------------------- 4. replay
bold "Replaying recorded traffic: v1 (primary) vs v2 (candidate)"
"$PY" -m shadowtest.cli replay --session "$SESSION" \
      --primary "$V1" --candidate "$V2" --concurrency "$CONCURRENCY" ${ROUTES[@]+"${ROUTES[@]}"}

# ---------------------------------------------------------------- 5. report + check
bold "Report"
"$PY" -m shadowtest.cli report --session "$SESSION"

bold "CI gate: shadowtest check"
set +e
"$PY" -m shadowtest.cli check --session "$SESSION"
CHECK_CODE=$?
set -e
echo "check exit code = $CHECK_CODE  (1 = regressions found, so a CI pipeline would block this deploy)"

if [ "${NO_DASHBOARD:-0}" = "1" ]; then exit 0; fi

bold "Starting dashboard"
"$PY" -m shadowtest.cli dashboard --session "$SESSION" --port "$DASH_PORT" > logs/dashboard.log 2>&1 &
PIDS+=($!)
wait_for "http://localhost:$DASH_PORT/api/sessions" "dashboard"
printf "\n\033[1;32m  Dashboard ready:  http://localhost:$DASH_PORT\033[0m\n"
echo "  (v1, v2 and the dashboard keep running; press Ctrl+C to stop everything)"
wait
