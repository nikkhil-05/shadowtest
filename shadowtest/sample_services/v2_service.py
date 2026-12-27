"""
v2_service.py — the NEW ("candidate") version of the sample User/Order API.
Runs on port 8002.

    uvicorn sample_services.v2_service:app --port 8002

It is a copy of v1_service.py with FIVE planted changes, each marked with a
"PLANTED" comment below:

  BUG 1  GET /users/{id}         `age` is returned as a string, not an int
  BUG 2  GET /orders/{id}        `total_price` renamed to `amount`
  BUG 3  GET /users/{id}/orders  HTTP 500 when user id is divisible by 7
  BUG 4  GET /users?limit=N      extra 300 ms delay (latency regression)
  OK  5  envelope + order objects use a different JSON key order.
         This is harmless and must NOT be flagged.
"""
import asyncio
import random
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Sample User/Order API", version="2.0")

# --------------------------------------------------------------------------- #
# Deterministic seed data (identical to v1)                                   #
# --------------------------------------------------------------------------- #
SEED = 42
NUM_USERS = 50
NUM_ORDERS = 150

FIRST_NAMES = ["Aarav", "Priya", "Rohan", "Ananya", "Vikram", "Sneha", "Arjun",
               "Kavya", "Rahul", "Isha", "Karan", "Meera", "Aditya", "Neha"]
LAST_NAMES = ["Sharma", "Verma", "Iyer", "Reddy", "Gupta", "Nair", "Singh",
              "Patel", "Mehta", "Das", "Kapoor", "Joshi"]
CITIES = ["Delhi", "Mumbai", "Bengaluru", "Hyderabad", "Chennai", "Pune", "Kolkata"]
PRODUCTS = [("Wireless Mouse", 799.0), ("Mechanical Keyboard", 3499.0),
            ("USB-C Hub", 1299.0), ("27in Monitor", 15999.0),
            ("Laptop Stand", 1499.0), ("Webcam HD", 2599.0),
            ("Noise-cancelling Headphones", 7999.0), ("Desk Lamp", 999.0)]
ORDER_STATUSES = ["placed", "shipped", "delivered", "cancelled"]


def build_seed_data():
    """Create the same 50 users and 150 orders every time (fixed seed)."""
    rng = random.Random(SEED)
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)

    users = {}
    for uid in range(1, NUM_USERS + 1):
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        users[uid] = {
            "id": uid,
            "name": f"{first} {last}",
            "email": f"{first.lower()}.{last.lower()}{uid}@example.com",
            "age": rng.randint(18, 65),
            "city": rng.choice(CITIES),
            "created_at": (base + timedelta(days=rng.randint(0, 300))).isoformat(),
        }

    orders = {}
    for oid in range(1, NUM_ORDERS + 1):
        items = []
        for _ in range(rng.randint(1, 3)):
            product, price = rng.choice(PRODUCTS)
            items.append({"product": product, "quantity": rng.randint(1, 4),
                          "unit_price": price})
        orders[oid] = {
            "id": oid,
            "user_id": rng.randint(1, NUM_USERS),
            "items": items,
            "total_price": round(sum(i["quantity"] * i["unit_price"] for i in items), 2),
            "status": rng.choice(ORDER_STATUSES),
            "created_at": (base + timedelta(days=rng.randint(0, 330))).isoformat(),
        }
    return users, orders


USERS, ORDERS = build_seed_data()


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
def envelope(data, **extra) -> dict:
    """Wrap a payload together with the two noisy fields."""
    # PLANTED CHANGE #5 (HARMLESS): the noisy fields now come FIRST, so the key
    # order differs from v1.  The parsed JSON is the same, so this must NOT be
    # flagged.
    return {
        "request_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
        **extra,
    }


def not_found(message: str) -> JSONResponse:
    return JSONResponse(status_code=404, content={
        "error": message,
        "request_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


class UserCreate(BaseModel):
    name: str
    email: str
    age: int
    city: str


# --------------------------------------------------------------------------- #
# Endpoints                                                                   #
# --------------------------------------------------------------------------- #
@app.get("/health")
async def health():
    # PLANTED CHANGE #5 (HARMLESS): keys reordered compared with v1.
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "request_id": str(uuid.uuid4()),
        "service": "user-order-api",
        "status": "ok",
    }


@app.get("/users")
async def list_users(limit: int = Query(10, ge=1, le=100)):
    # PLANTED BUG #4 (LATENCY REGRESSION): a slow "new feature" adds 300 ms.
    await asyncio.sleep(0.3)
    users = [USERS[uid] for uid in sorted(USERS)][:limit]
    return envelope(users, count=len(users))


@app.get("/users/{user_id}")
async def get_user(user_id: int):
    if user_id not in USERS:
        return not_found(f"user {user_id} not found")
    user = dict(USERS[user_id])
    # PLANTED BUG #1 (TYPE CHANGE): age is now returned as a string ("34"),
    # not an int (34).  Clients doing arithmetic on age will break.
    user["age"] = str(user["age"])
    return envelope(user)


@app.post("/users", status_code=201)
async def create_user(body: UserCreate):
    new_id = max(USERS) + 1
    user = {"id": new_id, **body.model_dump(),
            "created_at": datetime.now(timezone.utc).isoformat()}
    USERS[new_id] = user
    return envelope(user)


@app.get("/orders/{order_id}")
async def get_order(order_id: int):
    if order_id not in ORDERS:
        return not_found(f"order {order_id} not found")
    order = dict(ORDERS[order_id])
    # PLANTED BUG #2 (FIELD RENAME): `total_price` has been renamed to
    # `amount`.  Old clients reading `total_price` now get nothing.
    order["amount"] = order.pop("total_price")
    return envelope(order)


@app.get("/users/{user_id}/orders")
async def get_user_orders(user_id: int):
    # PLANTED BUG #3 (SERVER ERROR): a bad refactor crashes for every user
    # whose id is divisible by 7.
    if user_id % 7 == 0:
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
    if user_id not in USERS:
        return not_found(f"user {user_id} not found")
    orders = [o for o in ORDERS.values() if o["user_id"] == user_id]
    # PLANTED CHANGE #5 (HARMLESS): each order's keys are emitted in REVERSE
    # order.  Same data, different key order, so it must NOT be flagged.
    reordered = [{k: o[k] for k in reversed(list(o))} for o in orders]
    return envelope(reordered, user_id=user_id, count=len(reordered))
