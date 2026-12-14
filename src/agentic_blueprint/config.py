"""Runtime configuration, read from environment variables (12-factor)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

POLICY_DIR = Path(__file__).resolve().parent / "policies"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    jwt_secret: str = field(repr=False, default="")
    issuer: str = "agentic-blueprint"
    crm_url: str = "http://crm:8000/mcp"
    inventory_url: str = "http://inventory:8000/mcp"
    erp_url: str = "http://erp:8000/mcp"
    finance_url: str = "http://finance:8000"
    fulfillment_url: str = "http://fulfillment:8000"
    orchestrator_url: str = "http://orchestrator:8000"
    db_path: str = ":memory:"
    seed_demo_data: bool = True
    redis_url: str | None = None
    auto_approve_limit: Decimal = Decimal("1000")
    llm_base_url: str | None = None
    llm_api_key: str | None = field(repr=False, default=None)
    llm_model: str = "gpt-4o-mini"
    policy_dir: Path = POLICY_DIR

    @classmethod
    def from_env(cls) -> Settings:
        secret = os.environ.get("BLUEPRINT_JWT_SECRET", "")
        if len(secret) < 32:
            raise RuntimeError("BLUEPRINT_JWT_SECRET must be set to at least 32 characters")
        return cls(
            jwt_secret=secret,
            issuer=_env("BLUEPRINT_ISSUER", cls.issuer),
            crm_url=_env("BLUEPRINT_CRM_URL", cls.crm_url),
            inventory_url=_env("BLUEPRINT_INVENTORY_URL", cls.inventory_url),
            erp_url=_env("BLUEPRINT_ERP_URL", cls.erp_url),
            finance_url=_env("BLUEPRINT_FINANCE_URL", cls.finance_url),
            fulfillment_url=_env("BLUEPRINT_FULFILLMENT_URL", cls.fulfillment_url),
            orchestrator_url=_env("BLUEPRINT_ORCHESTRATOR_URL", cls.orchestrator_url),
            db_path=_env("BLUEPRINT_DB_PATH", cls.db_path),
            seed_demo_data=_env("BLUEPRINT_SEED_DEMO_DATA", "true").lower() == "true",
            redis_url=os.environ.get("BLUEPRINT_REDIS_URL") or None,
            auto_approve_limit=Decimal(_env("BLUEPRINT_AUTO_APPROVE_LIMIT", "1000")),
            llm_base_url=os.environ.get("BLUEPRINT_LLM_BASE_URL") or None,
            llm_api_key=os.environ.get("BLUEPRINT_LLM_API_KEY") or None,
            llm_model=_env("BLUEPRINT_LLM_MODEL", cls.llm_model),
            policy_dir=Path(_env("BLUEPRINT_POLICY_DIR", str(POLICY_DIR))),
        )
