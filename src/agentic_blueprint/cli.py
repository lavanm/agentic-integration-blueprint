"""``blueprint serve <component>`` runs one service; ``blueprint submit`` sends an order."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .config import Settings

COMPONENTS = ("crm", "inventory", "erp", "finance", "fulfillment", "orchestrator")


def build_app(component: str, settings: Settings) -> Any:
    from gateway_guardrails import RedisRateLimiter

    from .agents import create_finance_agent, create_fulfillment_agent, create_orchestrator
    from .systems import create_crm, create_erp, create_inventory

    limiter = RedisRateLimiter.from_url(settings.redis_url, prefix=f"blueprint:{component}") if settings.redis_url else None
    if component in ("crm", "inventory", "erp"):
        factory = {"crm": create_crm, "inventory": create_inventory, "erp": create_erp}[component]
        app, _ = factory(settings, limiter=limiter)
        return app
    http = httpx.AsyncClient(timeout=30.0)
    if component == "finance":
        return create_finance_agent(settings, http=http, limiter=limiter)
    if component == "fulfillment":
        return create_fulfillment_agent(settings, http=http, limiter=limiter)
    return create_orchestrator(settings, http=http, limiter=limiter)


async def submit(order: dict[str, Any], settings: Settings) -> dict[str, Any]:
    from .clients import A2APeer
    from .identity import TokenIssuer
    from .saga import StepError

    issuer = TokenIssuer(settings.jwt_secret, issuer=settings.issuer, subject="order-intake-cli")
    peer = A2APeer(settings.orchestrator_url, audience="orchestrator", scopes=["orders:submit"], issuer=issuer, timeout=120)
    try:
        return {"state": "completed", **await peer.ask("process-order", order)}
    except StepError as exc:
        return {"state": "not_completed", "code": exc.code, "error": str(exc)}
    finally:
        await peer.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="blueprint", description="Agentic order-to-cash integration blueprint.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run one service")
    serve.add_argument("component", choices=COMPONENTS)
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container default
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--log-level", default="info")
    send = sub.add_parser("submit", help="submit an order to the orchestrator")
    send.add_argument("order", type=Path, help="order JSON file")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.command == "serve":  # pragma: no cover - exercised by the container smoke test
        import uvicorn

        logging.basicConfig(level=args.log_level.upper(), format="%(message)s")
        uvicorn.run(build_app(args.component, settings), host=args.host, port=args.port, log_level=args.log_level, proxy_headers=False)
        return 0
    result = asyncio.run(submit(json.loads(args.order.read_text()), settings))
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0 if result.get("outcome") == "fulfilled" else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
