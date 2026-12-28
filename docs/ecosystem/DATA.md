# Data and Evidence Authority

## Boundary

Shield and Cortex keep customer content inside the declared customer boundary. Telemetry is metadata-first and edge-derived. Prompts, tool arguments, file contents, environment variables, stdout/stderr, URLs, filenames, repository names, exception messages, and stack traces are prohibited from export unless explicitly classified as permitted metadata.

## Integrity evidence

Receipts contain signed decisions and HMAC-protected identifiers. StateAnchor receives roots and opaque checkpoint commitments, not raw records, paths, identifiers, or PHI. Optional DecisionTrace annotations are labeled model-generated and non-authoritative.

## Cortex content

- Provenance metadata and content storage are separate.
- Content, indexes, blobs, embeddings, replicas, and encryption keys are purgeable.
- Historical roots may remain as non-content evidence but must not reconstruct PHI.
- A spot-check proves current provider retrieval for a fresh nonce; it does not prove permanent persistence.

## Retention and deletion

Retention is pack- and tenant-scoped. Purge removes content and required decryption material within the declared retention boundary, including searchable and replicated copies. The deletion evidence must identify what was removed, what non-content commitments remain, and what remains unverified.

## Provider and key handling

Remote provider keys remain host-managed and never enter browser-visible settings or trace payloads. Non-loopback provider endpoints require HTTPS. Device signing keys, agent identity keys, HMAC keys, and encryption keys have separate scopes and rotation/revocation procedures.

## Data classes

| Class | Examples | Default boundary |
|---|---|---|
| Identity | DID document, public keys, device binding | Public identity material; private keys stay outside harness roots |
| Policy | Signed pack metadata, rules, pack hash, version | Customer/operator control plane |
| Decision evidence | Decision, reason code, sequence, receipt references, hashes | Signed and locally verifiable; identifiers may be HMAC-protected |
| Provenance metadata | Event IDs, timestamps, content commitments, receipt references | Append-only; no customer content by implication |
| Customer content | Prompts, tool arguments, file contents, model output, PHI | Customer boundary; not exported by default |
| Derived data | FTS indexes, blobs, embeddings, cached projections | Purgeable within the declared retention boundary |
| External evidence | Anchor roots, checkpoints, Oracle/AIS results | Availability enhancement; never the only local enforcement path |

## Evidence semantics

An anchor root proves a commitment, not recovery of the records or content behind it.
Claims about live Oracle, BCC, public-chain, vendor, or production-PHI behavior require
the corresponding runtime evidence; source-level support alone is not deployment proof.
