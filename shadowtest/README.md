# ShadowTest: catching API regressions by replaying real traffic

ShadowTest records real HTTP traffic going to the **current** version of a
backend service, replays it against a **new** version, and reports every
meaningful difference:
- changed status codes
- removed, added or renamed fields
- type and value changes
- re-ordered or shifted lists
- latency regressions

It ignores "noise" such as timestamps and random values, which it learns
automatically.

It ships with two demo scenarios:

| Scenario | v1: current / "production" | v2: candidate / "our new version" |
|----------|-----------------------------|-----------------------------------|
| **real** (default) | The **live public shop API** at https://dummyjson.com (products, users, carts, login tokens, search, pagination, quotes) | `sample_services/real_v2_service.py`: our rewrite of that API, with **11 planted bugs** |
| **local** (offline) | `sample_services/v1_service.py`, a small User/Order API | `sample_services/v2_service.py`, with 4 planted bugs |

---

## 1. Problem statement

Unit tests only check the cases a developer thought of. Real users send
requests nobody planned for. A new release can pass the whole test suite and
still break clients in quiet ways:

* a field changes type (`34` → `"34"`), or an empty string becomes `null`;
* page 2 of a product list starts one item late (pagination off-by-one);
* an endpoint stops checking the login token (security hole);
* an endpoint becomes slow, but only for big result sets;
* "not found" suddenly returns `200` instead of `404`.

A naive "diff the responses" approach fails, because some fields change on
every call (timestamps, random ids, a random "quote of the day"...). Every
request would look broken.

**ShadowTest** solves this with *traffic replay* and *automatic noise
detection*, the technique used by Twitter's open-source tool **Diffy**.

---

## 2. How it works

```
                         RECORD PHASE
   ┌──────────┐  HTTP   ┌────────────────────┐  forward  ┌──────────────────────────┐
   │  Users / │ ──────► │  Recording proxy   │ ────────► │ v1 (current)             │
   │  traffic │ ◄────── │  :9000  proxy.py   │ ◄──────── │ dummyjson.com  or  :9001 │
   └──────────┘ response└─────────┬──────────┘           └──────────────────────────┘
                                  │ background task (after the response is sent;
                                  ▼  Authorization / Cookie headers are stripped)
                        ┌────────────────────┐
                        │  SQLite            │  recordings, replay_results,
                        │  storage.py        │  noise_fields, replay_runs
                        └─────────┬──────────┘
                                  │
                         REPLAY PHASE  (replay.py: asyncio + Semaphore,
                                  │      retries on HTTP 429, re-measures slow requests)
             ┌────────────────────┼───────────────────────┐
             ▼                    ▼                       ▼
     recorded response     replay → v1 again        replay → v2
       (v1, sample A)       (v1, sample B)          (candidate :9002)
             │                    │                       │
             └──── A vs B ────────┘                       │
                   = NOISE fields                         │
                   (timestamp, random quote ...)          │
                                  └──── B vs v2 ──────────┘
                                        minus noise = REGRESSIONS
                                  │
                          DIFF PHASE (differ.py)
                                  ▼
          ┌──────────────────────────────┐   ┌───────────────────────────┐
          │ CLI  report / check (exit 1) │   │ Dashboard :9080           │
          │ cli.py                       │   │ dashboard.py + HTML/JS    │
          └──────────────────────────────┘   └───────────────────────────┘
```

| File | Role |
|------|------|
| `sample_services/real_v2_service.py` | **Our rewrite of the real DummyJSON shop API** (v2, 11 planted bugs) |
| `sample_services/v1_service.py` / `v2_service.py` | Small offline User/Order API and its buggy copy |
| `shadowtest/proxy.py` | Recording reverse proxy |
| `shadowtest/storage.py` | SQLite tables and queries |
| `shadowtest/replay.py` | Async replay engine: concurrency limit, 429 back-off, latency confirmation |
| `shadowtest/differ.py` | Noise detection, recursive JSON diff, list order/shift detection, latency check, endpoint grouping |
| `shadowtest/dashboard.py` + `static/dashboard.html` | Web report |
| `shadowtest/cli.py` | `record`, `replay`, `report`, `check`, `dashboard`, `sessions` |
| `scripts/generate_traffic.py` | ~200 realistic requests (`--scenario real` or `local`) |
| `scripts/dummyjson_routes.txt` | Route templates such as `/products/category/{slug}` |
| `scripts/run_demo.sh` | Runs the whole demo end to end |

