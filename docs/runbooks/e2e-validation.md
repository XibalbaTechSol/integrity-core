# Integrity Fleet Validation Standard (IFVS)

## Purpose
To provide a deterministic, repeatable process for verifying that an agent is fully integrated into the Integrity Protocol ecosystem.

## The 4-Point Evidence Chain
A validation is considered 'SUCCESSFUL' only if all four points are verified.

| Step | Layer | Action | Pass Criteria |
| :--- | :--- | :--- | :--- |
| 1 | **Identity** | `V2IdentityResolver.get_identity(did)` | Returns correct `AgentSubject` and `XNS Handle`. |
| 2 | **Commitment**| `integrity-cli vault anchor <payload>` | Returns a valid `tx_hash` and `leaf` index. |
| 3 | **Enforcement**| `bcc_middleware` intercept check | Result: `allow` linked to the anchor's `invocation_id`. |
| 4 | **Epistemic** | `super_cortex.memory_remember` | Memory ID returned; fact linked to `AgentSubject`. |

## Operational Commands
- **Resolver Test:** `python3 -c "from integrity_sdk.identity_resolver import resolver; print(resolver.get_identity('<DID>'))"`
- **Vault Anchor:** `uv run python -m integrity_cli.main vault anchor '<payload>'`
- **Memory Commit:** Use `mcp__super_cortex__memory_remember` with `namespace='xibalba.fleet'`.
