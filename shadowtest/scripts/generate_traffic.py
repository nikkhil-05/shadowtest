"""
generate_traffic.py — simulate realistic users by sending ~200 varied requests
through the ShadowTest recording proxy.

    python scripts/generate_traffic.py --scenario real  --proxy http://localhost:8000
    python scripts/generate_traffic.py --scenario local --proxy http://localhost:8000

Scenarios
  real   traffic for the real public shop API (dummyjson.com): browse and
         paginate products, search, categories, users, carts, logged-in
         "my profile", random quotes, plus a login and some add-to-cart calls.
  local  traffic for the small offline sample API (sample_services/v1_service.py).

A fixed random seed means every run sends the same traffic.  Requests are sent
CONCURRENTLY (8 at a time), the way many users hit a server at once.  Each
request carries a fake Cookie header, and logged-in requests carry a real
Bearer token, so you can check that the proxy never stores either.
"""
import argparse
import asyncio
import random
import sys
from collections import Counter

import httpx

CONCURRENCY = 8


# --------------------------------------------------------------------------- #
# Scenario: REAL public API (dummyjson.com)                                   #
# --------------------------------------------------------------------------- #
LOW_OR_OUT_OF_STOCK = [9, 15, 26, 64, 86, 102, 105, 152, 155, 180, 117, 132, 153]
CATEGORIES = ["smartphones", "laptops", "fragrances", "skin-care", "groceries",
              "furniture", "beauty", "mens-shirts", "sunglasses"]
SMALL_SEARCHES = ["laptop", "watch", "perfume", "chair", "mascara", "iphone", "sofa"]
BIG_SEARCHES = ["e", "a", "s"]      # match lots of products


def real_request(rng: random.Random):
    """Pick one request (method, path, query params, JSON body, needs_login)."""
    kind = rng.choices(
        ["page", "sorted", "product", "product_404", "bad_input", "search_small", "search_big",
         "categories", "category", "users_page", "user", "user_404", "cart", "cart_404",
         "user_carts", "me", "quote_random", "quote", "add_to_cart"],
        weights=[9, 4, 14, 3, 3, 6, 4, 3, 8, 6, 9, 1, 8, 2, 4, 5, 5, 2, 2],
    )[0]
    if kind == "page":            # browsing the catalogue page by page
        return "GET", "/products", {"limit": rng.choice([10, 20]), "skip": rng.choice([0, 10, 20, 30, 60]),
                                    "select": "title,price,rating"}, None, False
    if kind == "sorted":
        return "GET", "/products", {"sortBy": "price", "order": rng.choice(["asc", "desc"]), "limit": 10,
                                    "select": "title,price"}, None, False
    if kind == "product":         # product detail page; some are low / out of stock
        pid = rng.choice(LOW_OR_OUT_OF_STOCK) if rng.random() < 0.35 else rng.randint(1, 194)
        return "GET", f"/products/{pid}", None, None, False
    if kind == "product_404":
        return "GET", f"/products/{rng.choice([0, 250, 999, 99999])}", None, None, False
    if kind == "bad_input":       # clients sending rubbish
        return rng.choice([("GET", "/products/abc", None, None, False),
                           ("GET", "/products", {"limit": "abc"}, None, False)])
    if kind == "search_small":
        return "GET", "/products/search", {"q": rng.choice(SMALL_SEARCHES)}, None, False
    if kind == "search_big":
        return "GET", "/products/search", {"q": rng.choice(BIG_SEARCHES), "limit": 50,
                                           "select": "title,price"}, None, False
    if kind == "categories":
        return "GET", "/products/categories", None, None, False
    if kind == "category":
        return "GET", f"/products/category/{rng.choice(CATEGORIES)}", {"select": "title,price"}, None, False
    if kind == "users_page":
        return "GET", "/users", {"limit": 10, "skip": rng.choice([0, 10, 20, 50]),
                                 "select": "firstName,lastName,maidenName,age"}, None, False
    if kind == "user":
        return "GET", f"/users/{rng.randint(1, 208)}", None, None, False
    if kind == "user_404":
        return "GET", "/users/9999", None, None, False
    if kind == "cart":
        return "GET", f"/carts/{rng.randint(1, 50)}", None, None, False
    if kind == "cart_404":
        return "GET", f"/carts/{rng.choice([999, 4040])}", None, None, False
    if kind == "user_carts":
        return "GET", f"/carts/user/{rng.randint(1, 60)}", None, None, False
    if kind == "me":              # logged-in "my profile" page
        return "GET", "/auth/me", None, None, True
    if kind == "quote_random":    # homepage "quote of the day" widget
        return "GET", "/quotes/random", None, None, False
    if kind == "quote":
        return "GET", f"/quotes/{rng.randint(1, 100)}", None, None, False
    # add to cart (a write: recorded but not replayed by default)
    return "POST", "/carts/add", None, {"userId": rng.randint(1, 50),
                                        "products": [{"id": rng.randint(1, 194), "quantity": rng.randint(1, 3)}]}, False


