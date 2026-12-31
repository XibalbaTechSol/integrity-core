"""
Runtime configuration for the BCC middleware.

Every knob here is read from the environment (with `.env` support for local
dev) rather than hardcoded, because this service's security posture depends
on operators being able to point it at the right OPA server, chain RPC, and
deployed contract addresses per environment (local anvil vs. a real testnet)
without editing code.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from app import ais_zone, ontology_gate
from app.transport_security import is_production_env, validate_endpoint_url

load_dotenv()  # no-op in prod if no .env file is present; picks it up for local dev


#: Shortest accepted admin token. Chosen so a hex token from `openssl rand -hex 16` (32 chars, 128 bits) passes
#: and anything a person would type does not.
MIN_ADMIN_TOKEN_LENGTH = 32


def _bool_env(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _csv_env(name: str, default: tuple[str, ...]) -> frozenset[str]:
    value = os.getenv(name)
    if value is None:
        return frozenset(default)
    return frozenset(item.strip() for item in value.split(",") if item.strip())


def _action_classes_env(name: str) -> dict[str, str]:
    """The JSON object in `name` (intent_type -> action class), or {} when unset.

    Anything that is not a JSON object raises (the service refuses to start): a typo must not leave a
    map the operator did not intend deciding what a demoted agent may do. Settings.__post_init__
    validates the classes and merges the result over the shipped defaults."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return {}
    try:
        overrides = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} is not valid JSON: {exc}") from exc
    if not isinstance(overrides, dict):
        raise ValueError(f"{name} must be a JSON object of intent_type -> action class")
    return overrides


