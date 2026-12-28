---
title: Ontology
acronyms: [XB, SHACL, PROV-O, ODRL]
created: 2026-12-28
updated: 2026-12-28
type: concept
tags: [identity, compliance, sdk, infrastructure]
confidence: high
source_files:
  - integrity-sdk/integrity_sdk/ontology.py
  - bcc_middleware/app/ontology_gate.py
  - integrity-oracle/python/integrity_oracle/ontology_guard.py
  - packs/hipaa/controls.yaml
  - docs/archive/2026-design/ontology-primitive-question.md
  - docs/archive/2026-design/evidence-export.md
---

# Ontology

The **ontology** is the shared, versioned vocabulary (`xb:` terms, SHACL
shapes, SPARQL preconditions, JSON-LD context, and payload adapters) that
gives the same actor, span, grant, and evidence record the same meaning on
every Integrity Protocol surface — SDK, BCC middleware, oracle, Cortex,
Shield, Console, and pca-os. It lives in its own package,
[`xibalba-ontology`](https://github.com/XibalbaTechSol/xibalba-ontology)
(PyPI-style git dependency `xibalba-ontology[shacl]`), not in this repo;
this page is the protocol-side explainer.

The design maxim is: **probabilistic reasoning on the inside, formal
constraints on the outside.** Agents may reason freely; what crosses a
trust boundary must conform to a shape, be true in the graph, and be
governed by a [Policy Pack](../entities/policy-packs.md).

## Table of contents

- [Ontology is not a fifth primitive](#ontology-is-not-a-fifth-primitive)
- [Module layout](#module-layout)
- [Core identity model](#core-identity-model)
- [The guardrail stack](#the-guardrail-stack)
- [Domain modules](#domain-modules)
- [Using it from this repo](#using-it-from-this-repo)
- [Versioning](#versioning)

## Ontology is not a fifth primitive

The [foundational primitives](foundational-primitives.md) are four, and the
set is closed by argument. Ontology does not entail a new thesis clause:
it deepens Primitive #3 ([Authority](foundational-primitives.md) — may it
act, and for whom) and the interpretation of Primitive #4 evidence, by
fixing what terms *mean* before anyone argues about what they *prove*.
The full decision memo is archived at
`docs/archive/2026-design/ontology-primitive-question.md`.

## Module layout

`load_graph()` merges every module in `xibalba_ontology/ontology/`:

| Module | Contents |
|---|---|
| `integrity-core.ttl` | actors, execution spans/receipts, fleet membership, placement, AIS, packs, contact submissions, the action gate (proposals, grants, control zones) |
| `scope.ttl` | subject / identity / principal / instance split, accounts, workspaces, DID classes, namespace scope, ERC-8004 passports |
| `memory.ttl` | memory sources vs records, semantic/episodic/procedural/taxonomic/thought, the five axes (epistemic, lifecycle, visibility, bitemporal) |
| `telemetry.ttl` | session → run → turn/step, OTel spans vs signed execution spans |
| `clinical.ttl` | FHIR-aligned clinical records (pca-os) |
| `immunity.ttl` | Shield mesh: behavior descriptors, antibodies, bundles |
| `trading.ttl` | quant portfolios/orders/positions/trades |
| `compliance.ttl` | frameworks, controls, reason-code mappings, findings |
| `imports.ttl` | external-vocabulary manifest (FOAF, PROV-O, SKOS, ODRL, schema.org) — declared, not fetched at runtime |

## Core identity model

Five different questions, five different nodes — conflating them is how
fleet lists drifted apart historically:

- **Who is the durable actor?** `xb:Subject`. An `xb:Agent` *is* a subject;
  never mint a separate subject node for an agent.
- **What proves it right now?** `xb:Identity` — a credential
  (`xb:identityDid`, functional) linked by `xb:hasSubject` and activated by
  `xb:activeIdentity`. [DIDs](did.md) come in two forms:
  `did:integrity:agent:<26 base32>` durable subjects
  (`xb:DidClassSubject`) and legacy key-derived `did:integrity:<64 hex>`
  (`xb:DidClassKey`); the class is never silently promoted.
- **Where does it serve?** `xb:FleetMembership` → `xb:Tenant`. This reified
  relation is the *only* agent↔tenant edge; there is no direct
  agent→tenant property.
- **Under whose authority?** `xb:Principal` via `xb:controlledBy`
  (non-functional) and delegation via `xb:AuthorityGrant`. Control,
  membership, and delegation are independent facts.
- **What is running?** `xb:AgentInstance` — one process of a harness on one
  `xb:Host`, `xb:instanceOf` the durable agent. Disjoint from `xb:Agent`:
  placement is a fact about the instance, never the identity.

Accounts are logins, not principals and not tenants: an `xb:Account`
`xb:represents` exactly one principal and holds tenant-scoped roles via
`xb:AccountMembership`.

## The guardrail stack

Four layers, run cheapest-first, one decision envelope (`guard()`):

| Layer | Question | Mechanism |
|---|---|---|
| Shape | Is it well-formed? | SHACL (`shapes/*.shacl.ttl`, 26 shapes) |
| Truth | Is it true in this graph? | SPARQL ASK preconditions (10, in `queries/*.rq`) |
| Policy | What rule applies? | ODRL + signed [BCC](../concepts/bcc.md) packs (`packs/`) |
| Lineage | Who did it, from what, when? | PROV-O triples on spans/receipts/memory |

```python
from xibalba_ontology import guard
from xibalba_ontology.adapters import proposal_to_graph, proposal_uri

decision = guard(
    proposal_to_graph(payload),          # merge membership/grant/zone triples in
    shape="action-proposal",             # closed: one proposer, class, target, hash
    preconditions=["agent-registered", "action-authorized", "zone-permits-action"],
    bindings={"proposal": proposal_uri(payload)},
    now="2026-12-14T04:00:00Z",          # explicit clock: replays stay reproducible
)
# decision.allowed is False on ANY failure, including evaluation errors (fail-closed).
```

Escalate is exempt from both rank tests — a demoted agent must always be
able to hand the decision to a human — but still needs an in-tenant grant
and a zone. The BCC pack stage itself is not reimplemented in the package;
`guard()` authorizes the proposal, then the signed pack decides.

Evidence is not telemetry: `xb:Span`/`xb:ExecutionSpan` is signed and
intent-bound; `xb:OtelSpan` is observability data whose attributes are
untrusted and `owl:disjointWith` both `xb:Span` and `xb:ActionProposal`.
`xb:correlatesWith` links the two without equating them.

## Domain modules

- **Clinical** (`clinical.ttl`): FHIR-aligned records for the pca-os pilot
  — Patient/Practitioner, Encounter+Consent (with `consent-active` ASK),
  Condition, Observation (incl. wound assessments), MedicationRequest,
  AllergyIntolerance, CarePlan, SOAP notes, advance directives, referrals,
  Medicaid eligibility checks, EVV visits, clinical incidents. HIPAA pack
  governance attaches via `xb:governedBy`.
- **Immunity** (`immunity.ttl`): Shield mesh vocabulary — content-free
  behavior descriptors (closed shapes: raw content cannot even be
  expressed), signed antibodies as episodic memories, expiring signed
  bundles/rules with DP-noised provenance.
- **Trading** (`trading.ttl`): `xb:Order ⊑ xb:ActionProposal`, so the same
  gate binds capital movement; `xb:riskFraction` carries the 5% equity
  boundary (`trade-order` shape + `order-risk-within-limit` ASK).
- **Compliance** (`compliance.ttl`): the graduated evidence-export Phase B —
  `reason_code`/`intent_type` → formal `xb:Control` in a framework
  (HIPAA/SOC 2/ISO 42001), reified versioned `xb:ControlMapping`s scoped to
  a pack (cf. `packs/hipaa/controls.yaml`), findings and evidence reports.

## Using it from this repo

- `integrity-sdk/integrity_sdk/ontology.py` — registration/ERC-8004
  validation and hook-time proposal projection (`guard_tool_call`,
  `lineage_graph_from_hook`).
- `bcc_middleware/app/ontology_gate.py` — middleware-side gate wiring.
- `integrity-oracle/python/integrity_oracle/ontology_guard.py` — oracle-side
  guard.

Consumers keep their pydantic models; `xibalba_ontology.adapters` projects
payloads to triples (`agent_to_graph`, `membership_to_graph`,
`proposal_to_graph`, `authority_to_graph`, `erc8004_to_graph`,
`encounter_to_graph`, `antibody_to_graph`, `order_to_graph`, …). One error
type, `GuardrailViolation`, with a machine-readable `to_dict()` envelope.

## Versioning

Releases are Git tags on `XibalbaTechSol/xibalba-ontology`; consumers pin
the **tag** (`rev = "v0.8.0"` in `[tool.uv.sources]`), never a raw SHA of
an unmerged branch. v0.8.0 (2026-12-28) was a breaking cleanup: every
deprecated alias was removed (`xb:did`, `xb:withinTenant`, `xb:controls`,
the `xb:Operator` class, bare state names, `xb:MemoryDocument`, …) in
favour of the canonical terms above. Deprecations must name the release
that removes them.

`https://ontology.xibalba.solutions/` (the namespace host)

[PLANNED] is specified in the package repo (`docs/ontology/NAMESPACE.md`)
but the host currently has no DNS record, so the IRIs are identifiers, not
dereferenceable URLs. Distribution is the tagged package; `load_graph()`
never fetches `owl:imports` IRIs at runtime.
