"""ERC-8004 registration-file validation (port of `erc8004.rs`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

REGISTRATION_TYPE: str = "https://eips.ethereum.org/EIPS/eip-8004#registration-v1"


def caip10(chain_id: int, registry: str) -> str:
    return f"eip155:{chain_id}:{registry.lower()}"


@dataclass(frozen=True)
class VerifiedRegistration:
    name: str
    description: str
    image: str
    active: bool
    x402_support: bool
    supported_trust: list[str]
    did_backlink: str
    mcp_endpoint: str | None
    a2a_endpoint: str | None
    a2a_version: str | None


def _token_id_matches(value: Any, expected: str) -> bool:
    if isinstance(value, str):
        return value == expected
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value) == expected
    return False


def validate_registration(
    raw_bytes: bytes,
    integrity_did: str,
    expected_registry: str,
    expected_token_id: str,
) -> VerifiedRegistration:
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError("registration file is not valid JSON") from exc

    if not isinstance(doc, dict):
        raise ValueError("registration file is not valid JSON")  # noqa: TRY004

    reg_type = doc.get("type")
    name = doc.get("name")
    description = doc.get("description")
    image = doc.get("image")
    services = doc.get("services")
    x402_support = doc.get("x402Support")
    active = doc.get("active")
    registrations = doc.get("registrations")
    supported_trust = doc.get("supportedTrust", [])

    if (
        not isinstance(reg_type, str)
        or not isinstance(name, str)
        or not isinstance(description, str)
        or not isinstance(image, str)
        or not isinstance(services, list)
        or not isinstance(x402_support, bool)
        or not isinstance(active, bool)
        or not isinstance(registrations, list)
        or not isinstance(supported_trust, list)
    ):
        raise ValueError("registration file is not valid JSON")  # noqa: TRY004

    if reg_type != REGISTRATION_TYPE:
        raise ValueError("registration file has an unsupported ERC-8004 type")

    if any(not f.strip() for f in (name, description, image)):
        raise ValueError("registration file requires non-empty name, description, and image")

    expected_reg_lower = expected_registry.lower()
    has_backlink = any(
        isinstance(entry, dict)
        and isinstance(entry.get("agentRegistry"), str)
        and entry["agentRegistry"].lower() == expected_reg_lower
        and _token_id_matches(entry.get("agentId"), expected_token_id)
        for entry in registrations
    )
    if not has_backlink:
        raise ValueError(
            "registration file does not backlink to the supplied ERC-8004 identity"
        )

    def _find_service(svc_name: str) -> dict[str, Any] | None:
        target = svc_name.lower()
        for item in services:
            if (
                isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and item["name"].lower() == target
                and isinstance(item.get("endpoint"), str)
            ):
                return item
        return None

    did_svc = next(
        (
            item
            for item in services
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"].lower() == "did"
            and item.get("endpoint") == integrity_did
        ),
        None,
    )
    if did_svc is None:
        raise ValueError("registration file has no matching Integrity DID service")

    mcp = _find_service("MCP")
    a2a = _find_service("A2A")
    return VerifiedRegistration(
        name=name,
        description=description,
        image=image,
        active=active,
        x402_support=x402_support,
        supported_trust=[str(t) for t in supported_trust],
        did_backlink=did_svc["endpoint"],
        mcp_endpoint=mcp["endpoint"] if mcp else None,
        a2a_endpoint=a2a["endpoint"] if a2a else None,
        a2a_version=a2a.get("version") if (a2a and isinstance(a2a.get("version"), str)) else None,
    )