---

## 3. Setup

Requirements: **Python 3.11+**. Docker is not needed. The `real` scenario
needs an internet connection.

```bash
cd shadowtest
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt        # versions are pinned on purpose
```

(`run_demo.sh` creates the `.venv` automatically if it doesn't exist.)

---

## 4. Run the demo (one command)

```bash
./scripts/run_demo.sh          # real scenario: live dummyjson.com vs our v2 (about 40 s)
./scripts/run_demo.sh local    # offline scenario (about 15 s)
```

If the internet can't be reached, `real` automatically falls back to `local`.

The script:
1. starts v2 (and, for `local`, v1);
2. starts the recording proxy on :9000 in front of v1;
3. sends 200 realistic requests through it: browsing pages, searches,
   categories, users, carts, a login, "my profile", random quotes;
4. stops recording and replays every GET against v1 and v2;
5. prints the coloured report and runs the CI `check` (exit code **1**);
6. starts the dashboard at **http://localhost:9080**.

Press **Ctrl+C** to stop everything. Logs are in `logs/`.
Default ports: proxy 9000, v1 9001, v2 9002, dashboard 9080. To change them:

```bash
V1_PORT=9101 V2_PORT=9102 PROXY_PORT=9100 DASH_PORT=9180 ./scripts/run_demo.sh
```

### Running the real scenario by hand

```bash
# terminal 1: our new version (v2)
uvicorn sample_services.real_v2_service:app --port 9002

# terminal 2: recording proxy in front of the REAL api
python -m shadowtest.cli record --target https://dummyjson.com --session shop --port 9000

# terminal 3
python scripts/generate_traffic.py --scenario real --proxy http://localhost:9000
#   (stop the proxy with Ctrl+C in terminal 2)
python -m shadowtest.cli replay --session shop --primary https://dummyjson.com \
       --candidate http://localhost:9002 --concurrency 5 --routes scripts/dummyjson_routes.txt
python -m shadowtest.cli report --session shop
python -m shadowtest.cli check  --session shop ; echo "exit code: $?"
python -m shadowtest.cli dashboard --session shop --port 9080
```

Useful options: `replay --include-writes` (also replays POST/PUT/DELETE; this
changes data, so use it only on test environments), `--db path/to/file.db`, `sessions`.

---

## 5. Noise detection (the key idea)

Some fields differ on every call even when the code is the same. ShadowTest
does **not** hard-code their names. For every recorded request it holds **two
responses from the same version (v1)**:

* **A**: the response recorded by the proxy, and
* **B**: the response from replaying the same request against v1 again.

The code is identical, so **any field that differs between A and B is noise.**
These fields are collected **per endpoint** (list indices generalised, e.g.
`data[*].created_at`) and ignored when comparing v1 (B) with v2.

What it found by itself in the demos:
* **real**: `GET /quotes/random` returns a random quote every time, so its
  `id`, `quote` and `author` are noise. That endpoint passes even though every
  answer is different.
* **local**: `timestamp` and `request_id` on all 5 endpoints.

## 6. What the differ reports (`differ.py`)

* Bodies are parsed as JSON and compared **recursively**. **Object key order is
  ignored**, because keys are compared as sets.
* **List order does matter**, because in a product list the order is data.
  Two smart list checks give one clear finding instead of dozens of lines:
  * `order_changed`: same items, different order (e.g. a sorting bug);
  * `list_shifted`: items moved by 1–3 positions (a pagination off-by-one).
* Other kinds: `status_changed`, `field_removed`, `field_added`,
  `type_changed` (e.g. `str → null`), `value_changed`, `latency_regression`.
  A rename appears as removed + added, with a "possibly renamed" note.
* Numbers are compared as JSON numbers: `4` and `4.0` are equal.
* **Latency regression** means more than **1.5×** slower **and** more than
  **100 ms** slower. Over the internet a single timing can spike, so
  `replay.py` **re-measures every suspected slow request 3 more times** and
  compares the **medians**. In the real demo this typically turns 13–24
  "slow-looking" requests into the 11 that are really slow.
* **Endpoint grouping**: numeric/UUID path segments become `{id}`. Text
  segments such as category slugs need a route template
  (`--routes scripts/dummyjson_routes.txt`), checked top to bottom like a web
  framework's router.
* **Rate limits**: public APIs return `429 Too Many Requests`. The replay
  engine waits for `Retry-After` / `X-RateLimit-Reset` and retries, so rate
  limiting is never reported as a bug.

---

## 7. Planted bugs and how each is detected

### Real scenario: `real_v2_service.py` vs live dummyjson.com

| # | Type | Endpoint | What v2 does wrong | Reported as |
|---|------|----------|--------------------|-------------|
| D1 | data | `GET /products?skip=N` | pagination off by one | `List items shifted: products` |
| D2 | data | `GET /products/category/{slug}` | re-sorted by price | `List order changed: products` |
| D3 | data | `GET /carts/{id}` | `discountedTotal` rounded to 1 decimal | `Value change: discountedTotal` |
| D4 | data | `GET /users` | empty `maidenName` `""` becomes `null` | `Type change: users[*].maidenName (str → null)` |
| D5 | data | `GET /products/{id}` | typo "Low stock" for the 14 low-stock products only | `Value change: availabilityStatus` |
| S1 | security | `GET /auth/me` | no token: returns user #1 instead of 401 | `Status 401 → 200` |
| S2 | security | `GET /users/{id}` | leaks a `passwordHash` field | `Field added: passwordHash` |
| P1 | performance | `GET /products/search` | N+1 slowness, only for >25 results | `Latency regression` (≈ 0.2 s → 1.5 s) |
| E1 | errors | `/products/abc`, `?limit=abc` | 404/400 become FastAPI's 422 | `Status 404 → 422`, `Status 400 → 422` |
| E2 | errors | `GET /products/{id}` (missing) | 404 becomes 200 with `{}` | `Status 404 → 200` |
| E3 | errors | `GET /carts/{id}` (missing) | error message text changed | `Value change: message` |
| H1 | harmless | product objects | keys re-ordered | **not flagged** |
| H2 | harmless | product `weight` | `4` sent as `4.0` | **not flagged** |

Why S1 is caught: the proxy **never stores tokens**, so replayed requests
arrive without one. The real API correctly answers `401`; v2 answers `200`
with someone's profile. ShadowTest flags it.

Endpoints that correctly **pass**: `/products/categories`, `/carts/user/{id}`,
`/quotes/{id}`, `/quotes/random` (noise), small searches, sorted product
lists with no skip, normal stock products, existing-user 404s.

Typical result: 192 replayed, 65 pass, 127 fail, 3 noise fields, 11 latency
regressions, `check` exit code 1.

### Local scenario: `v2_service.py` vs `v1_service.py`

| # | Change | Reported as |
|---|--------|-------------|
| 1 | `GET /users/{id}`: `age` int → string | `Type change: data.age (int → str)` |
| 2 | `GET /orders/{id}`: `total_price` → `amount` | `Field removed` + `Field added` (possibly renamed) |
| 3 | `GET /users/{id}/orders`: 500 when id % 7 == 0 | `Status 200 → 500` |
| 4 | `GET /users?limit=N`: +300 ms | `Latency regression` |
| 5 | key order changed | **not flagged** |

POST requests (login, add-to-cart, sign-up) are recorded but **not replayed
by default**, because replaying writes would change data in both systems.

---

## 8. Security and performance notes

* `Authorization`, `Cookie` and `Set-Cookie` headers are **removed before storage**.
* The proxy returns the response first. The SQLite write runs afterwards in a
  Starlette `BackgroundTask`, so recording adds no latency for the client.
* SQLite runs in WAL mode, so the dashboard can read while the proxy writes.
* The replay engine uses `asyncio.Semaphore(concurrency)` (5 for the public API,
  10 locally) and backs off on HTTP 429.

## 9. Limitations / future work
* A field that is noisy **and** genuinely changed is hidden (Diffy has the same
  limitation). More samples per endpoint would reduce this.
* Writes are not replayed safely. A real system would replay them against
  isolated, snapshot-restored databases.
* Authenticated endpoints are replayed without credentials. A future version
  could inject a test account's token at replay time.
* Could add: sampling a percentage of production traffic, a GitHub Actions
  example, and HTML/JUnit report export.
