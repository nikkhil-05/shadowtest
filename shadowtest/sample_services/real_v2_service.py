"""
real_v2_service.py — "ShopAPI v2": our NEW implementation of a real, public
e-commerce API.  Runs on port 8012.

    uvicorn sample_services.real_v2_service:app --port 8012

The story
---------
v1 (primary) is a REAL service on the internet: https://dummyjson.com, a
public shop API with products, users, carts, login tokens, search,
pagination and sorting.  We can't change its code, so v1 is "what production
does today".

This file is v2 (candidate): our team's rewrite of that API.  It serves the
same URLs, uses the real API as its data source, then adds its own business
logic on top.  The rewrite introduced bugs that the normal tests did not catch.
Each one is marked with a "PLANTED" comment:

  Subtle data bugs
    D1  GET /products?skip=N            pagination off by one (skips one extra item)
    D2  GET /products/category/{slug}   results re-sorted by price (order changed)
    D3  GET /carts/{id}                 discountedTotal rounded to 1 decimal
    D4  GET /users                      empty maidenName "" becomes null
    D5  GET /products/{id}              typo in a status label: "Low Stock" -> "Low stock"
  Security bugs
    S1  GET /auth/me                    no token? a leftover debug fallback returns user #1
    S2  GET /users/{id}                 leaks an internal passwordHash field
  Performance bug
    P1  GET /products/search            slow (N+1 loading) only when there are many results
  Error-handling bugs
    E1  invalid input                   400/404 become FastAPI's default 422
    E2  GET /products/{id} not found    404 becomes 200 with an empty object
    E3  GET /carts/{id} not found       error message text changed
  Harmless changes (must NOT be flagged)
    H1  product keys re-ordered (id, title, price first)
    H2  product weight sent as a float (4.0 instead of 4): same JSON number
"""
import asyncio
import copy
import hashlib
import os
from contextlib import asynccontextmanager
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

UPSTREAM = os.environ.get("SHOP_UPSTREAM", "https://dummyjson.com").rstrip("/")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # One shared client means connection pooling to the upstream API.
    app.state.http = httpx.AsyncClient(base_url=UPSTREAM, timeout=20.0)
    yield
    await app.state.http.aclose()


