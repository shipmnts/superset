# Superset MCP: per-user access via Octelium

## Intent & why

Today `superset-mcp` authenticates every MCP request as a single
config-defined Superset user (`MCP_DEV_USERNAME`). On staging this
defaults to `'admin'` when the env var is unset; on production it
requires an explicit admin-equivalent user. Either way, anyone with MCP
access gets that one account's full permissions, regardless of their own
Superset role. That blocks rolling MCP access out to the wider team, who
already have scoped (non-admin) Superset accounts.

Separately, `superset-mcp` currently runs in the shared `default`
Kubernetes namespace alongside unrelated workloads (`alex-*`, `docgen`,
`elasticsearch`, `turingbot`, etc.), with no network boundary beyond a
raw ClusterIP `Service`.

This design replaces the single shared identity with real per-user
access enforced by Superset's own existing RBAC, and isolates the MCP
workload behind Octelium — the zero-trust proxy already used for other
internal services (currently GKE `kubectl` access) — in its own
namespace.

## Goals

- Each MCP request acts as the real Superset user making it, not a
  shared admin/service account.
- Superset's existing roles (Admin/Alpha/Gamma/custom) are the sole
  source of truth for what an MCP session can do — no new permission
  system.
- `superset-mcp` is reachable only through Octelium — no direct
  ClusterIP/port-forward path left open.
- `superset-mcp` runs in its own namespace, not `default`.
- Works the same way in staging and production.

## Non-goals

- Not replacing Superset's RBAC model or adding a new permission layer —
  MCP must inherit whatever the logged-in user can already do in the
  Superset UI.
- Not implementing full OIDC/JWT issuance for MCP. Octelium does not
  natively mint a verifiable JWT for the services it fronts (confirmed
  against its docs), so this design does not pursue that path.
- Not covering machine-to-machine / non-interactive MCP access (e.g. CI
  bots). Current known usage is human developers only; out of scope
  until a concrete need appears.
- Not touching MCP's existing JWT-bearer-token code path
  (`MCP_AUTH_ENABLED`, `JWTVerifier`) — that remains dormant/unused.
  This design adds a separate, parallel trust mechanism instead of
  retrofitting JWT verification onto Octelium's plain headers.

## Anti-goals

(Things that would make this a failure even if it "technically works".)

- Any network path to `superset-mcp` that doesn't go through Octelium —
  e.g. a leftover `NodePort`/`LoadBalancer` Service, or a ClusterIP still
  reachable from other pods in `default`. The whole trust model depends
  on Octelium being the only way in.
- Silent misattribution: if identity resolution fails or is ambiguous,
  the request must be denied — never fall back to acting as a different
  or default user.
- Requiring ongoing per-person maintenance (e.g. a hand-maintained
  `{email: username}` map for the whole team) when a one-time email-sync
  cleanup achieves the same result with no ongoing burden.

## Constraints / confirmed facts

These were established by reading the actual code and docs, not assumed:

- Superset's `User.email` and Octelium's `users-config.yaml` emails will
  be kept in sync by the user as a one-time manual cleanup, done before
  rollout. This design assumes that's already true.
- Octelium does not forward a cryptographically verifiable identity
  assertion to upstream HTTP services by default. It *can* inject plain,
  unsigned headers via `addRequestHeaders` (CEL `eval`, e.g.
  `ctx.user.spec.email`) or a Lua plugin (confirmed against
  octelium.com/docs). There is no documented JWKS/public-key endpoint
  for an upstream to independently verify these headers.
- `superset/mcp_service/auth.py::load_user_with_relationships(email=...)`
  (~line 132) already does an exact `User.email == email` lookup with
  roles/groups eagerly loaded. This is the correct, existing function to
  reuse — no new user-lookup code is needed.
- MCP's JWT auth path (`MCP_AUTH_ENABLED`,
  `create_default_mcp_auth_factory` in `mcp_config.py:306`) validates JWT
  signatures but never bridges the result into `g.user`:
  `default_user_resolver` (`mcp_config.py:359`) is defined but unused
  anywhere in the codebase. This design does not fix that gap; it builds
  a separate, simpler bridge for the header-based case, since Octelium
  isn't issuing JWTs anyway.
