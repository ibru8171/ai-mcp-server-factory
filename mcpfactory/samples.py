"""Fictional sample resources and the app's workspace folder.

The workspace is where specs and the files they use live together: specs are workspace/*.yaml and data
is under workspace/data/. Paths inside a spec are relative to the workspace, so a spec can be served,
tested and exported unchanged. All sample people, orders and the ShopAPI host are made up.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
SHOP_HOST = "api.shopapi.example"

SAMPLE_NEEDS = (
    "An agent for our customer-support team. It should look up customers, orders and shipments in our "
    "orders.db database, check order and shipment status through ShopAPI (api.shopapi.example), search the "
    "FAQ and policy documents in the docs folder, and look up product prices in price_list.csv. It must never "
    "change or delete anything; refunds stay with humans."
)

FIRST = ["Asha", "Ben", "Chitra", "Daniel", "Elena", "Farid", "Grace", "Hari", "Isha", "Jonas", "Kavya", "Leo",
         "Meera", "Nikhil", "Olga", "Pranav", "Rhea", "Samir", "Tanvi", "Uday"]
LAST = ["Menon", "Clarke", "Iyer", "Okafor", "Rossi", "Haddad", "Lim", "Prasad", "Kapoor", "Berg", "Nair",
        "Silva", "Das", "Joshi", "Novak", "Rao", "Thomas", "Qureshi", "Bose", "Shetty"]
CITIES = ["Kochi", "Bengaluru", "Pune", "Chennai", "Jaipur", "Lucknow", "Mysuru", "Thrissur"]
STATUSES = ["delivered", "delivered", "delivered", "shipped", "packed", "cancelled", "returned"]


def workspace_dir() -> Path:
    return Path(os.getenv("MCPFACTORY_WORKSPACE", ROOT / "workspace")).resolve()


def build_orders_db(path: Path, seed: int = 11) -> Path:
    rng = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE customers (customer_id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT, city TEXT,
                                joined_on TEXT);
        CREATE TABLE orders (order_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(customer_id),
                             placed_on TEXT, status TEXT, total_inr REAL, items INTEGER);
        CREATE TABLE shipments (shipment_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(order_id),
                                carrier TEXT, tracking_no TEXT, status TEXT, expected_on TEXT);
        CREATE INDEX idx_orders_customer ON orders(customer_id);
        CREATE INDEX idx_shipments_order ON shipments(order_id);
    """)
    start = date(2026, 9, 1)
    for i in range(20):
        name = f"{FIRST[i]} {LAST[(i * 7) % len(LAST)]}"
        con.execute("INSERT INTO customers VALUES (?,?,?,?,?)",
                    (f"CUS-{1001 + i}", name, f"{FIRST[i].lower()}.{i + 1}@example.com", rng.choice(CITIES),
                     (start - timedelta(days=rng.randint(30, 700))).isoformat()))
    n = 0
    for i in range(20):
        for _ in range(rng.randint(1, 4)):
            n += 1
            oid = f"ORD-{50000 + n:05d}"
            placed = start + timedelta(days=rng.randint(0, 100))
            status = rng.choice(STATUSES)
            con.execute("INSERT INTO orders VALUES (?,?,?,?,?,?)",
                        (oid, f"CUS-{1001 + i}", placed.isoformat(), status, round(rng.uniform(299, 8999), 2),
                         rng.randint(1, 5)))
            if status in ("delivered", "shipped", "returned"):
                carrier = rng.choice(["BlueRiver Logistics", "QuickShip", "IndiPost Parcel"])
                con.execute("INSERT INTO shipments VALUES (?,?,?,?,?,?)",
                            (f"SHP-{70000 + n}", oid, carrier, f"TRK{rng.randint(10**8, 10**9 - 1)}",
                             {"delivered": "delivered", "shipped": "in transit", "returned": "returned to seller"}[status],
                             (placed + timedelta(days=rng.randint(2, 7))).isoformat()))
    con.commit()
    con.close()
    return path


def ensure_workspace(ws: Path | None = None) -> Path:
    """Create the workspace with the sample data the first time (never overwrites the user's files)."""
    ws = ws or workspace_dir()
    data = ws / "data"
    data.mkdir(parents=True, exist_ok=True)
    for src in SAMPLES.rglob("*"):
        if src.is_file():
            dst = data / src.relative_to(SAMPLES)
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    if not (data / "orders.db").exists():
        build_orders_db(data / "orders.db")
    return ws


# --- a mock of the fictional ShopAPI, for the test bench and the tests ----------------------------------
def shopapi_mock_transport(db_path: Path):
    """Return a transport that answers ShopAPI GET requests from the sample database."""

    def transport(method, url, headers, body, timeout, max_bytes):
        from urllib.parse import parse_qs, urlsplit

        parts = urlsplit(url)
        if parts.hostname != SHOP_HOST:
            return 502, {}, b'{"error": "the demo mock only knows api.shopapi.example"}'
        path = parts.path.removeprefix("/v1")
        con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            if m := re.fullmatch(r"/orders/(ORD-\d{5})", path):
                if method == "DELETE":
                    return 403, {}, b'{"error": "demo mock: cancelling is disabled"}'
                row = con.execute("SELECT * FROM orders WHERE order_id=?", (m.group(1),)).fetchone()
                return _reply(dict(row) if row else None, "order")
            if m := re.fullmatch(r"/orders/(ORD-\d{5})/shipment", path):
                row = con.execute("SELECT carrier, tracking_no, status, expected_on FROM shipments WHERE order_id=?",
                                  (m.group(1),)).fetchone()
                if row is None:
                    return 404, {"Content-Type": "application/json"}, b'{"error": "no shipment yet for this order"}'
                d = dict(row)
                d["latest_scan"] = {"delivered": "Delivered to customer", "in transit": "Arrived at sorting hub",
                                    "returned to seller": "Returned to origin"}.get(d["status"], d["status"])
                return _reply(d, "shipment")
            if path == "/products":
                q = (parse_qs(parts.query).get("q") or [""])[0].lower()
                rows = [r for r in _price_rows(db_path) if q in r["product"].lower() or q in r["category"].lower()]
                limit = int((parse_qs(parts.query).get("limit") or ["10"])[0])
                return _reply({"items": rows[:limit], "count": len(rows)}, "products")
            if m := re.fullmatch(r"/products/(SKU-\d{4})/stock", path):
                rng = random.Random(m.group(1))
                return _reply({"sku": m.group(1), "warehouses": [{"city": c, "units": rng.randint(0, 40)}
                                                                  for c in ("Kochi", "Pune", "Delhi")]}, "stock")
            return 404, {"Content-Type": "application/json"}, b'{"error": "not found"}'
        finally:
            con.close()

    return transport


def _reply(obj, what):
    if obj is None:
        return 404, {"Content-Type": "application/json"}, json.dumps({"error": f"{what} not found"}).encode()
    return 200, {"Content-Type": "application/json"}, json.dumps(obj).encode()


def _price_rows(db_path: Path) -> list[dict]:
    import csv

    path = db_path.parent / "price_list.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))
