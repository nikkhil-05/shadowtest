"""
v1_service.py — the CURRENT (known-good, "primary") version of a sample
e-commerce User/Order API.  Runs on port 8001.

    uvicorn sample_services.v1_service:app --port 8001

Data is generated in memory from a fixed random seed, so v1 and v2 start with
exactly the same users and orders.  Every response also contains two "noisy"
fields that change on EVERY call even when nothing is wrong:

    timestamp   – current server time
    request_id  – a random UUID

ShadowTest must learn on its own that these fields are noise.
"""
import random
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Sample User/Order API", version="1.0")

# --------------------------------------------------------------------------- #
# Deterministic seed data                                                     #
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
    return {
        "data": data,
        **extra,
        "request_id": str(uuid.uuid4()),                    # noisy: random every call
        "timestamp": datetime.now(timezone.utc).isoformat(),  # noisy: current time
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
    return {
        "status": "ok",
        "service": "user-order-api",
        "request_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/users")
async def list_users(limit: int = Query(10, ge=1, le=100)):
    users = [USERS[uid] for uid in sorted(USERS)][:limit]
    return envelope(users, count=len(users))


@app.get("/users/{user_id}")
async def get_user(user_id: int):
    if user_id not in USERS:
        return not_found(f"user {user_id} not found")
    return envelope(USERS[user_id])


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
    return envelope(ORDERS[order_id])


@app.get("/users/{user_id}/orders")
async def get_user_orders(user_id: int):
    if user_id not in USERS:
        return not_found(f"user {user_id} not found")
    orders = [o for o in ORDERS.values() if o["user_id"] == user_id]
    return envelope(orders, user_id=user_id, count=len(orders))
