"""Runs the whole blueprint (3 MCP systems + 3 A2A agents) on real ports for end-to-end tests."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import uvicorn

SECRET = "test-signing-secret-at-least-32-characters!"
os.environ["BLUEPRINT_JWT_SECRET"] = SECRET
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

from agentic_blueprint.agents import create_finance_agent, create_fulfillment_agent, create_orchestrator  # noqa: E402
from agentic_blueprint.config import Settings  # noqa: E402
from agentic_blueprint.identity import TokenIssuer  # noqa: E402
from agentic_blueprint.saga import LoggingDeadLetterSink  # noqa: E402
from agentic_blueprint.store import Store  # noqa: E402
from agentic_blueprint.systems import ErpFaults, create_crm, create_erp, create_inventory  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Server:
    def __init__(self, app: Any, port: int) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:  # pragma: no cover
                raise RuntimeError("server did not start")
            time.sleep(0.02)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@dataclass
class Stack:
    settings: Settings
    crm: Store
    inventory: Store
    erp: Store
    faults: ErpFaults
    dead_letters: LoggingDeadLetterSink

    def issuer(self, subject: str = "test-client") -> TokenIssuer:
        return TokenIssuer(SECRET, issuer=self.settings.issuer, subject=subject)

    def stock(self, sku: str) -> int:
        return int(self.inventory.query("SELECT available FROM stock WHERE sku = ?", (sku,))[0]["available"])

    def erp_order(self, order_id: str) -> dict[str, Any] | None:
        rows = self.erp.query("SELECT * FROM sales_orders WHERE order_id = ?", (order_id,))
        return dict(rows[0]) if rows else None


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    ports = {name: _free_port() for name in ("crm", "inventory", "erp", "finance", "fulfillment", "orchestrator")}
    base = {name: f"http://127.0.0.1:{port}" for name, port in ports.items()}
    settings = Settings(
        jwt_secret=SECRET,
        crm_url=f"{base['crm']}/mcp",
        inventory_url=f"{base['inventory']}/mcp",
        erp_url=f"{base['erp']}/mcp",
        finance_url=base["finance"],
        fulfillment_url=base["fulfillment"],
        orchestrator_url=base["orchestrator"],
    )
    faults = ErpFaults()
    dead_letters = LoggingDeadLetterSink()
    crm_app, crm_store = create_crm(settings)
    inv_app, inv_store = create_inventory(settings)
    erp_app, erp_store = create_erp(settings, faults=faults)
    http = httpx.AsyncClient(timeout=30)
    apps = {
        "crm": crm_app,
        "inventory": inv_app,
        "erp": erp_app,
        "finance": create_finance_agent(settings, http=http),
        "fulfillment": create_fulfillment_agent(settings, http=http),
        "orchestrator": create_orchestrator(settings, http=http, dead_letters=dead_letters),
    }
    servers = [_Server(app, ports[name]) for name, app in apps.items()]
    for server in servers:
        server.start()
    try:
        yield Stack(settings, crm_store, inv_store, erp_store, faults, dead_letters)
    finally:
        for server in servers:
            server.stop()
        for store in (crm_store, inv_store, erp_store):
            store.close()


@pytest.fixture(autouse=True)
def _reset_faults(request: pytest.FixtureRequest) -> Iterator[None]:
    yield
    if "stack" in request.fixturenames:
        stack: Stack = request.getfixturevalue("stack")
        stack.faults.fail_invoice_times = 0
        stack.faults.fail_cancel_times = 0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
