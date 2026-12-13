"""XNS handle availability, as the Integrity Oracle reports it.

A handle lives in two namespaces: the Oracle directory (`xns_handles`, used by off-chain
registration) and the on-chain `XibalbaNameService`. The Oracle's
`GET /v1/xns/available/{handle}` checks both and is the single implementation of that merge;
this module is a thin client so the SDK, the CLI and any UI agree on one answer.

`available` is True only when the handle is well-formed and verified free in both namespaces
(or XNS is not deployed). When the on-chain read could not be verified, `available` is False
and `onchain == "unverified"`: that means "can't confirm right now", not "taken".
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote

import requests

from integrity_sdk.core.jcs import canonical_bytes
from integrity_sdk.did import fingerprint_for_pubkey

if TYPE_CHECKING:
    from integrity_sdk.did import Keypair

ONCHAIN_STATUSES = ("free", "taken", "not_deployed", "unverified")

#: Domain tag of the signed XNS claim statement (see `claim_signing_message`).
CLAIM_DOMAIN = "integrity.xns.claim.v1"
_DID_PREFIX = "did:integrity:"


@dataclass(frozen=True)
class HandleAvailability:
    handle: str
    available: bool
    valid: bool
    directory_available: bool | None
    onchain: str | None  # one of ONCHAIN_STATUSES, or None when the handle is malformed
    suggestions: tuple[str, ...]

    @property
    def unverified(self) -> bool:
        """The answer is unknown (on-chain XNS unreachable), not a refusal."""
        return self.onchain == "unverified"

    @property
    def taken_by(self) -> str | None:
        """Which namespace holds it: "directory", "onchain", "both", or None."""
        directory = self.directory_available is False
        onchain = self.onchain == "taken"
        if directory and onchain:
            return "both"
        if directory:
            return "directory"
        if onchain:
            return "onchain"
        return None


class XnsAvailabilityError(RuntimeError):
    """`status` is the HTTP status, or None when the Oracle was unreachable."""

    def __init__(self, status: int | None, detail: str):
        super().__init__(f"xns availability check failed ({status if status is not None else 'unreachable'}): {detail}")
        self.status = status
        self.detail = detail


def check_handle_availability(oracle_url: str, handle: str, *, timeout: float = 30.0) -> HandleAvailability:
    """Asks the Oracle whether `handle` is free in BOTH the directory and on-chain XNS.

    A malformed handle is not an error: it comes back `valid=False, available=False`.
    `timeout` defaults high enough to cover a free-tier cold start.
    """
    from .transport_security import validate_endpoint_url

    oracle_url = validate_endpoint_url(oracle_url.rstrip("/"), name="oracle_url")
    url = f"{oracle_url}/v1/xns/available/{quote(handle, safe='')}"
    try:
        resp = requests.get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise XnsAvailabilityError(None, str(exc)) from exc
    if resp.status_code != 200:
        raise XnsAvailabilityError(resp.status_code, resp.text)
    try:
        body = resp.json()
        onchain = body.get("onchain")
        if onchain is not None and onchain not in ONCHAIN_STATUSES:
            raise ValueError(f"unknown onchain status {onchain!r}")
        return HandleAvailability(
            handle=body["handle"],
            available=bool(body["available"]),
            # Pre-dual-namespace Oracles omit these; treat "absent" as unknown, never as free.
            valid=bool(body.get("valid", body["available"])),
            directory_available=body.get("directory_available"),
            onchain=onchain,
            suggestions=tuple(body.get("suggestions") or ()),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise XnsAvailabilityError(resp.status_code, f"malformed response: {resp.text}") from exc


# ---------------------------------------------------------------------------
# Claiming a handle: POST /v1/xns/claim requires a signed proof of possession
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class XnsClaim:
    agent_id: str
    handle: str


class XnsClaimError(RuntimeError):
    """`status` is the HTTP status, or None when the Oracle was unreachable."""

    def __init__(self, status: int | None, detail: str):
        super().__init__(f"xns claim failed ({status if status is not None else 'unreachable'}): {detail}")
        self.status = status
        self.detail = detail


def _normalize_hex(value: str) -> str:
    v = value.strip()
    if v[:2] in ("0x", "0X"):
        v = v[2:]
    return v.lower()


def claim_signing_message(agent_id: str, handle: str, pubkey_hex: str, timestamp: int) -> bytes:
    """Canonical bytes an Ed25519 claim client signs; byte-identical to the Oracle's
    `xns_claim_signing_message` (Rust canonical, Python mirror)."""
    return canonical_bytes({
        "agent_id": agent_id,
        "domain": CLAIM_DOMAIN,
        "ed25519_pubkey_hex": _normalize_hex(pubkey_hex),
        "handle": handle,
        "timestamp": timestamp,
    })


def claim_modular_signing_message(
    agent_id: str, handle: str, pubkey_multibase: str, timestamp: int
) -> bytes:
    """Canonical bytes a modular-suite claim client signs (same domain)."""
    return canonical_bytes({
        "agent_id": agent_id,
        "domain": CLAIM_DOMAIN,
        "handle": handle,
        "pubkey_multibase": pubkey_multibase,
        "timestamp": timestamp,
    })


def build_claim_request(
    agent_id: str, handle: str, keypair: "Keypair", *, now: int | None = None
) -> dict:
    """The signed `POST /v1/xns/claim` body for `agent_id` claiming `handle`.

    Raises ValueError before signing if the keypair does not control `agent_id`:
    a claim for someone else's DID can never verify, so don't send it.
    """
    pubkey = keypair.public_bytes()
    suite_id = getattr(keypair, "suite_id", "ed25519")
    if agent_id != _DID_PREFIX + fingerprint_for_pubkey(pubkey, suite=suite_id):
        raise ValueError("agent_id does not match the keypair's public key")
    timestamp = int(time.time()) if now is None else now
    if suite_id == "ed25519":
        pubkey_hex = pubkey.hex()
        return {
            "agent_id": agent_id,
            "handle": handle,
            "ed25519_pubkey_hex": pubkey_hex,
            "timestamp": timestamp,
            "signature": keypair.sign(
                claim_signing_message(agent_id, handle, pubkey_hex, timestamp)
            ).hex(),
        }
    multibase = keypair.public_key_multibase()
    return {
        "agent_id": agent_id,
        "handle": handle,
        "pubkey_multibase": multibase,
        "timestamp": timestamp,
        "signature": keypair.sign(
            claim_modular_signing_message(agent_id, handle, multibase, timestamp)
        ).hex(),
    }


def claim_handle(
    oracle_url: str,
    agent_id: str,
    handle: str,
    keypair: "Keypair",
    *,
    timeout: float = 30.0,
    now: int | None = None,
) -> XnsClaim:
    """Claim `handle` in the Oracle directory, signing the claim proof with `keypair`."""
    from .transport_security import validate_endpoint_url

    oracle_url = validate_endpoint_url(oracle_url.rstrip("/"), name="oracle_url")
    body = build_claim_request(agent_id, handle, keypair, now=now)
    try:
        resp = requests.post(
            f"{oracle_url.rstrip('/')}/v1/xns/claim", json=body, timeout=timeout
        )
    except requests.RequestException as exc:
        raise XnsClaimError(None, str(exc)) from exc
    if resp.status_code != 200:
        detail = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                detail = payload["error"]
        except ValueError:
            pass
        raise XnsClaimError(resp.status_code, detail or resp.text)
    try:
        data = resp.json()
        return XnsClaim(agent_id=data["agent_id"], handle=data["handle"])
    except (ValueError, KeyError, TypeError) as exc:
        raise XnsClaimError(resp.status_code, f"malformed response: {resp.text}") from exc
