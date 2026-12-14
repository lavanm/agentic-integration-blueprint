"""Systems of record exposed to agents as MCP servers: CRM, Inventory, and ERP.

Each system is an independent service with its own database and its own guardrail
policy (``policies/<system>.yaml``). Write tools take an ``idempotency_key`` so that
agent retries are safe, and business outcomes are returned as structured data
(``status: approved | denied | reserved | insufficient_stock ...``) rather than
exceptions, so agents can reason about them.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from gateway_guardrails import GuardrailMiddleware, Policy, RateLimiter
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings
from .store import Store


class StockLine(BaseModel):
    sku: str = Field(pattern=r"^[A-Z0-9-]{2,32}$")
    quantity: int = Field(gt=0, le=10_000)


KeyField = Field(min_length=8, max_length=200, description="Unique per business operation; replays return the first result.")


def _guarded(server: MCPServer, name: str, settings: Settings, limiter: RateLimiter | None) -> Any:
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "system": name})

    server.custom_route("/healthz", methods=["GET"], include_in_schema=False)(health)
    server.custom_route("/readyz", methods=["GET"], include_in_schema=False)(health)
    policy = Policy.load(settings.policy_dir / f"{name}.yaml")
    app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")  # noqa: S104
    return GuardrailMiddleware(app, policy, limiter=limiter)


# -- CRM -----------------------------------------------------------------------------

CRM_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY, name TEXT NOT NULL, tier TEXT NOT NULL,
    credit_limit TEXT NOT NULL, open_balance TEXT NOT NULL, on_hold INTEGER NOT NULL DEFAULT 0
);
"""

DEMO_CUSTOMERS = [
    ("C-100", "Contoso Retail", "gold", "50000.00", "1200.00", 0),
    ("C-200", "Fabrikam Stores", "standard", "2000.00", "1500.00", 0),
    ("C-300", "Northwind Traders", "standard", "10000.00", "0.00", 1),
]


def create_crm(settings: Settings, *, limiter: RateLimiter | None = None) -> tuple[Any, Store]:
    store = Store(settings.db_path, CRM_SCHEMA)
    if settings.seed_demo_data:
        with store.transaction() as conn:
            conn.executemany("INSERT OR IGNORE INTO customers VALUES (?, ?, ?, ?, ?, ?)", DEMO_CUSTOMERS)
    server = MCPServer("crm", instructions="Customer master data and credit exposure.")

    @server.tool()
    def get_customer(customer_id: str) -> dict[str, Any]:
        """Return a customer's profile: tier, credit limit, open balance, hold flag."""
        rows = store.query("SELECT * FROM customers WHERE customer_id = ?", (customer_id,))
        if not rows:
            return {"status": "not_found", "customer_id": customer_id}
        row = rows[0]
        return {
            "status": "found",
            "customer_id": row["customer_id"],
            "name": row["name"],
            "tier": row["tier"],
            "credit_limit": row["credit_limit"],
            "open_balance": row["open_balance"],
            "on_hold": bool(row["on_hold"]),
        }

    @server.tool()
    def check_credit(customer_id: str, amount: str) -> dict[str, Any]:
        """Decide whether the customer can take on `amount` of additional exposure."""
        requested = Decimal(amount)
        customer = get_customer(customer_id)
        if customer["status"] != "found":
            return {"status": "denied", "reason": "unknown_customer"}
        if customer["on_hold"]:
            return {"status": "denied", "reason": "account_on_hold"}
        available = Decimal(customer["credit_limit"]) - Decimal(customer["open_balance"])
        if requested > available:
            return {"status": "denied", "reason": "insufficient_credit", "available": str(available)}
        return {"status": "approved", "available_after": str(available - requested), "tier": customer["tier"]}

    return _guarded(server, "crm", settings, limiter), store


# -- Inventory -------------------------------------------------------------------------

INVENTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS stock (sku TEXT PRIMARY KEY, available INTEGER NOT NULL CHECK (available >= 0));
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, sku TEXT NOT NULL,
    quantity INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reservations_order ON reservations (order_id);
