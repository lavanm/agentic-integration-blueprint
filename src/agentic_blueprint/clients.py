"""Clients agents use to reach systems (MCP) and other agents (A2A).

Both translate transport and protocol failures into :class:`~agentic_blueprint.saga.StepError`
with an explicit ``retryable`` flag, which is what the saga engine needs to decide between
retrying, compensating, or stopping:

=====================================  =========  =========================
Failure                                retryable  code
=====================================  =========  =========================
connection error / timeout             yes        ``unavailable``
HTTP 429 (guardrail rate limit)        yes        ``rate_limited``
HTTP 5xx, MCP tool error               yes        ``upstream_error``
HTTP 401 / 403 (guardrail denied)      no         ``unauthorized`` / ``forbidden``
other HTTP 4xx, protocol errors        no         ``bad_request``
=====================================  =========  =========================
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, new_data_message
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, Role, SendMessageRequest, TaskState
from a2a.utils.constants import TransportProtocol
from google.protobuf.json_format import MessageToDict

from .identity import TokenIssuer
from .saga import StepError

_MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
_ids = itertools.count(1)


def _http_error(response: httpx.Response, target: str) -> StepError:
    status = response.status_code
    try:
        message = response.json().get("error", {}).get("message", response.text[:200])
    except (ValueError, AttributeError):
        message = response.text[:200]
    if status == 429:
        return StepError(f"{target}: {message}", retryable=True, code="rate_limited")
    if status >= 500:
        return StepError(f"{target}: HTTP {status} {message}", retryable=True, code="upstream_error")
    if status == 401:
        return StepError(f"{target}: {message}", retryable=False, code="unauthorized")
    if status == 403:
        return StepError(f"{target}: {message}", retryable=False, code="forbidden")
    return StepError(f"{target}: HTTP {status} {message}", retryable=False, code="bad_request")


class McpToolClient:
    """Calls tools on a Streamable HTTP MCP server with an audience-bound token."""

    def __init__(
        self,
        url: str,
        *,
        audience: str,
        scopes: list[str],
        issuer: TokenIssuer,
        http: httpx.AsyncClient,
    ) -> None:
        self.url = url
        self.audience = audience
        self.scopes = scopes
        self._issuer = issuer
        self._http = http

    async def call(self, tool: str, arguments: dict[str, Any], *, correlation_id: str | None = None) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        headers = {**_MCP_HEADERS, **self._issuer.headers(self.audience, self.scopes)}
        if correlation_id:
            headers["x-correlation-id"] = correlation_id
        target = f"{self.audience}.{tool}"
        try:
            response = await self._http.post(self.url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise StepError(f"{target}: timed out", retryable=True, code="unavailable") from exc
        except httpx.TransportError as exc:
            raise StepError(f"{target}: {exc.__class__.__name__}", retryable=True, code="unavailable") from exc
        if response.status_code != 200:
            raise _http_error(response, target)
        body = response.json()
        if "error" in body:
            raise StepError(f"{target}: {body['error'].get('message')}", retryable=False, code="bad_request")
        result = body.get("result", {})
        if result.get("isError"):
            text = " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
            raise StepError(f"{target}: {text or 'tool error'}", retryable=True, code="upstream_error")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        raise StepError(f"{target}: tool returned no structured content", retryable=False, code="bad_request")


class A2APeer:
    """Sends a skill request to another agent over A2A (JSON-RPC binding) and returns its data artifact."""

    def __init__(
        self,
        url: str,
        *,
        audience: str,
        scopes: list[str],
        issuer: TokenIssuer,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.audience = audience
        self.scopes = scopes
        self._issuer = issuer
        # One HTTP client per peer: the bearer token is audience-specific.
        self._http = httpx.AsyncClient(transport=transport, timeout=timeout)
        # A minimal card for the JSON-RPC endpoint; the agent's full card is public at
        # /.well-known/agent-card.json for discovery tools.
        self._card = AgentCard(
            name=audience,
            description="",
            version="",
            supported_interfaces=[
                AgentInterface(url=f"{self.url}/a2a", protocol_binding=TransportProtocol.JSONRPC, protocol_version="1.0")
            ],
            capabilities=AgentCapabilities(streaming=False),
        )

    async def ask(self, skill: str, payload: dict[str, Any], *, context_id: str | None = None) -> dict[str, Any]:
        self._http.headers.update(self._issuer.headers(self.audience, self.scopes))
        client = await create_client(self._card, ClientConfig(streaming=False, httpx_client=self._http))
        message = new_data_message({"skill": skill, "input": payload}, context_id=context_id, role=Role.ROLE_USER)
        target = f"{self.audience}.{skill}"
        try:
            async for event in client.send_message(SendMessageRequest(message=message)):
                if event.HasField("task"):
                    return _task_result(event.task, target)
        except StepError:
            raise
        except httpx.TimeoutException as exc:
            raise StepError(f"{target}: timed out", retryable=True, code="unavailable") from exc
        except httpx.TransportError as exc:
            raise StepError(f"{target}: {exc.__class__.__name__}", retryable=True, code="unavailable") from exc
        except httpx.HTTPStatusError as exc:
            raise _http_error(exc.response, target) from exc
        except Exception as exc:
            status = _status_from_exception(exc)
            if status is not None:
                raise StepError(f"{target}: HTTP {status}", retryable=status == 429 or status >= 500, code=_code(status)) from exc
            raise StepError(f"{target}: {exc}", retryable=False, code="bad_request") from exc
        raise StepError(f"{target}: agent returned no task", retryable=False, code="bad_request")

    async def aclose(self) -> None:
        await self._http.aclose()


def _restore_ints(value: Any) -> Any:
    """A2A data parts travel as protobuf Structs, where every number is a double."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _restore_ints(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_restore_ints(v) for v in value]
    return value


def _task_result(task: Any, target: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for artifact in task.artifacts:
        for item in get_data_parts(artifact.parts):
            if isinstance(item, dict):
                data.update(_restore_ints(item))
    state = task.status.state
    if state == TaskState.TASK_STATE_COMPLETED:
        return data
    if state == TaskState.TASK_STATE_REJECTED:
        # A business decision by the peer agent (e.g. credit denied): never retried.
        raise StepError(f"{target}: {data.get('reason', 'rejected')}", retryable=False, code=str(data.get("reason", "rejected")))
    if state == TaskState.TASK_STATE_FAILED:
        raise StepError(
            f"{target}: {data.get('error', 'failed')}",
            retryable=bool(data.get("retryable", False)),
            code=str(data.get("code", "agent_failed")),
        )
    raise StepError(f"{target}: unexpected task state {TaskState.Name(state)}", retryable=False, code="bad_request")


def _status_from_exception(exc: BaseException) -> int | None:
    current: BaseException | None = exc
    while current is not None:
        response = getattr(current, "response", None)
        if isinstance(response, httpx.Response):
            return response.status_code
        status = getattr(current, "status_code", None)
        if isinstance(status, int):
            return status
        current = current.__cause__ or current.__context__
    return None


def _code(status: int) -> str:
    return {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(status, "upstream_error" if status >= 500 else "bad_request")


def task_to_dict(task: Any) -> dict[str, Any]:
    """JSON view of an A2A task, for logs and CLI output."""
    result: dict[str, Any] = json.loads(json.dumps(MessageToDict(task, preserving_proto_field_name=True), default=str))
    return result
