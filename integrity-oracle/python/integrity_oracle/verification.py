"""Verification Ladder rungs 2 and 3.

Matches verification.rs.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

logger = logging.getLogger(__name__)

TXT_PREFIX = "integrity-verification="
VERIFICATION_SUBDOMAIN = "_integrity"
DNS_VERIFICATION_TTL_DAYS = 90
CHALLENGE_TTL_MINUTES = 60
TIER_DNS_VERIFIED = 2
TIER_KYC_VERIFIED = 3

DEV_OVERRIDE_ENABLE_VAR = "INTEGRITY_ENABLE_DEV_TIER_OVERRIDES"
DEV_OVERRIDE_MAP_VAR = "INTEGRITY_DEV_TIER_OVERRIDES"


class VerificationError(Exception):
    """Base error for identity verification failures."""


class ResolutionError(VerificationError):
    pass


class ResolverDisagreementError(VerificationError):
    pass


class RecordNotFoundError(VerificationError):
    pass


class MalformedRecordError(VerificationError):
    pass


class BadSignatureError(VerificationError):
    pass


class NoAgentKeyError(VerificationError):
    pass


class NoChallengeError(VerificationError):
    pass


class ChallengeExpiredError(VerificationError):
    pass


class InvalidDomainError(VerificationError):
    pass


class BadRevocationSignatureError(VerificationError):
    pass


def challenge_message(did: str, domain: str, nonce: str) -> str:
    """Exact string an agent signs for DNS / domain verification."""
    return f"integrity-domain-verification:v1:{did}:{domain}:{nonce}"


def revocation_message(did: str, verification_id: int | str, nonce: str, reason: str) -> str:
    """Exact string signed to revoke one verification row."""
    reason_hex = reason.encode("utf-8").hex()
    return f"integrity-verification-revoke:v1:{did}:{verification_id}:{nonce}:{reason_hex}"


def verify_revocation_signature(
    agent_pubkey: bytes,
    did: str,
    verification_id: int | str,
    nonce: str,
    reason: str,
    signature_hex: str,
) -> None:
    """Verifies revocation signature against agent's registered Ed25519 pubkey."""
    if len(agent_pubkey) != 32:
        raise NoAgentKeyError("agent pubkey must be 32 bytes")

    clean_sig = signature_hex
    if clean_sig.startswith("0x") or clean_sig.startswith("0X"):
        clean_sig = clean_sig[2:]

    try:
        sig_bytes = bytes.fromhex(clean_sig)
        if len(sig_bytes) != 64:
            raise BadRevocationSignatureError("signature must be 64 bytes")
        pub = Ed25519PublicKey.from_public_bytes(agent_pubkey)
        msg = revocation_message(did, verification_id, nonce, reason).encode("utf-8")
        pub.verify(sig_bytes, msg)
    except (ValueError, InvalidSignature) as e:
        raise BadRevocationSignatureError("revocation signature does not verify") from e


def expected_txt_record(signature_hex: str) -> str:
    """Full TXT record value published by operator."""
    clean = signature_hex.lower()
    if clean.startswith("0x"):
        clean = clean[2:]
    return f"{TXT_PREFIX}{clean}"


def validate_domain(domain: str) -> None:
    """Validates domain name format to prevent SSRF and injection."""
    d = domain.strip()
    if not d or len(d) > 253 or "." not in d:
        raise InvalidDomainError(f"invalid domain: {domain}")

    for label in d.split("."):
        if (
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or not all(c.isalnum() or c in "-_" for c in label)
        ):
            raise InvalidDomainError(f"invalid label in domain: {domain}")


def validate_github_login(login: str) -> None:
    """Validates GitHub login name."""
    l = login.strip()
    if (
        not l
        or len(l) > 39
        or l.startswith("-")
        or l.endswith("-")
        or "--" in l
        or not all(c.isalnum() or c == "-" for c in l)
    ):
        raise InvalidDomainError(f"invalid github login: {login}")


def github_subject(login: str) -> str:
    """Canonical subject string for GitHub verification."""
    return f"github:{login.lower()}"