- `get_user_from_request()` (`auth.py:176`) is the single existing hook
  point: if `g.user` is already set when it runs, it's used as-is;
  otherwise it falls back to `MCP_DEV_USERNAME`. Setting `g.user` earlier
  (before any tool's `@mcp_auth_hook` fires) is sufficient — no change to
  `get_user_from_request()` itself is needed.
- `fastmcp.server.dependencies.get_http_headers()` returns the raw
  incoming HTTP headers from within tool-execution context (confirmed by
  reading the installed `fastmcp` package). This is how the new code
  reads Octelium's injected header, without a custom Starlette
  `AuthenticationMiddleware` or a custom FastMCP `AuthProvider`.
- `MCP_RBAC_ENABLED` already defaults to `True` (`mcp_config.py:50`) and
  enforces Superset's existing permission model against `g.user` —
  nothing to change there.
- Current live state: `origin/production` already runs `superset-mcp` in
  the `default` namespace with `MCP_DEV_USERNAME` requiring an explicit
  env var (no `'admin'` default). `origin/staging` runs the same but
  defaults to `'admin'` if the env var is unset. Both are real,
  currently-deployed configurations, not drafts.
- Octelium's existing config (`~/Shipments/deployment/octelium/`) only
  has `mode: KUBERNETES` services today (kubectl API proxying for GKE
  clusters) — no existing `mode: HTTP` service to copy conventions from.
  The new Superset MCP service is this org's first Octelium HTTP-mode
  service.

## Decided design

### 1. Identity bridge (new code, `superset` repo)

Add a function — e.g. `resolve_trusted_header_user()` — in
`superset/mcp_service/auth.py`, called from **inside
`_setup_user_context()`** (line ~283), as the very first thing it does —
ahead of its existing `has_request_context()` / `g.pop("user", None)`
logic and ahead of `get_user_from_request()`.

This exact placement matters and is not arbitrary: `mcp_auth_hook`
(line 369) calls `with _get_app_context_manager(): user =
_setup_user_context()`. `_get_app_context_manager()` deliberately pushes
a **fresh** Flask app context per tool call, because FastMCP dispatches
concurrent tool calls via `asyncio.create_task()`, and without a fresh
context, concurrent calls would share one `g` namespace — one user's
identity could overwrite another's mid-flight. `_setup_user_context()`
is the only point that is simultaneously (a) inside that freshly-pushed
per-call context and (b) before the existing user lookup. Setting
`g.user` any earlier (e.g. "at the start of `mcp_auth_hook`", outside the
`with` block) would set it on the wrong, shared, long-lived context and
either be invisible once the fresh context is pushed, or get immediately
erased by the unconditional `g.pop("user", None)` that already runs
first in production (the deployed server never pushes a Flask *request*
context, only an app context, so that pop always fires). Getting this
wrong would reintroduce exactly the cross-request identity race the
existing fresh-context design exists to prevent — not a simple bug, but
one invisible under light testing and real under concurrent multi-user
load.

`resolve_trusted_header_user()` itself:

1. Call `fastmcp.server.dependencies.get_http_headers()`.
2. Check a shared-secret header (e.g. `X-MCP-Gateway-Secret`, value from
   a new `MCP_TRUSTED_PROXY_SECRET` config/env var) matches exactly. If
   missing or wrong, do nothing — fall through to the existing
   `MCP_DEV_USERNAME`/deny behavior, unchanged. This stops the identity
   header from being trusted if the service were somehow reached
   directly — defense in depth alongside the network isolation in part 2.
3. If the secret matches, read `X-User-Email`, **normalize it
   (`.strip().lower()`)**, and look up the user with a case-insensitive
   match on `User.email` (the existing `load_user_with_relationships()`
   does an exact `==` match — this call site does its own
   case-insensitive query instead of changing that shared helper's
   behavior for other callers). Email casing commonly differs between
   SSO-provisioned and manually-created accounts, and matching exactly
   would otherwise silently lock out real users after rollout — failing
   closed (deny) is acceptable per the anti-goals, but failing
   *unnecessarily* often isn't worth the support load.
4. If no user is found for that (normalized) email: deny the request.
   Do not fall through to `MCP_DEV_USERNAME` (anti-goal: no silent
   misattribution).
5. If found: set `g.user = user` (the same assignment
   `get_user_from_request()` already does at line 353) and return —
   everything downstream is unchanged.

Gated by a new config flag, e.g. `MCP_TRUSTED_HEADER_AUTH_ENABLED`
(default `False`), turned on only in staging/production
`superset-config.py` once Octelium is wired up.

Once this is live and verified in an environment, remove
`MCP_DEV_USERNAME` from that environment's config entirely — no admin
fallback left.

### 2. Kubernetes isolation (`deployment/{staging,production}/`)

- New namespace per environment (e.g. `superset-mcp`).
- Move the existing `superset-mcp` Deployment + Service (currently in
  `superset-deployment.yaml`, namespace `default`) into a new manifest
  in the new namespace.
- Copy (or scope down to only what MCP needs — DB creds,
  `MCP_TRUSTED_PROXY_SECRET`) `superset-secret` into the new namespace.
- Remove the old Deployment/Service from `default`.
- ClusterIP only — no ingress, no `NodePort`/`LoadBalancer`.
- **Add a `NetworkPolicy`** in the new namespace restricting ingress to
  only Octelium's in-cluster connector (by pod/namespace label — exact
  selector depends on how that connector is deployed, see open question
  below). A namespace alone provides no network isolation in Kubernetes:
  without this, any pod in any namespace could still reach the
  ClusterIP directly, which is exactly what the anti-goals section rules
  out. No `NetworkPolicy` exists anywhere in this repo today (checked),
  so this is new, not a copy of an existing pattern.