# --------------------------------------------------------------------------- #
# Scenario: LOCAL offline sample API                                          #
# --------------------------------------------------------------------------- #
FIRST = ["Asha", "Dev", "Ira", "Kabir", "Lina", "Manav", "Nisha", "Om", "Riya", "Sahil"]
CITIES = ["Delhi", "Mumbai", "Bengaluru", "Pune", "Jaipur", "Lucknow"]


def local_request(rng: random.Random):
    kind = rng.choices(["user", "list", "order", "user_orders", "health", "create", "invalid"],
                       weights=[28, 12, 22, 20, 5, 7, 6])[0]
    if kind == "user":
        return "GET", f"/users/{rng.randint(1, 50)}", None, None, False
    if kind == "list":
        return "GET", "/users", {"limit": rng.choice([5, 10, 20, 25, 50])}, None, False
    if kind == "order":
        return "GET", f"/orders/{rng.randint(1, 150)}", None, None, False
    if kind == "user_orders":
        return "GET", f"/users/{rng.randint(1, 50)}/orders", None, None, False
    if kind == "health":
        return "GET", "/health", None, None, False
    if kind == "create":
        name = f"{rng.choice(FIRST)} Test{rng.randint(100, 999)}"
        body = {"name": name, "email": f"{name.lower().replace(' ', '.')}@example.com",
                "age": rng.randint(18, 60), "city": rng.choice(CITIES)}
        return "POST", "/users", None, body, False
    return "GET", rng.choice(["/users/9999", "/orders/99999", "/users/1234", "/orders/5000"]), None, None, False


# --------------------------------------------------------------------------- #
# Sending                                                                     #
# --------------------------------------------------------------------------- #
async def login(client: httpx.AsyncClient):
    """Log in as a demo user through the proxy (a POST, so it's recorded but not replayed)."""
    try:
        r = await client.post("/auth/login", json={"username": "emilys", "password": "emilyspass",
                                                   "expiresInMins": 60})
        return r.json().get("accessToken") if r.status_code == 200 else None
    except (httpx.RequestError, ValueError):
        return None


async def run(args):
    rng = random.Random(args.seed)
    make = real_request if args.scenario == "real" else local_request
    plan = [make(rng) for _ in range(args.count)]
    headers = {"User-Agent": "shop-mobile-app/3.2 (simulated)",
               "Cookie": "session_id=abc123"}                 # must be stripped by the proxy
    statuses = Counter()
    sem = asyncio.Semaphore(CONCURRENCY)
    sent = 0

    async with httpx.AsyncClient(base_url=args.proxy, headers=headers, timeout=30.0) as client:
        token = await login(client) if args.scenario == "real" else None
        if args.scenario == "real":
            print(f"  logged in as demo user: {'yes' if token else 'NO (continuing without token)'}")

        async def send(method, path, params, body, needs_login):
            nonlocal sent
            extra = {"Authorization": f"Bearer {token}"} if (needs_login and token) else {}
            async with sem:
                try:
                    resp = await client.request(method, path, params=params, json=body, headers=extra)
                except httpx.RequestError as exc:
                    print(f"ERROR: cannot reach proxy at {args.proxy}: {exc}", file=sys.stderr)
                    statuses["error"] += 1
                    return
            statuses[resp.status_code] += 1
            sent += 1
            if sent % 50 == 0:
                print(f"  sent {sent}/{args.count} requests")

        await asyncio.gather(*(send(*req) for req in plan))

    if statuses.get("error") == args.count:
        sys.exit(1)
    print(f"Traffic done: {sum(statuses.values())} requests. Status codes: "
          + ", ".join(f"{k}={v}" for k, v in sorted(statuses.items(), key=str)))


def main():
    ap = argparse.ArgumentParser(description="Send simulated user traffic through the proxy.")
    ap.add_argument("--proxy", default="http://localhost:8000")
    ap.add_argument("--scenario", choices=["real", "local"], default="local")
    ap.add_argument("--count", type=int, default=200)
    ap.add_argument("--seed", type=int, default=7)
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