async def resolve_verification_txt(domain: str, client: httpx.AsyncClient | None = None) -> list[str]:
    """Resolves TXT records via DNS-over-HTTPS from Cloudflare and Google."""
    validate_domain(domain)
    target = f"{VERIFICATION_SUBDOMAIN}.{domain}"

    async def _query_doh(doh_url: str, h_client: httpx.AsyncClient) -> set[str]:
        resp = await h_client.get(
            doh_url,
            params={"name": target, "type": "TXT"},
            headers={"Accept": "application/dns-json"},
            timeout=5.0,
        )
        if resp.status_code != 200:
            return set()
        data = resp.json()
        records = set()
        for ans in data.get("Answer", []):
            if ans.get("type") == 16:  # TXT
                data_val = ans.get("data", "").strip('"')
                records.add(data_val)
        return records

    should_close = False
    if client is None:
        client = httpx.AsyncClient()
        should_close = True

    try:
        cf_records = await _query_doh("https://cloudflare-dns.com/dns-query", client)
        google_records = await _query_doh("https://dns.google/resolve", client)
    finally:
        if should_close:
            await client.aclose()

    # If neither resolver found records on _integrity.<domain>, fallback to <domain>
    if not cf_records and not google_records:
        target = domain
        should_close_fb = False
        if client is None or client.is_closed:
            client = httpx.AsyncClient()
            should_close_fb = True
        try:
            cf_records = await _query_doh("https://cloudflare-dns.com/dns-query", client)
            google_records = await _query_doh("https://dns.google/resolve", client)
        finally:
            if should_close_fb:
                await client.aclose()

    if not cf_records and not google_records:
        raise RecordNotFoundError(f"no TXT records found for {domain}")

    # Check resolver agreement if both returned data
    if cf_records and google_records and not (cf_records & google_records):
        raise ResolverDisagreementError(f"resolvers disagreed about {domain}")

    records = list(cf_records | google_records)
    matching = [r for r in records if r.startswith(TXT_PREFIX)]
    if not matching:
        raise RecordNotFoundError(f"no TXT record starting with {TXT_PREFIX} found on {domain}")

    return matching


def verify_txt_records(records: list[str], expected_signature: str) -> None:
    """Verifies that at least one TXT record matches the expected signature."""
    expected = expected_txt_record(expected_signature)
    for r in records:
        if r == expected:
            return
    raise BadSignatureError("no matching TXT signature record found")


def effective_tier(registration_tier: int, active_verification_tiers: list[int]) -> int:
    """Returns effective verification tier."""
    if not active_verification_tiers:
        return registration_tier
    return max([registration_tier] + active_verification_tiers)


def parse_dev_overrides(raw: str) -> dict[str, int]:
    """Parses INTEGRITY_DEV_TIER_OVERRIDES as did=tier comma-separated mapping."""
    res = {}
    for entry in raw.split(","):
        if "=" not in entry:
            continue
        did, tier_str = entry.strip().split("=", 1)
        try:
            t = int(tier_str.strip())
            if 0 <= t <= 3:
                res[did.strip()] = t
        except ValueError:
            continue
    return res


def dev_tier_override(agent_id: str) -> int | None:
    """Returns configured dev tier override if enabled."""
    if os.getenv(DEV_OVERRIDE_ENABLE_VAR) != "1":
        return None
    raw = os.getenv(DEV_OVERRIDE_MAP_VAR, "")
    return parse_dev_overrides(raw).get(agent_id)


def apply_dev_override(agent_id: str, verified_tier: int) -> tuple[int, str]:
    """Applies dev tier override, returning (tier, source)."""
    dev = dev_tier_override(agent_id)
    if dev is not None and dev > verified_tier:
        logger.warning(
            "DEV TIER OVERRIDE APPLIED for agent %s (dev_tier=%d, verified=%d)",
            agent_id,
            dev,
            verified_tier,
        )
        return dev, "dev_override"
    return verified_tier, "verified"
