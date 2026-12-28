"""Agent-registration ontology gate (ontology v0.8).

Projects a registration payload with
``xibalba_ontology.adapters.agent_to_graph`` and validates the
``agent-registration`` SHACL shape: one canonical ``currentDid``, one
display name. Tenancy is not an agent edge in v0.8: when a tenant is known
the SDK projection also emits the canonical ``xb:FleetMembership``.

The ontology package is an optional runtime dependency. When it is not
installed this gate logs and steps aside rather than making every registration
fail; when it is installed, a non-conforming payload is rejected with the SHACL
reasons.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def tenant_of(document: dict[str, Any] | None, fallback: str | None = None) -> str | None:
    """Tenant id from the explicit request field, else the DID document.

    ``jacob-v-universe-org`` is a tenant id, not a hostname: it is kept verbatim
    so the same string appears in registration, storage, and fleet filters.
    """
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    if not isinstance(document, dict):
        return None
    for key in ("tenant_id", "tenantId", "tenant"):
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def display_name_of(
    *, did: str, handle: str | None = None, document: dict[str, Any] | None = None
) -> str:
    """A 1-120 char display name for the registration shape.

    Prefers the DID document's own name, then its first ``alsoKnownAs`` entry,
    then the XNS handle, and finally the DID itself.
    """
    if isinstance(document, dict):
        for key in ("display_name", "displayName", "name"):
            value = document.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:120]
        also = document.get("alsoKnownAs")
        if isinstance(also, list) and also and isinstance(also[0], str) and also[0].strip():
            return also[0].strip()[:120]
    if isinstance(handle, str) and handle.strip():
        return handle.strip()[:120]
    return did[:120]


def with_tenant(
    document: dict[str, Any] | None, tenant_id: str | None
) -> dict[str, Any] | None:
    """Carry the tenant into the stored DID document (JSONB), unchanged otherwise."""
    if tenant_id is None:
        return document
    carried = dict(document or {})
    carried["tenant_id"] = tenant_id
    return carried


def validate_agent_registration(
    *,
    did: str,
    display_name: str,
    tenant_id: str | None,
    document: dict[str, Any] | None = None,
) -> None:
    """Validate a registration payload, raising ``BadRequestError`` on failure.

    No tenant means there is nothing to scope the registration to, so the gate
    is skipped (the Oracle must not invent a tenant/FleetMembership). ``ImportError`` from a deployment without the optional
    ontology package is logged and skipped, never surfaced as a crash.
    """
    if tenant_id is None:
        logger.debug("agent registration ontology gate skipped: no tenant")
        return

    try:
        from integrity_sdk import ontology as sdk_ontology
    except ImportError as exc:  # pragma: no cover - module always importable
        logger.warning("agent registration ontology gate unavailable: %s", exc)
        return

    payload = {
        "did": did,
        "display_name": display_name,
        "tenant_id": tenant_id,
    }
    try:
        sdk_ontology.validate_agent_registration(payload, tenant=tenant_id, raise_on_fail=True)
    except ImportError as exc:  # xibalba-ontology not installed in this deployment
        logger.warning("agent registration ontology gate unavailable: %s", exc)
    except sdk_ontology.AgentRegistrationInvalid as exc:
        from integrity_oracle.error import BadRequestError

        raise BadRequestError(f"agent registration rejected by ontology: {exc}") from exc


def validate_erc8004_binding(
    *,
    subject_did: str,
    binding: dict[str, Any],
) -> None:
    """Validate an ERC-8004 binding against the v0.8 ``erc8004-binding`` shape."""
    try:
        from integrity_sdk import ontology as sdk_ontology
    except ImportError as exc:  # pragma: no cover - module always importable
        logger.warning("erc8004 binding ontology gate unavailable: %s", exc)
        return

    try:
        sdk_ontology.validate_erc8004_binding(
            binding, subject_did=subject_did, raise_on_fail=True
        )
    except ImportError as exc:  # xibalba-ontology not installed in this deployment
        logger.warning("erc8004 binding ontology gate unavailable: %s", exc)
    except sdk_ontology.Erc8004BindingInvalid as exc:
        from integrity_oracle.error import BadRequestError

        raise BadRequestError(f"erc8004 binding rejected by ontology: {exc}") from exc


__all__ = [
    "display_name_of",
    "tenant_of",
    "validate_agent_registration",
    "validate_erc8004_binding",
    "with_tenant",
]
