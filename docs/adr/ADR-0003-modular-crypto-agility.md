# ADR-0003: Modular crypto-agility and post-quantum readiness

- **Status:** Accepted
- **Date:** 2026-12-04
- **Decision owner:** Integrity protocol maintainers

## Context

Accelerated NIST Post-Quantum Cryptography (PQC) timelines (FIPS 203, 204, 205), agency advisories regarding AI-assisted cryptanalysis, and harvest-now/forge-later threat models expose a structural risk in protocols that hardcode classical 32-byte `Ed25519` public keys and 64-byte signatures directly into wire schemas, DID resolvers, receipt logs, and smart contracts. Conversely, ad-hoc panic swaps to a single post-quantum lattice primitive create implementation and single-assumption risk, as well as algorithm-downgrade vulnerabilities when wire payloads self-declare verification algorithms.

## Decision

Integrity adopts a permanent, downgrade-proof **Modular Cryptographic Suite Architecture** (`SignatureSuite` + `CryptoSuiteRegistry`) across SDK, CLI, BCC, Oracle, Shield, Cortex, and on-chain registration:

1. **Self-Describing Multicodec Public Keys (Zero Downgrade Surface):**
   Verification MUST recover the `SignatureSuite` deterministically from the trusted or DID-bound `publicKeyMultibase` (`z` + `base58btc(multicodec_prefix || raw_pubkey)`), NEVER from an untrusted caller header.
2. **Canonical Suite Registry (`integrity_sdk.crypto.suites` / `integrity_oracle::crypto::suites` / `CryptoSuiteRegistry.sol`):**
   - `0x01` · `ed25519` (`0xed01`, 32B pk / 64B sig) — Classical high-throughput default (`[BUILT]`).
   - `0x03` · `ed448` (`0x8324`, 57B pk / 114B sig) — High-margin uncorrelated classical curve (`[BUILT]`).
   - `0x11` · `ml-dsa-44` (`0x9024`, 1312B pk / 2420B sig) — NIST FIPS 204 Category 2 (`[BUILT]`).
   - `0x10` · `ml-dsa-65` (`0x9124`, 1952B pk / 3309B sig) — NIST FIPS 204 Category 3 primary PQC suite (`[BUILT]`).
   - `0x12` · `ml-dsa-87` (`0x9224`, 2592B pk / 4627B sig) — NIST FIPS 204 Category 5 / CNSA 2.0 (`[BUILT]`).
   - `0x20` · `hybrid-ed25519-ml-dsa-65` (`0xa024`, 1984B pk / 3373B sig) — Domain-separated composite classical + PQC suite (`[BUILT]`).
3. **Strict `AND` Hybrid Composition with Transcript Binding:**
   `hybrid-ed25519-ml-dsa-65` signs `b"integrity.hybrid.ed25519-mldsa65.v1\x00" || message` with independent Ed25519 and ML-DSA-65 keys and requires BOTH signatures to verify. Domain separation prevents signature-stripping attacks against standalone Ed25519 endpoints.
4. **Backward-Compatible Hash-Bound DIDs (`did:integrity:<64-hex>`):**
   - `ed25519`: `sha256(raw_32B_pubkey)` — 100% byte-compatible with all deployed v1 identities and `AgentRegistry.register` records.
   - Non-Ed25519 suites: `sha256(multicodec_prefix || raw_pubkey)` — domain-separated across suite preimage spaces.
5. **On-Chain Emergency Deprecation Circuit-Breaker:**
   `CryptoSuiteRegistry.sol` maps `uint8 algId` to `ISignatureVerifier` implementations and allows `CIRCUIT_BREAKER_ROLE` to permanently deprecate any compromised `algId` in $O(1)$ gas without redeploying `AgentRegistry` or migrating `SovereignAgent` accounts.

## References

- [`docs/SPEC.md`](../SPEC.md) — normative §3.3 and §3.8
- [`docs/ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md`](../ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md) — execution authority (C12 / C2a)
- [`STATUS.md`](../../STATUS.md) — bounded current-state summary
