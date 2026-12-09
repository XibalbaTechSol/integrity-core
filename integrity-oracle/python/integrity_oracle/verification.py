"""Verification Ladder rungs 2 and 3: DNS TXT, GitHub, revocation, and dev overrides (port of `verification.rs`)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

logger = logging.getLogger(__name__)

DOH_RESOLVERS: tuple[tuple[str, str], ...] = (
    ("cloudflare", "https://cloudflare-dns.com/dns-query"),
    ("google", "https://dns.google/resolve"),
)

TXT_PREFIX: str = "integrity-verification="
VERIFICATION_SUBDOMAIN: str = "_integrity"
DNS_VERIFICATION_TTL_DAYS: int = 90
CHALLENGE_TTL_MINUTES: int = 60

TIER_DNS_VERIFIED: int = 2
TIER_KYC_VERIFIED: int = 3

DNS_TYPE_TXT: int = 16

GITHUB_MARKER_FILENAME: str = "integrity-verification.txt"
GITHUB_REPO_MARKER_PATH: str = ".well-known/integrity-verification.txt"

DEV_OVERRIDE_ENABLE_VAR: str = "INTEGRITY_ALLOW_DEV_TIER_OVERRIDE"
DEV_OVERRIDE_MAP_VAR: str = "INTEGRITY_DEV_TIER_OVERRIDES"


class VerificationError(ValueError):
    """Base error for verification ladder checks."""


class ResolutionError(VerificationError):
    pass


class ResolverDisagreementError(VerificationError):
    def __init__(self, domain: str) -> None:
        self.domain = domain
        super().__init__(
            f"resolvers disagreed about {domain} — refusing to verify "
            "(this is what the two-resolver check is for)"
        )


class RecordNotFoundError(VerificationError):
    def __init__(self, domain: str) -> None:
        self.domain = domain
        super().__init__(f"no TXT record starting with `{TXT_PREFIX}` found on {domain}")


class MalformedRecordError(VerificationError):
    pass


class BadSignatureError(VerificationError):
    def __init__(self, domain: str) -> None:
        self.domain = domain
        super().__init__(
            f"signature did not verify for {domain} — the record was not signed by this agent's key"
        )


class NoAgentKeyError(VerificationError):
    def __init__(self) -> None:
        super().__init__(
            "agent has no Ed25519 public key registered; cannot verify a signed challenge"
        )


class InvalidDomainError(VerificationError):
    pass


class BadRevocationSignatureError(VerificationError):
    def __init__(self) -> None:
        super().__init__(
            "verification-revocation signature is malformed or does not match the registered agent key"
        )


def challenge_message(did: str, domain: str, nonce: str) -> str:
    return f"integrity-domain-verification:v1:{did}:{domain}:{nonce}"


def revocation_message(did: str, verification_id: int, nonce: str, reason: str) -> str:
    return f"integrity-verification-revoke:v1:{did}:{verification_id}:{nonce}:{reason.encode('utf-8').hex()}"


def verify_revocation_signature(
    agent_pubkey: bytes,
    did: str,
    verification_id: int,
    nonce: str,
    reason: str,
    signature_hex: str,
) -> None:
    if len(agent_pubkey) != 32:
        raise NoAgentKeyError()
    try:
        vk = Ed25519PublicKey.from_public_bytes(agent_pubkey)
    except Exception as exc:
        raise NoAgentKeyError() from exc

    try:
        sig_bytes = bytes.fromhex(signature_hex.removeprefix("0x"))
    except ValueError as exc:
        raise BadRevocationSignatureError() from exc
    if len(sig_bytes) != 64:
        raise BadRevocationSignatureError()

    msg = revocation_message(did, verification_id, nonce, reason).encode("utf-8")
    try:
        vk.verify(sig_bytes, msg)
    except InvalidSignature as exc:
        raise BadRevocationSignatureError() from exc


def expected_txt_record(signature_hex: str) -> str:
    return f"{TXT_PREFIX}{signature_hex}"


def validate_domain(domain: str) -> None:
    d = domain.strip()
    if not d or len(d) > 253:
        raise InvalidDomainError(f"domain is not a valid hostname: {domain}")
    if "." not in d:
        raise InvalidDomainError(f"domain is not a valid hostname: {domain} (needs a dot)")
    ok = all(
        label
        and len(label) <= 63
        and not label.startswith("-")
        and not label.endswith("-")
        and all(c.isascii() and (c.isalnum() or c in "-_") for c in label)
        for label in d.split(".")
    )
    if not ok:
        raise InvalidDomainError(f"domain is not a valid hostname: {domain}")


def normalize_txt(raw: str) -> str:
    out: list[str] = []
    in_quotes = False
    escaped = False
    for ch in raw:
        if escaped:
            out.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
        elif in_quotes:
            out.append(ch)
    joined = "".join(out)
    return joined if joined else raw.strip().strip('"')


async def _query_txt_one(
    client: httpx.AsyncClient,
    endpoint: str,
    domain: str,
) -> set[str]:
    try:
        resp = await client.get(
            endpoint,
            params={"name": domain, "type": "TXT"},
            headers={"accept": "application/dns-json"},
        )
    except Exception as exc:
        raise ResolutionError(f"{endpoint}: {exc}") from exc

    if resp.status_code >= 400:
        raise ResolutionError(f"{endpoint}: HTTP {resp.status_code}")

    try:
        body = resp.json()
    except Exception as exc:
        raise ResolutionError(f"{endpoint}: bad JSON: {exc}") from exc

    answers = body.get("Answer", []) if isinstance(body, dict) else []
    return {
        normalize_txt(str(a["data"]))
        for a in answers
        if isinstance(a, dict) and a.get("type") == DNS_TYPE_TXT and "data" in a
    }


async def resolve_verification_txt(
    client: httpx.AsyncClient,
    domain: str,
) -> set[str]:
    validate_domain(domain)
    names = (f"{VERIFICATION_SUBDOMAIN}.{domain}", domain)
    found: set[str] = set()
    errors: list[str] = []
    any_resolver_answered = False

    for name in names:
        seen: set[str] | None = None
        answered_here = False
        for resolver, endpoint in DOH_RESOLVERS:
            try:
                records = await _query_txt_one(client, endpoint, name)
            except VerificationError as exc:
                errors.append(f"{resolver}/{name}: {exc}")
                continue
            answered_here = True
            any_resolver_answered = True
            relevant = {r for r in records if r.startswith(TXT_PREFIX)}
            if seen is None:
                seen = relevant
            elif seen != relevant:
                raise ResolverDisagreementError(name)
        if answered_here and seen is not None:
            found.update(seen)

    if not any_resolver_answered:
        raise ResolutionError(f"no resolver answered ({'; '.join(errors)})")
    if not found:
        raise RecordNotFoundError(domain)
    return found


def verify_txt_records(
    records: set[str],
    agent_pubkey: bytes,
    did: str,
    domain: str,
    nonce: str,
) -> str:
    if len(agent_pubkey) != 32:
        raise NoAgentKeyError()
    try:
        vk = Ed25519PublicKey.from_public_bytes(agent_pubkey)
    except Exception as exc:
        raise NoAgentKeyError() from exc

    msg = challenge_message(did, domain, nonce).encode("utf-8")
    for record in records:
        sig_hex = record.removeprefix(TXT_PREFIX).strip()
        try:
            sig_bytes = bytes.fromhex(sig_hex)
        except ValueError:
            continue
        if len(sig_bytes) != 64:
            continue
        try:
            vk.verify(sig_bytes, msg)
            return sig_hex
        except InvalidSignature:
            continue

    if not records:
        raise RecordNotFoundError(domain)
    raise BadSignatureError(domain)


@dataclass(frozen=True)
class DnsEvidence:
    domain: str
    signature: str
    nonce: str
    resolvers: list[str]
    challenge_format: str


def dns_evidence(domain: str, signature: str, nonce: str) -> DnsEvidence:
    return DnsEvidence(
        domain=domain,
        signature=signature,
        nonce=nonce,
        resolvers=[name for name, _ in DOH_RESOLVERS],
        challenge_format="integrity-domain-verification:v1:<did>:<domain>:<nonce>",
    )


def effective_tier(registration_tier: int, active_verification_tiers: list[int]) -> int:
    best = registration_tier
    for t in active_verification_tiers:
        best = max(best, t)
    return max(0, min(3, best))


def validate_github_login(login: str) -> None:
    stripped = login.strip()
    ok = (
        bool(stripped)
        and len(stripped) <= 39
        and all(c.isascii() and (c.isalnum() or c == "-") for c in stripped)
        and not stripped.startswith("-")
        and not stripped.endswith("-")
        and "--" not in stripped
    )
    if not ok:
        raise InvalidDomainError(f"github login {login!r}")


def _repo_label(repo: str) -> str:
    for sep in (".", "_"):
        if sep in repo:
            return repo.split(sep, 1)[0]
    return repo


def github_subject(login: str) -> str:
    return f"github:{login.lower()}"


async def fetch_github_repo_payload(
    client: httpx.AsyncClient,
    login: str,
    repo: str,
) -> str:
    validate_github_login(login)
    validate_github_login(_repo_label(repo))

    meta_url = f"https://api.github.com/repos/{login}/{repo}"
    try:
        meta_resp = await client.get(
            meta_url, headers={"accept": "application/vnd.github+json"}
        )
    except Exception as exc:
        raise ResolutionError(f"github repo: {exc}") from exc

    if meta_resp.status_code == 404:
        raise RecordNotFoundError(f"github {login}/{repo} (not found or not public)")
    if meta_resp.status_code == 403:
        raise ResolutionError(
            "github API rate limit or access denied (unauthenticated limit is 60/hr)"
        )
    if meta_resp.status_code >= 400:
        raise ResolutionError(f"github repo: HTTP {meta_resp.status_code}")

    meta = meta_resp.json()
    if meta.get("private"):
        raise MalformedRecordError(
            f"{login}/{repo} is private; the proof must be publicly verifiable"
        )
    owner_login = (meta.get("owner") or {}).get("login", "")
    if owner_login.lower() != login.lower():
        raise MalformedRecordError(f"{repo} is owned by {owner_login}, not {login}")

    raw_url = f"https://raw.githubusercontent.com/{login}/{repo}/HEAD/{GITHUB_REPO_MARKER_PATH}"
    try:
        body_resp = await client.get(raw_url)
    except Exception as exc:
        raise ResolutionError(f"github raw: {exc}") from exc
    if body_resp.status_code >= 400:
        raise RecordNotFoundError(f"github {login}/{repo}:{GITHUB_REPO_MARKER_PATH}")
    return body_resp.text.strip()


async def fetch_github_challenge_payloads(
    client: httpx.AsyncClient,
    login: str,
) -> list[str]:
    validate_github_login(login)
    list_url = f"https://api.github.com/users/{login}/gists?per_page=100"
    try:
        resp = await client.get(
            list_url, headers={"accept": "application/vnd.github+json"}
        )
    except Exception as exc:
        raise ResolutionError(f"github list: {exc}") from exc

    if resp.status_code == 404:
        raise RecordNotFoundError(f"github user {login}")
    if resp.status_code == 403:
        raise ResolutionError(
            "github API rate limit or access denied (unauthenticated limit is 60/hr) — retry later"
        )
    if resp.status_code >= 400:
        raise ResolutionError(f"github list: HTTP {resp.status_code}")

    gists = resp.json()
    want = login.lower()
    payloads: list[str] = []
    for gist in gists:
        if not gist.get("public"):
            continue
        owner_login = (gist.get("owner") or {}).get("login", "")
        if owner_login.lower() != want:
            continue
        file_entry = (gist.get("files") or {}).get(GITHUB_MARKER_FILENAME)
        if not isinstance(file_entry, dict):
            continue
        raw_url = file_entry.get("raw_url")
        if not isinstance(raw_url, str) or not raw_url.startswith(
            "https://gist.githubusercontent.com/"
        ):
            continue
        try:
            body_resp = await client.get(raw_url)
            if body_resp.status_code < 400:
                payloads.append(body_resp.text.strip())
        except Exception:  # noqa: BLE001, S112
            continue

    if not payloads:
        raise RecordNotFoundError(
            f"github user {login} (no public gist named {GITHUB_MARKER_FILENAME})"
        )
    return payloads


def verify_github_payloads(
    payloads: list[str],
    agent_pubkey: bytes,
    did: str,
    subject: str,
    nonce: str,
) -> str:
    records = {
        p.strip() if p.strip().startswith(TXT_PREFIX) else expected_txt_record(p.strip())
        for p in payloads
    }
    return verify_txt_records(records, agent_pubkey, did, subject, nonce)


class TierSource(Enum):
    VERIFIED = "verified"
    DEV_OVERRIDE = "dev_override"


def parse_dev_overrides(raw: str) -> list[tuple[str, int]]:
    result: list[tuple[str, int]] = []
    for entry in raw.split(","):
        if "=" not in entry:
            continue
        did, tier_str = entry.strip().split("=", 1)
        try:
            tier = int(tier_str.strip())
        except ValueError:
            continue
        if 0 <= tier <= 3:
            result.append((did.strip(), tier))
    return result


def dev_tier_override(agent_id: str) -> int | None:
    if os.environ.get(DEV_OVERRIDE_ENABLE_VAR, "") != "1":
        return None
    raw = os.environ.get(DEV_OVERRIDE_MAP_VAR, "")
    for did, tier in parse_dev_overrides(raw):
        if did == agent_id:
            return tier
    return None


def apply_dev_override(agent_id: str, verified_tier: int) -> tuple[int, TierSource]:
    dev = dev_tier_override(agent_id)
    if dev is not None and dev > verified_tier:
        logger.warning(
            "DEV TIER OVERRIDE APPLIED for %s (verified=%d -> dev=%d). "
            "Never enable %s in production.",
            agent_id,
            verified_tier,
            dev,
            DEV_OVERRIDE_ENABLE_VAR,
        )
        return dev, TierSource.DEV_OVERRIDE
    return verified_tier, TierSource.VERIFIED


def warn_about_dev_overrides_at_startup() -> None:
    if os.environ.get(DEV_OVERRIDE_ENABLE_VAR, "") != "1":
        return
    raw = os.environ.get(DEV_OVERRIDE_MAP_VAR, "")
    overrides = parse_dev_overrides(raw)
    if not overrides:
        logger.warning(
            "%s is set but %s configures no agents — no overrides are active",
            DEV_OVERRIDE_ENABLE_VAR,
            DEV_OVERRIDE_MAP_VAR,
        )
        return
    logger.warning(
        "DEV TIER OVERRIDES ACTIVE for %d agent(s): %r. Verification tiers for these "
        "agents are ASSERTED, not proven. Never enable in production.",
        len(overrides),
        overrides,
    )