app = FastAPI(title="ShopAPI v2 (candidate)", version="2.0", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
_cache = {}   # (path, params) -> (status, data)


async def fetch(request: Request, path: str, params: Optional[dict] = None, headers=None):
    """GET from the data source; returns (status_code, parsed JSON).

    New in v2 (an improvement, not a bug): successful catalogue reads are
    cached in memory, so repeated requests don't hit the upstream API again.
    Requests with an Authorization header are never cached.
    """
    clean = {k: v for k, v in (params or {}).items() if v is not None}
    key = (path, tuple(sorted(clean.items())))
    if not headers and key in _cache:
        status, data = _cache[key]
        return status, copy.deepcopy(data)
    resp = await request.app.state.http.get(path, params=clean, headers=headers)
    status, data = resp.status_code, resp.json()
    if status == 200 and not headers:
        _cache[key] = (status, copy.deepcopy(data))
    return status, data


def pass_through(status: int, data) -> JSONResponse:
    return JSONResponse(content=data, status_code=status)


PRODUCT_KEY_ORDER = ["id", "title", "price", "category", "brand", "stock", "availabilityStatus"]

# PLANTED BUG D5 (subtle data): the new "status label" table has a typo:
# "Low stock" instead of "Low Stock".  Only the 14 low-stock products are affected.
STATUS_LABELS = {"In Stock": "In Stock", "Low Stock": "Low stock", "Out of Stock": "Out of Stock"}


def present_product(p: dict) -> dict:
    """v2's product serializer."""
    p = dict(p)
    if "availabilityStatus" in p:
        p["availabilityStatus"] = STATUS_LABELS.get(p["availabilityStatus"], p["availabilityStatus"])
    if isinstance(p.get("weight"), int):
        p["weight"] = float(p["weight"])        # HARMLESS H2: 4 -> 4.0, same JSON number
    # HARMLESS H1: important keys first; the key order differs from v1.
    ordered = {k: p[k] for k in PRODUCT_KEY_ORDER if k in p}
    ordered.update({k: v for k, v in p.items() if k not in ordered})
    return ordered


# --------------------------------------------------------------------------- #
# Products                                                                    #
# --------------------------------------------------------------------------- #
@app.get("/products")
async def list_products(request: Request,
                        # PLANTED BUG E1 (error handling): typed as int, so FastAPI
                        # rejects ?limit=abc with 422; v1 answered 400.
                        limit: Optional[int] = None, skip: Optional[int] = None,
                        select: Optional[str] = None, sortBy: Optional[str] = None,
                        order: Optional[str] = None):
    # PLANTED BUG D1 (subtle data): pagination off by one; page 2 starts one item late.
    if skip:
        skip = skip + 1
    status, data = await fetch(request, "/products", {"limit": limit, "skip": skip, "select": select,
                                                      "sortBy": sortBy, "order": order})
    if status == 200 and skip:
        data["skip"] = skip - 1     # the response even *claims* the right skip value
    return pass_through(status, data)


@app.get("/products/search")
async def search_products(request: Request, q: str = "", limit: Optional[int] = None,
                          skip: Optional[int] = None, select: Optional[str] = None):
    status, data = await fetch(request, "/products/search",
                               {"q": q, "limit": limit, "skip": skip, "select": select})
    if status == 200:
        # PLANTED BUG P1 (performance): reviews are "loaded" one product at a
        # time (an N+1 query).  Small searches feel fine, but big result sets
        # get very slow.
        found = len(data.get("products", []))
        if found > 25:
            await asyncio.sleep(0.03 * found)
    return pass_through(status, data)


@app.get("/products/categories")
async def categories(request: Request):
    return pass_through(*await fetch(request, "/products/categories"))


@app.get("/products/category/{slug}")
async def products_in_category(slug: str, request: Request, limit: Optional[int] = None,
                               skip: Optional[int] = None, select: Optional[str] = None):
    status, data = await fetch(request, f"/products/category/{slug}",
                               {"limit": limit, "skip": skip, "select": select})
    if status == 200 and "products" in data:
        # PLANTED BUG D2 (subtle data): "cheapest first" sorting was switched on
        # for everyone.  Same products, different order, so clients showing
        # "featured first" now show the wrong items.
        data["products"] = sorted(data["products"], key=lambda p: p.get("price", 0))
    return pass_through(status, data)


@app.get("/products/{product_id}")
async def get_product(product_id: int, request: Request):
    # PLANTED BUG E1 (error handling): product_id is typed as int, so
    # /products/abc now gives 422 (v1 gave 404).
    status, data = await fetch(request, f"/products/{product_id}")
    if status == 404:
        # PLANTED BUG E2 (error handling): "not found" is returned as 200 with
        # an empty object.  Clients now think the product exists.
        return JSONResponse(content={}, status_code=200)
    if status != 200:
        return pass_through(status, data)
    return present_product(data)


# --------------------------------------------------------------------------- #
# Users                                                                       #
# --------------------------------------------------------------------------- #
@app.get("/users")
async def list_users(request: Request, limit: Optional[int] = None, skip: Optional[int] = None,
                     select: Optional[str] = None):
    status, data = await fetch(request, "/users", {"limit": limit, "skip": skip, "select": select})
    if status == 200:
        for u in data.get("users", []):
            # PLANTED BUG D4 (subtle data): a "cleanup" step turns empty strings
            # into null.  Clients calling .length on maidenName now crash.
            if u.get("maidenName") == "":
                u["maidenName"] = None
    return pass_through(status, data)


@app.get("/users/{user_id}")
async def get_user(user_id: int, request: Request):
    status, data = await fetch(request, f"/users/{user_id}")
    if status == 200:
        # PLANTED BUG S2 (security): the new auth module attaches a password
        # hash to the user object, and nobody removed it from the public response.
        data["passwordHash"] = hashlib.sha256(data.get("password", "").encode()).hexdigest()
    return pass_through(status, data)


# --------------------------------------------------------------------------- #
# Carts                                                                       #
# --------------------------------------------------------------------------- #
@app.get("/carts/user/{user_id}")
async def carts_of_user(user_id: int, request: Request):
    return pass_through(*await fetch(request, f"/carts/user/{user_id}"))


@app.get("/carts/{cart_id}")
async def get_cart(cart_id: int, request: Request):
    status, data = await fetch(request, f"/carts/{cart_id}")
    if status == 404:
        # PLANTED BUG E3 (error handling): the error message text changed.
        # Apps that match on the message break.
        return JSONResponse(status_code=404, content={"message": "Cart not found"})
    if status == 200:
        # PLANTED BUG D3 (subtle data): price display rounding moved into the
        # API, so 11510.81 becomes 11510.8.
        data["discountedTotal"] = round(data["discountedTotal"], 1)
    return pass_through(status, data)


# --------------------------------------------------------------------------- #
# Auth                                                                        #
# --------------------------------------------------------------------------- #
@app.get("/auth/me")
async def me(request: Request):
    token = request.headers.get("authorization")
    if not token:
        # PLANTED BUG S1 (security): a debug fallback left in.  With no login
        # token, v2 returns user #1's profile instead of 401 Unauthorized.
        status, data = await fetch(request, "/users/1")
        return pass_through(status, data)
    return pass_through(*await fetch(request, "/auth/me", headers={"Authorization": token}))


# --------------------------------------------------------------------------- #
# Everything else is passed through unchanged (not rewritten yet)             #
# --------------------------------------------------------------------------- #
@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def passthrough(path: str, request: Request):
    """Routes v2 hasn't rewritten (quotes, login, add-to-cart...) go to the data source unchanged."""
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in {"authorization", "content-type"}}
    resp = await request.app.state.http.request(
        request.method, "/" + path, params=request.query_params,
        content=await request.body(), headers=headers)
    return Response(content=resp.content, status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"))