@dataclass
class Settings:
    # --- Cross-package shared env vars (see docs/INTERFACE_CONTRACT.md §3) ---
    opa_url: str = field(default_factory=lambda: os.getenv("OPA_URL", "http://localhost:8181"))
    oracle_url: str = field(default_factory=lambda: os.getenv("ORACLE_URL", "http://localhost:8080"))
    rpc_url: str = field(default_factory=lambda: os.getenv("RPC_URL", "http://localhost:8545"))
    chain_id: int = field(default_factory=lambda: int(os.getenv("CHAIN_ID", "31337")))
    deployments_file: str = field(
        default_factory=lambda: os.getenv("DEPLOYMENTS_FILE", str(Path(__file__).resolve().parents[2] / "deployments.local.json"))
    )
    # CORS origins for browser callers (e.g. the dashboard's health checks / Guided System
    # Test wizard) -- comma-separated, or "*". Without this, a browser fetch from a
    # different origin is blocked before it ever reaches an endpoint, even though a plain
    # curl (no CORS enforcement) works fine -- this was a real, previously-silent gap.
    cors_allowed_origins: str = field(default_factory=lambda: os.getenv("CORS_ALLOWED_ORIGINS", "*"))

    # --- Admin API authentication (app/main.py::require_admin) ---
    # Bearer token for every /v1/admin/* route. UNSET MEANS THE ADMIN API IS DISABLED (503), not open:
    # these routes change who may commit clinical intents, and they had no authentication at all.
    # Generate with e.g. `openssl rand -hex 32`. A set-but-short token is a startup error rather than a
    # weak secret that looks like protection.
    admin_token: str | None = field(default_factory=lambda: os.getenv("BCC_ADMIN_TOKEN") or None)

    # --- OPA policy document coordinates (§7) ---
    # We evaluate the whole `integrity/bcc` package document in one call rather
    # than only the `/allow` leaf so we can also read `violation` (for audit
    # logging) and `requires_baa` (to decide whether the on-chain BAA gate
    # applies) out of the *same* OPA evaluation as the allow/deny decision.
    # This is the identical Rego rule set the interface contract's
    # `/v1/data/integrity/bcc/allow` path evaluates -- see README "Integration
    # reconciliation" section for why integrity-sdk calling the narrower path
    # is still guaranteed to agree with us.
    opa_package_path: str = field(default_factory=lambda: os.getenv("OPA_PACKAGE_PATH", "/v1/data/integrity/bcc"))
    opa_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("OPA_TIMEOUT_SECONDS", "3.0")))

    # --- Signed policy pack (docs/design/bcc-shared-pack-migration.md, stage 2) ---
    # Everything here is optional and off by default: with none of it set, BCC decides with
    # policies/bcc.rego exactly as before. Setting BCC_POLICY_PACK_DIR turns on DUAL-RUN: the signed
    # pack is evaluated beside bcc.rego on every request, any disagreement is logged and counted, and
    # bcc.rego still decides. BCC_POLICY_ENGINE=pack then flips the decider; flipping it back is the
    # rollback. See app/pack_policy.py for the failure postures.
    policy_engine: str = field(default_factory=lambda: os.getenv("BCC_POLICY_ENGINE", "rego").strip().lower())
    policy_pack_dir: str | None = field(default_factory=lambda: os.getenv("BCC_POLICY_PACK_DIR") or None)
    # Pin the exact pack hash (`sha256:...`). Optional but recommended: with it, a pack that verifies
    # under a trusted signer but is not THE pack the operator approved is still refused.
    policy_pack_hash: str | None = field(default_factory=lambda: os.getenv("BCC_POLICY_PACK_HASH") or None)
    # Multibase Ed25519 public keys allowed to have signed the pack, comma-separated. Required with a pack.
    trusted_pack_signers: frozenset[str] = field(default_factory=lambda: _csv_env("BCC_TRUSTED_PACK_SIGNERS", ()))
    # A DEDICATED OPA for the pack. There is deliberately no fallback to `opa_url`: OpaClient owns, and
    # replaces, every policy under one fixed id prefix, and two gates' packs are both `policy.rego`, so
    # sharing one OPA would have each gate silently overwrite the other's pack.
    pack_opa_url: str | None = field(default_factory=lambda: os.getenv("BCC_PACK_OPA_URL") or None)
    # JSON file `{"agents": ["did:..."]}`: extra agents allowed to commit clinical intents, re-read when
    # it changes. A signed pack cannot carry a runtime data document, so the gate supplies it as input.
    clinical_allowlist_file: str | None = field(default_factory=lambda: os.getenv("BCC_CLINICAL_ALLOWLIST_FILE") or None)

    # --- Signed decision receipts (integrity-core B2 stage 3) ---
    # Set BCC_RECEIPT_DIR (with both key files) to record a signed, hash-chained, checkpointed receipt for every
    # decision made AFTER the commitment's signature verifies. Unauthenticated denials get none: the agent id
    # on them is attacker-chosen, so a receipt would attribute a forgery to a real agent. Unset = no receipts.
    receipt_dir: str | None = field(default_factory=lambda: os.getenv("BCC_RECEIPT_DIR") or None)
    receipt_key_file: str | None = field(default_factory=lambda: os.getenv("BCC_RECEIPT_KEY_FILE") or None)
    receipt_hmac_key_file: str | None = field(default_factory=lambda: os.getenv("BCC_RECEIPT_HMAC_KEY_FILE") or None)
    # Names this gate inside the receipts (as an HMAC, never in the clear).
    receipt_gate_id: str = field(default_factory=lambda: os.getenv("BCC_GATE_ID", "bcc-middleware"))
    receipt_checkpoint_every: int = field(default_factory=lambda: int(os.getenv("BCC_RECEIPT_CHECKPOINT_EVERY", "1000")))
    # A log is closed and a new epoch (new log_id, fresh chain) opened at whichever bound is hit first. 0 disables a bound.
    receipt_epoch_max_receipts: int = field(default_factory=lambda: int(os.getenv("BCC_RECEIPT_EPOCH_MAX_RECEIPTS", "50000")))
    receipt_epoch_max_age_seconds: float = field(default_factory=lambda: float(os.getenv("BCC_RECEIPT_EPOCH_MAX_AGE_SECONDS", "86400")))
    # Anchor each CLOSED receipt epoch's signed final checkpoint root on-chain (the evidence ActionAnchor, via the
    # existing anchor signer), so deleting the newest closed epoch becomes detectable. Needs epochs (the epoch bounds
    # above): without rotation nothing ever closes. Best-effort: a failed anchor stays pending and is retried; it never
    # blocks recording or a decision. OFF by default because it sends chain transactions.
    receipt_anchor_enabled: bool = field(default_factory=lambda: _bool_env("BCC_RECEIPT_ANCHOR_ENABLED", False))
    receipt_anchor_interval_seconds: int = field(default_factory=lambda: int(os.getenv("BCC_RECEIPT_ANCHOR_INTERVAL_SECONDS", "300")))
    # Which deployments-file entry receives the epoch roots. Empty means the evidence ActionAnchor, where they share
    # this service's signer slot with its per-flush batch roots; a verifier handed every RootAnchored root from that slot
    # then sees roots that are no epoch's and reports them as a removed epoch. Keeping the two apart needs a separate
    # ActionAnchor deployment named here (or a distinct signer), so the slot holds exactly this gate's epochs, which is
    # what verify_epoch_directory(anchored_roots=...) expects.
    receipt_anchor_contract_name: str = field(default_factory=lambda: os.getenv("BCC_RECEIPT_ANCHOR_CONTRACT_NAME", ""))
    # STRICT is the default: in enforce mode an allow whose receipt cannot be written is denied. Lenient lets it
    # through (receipt_status "failed" on the response, CRITICAL log). Shadow mode never blocks either way.
    lenient_receipts: bool = field(default_factory=lambda: _bool_env("BCC_LENIENT_RECEIPTS", False))

    # --- Commitment freshness / replay window ---
    # A signed commitment older than this is refused even if everything else
    # checks out -- this bounds how long a captured-and-replayed commitment
    # stays valid.
    max_commitment_age_ms: int = field(default_factory=lambda: int(os.getenv("BCC_MAX_AGE_MS", "60000")))

    # Quarantine reads run for every request. An RPC/oracle outage therefore
    # must not take down harmless traffic, but it must fail closed for actions
    # that can move value, change credentials, or bypass a control plane.
    # Values match exact intent types or the `claude_tool:<tool>:<risk_class>`
    # suffix emitted by the runtime hook.
    quarantine_fail_closed_intents: frozenset[str] = field(
        default_factory=lambda: _csv_env(
            "BCC_QUARANTINE_FAIL_CLOSED_INTENTS",
            (
                "chain_write",
                "destructive",
                "credential",
                "privileged",
                "EMR_WRITE",
                "DISPENSE_MEDICATION",
                "BILLING_SUBMISSION",
                "SECURE_EMR_WRITE",
                "CLINICAL_DATA_ACCESS",
            ),
        )
    )

    # --- Shadow (monitor-only) mode ---------------------------------------
    # The enterprise-adoption on-ramp: when true, run_intercept still runs the
    # full authorization gauntlet (signature, replay, freshness, OPA, BAA) and
    # still records every would-be decision to the audit trail, but it NEVER
    # blocks -- a commitment that would be denied under enforcement returns
    # `authorized=True, enforced=False, shadow_would_deny=True` with the reason
    # it *would* have been denied for. This lets an operator deploy the gate in
    # front of real agent traffic with zero production risk, watch the
    # "would-have-blocked" report accumulate, and only then flip to enforcement.
    # In shadow mode the circuit breaker is never tripped (observing, not
    # enforcing -- locking out a well-behaved agent for a violation we didn't
    # act on would be wrong). Observation is the safe adoption default: a
    # missing compliance pack or an unreviewed policy must not stop an agent.
    # Operators opt into blocking explicitly with BCC_SHADOW_MODE=false.
    shadow_mode: bool = field(default_factory=lambda: _bool_env("BCC_SHADOW_MODE", True))

    # --- AIS control-zone gate (app/ais_zone.py, main.py step 5a) -------------
    # OFF by default. Restricts a tool call by the agent's oracle-computed control zone:
    # green = read, draft, execute; yellow = read, draft; red = read; escalate always.
    #   off      no zone lookup, no change to any response (the pipeline is exactly what it was)
    #   shadow   a restriction is written to the audit trail as decision="shadow_deny"
    #            (reason_code AIS_ZONE_RESTRICTED) and the request CONTINUES through the remaining
    #            gates. It does not go through _deny, so it cannot switch off a later enforcing gate.
    #   enforce  a restriction goes through _deny like every other denial, so the global
    #            BCC_SHADOW_MODE still decides whether it blocks: with BCC_SHADOW_MODE=true (the
    #            default) "enforce" here is still only a would-deny.
    # Before enforce, check the oracle's zone policy (closed_loop_reward.zone_policy). Its default,
    # per_tier, gives every tier reachable thresholds. Under `absolute` (750 / 900 / 920 for all) a
    # tier 0-1 agent is always red and a tier 2 agent can never be green.
    ais_zone_mode: str = field(default_factory=lambda: os.getenv("BCC_AIS_ZONE_MODE", ais_zone.MODE_OFF))
    # What to do when the zone cannot be read (oracle down, 404 unknown agent, malformed body, and no
    # last-known-good): "allow" = the gate has no opinion; "restrict" = treat as red.
    ais_zone_unavailable: str = field(default_factory=lambda: os.getenv("BCC_AIS_ZONE_UNAVAILABLE", ais_zone.UNAVAILABLE_ALLOW))
    # intent_type -> read | draft | execute | escalate, EXACT match. Not in the map = execute.
    # BCC_AIS_ZONE_ACTION_CLASSES is a JSON object of OVERRIDES; __post_init__ merges it over
    # ais_zone.DEFAULT_ACTION_CLASSES, so after construction this is the full effective map.
    ais_zone_action_classes: dict[str, str] = field(default_factory=lambda: _action_classes_env("BCC_AIS_ZONE_ACTION_CLASSES"))

    # --- Ontology guardrail gate (app/ontology_gate.py, main.py step 4c) -------
    # OFF by default. Projects the signed commitment into an xb:ActionProposal
    # graph (xibalba-ontology) and runs the closed SHACL shape plus the
    # agent-registered / action-authorized / zone-permits-action ASK
    # preconditions BEFORE policy evaluation.
    #   off      the pipeline is exactly what it was
    #   shadow   a would-deny is audited (decision="shadow_deny") and the request
    #            CONTINUES through every later gate
    #   enforce  a denial blocks (subject to the global BCC_SHADOW_MODE, like the
    #            AIS zone gate: shadow deployments only ever record would-denies)
    # shadow/enforce refuse to START without BCC_ONTOLOGY_TENANT_ID (this
    # deployment's tenant) and BCC_ONTOLOGY_GRANTS_FILE (a TTL authority
    # snapshot of xb:AuthorityGrant + xb:FleetMembership triples) -- a gate that
    # cannot see any grants must fail at startup, not deny-or-allow by accident.
    ontology_gate_mode: str = field(default_factory=lambda: os.getenv("BCC_ONTOLOGY_GATE_MODE", ontology_gate.MODE_OFF))
    ontology_tenant_id: str | None = field(default_factory=lambda: os.getenv("BCC_ONTOLOGY_TENANT_ID") or None)
    ontology_grants_file: str | None = field(default_factory=lambda: os.getenv("BCC_ONTOLOGY_GRANTS_FILE") or None)

    # --- Circuit breaker ---
    circuit_breaker_violation_threshold: int = field(
        default_factory=lambda: int(os.getenv("BCC_CB_VIOLATION_THRESHOLD", "3"))
    )
    # DEV-TUNED DEFAULT, not a production recommendation: 60s, not the original 900s (15min).
    # Found live 2026-08-18: this shares one circuit breaker per agent DID across BOTH the
    # Claude Code hook (pretool_gate.py) and the Hermes/agy runtime (same identity, see that
    # file's own docstring on why they're deliberately unified) -- so background Hermes
    # activity tripping a real OPA policy denial (an agent-attributable violation, same as a
    # bad signature) locks out an unrelated interactive Claude Code session's Bash/Write/Edit
    # tools too, for however long this is set to. 900s of that during local development is
    # dead time with no attacker on the other end -- a real, observed adoption/DX cost, not a
    # hypothetical one. A production deployment facing real adversarial traffic should set
    # BCC_CB_LOCKOUT_SECONDS explicitly back up (900 or higher) -- this default trades away
    # containment speed against a genuine attacker for local-dev ergonomics, deliberately,
    # and that tradeoff is wrong for anything internet-facing.
    circuit_breaker_lockout_seconds: int = field(
        default_factory=lambda: int(os.getenv("BCC_CB_LOCKOUT_SECONDS", "60"))
    )

    # --- On-chain BAA check ---
    # Key looked up in deployments.<network>.json's `singletons` section (§6.6).
    # It's `SmartBAAFactory`, not `SmartBAA`: the FACTORY implements
    # `isBAAActive(coveredEntity, businessAssociate)`; the per-pair `SmartBAA`
    # escrow instances it creates do not. This is now a real deployed singleton
    # (bootstrapped by contracts/script/Deploy.s.sol), no longer a §6 gap.
    baa_contract_name: str = field(default_factory=lambda: os.getenv("BAA_CONTRACT_NAME", "SmartBAAFactory"))
    baa_check_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("BAA_CHECK_TIMEOUT_SECONDS", "5.0")))

    # --- Verification token (app/verification_token.py) ---
    # HMAC key for `POST /v1/bcc/intercept`'s `verification_token`. Unlike
    # the chain signer keys above, this doesn't custody real value -- it's
    # what makes the token an unforgeable (rather than trivially
    # recomputable-by-anyone) proof that THIS process actually evaluated and
    # approved a specific commitment, checkable later via
    # `POST /v1/bcc/verify_token` (PRODUCTION_GAPS.md §5). If unset, a random
    # secret is generated per-process-start: tokens are short-lived
    # "did this service just approve this" proofs, not long-term credentials,
    # so not surviving a restart is an accepted tradeoff (same in-memory,
    # single-process posture as nonce_store.py / circuit_breaker.py) -- set
    # this explicitly only if tokens need to remain verifiable across restarts.
    bcc_verification_secret: str = field(
        default_factory=lambda: os.getenv("BCC_VERIFICATION_SECRET") or secrets.token_hex(32)
    )

    # --- Merkle anchoring ---
    # The deployments-file `singletons` entry BCC batch roots anchor into: the v3 `ActionAnchor`
    # (owner question 8a of the v2 graph deletion plan). ActionAnchor keys roots on msg.sender,
    # so every root this service anchors lands in ONE slot, its signer address; per-agent
    # sub-roots are the leaves of each anchored batch root (see app/anchor.py).
    protocol_evidence_anchor_contract_name: str = field(
        default_factory=lambda: os.getenv("PROTOCOL_EVIDENCE_ANCHOR_CONTRACT_NAME", "ActionAnchor")
    )
    merkle_batch_size: int = field(default_factory=lambda: int(os.getenv("BCC_MERKLE_BATCH_SIZE", "8")))
    # Maximum time a low-traffic approved commitment may wait for a flush.
    # Size-triggered flushes still happen immediately when the batch fills.
    merkle_anchor_enabled: bool = field(default_factory=lambda: _bool_env("BCC_MERKLE_ANCHOR_ENABLED", True))
    merkle_anchor_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("BCC_MERKLE_ANCHOR_INTERVAL_SECONDS", "300"))
    )
    # Dev-only signer used to submit the anchorRoot() transaction. Never a
    # populated real value in committed config -- see .env.example.
    anchor_signer_private_key: str | None = field(
        default_factory=lambda: os.getenv("ANCHOR_SIGNER_PRIVATE_KEY")
    )

    # --- Score checkpoints / disputes (app/reputation.py, app/scoring_loop.py) ---
    # Closes the loop nothing else in the monorepo does: posts each agent's
    # oracle-computed AIS to AISRegistry as a checkpoint (SCORER_ROLE), and raises a
    # StakeVault dispute (DISPUTER_ROLE) when the oracle's own flagged-telemetry ratio crosses a
    # threshold. See app/reputation.py's module docstring for why this lives
    # in bcc_middleware rather than a new service or integrity-oracle itself.
    #
    # Falls back to anchor_signer_private_key when unset -- on today's
    # single-operator testnet deployment (deployments.baseSepolia.json's
    # protocolAddresses) oracleSigner/disputer/the anchor signer are the same
    # address, so a distinct key would just duplicate the same secret. Set
    # this explicitly once production key-separation happens.
    reputation_signer_private_key: str | None = field(
        default_factory=lambda: os.getenv("REPUTATION_SIGNER_PRIVATE_KEY")
    )
    score_sync_enabled: bool = field(default_factory=lambda: _bool_env("SCORE_SYNC_ENABLED", True))
    score_sync_interval_seconds: int = field(default_factory=lambda: int(os.getenv("SCORE_SYNC_INTERVAL_SECONDS", "300")))
    dispute_enabled: bool = field(default_factory=lambda: _bool_env("DISPUTE_ENABLED", True))
    # Minimum telemetry events in the lookback window before a flagged-ratio
    # is even considered -- prevents one flagged event out of one total from
    # reading as "100% flagged".
    dispute_min_events: int = field(default_factory=lambda: int(os.getenv("DISPUTE_MIN_EVENTS", "5")))
    dispute_flagged_ratio_threshold: float = field(default_factory=lambda: float(os.getenv("DISPUTE_FLAGGED_RATIO_THRESHOLD", "0.5")))
    # Bucket window the flagged-ratio is computed over -- one of the oracle's
    # allowed history buckets (backend::handlers::parse_bucket_interval).
    dispute_lookback_bucket: str = field(default_factory=lambda: os.getenv("DISPUTE_LOOKBACK_BUCKET", "1h"))
    # Basis points of an agent's currently-AVAILABLE (unlocked) stake to lock
    # per raised dispute, not the whole stake -- raising only locks funds
    # (see StakeVault.raiseDispute's NatSpec), so this is deliberately conservative;
    # an arbiter decides the actual slash amount at resolveDispute time.
    dispute_stake_bps: int = field(default_factory=lambda: int(os.getenv("DISPUTE_STAKE_BPS", "1000")))
    # Per-agent cooldown between automated disputes, so one ongoing
    # misbehavior pattern doesn't raise a fresh dispute every sync cycle.
    dispute_cooldown_seconds: int = field(default_factory=lambda: int(os.getenv("DISPUTE_COOLDOWN_SECONDS", "86400")))

    # --- Durable audit-report spool (app/spool.py) ---
    # `app/audit.py`'s report_decision/report_anchor_events are best-effort POSTs to the
    # oracle -- before this, a failed POST (oracle down, network blip) was logged once and
    # then permanently lost, the exact gap PRODUCTION_READINESS_PLAN.md's Workstream D names:
    # "a durable local export/spool queue in bcc_middleware so an oracle outage cannot
    # silently drop an audit report." See app/spool.py's own module docstring for the full
    # design and its disclosed single-process/single-replica scope limitation.
    spool_enabled: bool = field(default_factory=lambda: _bool_env("BCC_SPOOL_ENABLED", True))
    spool_db_path: str = field(
        default_factory=lambda: os.getenv("BCC_SPOOL_DB_PATH", str(Path(__file__).resolve().parents[1] / "data" / "audit_spool.sqlite3"))
    )
    # Base retry-cycle interval AND the base unit of each row's own exponential backoff
    # (`spool.py::_backoff_seconds`: `min(spool_max_backoff_seconds, spool_retry_interval_seconds * 2**attempts)`).
    spool_retry_interval_seconds: int = field(default_factory=lambda: int(os.getenv("SPOOL_RETRY_INTERVAL_SECONDS", "30")))
    spool_max_backoff_seconds: int = field(default_factory=lambda: int(os.getenv("SPOOL_MAX_BACKOFF_SECONDS", "900")))
    # Bound the amount of work one retry cycle can issue. Without this cap, a
    # long outage can make every due row fire at once when the oracle returns,
    # overwhelming its rate limiter and starving fresh audit reports.
    spool_retry_batch_size: int = field(default_factory=lambda: int(os.getenv("SPOOL_RETRY_BATCH_SIZE", "100")))
    # Upper bound on undelivered rows. At the cap a *new* report is refused and
    # counted (spool_metrics.dropped_total) -- rows already queued are never
    # deleted. 500k is ~a day of Oracle outage at the 2026-09-26 observed rate.
    spool_max_rows: int = field(default_factory=lambda: int(os.getenv("BCC_SPOOL_MAX_ROWS", "500000")))
    # Spool backend: "sqlite" (default) is one local file -- durable across process
    # restarts on a normal host, but ephemeral on container platforms whose
    # filesystem is wiped on spin-down/restart/redeploy (Render free tier).
    # "mongodb" stores the same queue in MongoDB Atlas, which survives host loss.
    spool_backend: str = field(
        default_factory=lambda: os.getenv("BCC_SPOOL_BACKEND", "sqlite").strip().lower()
    )
    spool_mongodb_uri: str = field(default_factory=lambda: os.getenv("BCC_SPOOL_MONGODB_URI", ""))
    spool_mongodb_db: str = field(default_factory=lambda: os.getenv("BCC_SPOOL_MONGODB_DB", "bcc_audit"))

    @property
    def pack_is_decider(self) -> bool:
        """The signed pack decides (not bcc.rego): engine 'pack' (OPA server) or 'wasm' (in-process)."""
        return self.policy_engine in ("pack", "wasm")

    @property
    def uses_opa_server(self) -> bool:
        """The pack is evaluated by a separate OPA server (pack mode, or rego dual-run beside a pack).

        True for every engine except 'wasm', which is the only in-process evaluator and the only one
        that needs no BCC_PACK_OPA_URL.
        """
        return self.policy_engine != "wasm"

    def __post_init__(self) -> None:
        # One __post_init__ only: a second definition in this class would silently replace this one.
        # Secure transport: plaintext only to loopback/private/compose hosts; a
        # public http:// OPA/oracle/RPC endpoint is refused at startup.
        validate_endpoint_url(self.opa_url, name="OPA_URL")
        validate_endpoint_url(self.oracle_url, name="ORACLE_URL")
        validate_endpoint_url(self.rpc_url, name="RPC_URL", allow_sensitive_query=True)
        if self.pack_opa_url:
            validate_endpoint_url(self.pack_opa_url, name="BCC_PACK_OPA_URL")
        if is_production_env() and self.cors_allowed_origins.strip() == "*":
            raise ValueError(
                "CORS_ALLOWED_ORIGINS=* is refused in production; list the dashboard origin(s) explicitly"
            )
        if self.policy_engine not in ("rego", "pack", "wasm"):
            raise ValueError(f"BCC_POLICY_ENGINE must be 'rego', 'pack' or 'wasm', got {self.policy_engine!r}")
        if self.spool_backend not in ("sqlite", "mongodb"):
            raise ValueError(f"BCC_SPOOL_BACKEND must be 'sqlite' or 'mongodb', got {self.spool_backend!r}")
        if self.spool_backend == "mongodb" and not self.spool_mongodb_uri.strip():
            raise ValueError("BCC_SPOOL_MONGODB_URI is required when BCC_SPOOL_BACKEND=mongodb")
        if self.ais_zone_mode not in ais_zone.MODES:
            raise ValueError(f"BCC_AIS_ZONE_MODE must be one of {', '.join(ais_zone.MODES)}, got {self.ais_zone_mode!r}")
        if self.ais_zone_unavailable not in ais_zone.UNAVAILABLE_POSTURES:
            raise ValueError(f"BCC_AIS_ZONE_UNAVAILABLE must be one of {', '.join(ais_zone.UNAVAILABLE_POSTURES)}, got {self.ais_zone_unavailable!r}")
        # Overrides are merged over the shipped map, so an operator restates only what they change. To take a
        # shipped entry away, map it to "execute" (which is also what an absent entry means).
        self.ais_zone_action_classes = {
            **ais_zone.DEFAULT_ACTION_CLASSES, **ais_zone.validate_action_classes(self.ais_zone_action_classes),
        }
        if self.ontology_gate_mode not in ontology_gate.MODES:
            raise ValueError(f"BCC_ONTOLOGY_GATE_MODE must be one of {', '.join(ontology_gate.MODES)}, got {self.ontology_gate_mode!r}")
        if self.ontology_gate_mode != ontology_gate.MODE_OFF:
            if not self.ontology_tenant_id:
                raise ValueError("BCC_ONTOLOGY_TENANT_ID is required when BCC_ONTOLOGY_GATE_MODE is not off")
            if not self.ontology_grants_file:
                raise ValueError("BCC_ONTOLOGY_GRANTS_FILE is required when BCC_ONTOLOGY_GATE_MODE is not off")
        if self.admin_token is not None and len(self.admin_token) < MIN_ADMIN_TOKEN_LENGTH:
            raise ValueError(f"BCC_ADMIN_TOKEN must be at least {MIN_ADMIN_TOKEN_LENGTH} characters (try `openssl rand -hex 32`)")
        if self.receipt_dir is not None and not (self.receipt_key_file and self.receipt_hmac_key_file):
            raise ValueError("BCC_RECEIPT_DIR requires BCC_RECEIPT_KEY_FILE and BCC_RECEIPT_HMAC_KEY_FILE")
        if self.receipt_dir is None and (self.receipt_key_file or self.receipt_hmac_key_file):
            raise ValueError("BCC_RECEIPT_KEY_FILE / BCC_RECEIPT_HMAC_KEY_FILE are set but BCC_RECEIPT_DIR is not")
        if self.receipt_anchor_enabled:
            if self.receipt_dir is None:
                raise ValueError("BCC_RECEIPT_ANCHOR_ENABLED requires BCC_RECEIPT_DIR")
            if not (self.receipt_epoch_max_receipts or self.receipt_epoch_max_age_seconds):
                raise ValueError("BCC_RECEIPT_ANCHOR_ENABLED requires receipt epochs (set BCC_RECEIPT_EPOCH_MAX_RECEIPTS or _MAX_AGE_SECONDS): without rotation no epoch ever closes")
            if self.receipt_anchor_interval_seconds <= 0:
                raise ValueError("BCC_RECEIPT_ANCHOR_INTERVAL_SECONDS must be greater than zero")
        if self.receipt_checkpoint_every < 1 or self.receipt_epoch_max_receipts < 0 or self.receipt_epoch_max_age_seconds < 0:
            raise ValueError("receipt checkpoint/epoch bounds must be positive (epoch bounds may be 0 to disable)")
        if self.merkle_anchor_interval_seconds <= 0:
            raise ValueError("merkle anchor interval must be greater than zero")
        if self.spool_retry_batch_size <= 0:
            raise ValueError("spool retry batch size must be greater than zero")
        if self.spool_max_rows <= 0:
            raise ValueError("spool max rows must be greater than zero")

    def load_deployments(self) -> dict:
        """
        Best-effort read of the shared deployments.local.json (§6). Missing
        file (common in dev before `contracts/` has deployed anything) or a
        missing key is NOT an error here -- callers (baa.py, anchor.py) are
        responsible for treating "no address configured" as "cannot verify"
        and failing closed where that matters (BAA), vs. best-effort where
        it doesn't (anchoring, see README).
        """
        path = Path(self.deployments_file)
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return {}

    @property
    def receipt_anchor_target(self) -> str:
        """Deployments-file name of the contract that receives receipt-epoch roots."""
        return self.receipt_anchor_contract_name or self.protocol_evidence_anchor_contract_name

    def contract_address(self, name: str) -> str | None:
        """
        Resolve a deployed contract address by name from the nested
        deployments-file shape (§6.6): `singletons` first (the common case —
        SmartBAAFactory, XibalbaAgentRegistry, DomainRegistry, …), then
        `cloneTemplates` (the 5 implementation contracts). Per-agent primitive
        instances are deliberately NOT in this file and are never resolved here
        — they come from the on-chain registry / oracle (see app/anchor.py).

        Also accepts the old flat `contracts` map as a fallback so a legacy
        deployments file still works, though nothing writes that shape anymore.
        """
        data = self.load_deployments()
        for section in ("singletons", "cloneTemplates", "contracts"):
            addr = data.get(section, {}).get(name)
            if addr:
                return addr
        return None


settings = Settings()
