# Security and production hardening

The blueprint is secure by construction in the ways that matter architecturally
(audience-bound tokens, per-tool scopes, network policies, fail-closed guardrails,
idempotency). A few things are simplified so it runs anywhere; change them before production.

## Must change for production

| Blueprint default | Production |
|---|---|
| Tokens signed with a shared HMAC secret (`BLUEPRINT_JWT_SECRET`). Anyone holding it can mint any token. | Use your identity provider's workload identities (for example Microsoft Entra ID client credentials, or SPIFFE). Replace `TokenIssuer` with a token provider, and in each policy replace `hmac_secret_env` with `openid_config_url`, `issuers`, and `audiences` for your tenant. |
| SQLite systems of record. | Your real CRM/ERP behind an MCP adapter, or a managed database behind `Store`. |
| Saga state in orchestrator memory; dead letters logged. | Persist saga journals (database or durable workflow engine) and publish dead letters to a queue that pages an operator. |
| Plain HTTP inside the cluster. | mTLS through your service mesh, or TLS on each Service. |
| Front door open to the cluster. | Restrict the orchestrator NetworkPolicy to your ingress controller and put it behind your API gateway. |

Example production policy for the ERP with Entra ID:

```yaml
version: 1
name: erp
protocol: mcp
rules:
  - id: service-token
    jwt:
      openid_config_url: https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration
      issuers: [https://login.microsoftonline.com/<tenant-id>/v2.0]
      audiences: [api://erp-mcp]
  - id: write-scope
    match: {tools: [create_sales_order, cancel_sales_order, create_invoice]}
    jwt:
      openid_config_url: https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration
      audiences: [api://erp-mcp]
      required_claims: {roles: ERP.Write}
```

## LLM planner

- The model receives an order summary only (IDs, SKUs, quantities, totals), never tokens.
- It can only choose from a fixed step catalog; `enforce_policy` corrects anything else and
  records the correction. It cannot skip the credit check above the auto-approve limit.
- Any error, timeout, or invalid output falls back to deterministic rules.

## Reporting vulnerabilities

Use GitHub Security Advisories on this repository. Do not open public issues for vulnerabilities.
