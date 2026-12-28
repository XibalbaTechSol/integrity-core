"""
BCC Middleware -- pre-execution policy gating ("Behavioral Commitment Chain").

Request flow for POST /v1/bcc/intercept, in order (see inline comments for
why each step is where it is):

  0. Schema validation (FastAPI/pydantic, via BCCCommitment).
  1. Circuit breaker check -- cheap, no I/O, so it goes first.
  1b. Deployment-binding check (chain_id + verifying_contract) -- cheap, no
      I/O, no crypto, so it runs before the actual signature check. chain_id
      is checked unconditionally (Settings.chain_id always has a value);
      verifying_contract is checked only when this deployment has a
      configured XibalbaAgentRegistry address, so a local/dev/test topology
      with no deployments file configured (common -- see
      Settings.contract_address's own "missing key is NOT an error" rule)
      isn't turned into a blanket deny. Disclosed limitation, not a silent
      downgrade -- see docs/plans/2026-08-18-phase1-canonical-intent-
      encoding-proposal.md's "Real risks".
  2. Signature verification -- if we can't trust the commitment came from
     `agent_id`, nothing downstream matters.
  3. Nonce replay check.
  4. Freshness (timestamp) check.
  4b. Active quarantine check -- denies only if the agent's actor has stake POSITIVELY
      CONFIRMED held under an unresolved StakeVault dispute; fails OPEN (allows,
      logs a warning) if that can't be checked, since unlike step 6 this runs
      unconditionally for every request (app/quarantine.py). Closes
      PRODUCTION_GAPS.md §5's "nothing reads on-chain dispute state back into
      run_intercept" gap.
  4c. Ontology guardrail gate, OFF by default (BCC_ONTOLOGY_GATE_MODE;
      app/ontology_gate.py) -- projects the signed commitment into an
      xb:ActionProposal graph (xibalba-ontology), runs the closed SHACL shape,
      then agent-registered / action-authorized / zone-permits-action ASK
      preconditions over the graph merged with the TTL authority snapshot.
      Shape + truth BEFORE policy, cheapest-first; fail-closed on any input it
      cannot evaluate (missing snapshot, unreadable zone, broken graph).
  5. OPA policy evaluation -- FAIL CLOSED if OPA is unreachable/erroring.
  5a. AIS control-zone gate, OFF by default (BCC_AIS_ZONE_MODE) -- restricts
      the action class by the agent's oracle-computed zone (app/ais_zone.py).
      Not agent-attributable: never trips the circuit breaker.
  5b. Token budget check.
  6. On-chain BAA check, only if OPA flagged `requires_baa` -- FAIL CLOSED
     if we can't positively confirm an active BAA.
  7. Merkle batch admission + best-effort anchoring (not a gate -- see
     app/anchor.py).
  8. Best-effort audit reporting -- every allow AND deny decision (not just
     approved ones) is reported to the oracle's durable `audit_log` table
     (app/audit.py) so the dashboard's Audit Logs panel has a real event
     source. Never a gate; see app/audit.py's docstring for why.

Every deny path records *why* in the response `reason` field with a
consistent `SOME_CODE: detail` shape so operators/tests can pattern-match
on the failure category.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from app.baa import BAAStatus, check_baa_status
from app.canonical import SignatureVerificationError, verify_commitment_signature
from app import ais_zone, ontology_gate
from app.chain import resolve_control_zone, resolve_verification_tier
from app.quarantine import QuarantineStatus, check_quarantine_status, fail_closed_for_intent
from app.circuit_breaker import AgentCircuitBreaker
from app.config import Settings, settings as default_settings
from app.merkle import MerkleBatcher, leaf_hash
from app.nonce_store import NonceStore
from app.opa_client import OPADecision, OPAUnavailableError, evaluate as opa_evaluate
from app.receipt_anchor import anchor_pending_epochs
from app.gate_receipts import REASON_RECEIPT_UNAVAILABLE, REASON_REGO_DENY, REASON_REGO_PERMIT, BccReceipts, RecordResult
from integrity_sdk.core import ReceiptSetupError
from app.pack_policy import PackPolicy, PackPolicyError, requires_baa as pack_requires_baa
from app.token_budget import token_budget_enforcer
from app.schemas import (
    BCCCommitment,
    BCCInterceptResponse,
    ClinicalAllowlistRequest,
    ClinicalAllowlistResponse,
    PolicyPackReloadRequest,
    PolicyPackReloadResponse,
    HealthResponse,
    VerifyTokenRequest,
    VerifyTokenResponse,
)
from app import anchor as anchor_module
from app import audit as audit_module
from app import opa_client
from app import scoring_loop as scoring_loop_module
from app import spool as spool_module
from app import verification_token as verification_token_module

try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.trace import Status as OtelStatus, StatusCode as OtelStatusCode
    _otel_tracer = otel_trace.get_tracer("bcc_middleware")
except ImportError:
    otel_trace = None  # type: ignore[assignment]
    _otel_tracer = None  # type: ignore[assignment]

logger = logging.getLogger("bcc_middleware")

_score_sync_task: asyncio.Task | None = None
_spool_retry_task: asyncio.Task | None = None
_anchor_flush_task: asyncio.Task | None = None
_receipt_anchor_task: asyncio.Task | None = None
_audit_shutdown_started = False
_anchor_flush_lock = threading.Lock()


async def _score_sync_loop(settings: Settings) -> None:
    """
    Background loop, started at app startup: every
    `score_sync_interval_seconds`, runs one full run_sync_cycle over every
    agent the oracle knows about. Wrapped in try/except so one bad cycle
    (oracle hiccup, RPC blip) logs and retries on the next tick rather than
    killing the loop -- this is the ONLY thing that keeps agent scores
    moving on-chain at all today, so it must not silently stop running.
    """
    while True:
        try:
            result = await asyncio.to_thread(scoring_loop_module.run_sync_cycle, settings, now=time.time())
            pushed = sum(1 for r in result.results if r.score_pushed)
            disputed = sum(1 for r in result.results if r.dispute_raised)
            if result.errors:
                logger.warning("score sync cycle: %s", "; ".join(result.errors))
            else:
                logger.info(
                    "score sync cycle: %d agents seen, %d scores pushed, %d disputes raised",
                    result.agents_seen, pushed, disputed,
                )
        except Exception:
            logger.exception("score sync cycle crashed, will retry next interval")
        await asyncio.sleep(settings.score_sync_interval_seconds)


async def _spool_retry_loop(settings: Settings) -> None:
    """
    Background loop, started at app startup: every
    `spool_retry_interval_seconds`, retries every audit-report row currently
    due (see app/spool.py::run_retry_cycle). Same try/except-and-continue
    posture as _score_sync_loop -- one bad cycle logs and retries on the
    next tick rather than killing the loop, since this is the only thing
    that ever drains the durable spool outside a manual trigger.
    """
    while True:
        try:
            result = await asyncio.to_thread(spool_module.run_retry_cycle, settings)
            if result.attempted:
                logger.info(
                    "spool retry cycle: %d attempted, %d delivered, %d still pending",
                    result.attempted, result.delivered, result.still_pending,
                )
        except Exception:
            logger.exception("spool retry cycle crashed, will retry next interval")
        await asyncio.sleep(settings.spool_retry_interval_seconds)


async def _anchor_flush_loop(settings: Settings) -> None:
    """Flush partial Merkle batches on a bounded periodic cadence."""
    while True:
        await asyncio.sleep(settings.merkle_anchor_interval_seconds)
        flush_task = asyncio.create_task(
            asyncio.to_thread(_flush_and_anchor, settings, require_full=False)
        )
        try:
            await asyncio.shield(flush_task)
        except asyncio.CancelledError:
            # ``to_thread`` cannot stop work that is already running. Wait for
            # the single-flight claim/submit/report cycle before lifespan exits
            # so it cannot outlive this service instance unnoticed.
            await flush_task
            raise
        except Exception:
            logger.exception("periodic Merkle anchor cycle crashed, will retry next interval")


async def _receipt_anchor_loop(settings: Settings) -> None:
    """Anchor closed receipt epochs on a bounded periodic cadence (app/receipt_anchor.py). Best-effort."""
    while True:
        await asyncio.sleep(settings.receipt_anchor_interval_seconds)
        if receipts is None:
            continue
        sweep_task = asyncio.create_task(asyncio.to_thread(anchor_pending_epochs, settings, receipts))
        try:
            await asyncio.shield(sweep_task)
        except asyncio.CancelledError:
            await sweep_task  # a running sweep cannot be stopped mid-transaction; let it finish before shutdown continues
            raise
        except Exception:
            logger.exception("periodic receipt-epoch anchor sweep crashed, will retry next interval")


async def _drain_audit_reports(timeout: float = 10.0) -> None:
    """Drain audit tasks admitted before shutdown, with a hard deadline.

    The shutdown gate prevents new work from being admitted while this function
    drains. Re-checking the set handles tasks whose completion callbacks have not
    run yet, and cancelled/finished tasks are consumed so shutdown does not emit
    unhandled-task warnings.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while _audit_report_tasks:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.wait(list(_audit_report_tasks), timeout=remaining)

    if _audit_report_tasks:
        pending = list(_audit_report_tasks)
        logger.warning(
            "shutdown: %d audit report(s) still in flight after %.0fs, giving up "
            "on the ASGI shutdown wait (the underlying thread may still be running)",
            len(pending),
            timeout,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        _audit_report_tasks.difference_update(pending)


async def _init_pack_policy(settings: Settings) -> None:
    """Load the signed pack if one is configured (or required).

    Pack mode REFUSES TO START if the pack does not verify or install: the operator asked for the pack to
    decide, and quietly falling back to bcc.rego would be a different policy than the one they approved.
    In dual-run the pack is advisory, so a failure is logged loudly, surfaced on /health, and bcc.rego
    keeps deciding.
    """
    global pack_policy, pack_policy_error
    pack_policy, pack_policy_error = None, None
    if not settings.pack_is_decider and not settings.policy_pack_dir:
        return
    try:
        pack_policy = await asyncio.to_thread(PackPolicy.load, settings)
    except PackPolicyError as exc:
        if settings.pack_is_decider:
            raise
        pack_policy_error = str(exc)
        logger.error("policy pack not loaded, dual-run disabled (bcc.rego still decides): %s", exc)


def _init_receipts(settings: Settings) -> None:
    """Open the receipt log if configured. A log or key that cannot be used REFUSES START: carrying on without
    the evidence the operator asked for, or beside a log that fails verification, would be silent."""
    global receipts
    receipts = None
    try:
        receipts = BccReceipts.from_settings(settings)
    except ReceiptSetupError as exc:
        logger.critical("receipts are configured but unusable, refusing to start: %s", exc)
        raise
    if receipts is not None:
        logger.info("decision receipts on: log %s, signer %s, %s", receipts.health()["log_id"], receipts.signer_key,
                    "lenient" if receipts.lenient else "strict")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _score_sync_task, _spool_retry_task, _anchor_flush_task, _receipt_anchor_task, _audit_shutdown_started
    _audit_shutdown_started = False
    await _init_pack_policy(default_settings)
    _init_receipts(default_settings)
    if default_settings.score_sync_enabled:
        _score_sync_task = asyncio.create_task(_score_sync_loop(default_settings))
    if default_settings.spool_enabled:
        _spool_retry_task = asyncio.create_task(_spool_retry_loop(default_settings))
    if default_settings.merkle_anchor_enabled:
        _anchor_flush_task = asyncio.create_task(_anchor_flush_loop(default_settings))
    if default_settings.receipt_anchor_enabled and receipts is not None:
        _receipt_anchor_task = asyncio.create_task(_receipt_anchor_loop(default_settings))
    try:
        yield
    finally:
        background_tasks = [
            task
            for task in (_score_sync_task, _spool_retry_task, _anchor_flush_task, _receipt_anchor_task)
            if task is not None
        ]
        for task in background_tasks:
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        _score_sync_task = None
        _spool_retry_task = None
        _anchor_flush_task = None
        _receipt_anchor_task = None
        _audit_shutdown_started = True
        await _drain_audit_reports()
        if receipts is not None:
            await asyncio.to_thread(receipts.close)


app = FastAPI(title="BCC Middleware", version="3.0.0", lifespan=lifespan)

_cors_origins = default_settings.cors_allowed_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _cors_origins == "*" else [o.strip() for o in _cors_origins.split(",") if o.strip()],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

# Process-local state. See nonce_store.py / circuit_breaker.py docstrings
# for why in-memory is an accepted scope limitation for this service today
# (single replica dev/demo topology) rather than a correctness bug.
circuit_breaker = AgentCircuitBreaker(
    violation_threshold=default_settings.circuit_breaker_violation_threshold,
    lockout_duration_seconds=default_settings.circuit_breaker_lockout_seconds,
)
nonce_store = NonceStore()
batcher = MerkleBatcher(batch_size=default_settings.merkle_batch_size)

# Signed decision receipts (app/gate_receipts.py), opened at startup when BCC_RECEIPT_DIR is set. None = disabled.
receipts: BccReceipts | None = None


@dataclass
class _Trace:
    """What the pipeline learned about one request, for its receipt. Filled in as stages complete."""

    authenticated: bool = False  # the commitment's signature verified: only then does a decision get a receipt
    outcome: "_PolicyOutcome | None" = None
    result: "RecordResult | None" = None  # set once a receipt for this request has been attempted


# The signed policy pack (app/pack_policy.py), loaded at startup when BCC_POLICY_PACK_DIR is set.
# None means "not configured" (bcc.rego decides alone) or "failed to load while only dual-running";
# `pack_policy_error` says which. In pack mode a load failure stops the service instead.
pack_policy: PackPolicy | None = None
pack_policy_error: str | None = None


@dataclass(frozen=True)
class _PolicyOutcome:
    """The two things the pipeline needs from policy, whichever engine produced them."""

    allow: bool
    reasons: str  # shown to the caller after "OPA_REJECTION: " when denied
    requires_baa: bool
    # What a receipt records about this decision (app/gate_receipts.py). `pack_hash` is set only when the signed
    # pack DECIDED; under bcc.rego (including dual-run, where the pack is advisory) it is None.
    reason_code: str = ""
    controls: tuple = ()
    pack_hash: str | None = None


def _rego_outcome(decision: OPADecision) -> _PolicyOutcome:
    return _PolicyOutcome(
        allow=decision.allow,
        reasons="; ".join(decision.violations) or "policy denied without a specific reason",
        requires_baa=decision.requires_baa,
        reason_code=REASON_REGO_PERMIT if decision.allow else REASON_REGO_DENY,
    )


async def _policy_outcome(settings: Settings, opa_input: dict, intent_type: str) -> _PolicyOutcome:
    """Decide the commitment with the configured engine. Raises OPAUnavailableError to fail closed.

    * engine "pack": the signed pack decides; bcc.rego is not consulted. Any failure to evaluate it is
      reported as OPAUnavailableError, so it denies and never counts against the agent.
    * engine "rego" (default): bcc.rego decides exactly as before. If a pack is loaded it is evaluated
      CONCURRENTLY and compared (dual-run); nothing about that comparison can change the response or
      raise -- a failing or disagreeing pack is logged and counted, never acted on.
    """
    policy = pack_policy
    if settings.pack_is_decider:
        if policy is None:
            raise OPAUnavailableError(f"policy engine {settings.policy_engine!r} is selected but no pack is loaded ({pack_policy_error})")
        try:
            verdict = await policy.decide(opa_input)
        except PackPolicyError as exc:
            raise OPAUnavailableError(str(exc)) from exc
        reasons = "" if verdict.allow else f"{verdict.reason_code}: denied by policy pack {policy.name} {policy.version}"
        return _PolicyOutcome(
            allow=verdict.allow, reasons=reasons, requires_baa=pack_requires_baa(intent_type),
            reason_code=verdict.reason_code, controls=tuple(verdict.controls), pack_hash=policy.pack_hash,
        )

    if policy is None:
        return _rego_outcome(await opa_evaluate(settings, opa_input))

    old, new = await asyncio.gather(
        opa_evaluate(settings, opa_input), policy.decide(opa_input), return_exceptions=True
    )
    if isinstance(old, BaseException):
        raise old  # bcc.rego failing is handled exactly as it always was
    if isinstance(new, BaseException):
        policy.stats.record(error=True)
        logger.warning("policy pack dual-run could not evaluate (bcc.rego decided): %s", new)
    else:
        difference = PackPolicy.divergence(old, new, intent_type)
        policy.stats.record(divergence=difference)
        if difference is not None:
            logger.warning(
                "POLICY DIVERGENCE agent=%s intent_type=%s pack=%s: %s",
                opa_input.get("agent_id"), intent_type, policy.pack_hash[:19], difference,
            )
    return _rego_outcome(old)


# Holds references to in-flight audit-report background tasks so asyncio doesn't
# garbage-collect (and silently cancel) them before the HTTP call completes --
# `asyncio.ensure_future` alone doesn't keep a task alive on its own.
_audit_report_tasks: set[asyncio.Task] = set()


def _report_decision_background(settings: Settings, *, agent_id: str | None, decision: str, reason_code: str | None = None, detail: str | None = None, intent_type: str | None = None, metadata: dict | None = None) -> None:
    if _audit_shutdown_started:
        logger.warning(
            "audit report dropped because middleware shutdown has started: agent=%s decision=%s",
            agent_id,
            decision,
        )
        return
    task = asyncio.ensure_future(
        asyncio.to_thread(
            audit_module.report_decision,
            settings,
            agent_id=agent_id,
            decision=decision,
            reason_code=reason_code,
            detail=detail,
            intent_type=intent_type,
            metadata=metadata,
        )
    )
    _audit_report_tasks.add(task)
    task.add_done_callback(_audit_report_tasks.discard)


def _record_violation(agent_id: str | None, settings: Settings) -> None:
    """Trip the circuit breaker for an agent-attributable violation -- EXCEPT in
    shadow mode, where we only observe. Locking out a well-behaved agent for a
    violation we deliberately did not enforce would defeat the purpose of a
    risk-free monitor-only rollout (see Settings.shadow_mode)."""
    if settings.shadow_mode:
        return
    if agent_id is not None:
        circuit_breaker.record_violation(agent_id)


def _deny_metadata(commitment: BCCCommitment | None) -> dict | None:
    """Correlation keys for a deny/shadow_deny audit row -- the same two the ALLOW row
    carries (see the allow path's metadata), minus the Merkle leaf a denied commitment
    never gets. Without these a denied intent could not be joined to its invocation
    (e.g. a Shield event -> BCC deny) at evidence-export time. Both values come from the
    signed commitment; nothing unsigned is added."""
    if commitment is None:
        return None
    metadata = {
        "invocation_id": commitment.invocation_id,
        "intended_state_hash": commitment.intended_state_hash,
    }
    metadata = {key: value for key, value in metadata.items() if value is not None}
    return metadata or None


def _deny(reason: str, *, agent_id: str | None, settings: Settings, intent_type: str | None = None, commitment: BCCCommitment | None = None) -> BCCInterceptResponse:
    # Reported in the background (not awaited) so a slow/unreachable oracle can
    # never add latency to this response -- see audit.py's module docstring for
    # why this is best-effort, same asymmetry as anchor.py's on-chain anchoring.
    code, _, detail = reason.partition(": ")
    metadata = _deny_metadata(commitment)
    if settings.shadow_mode:
        # Monitor-only: record the would-be denial (decision="shadow_deny" so it
        # is distinguishable from a real, enforced deny in the audit trail) but
        # do NOT block -- surface what enforcement WOULD have done and let the
        # caller proceed.
        _report_decision_background(settings, agent_id=agent_id, decision="shadow_deny", reason_code=code, detail=detail or reason, intent_type=intent_type, metadata=metadata)
        return BCCInterceptResponse(authorized=True, enforced=False, shadow_would_deny=True, reason=reason)
    _report_decision_background(settings, agent_id=agent_id, decision="deny", reason_code=code, detail=detail or reason, intent_type=intent_type, metadata=metadata)
    return BCCInterceptResponse(authorized=False, reason=reason)


def _report_anchor_events(settings: Settings, leaves: list, results: dict) -> None:
    """
    After a batch anchors, report each agent's committed leaves + its on-chain
    (root, tx_hash) to the oracle so anchored ALLOW decisions can be JOINed to
    their ActionAnchor transaction at export time (evidence export, Lever 4).

    The reported root is the BATCH root that transaction's `RootAnchored` event carries, not
    the agent's sub-root, so (leaf, root, tx) is a fact a verifier can check on chain.

    Groups the flushed leaves by agent the same way anchor_batch_per_agent does,
    and reports only agents whose anchor actually landed on-chain
    (result.submitted with a real root + tx). Best-effort throughout: this runs
    off the event loop (called from within _flush_and_anchor's to_thread worker,
    or force_flush) and never raises -- a missed report just leaves that decision
    un-linked until re-anchored, never a gate.
    """
    by_agent: dict[str, list] = {}
    for leaf in leaves:
        by_agent.setdefault(leaf.commitment.agent_id, []).append(leaf)
    for agent_id, agent_leaves in by_agent.items():
        result = results.get(agent_id)
        if result is None or not result.submitted or result.batch_root is None or not result.tx_hash:
            continue
        audit_module.report_anchor_events(
            settings,
            agent_id=agent_id,
            leaves=[f"0x{leaf.leaf_hash.hex()}" for leaf in agent_leaves],
            root=f"0x{result.batch_root.hex()}",
            tx_hash=result.tx_hash,
            sub_root=f"0x{result.root.hex()}" if result.root is not None else None,
            proof=[f"0x{p.hex()}" for p in result.proof],
        )


def _flush_and_anchor(
    settings: Settings, *, require_full: bool = True
) -> tuple[list, dict] | None:
    """
    Flush the pending batch and best-effort submit it on-chain.

    Request-path callers keep ``require_full=True`` for immediate size-based
    flushes. The periodic and operator paths pass ``False`` so partial batches
    are time-bounded. The process-wide lock serializes the complete
    claim/submit/report cycle across request, timer, and operator triggers.
    """
    with _anchor_flush_lock:
        if require_full and not batcher.is_full():
            return None
        flushed = batcher.flush()
        if flushed is None:
            return None
        _root, leaves = flushed
        # Per-agent sub-roots become the leaves of one batch root, anchored on ActionAnchor
        # under this service's signer (see anchor.anchor_batch_per_agent).
        results = anchor_module.anchor_batch_per_agent(settings, leaves)
        # Link the anchored leaves back to their decisions (evidence export).
        _report_anchor_events(settings, leaves, results)
        return leaves, results


async def run_intercept(commitment: BCCCommitment, settings: Settings) -> BCCInterceptResponse:
    """
    Core interception logic, factored out of the route handler so tests can
    call it directly (and so a future non-HTTP entrypoint, e.g. a queue
    consumer, could reuse it).
    """
    agent_id = commitment.agent_id

    # Wrap the entire intercept pipeline in a single OTel span so every step
    # is traceable end-to-end. The span carries the agent's own trace_id/span_id
    # as correlation attributes (not as W3C context — bcc_middleware is a
    # standalone service, not part of the agent's distributed trace).
    _span_ctx = None
    if _otel_tracer is not None:
        _span_ctx = _otel_tracer.start_span("bcc.intercept")
        _span_ctx.set_attribute("agent.id", agent_id)
        _span_ctx.set_attribute("bcc.intent_type", commitment.intent_type)
        _span_ctx.set_attribute("bcc.nonce", commitment.nonce)
        _span_ctx.set_attribute("bcc.agent_trace_id", commitment.trace_id or "")
        _span_ctx.set_attribute("bcc.agent_span_id", commitment.span_id or "")
        _span_ctx.set_attribute("bcc.intent_rationale_length", len(commitment.intent_rationale or commitment.agent_thought or ""))
        _span_ctx.set_attribute("bcc.token_count", commitment.token_count or 0)

    def _finalize_span(decision: str, reason: str | None = None) -> None:
        if _span_ctx is None:
            return
        _span_ctx.set_attribute("bcc.decision", decision)
        if decision == "deny" and reason:
            _span_ctx.set_status(OtelStatus(OtelStatusCode.ERROR, reason))
        else:
            _span_ctx.set_status(OtelStatus(OtelStatusCode.OK))
        _span_ctx.end()

    trace = _Trace()
    try:
        resp = await _run_intercept_inner(commitment, settings, agent_id, _finalize_span, trace)
        return await _attach_receipt(commitment, settings, trace, resp)
    except Exception:
        _finalize_span("error")
        raise


async def _attach_receipt(commitment: BCCCommitment, settings: Settings, trace: _Trace, resp: BCCInterceptResponse) -> BCCInterceptResponse:
    """Record the receipt for a decision made after authentication and put its reference on the response.

    The allow path records its own receipt BEFORE admitting the commitment (so a strict failure can still deny
    with nothing to undo), which leaves only denials for this function. A failure to record a denial changes
    nothing about the response -- it is already the safe one -- but is logged CRITICAL and reported.
    """
    if receipts is None or not trace.authenticated:
        return resp
    if trace.result is None:
        if resp.authorized and not resp.shadow_would_deny:
            return resp  # an allow that skipped its own receipt cannot happen; do not invent one
        code = (resp.reason or "").partition(": ")[0] or "BCC_DENIED"
        outcome = trace.outcome
        policy_deny = code == "OPA_REJECTION" and outcome is not None
        trace.result = await receipts.record(
            agent_id=commitment.agent_id, intent_type=commitment.intent_type,
            intended_state_hash=commitment.intended_state_hash, permit=False,
            reason_code=outcome.reason_code if policy_deny else code,
            pack_hash=outcome.pack_hash if outcome is not None else None,
            controls=outcome.controls if policy_deny else (), shadow=settings.shadow_mode,
        )
        if trace.result.ref is None:
            logger.critical("denial for %s was NOT recorded as a receipt: %s", commitment.agent_id, trace.result.error)
    resp.receipt = trace.result.as_response()
    resp.receipt_status = trace.result.status
    return resp


async def _run_intercept_inner(
    commitment: BCCCommitment,
    settings: Settings,
    agent_id: str,
    finalize_span,
    trace: _Trace,
) -> BCCInterceptResponse:

    # --- 1. Circuit breaker -------------------------------------------------
    if circuit_breaker.is_locked_out(agent_id):
        remaining = int(circuit_breaker.lockout_remaining_seconds(agent_id))
        resp = _deny(f"CIRCUIT_BREAKER_OPEN: agent is locked out for {remaining}s due to prior violations", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp

    # --- 1b. Deployment-binding check ----------------------------------------
    # See module docstring for why this is split into an unconditional
    # chain_id check and a conditional verifying_contract check, and why
    # both run before signature verification (cheapest -- no crypto, no I/O).
    if commitment.chain_id != settings.chain_id:
        _record_violation(agent_id, settings)
        resp = _deny(
            f"BCC_CHAIN_MISMATCH: commitment signed for chain_id {commitment.chain_id}, this deployment is chain_id {settings.chain_id}",
            agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment,
        )
        finalize_span("deny", resp.reason)
        return resp

    configured_registry = settings.contract_address("XibalbaAgentRegistry")
    if configured_registry is not None and commitment.verifying_contract.lower() != configured_registry.lower():
        _record_violation(agent_id, settings)
        resp = _deny(
            f"BCC_VERIFYING_CONTRACT_MISMATCH: commitment names verifying_contract {commitment.verifying_contract}, this deployment's XibalbaAgentRegistry is {configured_registry}",
            agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment,
        )
        finalize_span("deny", resp.reason)
        return resp

    # --- 2. Signature verification ------------------------------------------
    # An invalid signature means we cannot trust `agent_id` authored this
    # commitment at all -- this DOES count as an agent-attributable
    # violation (either the agent is misbehaving, or someone is attempting
    # to forge commitments on its behalf; either way, lock it down).
    # Subject commitments (`did:integrity:agent:…`) bind to a key document,
    # not a fingerprint: resolve the subject's current AUTHORIZE-role keys
    # from the Oracle so canonical.py can check membership instead. Any
    # resolution failure leaves the set empty and verification fails closed.
    subject_authorize_pubkeys = None
    if agent_id.startswith("did:integrity:agent:"):
        try:
            from integrity_sdk.crypto.suites import decode_multibase_pubkey

            _resp = httpx.get(
                f"{settings.oracle_url.rstrip('/')}/v1/subject/{agent_id}",
                trust_env=False,
                timeout=5.0,
            )
            _resp.raise_for_status()
            _now_s = int(time.time())
            _keys: set[bytes] = set()
            for _k in ((_resp.json().get("document") or {}).get("keys") or []):
                if _k.get("role") != "authorize":
                    continue
                if _k.get("revoked_at") is not None:
                    continue
                if int(_k.get("valid_from") or 0) > _now_s:
                    continue
                _vu = _k.get("valid_until")
                if _vu is not None and _now_s > int(_vu):
                    continue
                try:
                    _suite, _raw = decode_multibase_pubkey(_k["public_key_multibase"])
                    _keys.add(_raw)
                except Exception:
                    continue
            subject_authorize_pubkeys = _keys or None
        except Exception:
            subject_authorize_pubkeys = None
    try:
        verify_commitment_signature(commitment, subject_authorize_pubkeys=subject_authorize_pubkeys)
    except SignatureVerificationError as exc:
        _record_violation(agent_id, settings)
        resp = _deny(f"BCC_INVALID_SIGNATURE: {exc}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp
    # Everything below decides about an agent that has PROVEN it wrote this commitment, so it gets a receipt.
    trace.authenticated = True

    # --- 3. Replay protection ------------------------------------------------
    if not nonce_store.check_and_record(agent_id, commitment.nonce):
        _record_violation(agent_id, settings)
        resp = _deny(f"BCC_NONCE_REPLAY: nonce {commitment.nonce} is not greater than the last accepted nonce for this agent", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp

    # --- 4. Freshness ----------------------------------------------------------
    age_ms = (time.time() * 1000) - commitment.timestamp
    if age_ms > settings.max_commitment_age_ms:
        _record_violation(agent_id, settings)
        resp = _deny(f"BCC_EXPIRED: commitment is {int(age_ms)}ms old, exceeds max age {settings.max_commitment_age_ms}ms", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp
    if age_ms < -settings.max_commitment_age_ms:
        _record_violation(agent_id, settings)
        resp = _deny("BCC_EXPIRED: commitment timestamp is implausibly far in the future", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp

    # --- 4b. Active quarantine check (fail-OPEN on CANNOT_VERIFY) -------------
    # An agent with stake held under an unresolved StakeVault dispute must not keep
    # transacting as if nothing happened — see app/quarantine.py's module docstring
    # for why this reads StakeVault.disputeLockedOf, and why (unlike the BAA check below)
    # it fails OPEN rather than closed: this runs unconditionally for every request,
    # so failing closed on an unverifiable check would let one infra hiccup deny all
    # traffic from every agent. Only a positively confirmed QUARANTINED denies.
    quarantine_status, quarantine_detail = await asyncio.to_thread(check_quarantine_status, settings, agent_id)
    if quarantine_status is QuarantineStatus.QUARANTINED:
        _record_violation(agent_id, settings)
        resp = _deny(f"AGENT_QUARANTINED: {quarantine_detail}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp
    elif quarantine_status in (QuarantineStatus.CANNOT_VERIFY, QuarantineStatus.NO_ACTOR):
        # NO_ACTOR (no actor bound in AgentRegistry) is handled exactly like CANNOT_VERIFY: the
        # posture for off-chain agents does not change in this PR (v2 deletion slice D2).
        if fail_closed_for_intent(settings, commitment.intent_type):
            _record_violation(agent_id, settings)
            resp = _deny(
                f"QUARANTINE_CANNOT_VERIFY: {quarantine_detail}",
                agent_id=agent_id,
                settings=settings,
                intent_type=commitment.intent_type,
                commitment=commitment,
            )
            finalize_span("deny", resp.reason)
            return resp
        logger.warning(
            "quarantine check inconclusive for low-risk intent %s/%s, continuing to OPA: %s",
            agent_id,
            commitment.intent_type,
            quarantine_detail,
        )

    # --- 4c. Ontology guardrail gate (OFF by default; app/ontology_gate.py) -----
    # Shape + truth BEFORE policy (cheapest-first), after authentication: the
    # commitment is signed by now, so the projected xb:ActionProposal graph is
    # bound to a proven agent. Runs the closed action-proposal SHACL shape and
    # the agent-registered / action-authorized / zone-permits-action ASK
    # preconditions over the projection merged with the TTL authority snapshot
    # (BCC_ONTOLOGY_GRANTS_FILE). Fail-closed: an unreadable zone, a missing or
    # unparseable snapshot, or a graph the gate cannot evaluate denies in
    # enforce mode -- there is no posture in which "could not check" authorizes.
    #   * shadow mode (or the global BCC_SHADOW_MODE): recorded as a would-deny
    #     and the request CONTINUES, exactly like the AIS zone gate's shadow --
    #     it does not go through _deny, so it cannot switch off a later gate.
    #   * enforce: denied through _deny. Attribution is the verdict's: an
    #     unauthorized attempt (ONTOLOGY_NOT_AUTHORIZED) trips the breaker; a
    #     shape failure in our own projection, a zone restriction, and an
    #     unavailable input never do (see ontology_gate.py).
    if settings.ontology_gate_mode != ontology_gate.MODE_OFF:
        zone = await asyncio.to_thread(resolve_control_zone, agent_id, oracle_url=settings.oracle_url)
        verdict = await asyncio.to_thread(ontology_gate.evaluate, commitment, settings, zone)
        if not verdict.allowed:
            ontology_reason = f"{verdict.code}: {verdict.detail}"
            if settings.ontology_gate_mode == ontology_gate.MODE_SHADOW or settings.shadow_mode:
                code, _, detail = ontology_reason.partition(": ")
                logger.info("ontology gate (shadow) would deny %s: %s", agent_id, ontology_reason)
                _report_decision_background(
                    settings, agent_id=agent_id, decision="shadow_deny", reason_code=code, detail=detail,
                    intent_type=commitment.intent_type, metadata=_deny_metadata(commitment),
                )
            else:
                if verdict.attributable:
                    _record_violation(agent_id, settings)
                resp = _deny(ontology_reason, agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
                finalize_span("deny", resp.reason)
                return resp

    # --- 5. OPA policy evaluation (FAIL CLOSED) -------------------------------
    # verification_tier is resolved unconditionally (not just for intent_types the
    # policy happens to gate) because Rego needs it as an input field to evaluate
    # `min_tier_by_intent_type` against -- see chain.resolve_verification_tier's
    # docstring for why an unresolvable tier fails to 0 rather than failing the
    # whole request closed.
    verification_tier = await asyncio.to_thread(resolve_verification_tier, commitment.agent_id, oracle_url=settings.oracle_url)
    opa_input = {
        "agent_id": commitment.agent_id,
        "intent_type": commitment.intent_type,
        "intended_state_hash": commitment.intended_state_hash,
        "nonce": commitment.nonce,
        "timestamp": commitment.timestamp,
        "verification_tier": verification_tier,
        "trace_id": commitment.trace_id,
        "span_id": commitment.span_id,
        "intent_rationale": commitment.intent_rationale,
        "agent_thought": commitment.agent_thought,
        "token_count": commitment.token_count or 0,
        "daily_token_spend": token_budget_enforcer.get_daily_spend(agent_id),
    }
    try:
        decision = await _policy_outcome(settings, opa_input, commitment.intent_type)
    except OPAUnavailableError as exc:
        # Infra failure, NOT an agent violation -- do not trip the circuit
        # breaker (see circuit_breaker.py docstring). Still deny: this is
        # the fail-closed behavior the interface contract requires.
        logger.error("OPA unavailable, failing closed: %s", exc)
        resp = _deny(f"BCC_POLICY_ENGINE_UNAVAILABLE: {exc}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp

    trace.outcome = decision
    if not decision.allow:
        _record_violation(agent_id, settings)
        resp = _deny(f"OPA_REJECTION: {decision.reasons}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
        finalize_span("deny", resp.reason)
        return resp

    # --- 5a. AIS control-zone gate (OFF by default; app/ais_zone.py) -----------
    # The first place the oracle's score restricts an agent: its control zone decides which CLASS of
    # action it may take. Runs after policy allows (a policy denial is a violation and stays one) and
    # before the token budget is charged (a call the gate refuses must not spend budget).
    #   * off: nothing below runs, and the oracle is never asked for the zone.
    #   * A class every zone permits (read, escalate) cannot be changed by the answer, so the oracle
    #     is not asked for those either.
    #   * enforce: through _deny, so the global BCC_SHADOW_MODE still decides whether it blocks.
    #   * shadow: recorded as a would-deny and the request CONTINUES. It does not use _deny, because
    #     under global enforcement that would mean returning an allow from here and skipping the
    #     token budget, the BAA check and the receipt.
    # Never _record_violation: the agent was demoted, it did not attempt a violation, and an
    # unreadable zone under the "restrict" posture is our failure. Counting it would also lock a red
    # agent out of the reads red is meant to leave it.
    if settings.ais_zone_mode != ais_zone.MODE_OFF:
        action_class = ais_zone.classify(commitment.intent_type, settings.ais_zone_action_classes)
        if action_class not in ais_zone.PERMITTED_IN_EVERY_ZONE:
            zone = await asyncio.to_thread(resolve_control_zone, agent_id, oracle_url=settings.oracle_url)
            zone_reason = ais_zone.restriction(
                zone=zone, unavailable=settings.ais_zone_unavailable,
                intent_type=commitment.intent_type, action_class=action_class,
            )
            if zone_reason is not None and settings.ais_zone_mode == ais_zone.MODE_ENFORCE:
                resp = _deny(zone_reason, agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
                finalize_span("deny", resp.reason)
                return resp
            if zone_reason is not None:
                code, _, detail = zone_reason.partition(": ")
                logger.info("AIS zone gate (shadow) would deny %s: %s", agent_id, zone_reason)
                _report_decision_background(
                    settings, agent_id=agent_id, decision="shadow_deny", reason_code=code, detail=detail,
                    intent_type=commitment.intent_type, metadata=_deny_metadata(commitment),
                )

    # --- 5b. Token budget check (Python-layer enforcement) -------------------
    # OPA also has a declarative budget rule (for audit), but this layer is the
    # authoritative enforcer because it tracks cumulative daily spend in-process.
    if commitment.token_count is not None and commitment.token_count > 0:
        budget_ok, budget_reason = token_budget_enforcer.check_and_record(
            agent_id, verification_tier, commitment.token_count
        )
        if not budget_ok:
            _record_violation(agent_id, settings)
            resp = _deny(f"TOKEN_BUDGET_EXCEEDED: {budget_reason}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
            finalize_span("deny", resp.reason)
            return resp

    # --- 6. On-chain BAA check (FAIL CLOSED), only for healthcare-vertical intents ---
    # `commitment.covered_entity_address` (schemas.py) names WHICH covered
    # entity (hospital) this healthcare-vertical commitment is against --
    # the real on-chain isBAAActive(coveredEntity, businessAssociate) call
    # (app/baa.py) is keyed on that pair, not on the agent alone. If it's
    # unset here, check_baa_status fails closed with CANNOT_VERIFY rather
    # than guessing or skipping the check.
    if decision.requires_baa:
        status, detail = await asyncio.to_thread(check_baa_status, settings, agent_id, commitment.covered_entity_address)
        if status is not BAAStatus.ACTIVE:
            # Both "definitively inactive" and "cannot verify" deny -- an
            # unverifiable BAA must never be treated as compliant.
            _record_violation(agent_id, settings)
            code = "BAA_INACTIVE" if status is BAAStatus.INACTIVE else "BAA_CANNOT_VERIFY"
            resp = _deny(f"{code}: {detail}", agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment)
            finalize_span("deny", resp.reason)
            return resp

    # --- 6b. Signed receipt for the allow (STRICT by default) ---------------------
    # Written BEFORE admission, so if it cannot be written the request is denied with nothing to undo: no
    # Merkle leaf, no verification token. Shadow mode never blocks on this; lenient mode lets it through.
    # (The token budget above has already been charged; a receipt outage therefore costs the agent budget for
    # a request we then refuse. Accepted: it is bounded by the budget and clears at the daily reset.)
    if receipts is not None:
        trace.result = await receipts.record(
            agent_id=agent_id, intent_type=commitment.intent_type, intended_state_hash=commitment.intended_state_hash,
            permit=True, reason_code=decision.reason_code, pack_hash=decision.pack_hash,
            controls=decision.controls, shadow=settings.shadow_mode,
        )
        if trace.result.ref is None:
            logger.critical("allow for %s has NO receipt: %s", agent_id, trace.result.error)
            if not settings.shadow_mode and not receipts.lenient:
                resp = _deny(
                    f"{REASON_RECEIPT_UNAVAILABLE}: the decision could not be recorded as a signed receipt ({trace.result.error})",
                    agent_id=agent_id, settings=settings, intent_type=commitment.intent_type, commitment=commitment,
                )
                finalize_span("deny", resp.reason)
                return resp

    # --- 7. Approved: admit to the merkle batch, issue a verification token ---
    batch_index = batcher.add(commitment)
    # The Merkle leaf for THIS commitment (same encoding the batcher/anchor use).
    # Recorded on the audit row so the anchor event reported once this leaf lands
    # on-chain can be JOINed back to this decision at export time (evidence
    # export, docs/design/evidence-export.md). Computed before the flush so it's
    # available regardless of whether this request triggers the flush.
    leaf_hex = f"0x{leaf_hash(commitment).hex()}"
    await asyncio.to_thread(_flush_and_anchor, settings)

    token = verification_token_module.issue_token(
        settings, commitment.agent_id, commitment.nonce, commitment.intended_state_hash
    )
    _report_decision_background(
        settings,
        agent_id=agent_id,
        decision="allow",
        detail=f"admitted to merkle batch index {batch_index}",
        intent_type=commitment.intent_type,
        # `intended_state_hash` is the join key `posttool_report.py` recomputes and reports
        # against after execution (see its module docstring: "a later verifier can line
        # intent up against effect") — until this line, that verifier was structurally
        # impossible, because the durable ALLOW row never carried the hash to join on at
        # all. It only ever lived in the in-memory `commitment` object here.
        metadata={
            "leaf": leaf_hex,
            "batch_index": batch_index,
            "verification_token": token,
            "intended_state_hash": commitment.intended_state_hash,
            "invocation_id": commitment.invocation_id,
        },
    )
    # `enforced` mirrors the deployment posture even on the allow path so a
    # caller/dashboard can tell a genuinely-gated approval from a shadow-mode
    # one without inspecting server config.
    finalize_span("allow")
    return BCCInterceptResponse(authorized=True, enforced=not settings.shadow_mode, verification_token=token, batch_index=batch_index)


@app.post("/v1/bcc/intercept", response_model=BCCInterceptResponse)
async def intercept(commitment: BCCCommitment) -> BCCInterceptResponse:
    response = await run_intercept(commitment, default_settings)
    # Echo the signed correlation key on every allow/deny response. This is not a new
    # authorization proof; it lets callers verify that the response belongs to the
    # commitment they submitted instead of correlating by content hash.
    response.invocation_id = commitment.invocation_id
    return response


async def require_admin(request: Request) -> None:
    """Authenticate an /v1/admin/* request with the bearer token in `BCC_ADMIN_TOKEN`.

    Fails CLOSED in both directions: with no token configured the admin API is disabled (503) rather than
    open, and anything other than exactly `Authorization: Bearer <token>` is a 401. The comparison is
    constant-time (`hmac.compare_digest`) so response timing cannot be used to recover the token one
    character at a time. A rejected request is logged with its method and path only, never the header.

    Reads `default_settings` at call time so it follows the module attribute, like the rest of this module.
    """
    token = default_settings.admin_token
    if token is None:
        raise HTTPException(status_code=503, detail="admin API disabled: BCC_ADMIN_TOKEN is not set")
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
        logger.warning("admin API: rejected %s %s (missing or wrong bearer token)", request.method, request.url.path)
        raise HTTPException(status_code=401, detail="admin authentication required", headers={"WWW-Authenticate": "Bearer"})


@app.post("/v1/reputation/sync", dependencies=[Depends(require_admin)])
async def force_score_sync() -> dict:
    """
    Operational/testing hook: run one score-sync cycle right now instead of
    waiting for the periodic loop. Not part of the interface contract; only
    exists so integration tests and operators don't have to wait
    `score_sync_interval_seconds` to observe a push.
    """
    result = await asyncio.to_thread(scoring_loop_module.run_sync_cycle, default_settings, now=time.time())
    return {
        "agents_seen": result.agents_seen,
        "errors": result.errors,
        "results": [
            {
                "agent_id": r.agent_id,
                "score_pushed": r.score_pushed,
                "score_detail": r.score_detail,
                "dispute_raised": r.dispute_raised,
                "dispute_detail": r.dispute_detail,
            }
            for r in result.results
        ],
    }


@app.post("/v1/audit/spool/retry", dependencies=[Depends(require_admin)])
async def force_spool_retry() -> dict:
    """
    Operational/testing hook: run one spool retry cycle right now instead of
    waiting for the periodic loop. Not part of the interface contract; only
    exists so integration tests and operators don't have to wait
    `spool_retry_interval_seconds` to observe a delivery.
    """
    result = await asyncio.to_thread(spool_module.run_retry_cycle, default_settings)
    return {
        "attempted": result.attempted,
        "delivered": result.delivered,
        "still_pending": result.still_pending,
    }


@app.get("/v1/audit/spool/status")
async def spool_status() -> dict:
    """
    Read-only ops hook: how many audit reports are currently spooled (never
    successfully delivered yet) and how old the oldest one is. A nonzero,
    growing `pending` count with an aging `oldest_pending_age_seconds` is the
    signal an operator should watch for a sustained oracle outage -- see
    app/spool.py's own disclosed "no dead-letter/alert yet" limitation.
    """
    result = spool_module.status(default_settings)
    return {
        "pending": result.pending,
        "oldest_pending_age_seconds": result.oldest_pending_age_seconds,
        "max_rows": result.max_rows,
        "dropped_total": result.dropped_total,
    }


@app.get("/v1/audit/spool/receipts")
async def spool_receipts(limit: int = 20) -> dict:
    """Read-only map from a retried local row to Oracle's acknowledgment."""
    return {"receipts": spool_module.recent_receipts(default_settings, limit=limit)}


@app.post("/v1/bcc/verify_token", response_model=VerifyTokenResponse)
async def verify_token(request: VerifyTokenRequest) -> VerifyTokenResponse:
    """
    Lets a relying party (not just the agent that received the token) ask
    this service whether `token` was genuinely issued for exactly the given
    (agent_id, nonce, intended_state_hash) -- see app/verification_token.py.
    """
    valid = verification_token_module.verify_token(
        default_settings, request.token, request.agent_id, request.nonce, request.intended_state_hash
    )
    return VerifyTokenResponse(valid=valid)


@app.post("/v1/bcc/anchor/flush", dependencies=[Depends(require_admin)])
async def force_flush() -> dict:
    """
    Operational/testing hook: anchor whatever's pending right now instead of
    waiting for the batch to fill. Not part of the interface contract; only
    exists so integration tests and operators don't have to send
    `merkle_batch_size` real commitments to observe an anchoring transaction.
    """
    flushed = await asyncio.to_thread(
        _flush_and_anchor, default_settings, require_full=False
    )
    if flushed is None:
        return {"flushed": False, "detail": "no pending commitments"}
    leaves, results = flushed
    # One ActionAnchor tx per flush, under this service's signer: per-agent sub-roots are
    # the leaves of the anchored batch root (see anchor.py). The MerkleBatcher's own
    # full-batch root (over raw leaves) matches nothing on-chain, so it is not returned.
    # Each agent's sub-root is `agents[agent_id].root`; `batch_root` is what was anchored,
    # and `proof` is the sub-root's path up to it.
    return {
        "flushed": True,
        "leaf_count": len(leaves),
        "agents": {
            agent_id: {
                "anchored": r.submitted,
                "detail": r.detail,
                "tx_hash": r.tx_hash,
                "root": f"0x{r.root.hex()}" if r.root is not None else None,
                "batch_root": f"0x{r.batch_root.hex()}" if r.batch_root is not None else None,
                "proof": [f"0x{p.hex()}" for p in r.proof],
                "anchorer": r.anchorer,
            }
            for agent_id, r in results.items()
        },
    }


@app.get("/v1/admin/clinical-allowlist", response_model=ClinicalAllowlistResponse, dependencies=[Depends(require_admin)])
async def get_clinical_allowlist() -> ClinicalAllowlistResponse:
    """
    Reads the runtime clinical-agent allowlist OPA data document
    (bcc.rego's `data.clinical_allowlist.agents` extension point, unioned into
    `authorized_clinical_agents` alongside the static demo set -- see
    policies/bcc.rego). This is the ONE part of policy behavior that can be
    changed without an OPA container redeploy; everything else in bcc.rego/
    general.rego requires editing the read-only-mounted .rego files and
    restarting the opa service. Returns an empty list if nothing has been set
    yet -- that's the real Rego default (`default _extra_clinical_agents :=
    []`), not a fabricated placeholder.

    In pack mode (BCC_POLICY_ENGINE=pack) the list is the hot-reloaded file named by
    BCC_CLINICAL_ALLOWLIST_FILE, so this returns what the pack is actually using.
    """
    if default_settings.pack_is_decider and pack_policy is not None:
        return ClinicalAllowlistResponse(agents=pack_policy.allowlist.current())
    url = f"{default_settings.opa_url.rstrip('/')}/v1/data/clinical_allowlist/agents"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=default_settings.opa_timeout_seconds) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"OPA unreachable: {exc}") from exc
    if resp.status_code == 404:
        return ClinicalAllowlistResponse(agents=[])
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"OPA returned HTTP {resp.status_code}: {resp.text[:500]}")
    agents = resp.json().get("result", [])
    return ClinicalAllowlistResponse(agents=[str(a) for a in agents] if isinstance(agents, list) else [])


@app.put("/v1/admin/clinical-allowlist", response_model=ClinicalAllowlistResponse, dependencies=[Depends(require_admin)])
async def set_clinical_allowlist(request: ClinicalAllowlistRequest) -> ClinicalAllowlistResponse:
    """
    Full-replacement write to the same data document `get_clinical_allowlist`
    reads, via OPA's own Data API. In-memory only on OPA's side -- lost on an
    `opa` container restart, since nothing here persists it to a mounted
    file. That's an accepted limitation of this being the narrow, real
    extension point rather than general policy editing (which does require a
    redeploy) -- not silently pretended to be durable.

    Refused in pack mode (409). The pack reads BCC_CLINICAL_ALLOWLIST_FILE, which this endpoint cannot
    write, so accepting the call would be a silent no-op (the operator believes an agent was granted
    clinical authority; the pack ignores it). Making it write that file would instead hand an
    UNAUTHENTICATED caller -- this endpoint has no authentication -- a way to grant authority to the
    pack. Edit the file instead. During dual-run this still writes bcc.rego's data document, and any
    disagreement with the file shows up as a POLICY DIVERGENCE log line.
    """
    if default_settings.pack_is_decider:
        raise HTTPException(
            status_code=409,
            detail="the clinical allowlist is managed by BCC_CLINICAL_ALLOWLIST_FILE while BCC_POLICY_ENGINE=pack",
        )
    url = f"{default_settings.opa_url.rstrip('/')}/v1/data/clinical_allowlist/agents"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=default_settings.opa_timeout_seconds) as client:
            resp = await client.put(url, json=request.agents)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"OPA unreachable: {exc}") from exc
    if resp.status_code not in (200, 204):
        raise HTTPException(status_code=502, detail=f"OPA returned HTTP {resp.status_code}: {resp.text[:500]}")
    return ClinicalAllowlistResponse(agents=request.agents)


@app.post("/v1/admin/policy-pack/reload", response_model=PolicyPackReloadResponse, dependencies=[Depends(require_admin)])
async def reload_policy_pack(request: PolicyPackReloadRequest) -> PolicyPackReloadResponse:
    """Replace the running signed pack with the one now in BCC_POLICY_PACK_DIR, or change nothing.

    All-or-nothing: the candidate is verified (signature against the startup trusted signers, manifest, file hashes,
    expiry) and must hash to `expected_pack_hash` BEFORE anything is installed; on any failure the previous pack keeps
    enforcing (see app/pack_policy.py, "Hot reload"). 409 when no pack is loaded or the reload is refused. The trusted
    signers and the pack OPA URL are startup configuration and are not changed here. Update BCC_POLICY_PACK_HASH if you
    pin it, or the next restart will refuse the new pack.
    """
    policy = pack_policy
    if policy is None:
        raise HTTPException(status_code=409, detail=f"no policy pack is loaded ({pack_policy_error or 'BCC_POLICY_PACK_DIR is not set'})")
    previous_hash = policy.pack_hash
    try:
        result = await asyncio.to_thread(policy.reload, default_settings, expected_pack_hash=request.expected_pack_hash)
    except PackPolicyError as exc:
        # A refused reload is evidence too (someone tried to activate a pack and was stopped): record it, then refuse.
        refusal = await _record_pack_reload("refused", previous_hash, request.expected_pack_hash, policy.pack_hash)
        if refusal is not None and refusal.ref is None:
            logger.critical("a refused pack reload could not be recorded as a receipt: %s", refusal.error)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    recorded = await _record_pack_reload("installed" if result.changed else "unchanged", result.previous_hash,
                                         request.expected_pack_hash, result.pack_hash)
    if recorded is not None and recorded.ref is None:
        logger.critical("pack reload %s -> %s HAPPENED but its receipt could not be written: %s",
                        result.previous_hash, result.pack_hash, recorded.error)
    return PolicyPackReloadResponse(
        changed=result.changed, previous_hash=result.previous_hash, pack_hash=result.pack_hash,
        name=result.name, version=result.version,
        receipt=recorded.as_response() if recorded is not None else None,
        receipt_status=recorded.status if recorded is not None else None,
    )


async def _record_pack_reload(outcome: str, previous_hash: str, requested_hash: str, active_hash: str):
    """Signed receipt for a reload attempt, or None when receipts are off. Never raises."""
    if receipts is None:
        return None
    return await receipts.record_pack_reload(outcome=outcome, previous_hash=previous_hash,
                                             requested_hash=requested_hash, active_hash=active_hash)


@app.post("/v1/admin/receipts/anchor", dependencies=[Depends(require_admin)])
async def anchor_receipt_epochs() -> dict:
    """Run one anchor sweep now: anchor every closed receipt epoch's signed final checkpoint root (app/receipt_anchor.py).

    Best-effort and idempotent: a failure leaves the epoch pending for the next sweep. 409 when receipts are not enabled
    or the receipt log has no epochs. Reports what was attempted and anchored.
    """
    if receipts is None:
        raise HTTPException(status_code=409, detail="receipts are not enabled (BCC_RECEIPT_DIR is not set)")
    sweep = await asyncio.to_thread(anchor_pending_epochs, default_settings, receipts)
    return {"attempted": sweep.attempted, "anchored": sweep.anchored, "failed": sweep.failed, "skipped": sweep.skipped,
            "details": sweep.details}


@app.get("/healthz", response_model=HealthResponse)
@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    opa_ok = await opa_client.is_reachable(default_settings)
    from app.chain import get_w3

    try:
        chain_ok = get_w3(default_settings.rpc_url).is_connected()
    except Exception:  # a misconfigured RPC URL shouldn't crash the health check
        chain_ok = False
    return HealthResponse(
        status="online",
        opa_reachable=opa_ok,
        chain_reachable=chain_ok,
        pending_batch_size=batcher.pending_count,
        mode="shadow" if default_settings.shadow_mode else "enforce",
        policy={
            "engine": default_settings.policy_engine,
            "pack": pack_policy.health() if pack_policy is not None else None,
            "pack_error": pack_policy_error,
        },
        receipts=receipts.health() if receipts is not None else {"enabled": False},
    )