"""

DEMO_STOCK = [("SKU-LAPTOP", 40), ("SKU-DOCK", 120), ("SKU-MONITOR", 5)]


def create_inventory(settings: Settings, *, limiter: RateLimiter | None = None) -> tuple[Any, Store]:
    store = Store(settings.db_path, INVENTORY_SCHEMA)
    if settings.seed_demo_data:
        with store.transaction() as conn:
            conn.executemany("INSERT OR IGNORE INTO stock VALUES (?, ?)", DEMO_STOCK)
    server = MCPServer("inventory", instructions="Stock levels and order reservations.")

    @server.tool()
    def get_stock(sku: str) -> dict[str, Any]:
        """Return available units for a SKU."""
        rows = store.query("SELECT available FROM stock WHERE sku = ?", (sku,))
        return {"sku": sku, "available": rows[0]["available"] if rows else 0}

    @server.tool()
    def reserve_stock(order_id: str, lines: list[StockLine], idempotency_key: str = KeyField) -> dict[str, Any]:
        """Reserve every line of an order atomically: all lines are reserved, or none."""

        def run(conn: Any) -> dict[str, Any]:
            shortages = []
            for line in lines:
                row = conn.execute("SELECT available FROM stock WHERE sku = ?", (line.sku,)).fetchone()
                available = row["available"] if row else 0
                if available < line.quantity:
                    shortages.append({"sku": line.sku, "requested": line.quantity, "available": available})
            if shortages:
                return {"status": "insufficient_stock", "order_id": order_id, "shortages": shortages}
            reservation_ids = []
            for line in lines:
                conn.execute("UPDATE stock SET available = available - ? WHERE sku = ?", (line.quantity, line.sku))
                rid = f"R-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO reservations VALUES (?, ?, ?, ?, 'held')",
                    (rid, order_id, line.sku, line.quantity),
                )
                reservation_ids.append(rid)
            return {"status": "reserved", "order_id": order_id, "reservation_ids": reservation_ids}

        return store.idempotent(idempotency_key, f"reserve:{order_id}", run)

    @server.tool()
    def release_reservation(order_id: str, idempotency_key: str = KeyField) -> dict[str, Any]:
        """Return an order's held stock to inventory (saga compensation)."""

        def run(conn: Any) -> dict[str, Any]:
            held = conn.execute(
                "SELECT reservation_id, sku, quantity FROM reservations WHERE order_id = ? AND status = 'held'", (order_id,)
            ).fetchall()
            for row in held:
                conn.execute("UPDATE stock SET available = available + ? WHERE sku = ?", (row["quantity"], row["sku"]))
                conn.execute("UPDATE reservations SET status = 'released' WHERE reservation_id = ?", (row["reservation_id"],))
            return {"status": "released", "order_id": order_id, "released": len(held)}

        return store.idempotent(idempotency_key, f"release:{order_id}", run)

    return _guarded(server, "inventory", settings, limiter), store


# -- ERP -----------------------------------------------------------------------------

ERP_SCHEMA = """
CREATE TABLE IF NOT EXISTS sales_orders (
    order_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, currency TEXT NOT NULL,
    total TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    invoice_id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE, amount TEXT NOT NULL, currency TEXT NOT NULL
);
"""


class ErpFaults:
    """Fault injection for resilience tests and game days (disabled by default)."""

    def __init__(self) -> None:
        self.fail_invoice_times = 0
        self.fail_cancel_times = 0


def create_erp(settings: Settings, *, limiter: RateLimiter | None = None, faults: ErpFaults | None = None) -> tuple[Any, Store]:
    store = Store(settings.db_path, ERP_SCHEMA)
    faults = faults or ErpFaults()
    server = MCPServer("erp", instructions="Sales orders and invoicing (system of record).")

    @server.tool()
    def create_sales_order(order_id: str, customer_id: str, currency: str, total: str, idempotency_key: str = KeyField) -> dict[str, Any]:
        """Book a sales order."""

        def run(conn: Any) -> dict[str, Any]:
            conn.execute(
                "INSERT INTO sales_orders VALUES (?, ?, ?, ?, 'booked')",
                (order_id, customer_id, currency, str(Decimal(total))),
            )
            return {"status": "booked", "order_id": order_id}

        return store.idempotent(idempotency_key, f"create_order:{order_id}", run)

    @server.tool()
    def cancel_sales_order(order_id: str, idempotency_key: str = KeyField) -> dict[str, Any]:
        """Cancel a booked sales order (saga compensation)."""
        if faults.fail_cancel_times > 0:
            faults.fail_cancel_times -= 1
            raise RuntimeError("ERP unavailable (injected fault)")

        def run(conn: Any) -> dict[str, Any]:
            updated = conn.execute(
                "UPDATE sales_orders SET status = 'cancelled' WHERE order_id = ? AND status = 'booked'", (order_id,)
            ).rowcount
            return {"status": "cancelled" if updated else "not_booked", "order_id": order_id}

        return store.idempotent(idempotency_key, f"cancel_order:{order_id}", run)

    @server.tool()
    def create_invoice(order_id: str, idempotency_key: str = KeyField) -> dict[str, Any]:
        """Invoice a booked sales order. This is the saga's pivot: once invoiced, the order is final."""
        if faults.fail_invoice_times > 0:
            faults.fail_invoice_times -= 1
            raise RuntimeError("ERP unavailable (injected fault)")

        def run(conn: Any) -> dict[str, Any]:
            order = conn.execute("SELECT total, currency, status FROM sales_orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None or order["status"] != "booked":
                return {"status": "not_invoiceable", "order_id": order_id}
            invoice_id = f"INV-{uuid.uuid4().hex[:10].upper()}"
            conn.execute("INSERT INTO invoices VALUES (?, ?, ?, ?)", (invoice_id, order_id, order["total"], order["currency"]))
            conn.execute("UPDATE sales_orders SET status = 'invoiced' WHERE order_id = ?", (order_id,))
            return {"status": "invoiced", "order_id": order_id, "invoice_id": invoice_id, "amount": order["total"]}

        return store.idempotent(idempotency_key, f"invoice:{order_id}", run)

    return _guarded(server, "erp", settings, limiter), store
