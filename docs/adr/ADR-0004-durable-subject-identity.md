# ADR-0004: Durable subject identity (identity v2)

Status: ACCEPTED for the five decisions below (2026-12-12). Identity core, Oracle subject
routes, and `integrity init` / `register` / `memory` are implemented and merged to `main`
(integrity-core #260, #261, #262). Deployment of the Oracle subject routes is **unverified**:
neither `http://localhost:8080` nor `https://integrity-oracle.onrender.com` answered when this
was written, so whether a live database has migration `0028_subjects.sql` is unknown.
Date: 2026-12-12
Supersedes: nothing. Amends the identity sections of `docs/SPEC.md` v1.0.0 only if accepted.

## Context

The current three-tier identity stack has three structural defects that no amount of
patching fixes, because each is in the shape of the identity itself.

1. **The identifier is a key.** `did:integrity:<64-hex>` is `sha256(ed25519 pubkey)`
   (`integrity-sdk/integrity_sdk/crypto/suites.py:478` `compute_did_fingerprint`).
   Rotating the key changes the agent's identity. `docs/SPEC.md:181` requires that key
   rotation MUST NOT drop identity, so the identifier contradicts the specification it
   implements. Every credential, memory scope, and anchored root bound to the string
   becomes orphaned by a routine rotation.

2. **Registration is split across routes with no route holding the full guarantee.**
   Verified 2026-12-12:

   | Route | Proof of possession | Genesis memory gate | Open (no privileged party) |
   |---|---|---|---|
   | Rust `POST /v1/agent/register` | no (stores a caller-supplied key unverified) | yes | no (`REGISTRAR_ROLE`-provisioned primitives) |
   | Rust `POST /v1/agent/register/offchain` | yes | no | yes |
   | Python `POST /v1/agent/register` | no | no | yes |
   | Python `POST /v1/xns/claim` | no | n/a | yes (unauthenticated) |

3. **One key carries every purpose.** A single Ed25519 key signs telemetry, authorizes
   consequential actions, and rotates identity. Compromise of the cheapest signer is
   compromise of the whole subject. There is also no replay protection: the existing
   proof is a signature over canonical JSON with a +/-300 s window, no nonce, and no
   audience (`integrity-oracle/python/integrity_oracle/offchain_registration.py:126`).

Secondary, verified the same day: handles are keyed `keccak256(bytes(handle))` on-chain
(case-sensitive) and unique on `lower(handle)` in the Oracle directory, so two different
agents can share one lookup; and `xns_handles` is documented as deliberately independent
of chain state, so it cannot be treated as a chain mirror.

## Decision

Replace key-identified agents with **durable subjects that hold role-separated keys**,
and make every assertion a short-lived, audience-addressed, nonce-bound, body-bound
signed envelope.

### D1. Subject is random and unlinkable; keys rotate around it

```
did:integrity:agent:<26 lowercase base32 chars>       # 128 random bits
```

The `agent` segment cannot collide with the legacy 64-hex key-derived form, so both
coexist and a parser reports which trust model it is looking at
(`identity.subject.describe` returns `subject`, `legacy_key_did`, or `unknown`).
Legacy identifiers remain valid and are reported as non-rotatable; they are never
silently promoted to subjects. A memory scope, an ownership record, or a delegation
target MUST be a subject identifier, never a key identifier and never a handle.

### D2. Keys are role-separated, and a role is a purpose

| Role | May sign | Rationale |
|---|---|---|
| `subject` | `identity.rotate` | rewrites the key set, so it is the highest-value key and should be cold |
| `authorize` | `action.authorize` | uses authority; cannot rewrite its own authority |
| `telemetry` | `telemetry.span` | high volume, low value, freely rotatable |
| `device` | `device.attest` | binds an installation; device-bound, not portable |

A key may only sign envelopes of its role's type, enforced at signing *and* at
verification. The signer's role is read from the subject's key record, never from a
parameter supplied by the caller — the first test-driven iteration of this module
had exactly that bug and it is now a regression test.

### D3. Every assertion is an envelope, and the envelope is the security boundary

```
v, typ, sub, kid, aud, nonce, iat, exp, body, body_hash, sig
```

`sig` is over `ENVELOPE_DOMAIN || JCS(v, typ, sub, kid, aud, nonce, iat, exp, body,
body_hash)`. Consequences:

- **audience** stops a signature made for one verifier being replayed at another;
- **nonce** is verifier-issued and consumed atomically, so a captured message spends once;
- **exp/iat/lifetime bound** (default 120 s, verified max 600 s) stops long-lived capture;
- **body_hash** stops field substitution under a valid signature;
- **valid_at(iat)** judges the key by the signing instant, so evidence stays verifiable
  after a later rotation or revocation.

Verification order is fixed: structure, body binding, subject, audience, key policy,
time window, signature, and nonce last — so an unauthenticated caller cannot burn a
victim's nonces. Missing nonce store is a hard failure, not a skip
(`NonceStoreUnavailable`), because a verifier without replay protection does not know
it is verifying a fresh message.

### D4. Key updates are a hash-chained, signed rotation

An update names `prev_digest`, adds keys, and revokes keys. It is applied only to the
exact document state it names, so a stale but validly signed update cannot be spliced
forward. A rotation that would leave no valid `subject` key is refused; recovery is a
separate authorized operation, not a side effect.

### D5. A handle is a display alias with one canonical form

`NFKC -> casefold -> charset` via `identity.handles.canonical_handle`; the on-chain name
service must hash `canonical_handle(handle).encode()`, so both namespaces key the same
preimage. A handle carries no authority: it resolves to a subject, never the reverse,
and a released or registrar-revoked handle never transfers memory or membership.

### D6. Registration is open, and the gate is durable memory

One route, no privileged party: valid envelope + non-zero anchored memory root +
self-service handle claim. Registration proves *the subject exists and controls its key
at that instant*. It does not prove the agent is well-behaved, which is what AIS and the
evidence ledger are for.

## Trust statement (what a verified envelope does and does not establish)

Establishes: a named key, valid and unrevoked at the recorded signing instant, signed
exactly these claims, addressed to exactly this verifier, inside this short window, and
that the claims had not been presented before.

Does not establish: that the agent behaved correctly, that a human consented, that the
content is true, that the memory is complete, or that the key holder is the person or
company that owns the agent. Those are separate evidence classes; conflating them is the
error this ADR exists to remove.

## Consequences

Positive: identity survives rotation; a leaked telemetry key cannot authorize money; a
captured authorization cannot be replayed or re-addressed; old evidence remains
verifiable; one canonical handle rule; open registration without a registrar.

Costly and unresolved:

- **Migration — none, by decision.** The first draft planned a subject minted per existing
  `did:integrity:<64-hex>` identity plus a legacy label. The owner's 2026-12-12 decision (D5 below)
  removes that work: no agent identity is registered on chain, and an Oracle directory row is a
  recreatable record, not state that has to survive. Old key-DIDs stay parseable so old artifacts
  still verify; nothing is back-mapped and no credentials are rewritten.
- **Where the subject key lives.** Process-local enforcement is correctness, not
  isolation: an agent running under the same UID can read its own key, config, and
  database. Isolation requires a distinct-UID verifier or a jailed signer. This ADR does
  not deliver that, and no document may claim it does.
- **Nonce store is load-bearing.** A shared atomic store is required for any deployment
  with more than one verifier process; `InMemoryNonceStore` is for a single process and
  tests only.
- **Contract changes.** On-chain registration currently keys `sha256(pubkey)` into
  `AgentRegistry`; subjects need a registry that stores `subject -> key set` and
  supports rotation. That is new contract surface, not a patch.

## Decisions (accepted by the owner, 2026-12-12)

1. **Custody — host-held by default.** Private keys live outside the agent folder at mode
   0600, in the profile key store (`$INTEGRITY_DID_HOME`, default `~/.integrity/did`).
   **The caveat is real and must be stated in bold wherever this is described: a
   host-held key is readable by anything running as that user. An agent that can execute
   code can read its own signing keys. This is a correctness and audit control, not an
   isolation boundary.** Hardware or cold custody stays open for high-value production
   agents and is not required for the default tier.

2. **Delegation — deferred.** The four role-separated keys are the whole authority model
   in v2. No ephemeral session keys. Spend limits and action bounds belong to the
   policy/hook layer (BCC, Shield gate), not to identity: identity says who, policy says
   what is allowed.

3. **Recovery — guardian or operator only, with a veto window.** A subject may record a
   guardian DID at registration. Recovery requires the guardian's signed authorization,
   and if any current subject-role key is still active it may veto inside the window. A
   subject registered without a guardian is **unrecoverable** on total key loss. That is
   the documented price of anonymous, permissionless registration, and `integrity init`
   prints it rather than burying it in a document.

4. **Authority placement — the Oracle is primary.** Registration and resolution are
   Oracle routes: off-chain, gas-free, open to anyone with durable memory. An on-chain
   subject registry is an optional higher-trust tier, not a prerequisite. Consequence to
   state honestly: at the default tier a subject is *oracle-verified*, not
   *chain-verified* — the memory root in a registration body is owner-signed but not
   chain-checked.

5. **Legacy — v2 is the standard, and no migration is built.** Decided by the owner on
   2026-12-12. There is no agent identity on chain, and an Oracle registration is a directory
   row that can simply be re-created, so there is nothing to migrate and no back-compat shim to
   maintain. Consequences: (a) a key-derived `did:integrity:<64-hex>` remains parseable and is
   still accepted where an artifact older than v2 already carries one, but it is never promoted
   to a subject and never a valid target for a new memory scope, ownership record, or delegation;
   (b) the legacy Oracle registration routes are deprecated and scheduled for removal, not
   maintained in parallel; (c) existing Cortex namespaces are **not** re-owned by this decision —
   which agent, if any, owns `agent-agy`'s 1759 memories is a data question decided separately,
   and the engine denies an unlisted namespace rather than guessing.

## Implementation status (merged to `main`)

Built and tested:

- `integrity_sdk/identity/subject.py` — subject identifiers, legacy classification
- `integrity_sdk/identity/keys.py` — roles, purposes, key records, validity windows
- `integrity_sdk/identity/envelope.py` — sign/verify, nonce store, error classes
- `integrity_sdk/identity/document.py` — document, rotation, digest chain
- `integrity_sdk/identity/handles.py` — one canonical handle form
- `integrity_sdk/identity/registration.py` — `identity.register` build/verify + memory-root gate
- `integrity-oracle/python/integrity_oracle/subjects.py` — Postgres + in-memory stores,
  atomic single-use nonce consumption
- `integrity-oracle/python/integrity_oracle/handlers/subjects.py` — challenge, register,
  resolve, rotate
- `integrity-oracle/backend/migrations/0028_subjects.sql` — `subjects`, `subject_nonces`
- `integrity-cli/integrity_cli/subject_cmd.py` + `integrity init` — subject creation at a
  folder root, keys written outside it
- `integrity-cli/integrity_cli/memory_cmd.py` + `integrity memory add/search` — reads and writes
  this subject's Cortex memory; the CLI sends the namespace `self` and the engine resolves it from
  the token's principal, so there is no namespace argument to point at another agent (#262)

Measured: `integrity-sdk` 946 passed / 3 skipped, `integrity-oracle/python` 134 passed,
`integrity-cli` 247 passed. Focused new tests: 28 (SDK), 13 (Oracle routes), 8 (CLI).

Not built: on-chain subject registry; the guardian recovery flow (the decision is
recorded, the code is not written); memory-scope binding in Cortex; migration of existing
key-derived DIDs onto subjects.