### 3. Octelium config (`~/Shipments/deployment/octelium/`, separate repo)

> **Open prerequisite — see "Open question" below before building this
> part.** Octelium's only existing config in this org (`mode: KUBERNETES`
> services proxying the GKE control-plane API, e.g.
> `kubernetes-prod-gke-service.yaml`'s `upstream.url: https://172.16.1.2`)
> reaches an external HTTPS endpoint, not an in-cluster pod-network
> ClusterIP. There is no existing `mode: HTTP` service in this org's
> config to confirm the gateway can route to a `*.svc.cluster.local`
> address at all.

- New `Service` (HTTP mode), one per environment (`nonprod/services/`,
  `prod/services/`), pointing at the new `superset-mcp-service`
  ClusterIP.
- `addRequestHeaders`: inject `X-User-Email: ctx.user.spec.email` and the
  shared-secret header.
- `authorization.policies`: reuse the existing
  `require-device-for-developers`, `deny-interns`, `global-default-deny`
  policies (same model as the `kubernetes-*-service.yaml` files), so MCP
  access follows the same group rules as everything else. No new policy
  types needed.

### 4. Rollout order

Staging first, verified end-to-end with a real non-admin developer
account, then production. `MCP_DEV_USERNAME` removal happens last, per
environment, only after the new path is confirmed working there.

## What's left to the builder

- Exact shared-secret value/rotation mechanism (a generated secret in
  `superset-secret`, referenced by both the Superset config and the
  Octelium service config) — any reasonable secret-management approach
  already used in this repo is fine.
- Exact namespace name and YAML file naming/layout — follow this repo's
  existing conventions under `deployment/{staging,production}/`.
- Unit/integration test coverage for `resolve_trusted_header_user()`
  (missing header, wrong secret, unknown email, happy path) — per this
  repo's conventions in `tests/unit_tests/mcp_service/`.
- The one-time Superset/Octelium email-sync cleanup itself is tracked
  separately and is not part of this code change.
- Apache license headers on any new `.py` file, per this repo's
  `CLAUDE.md`.
