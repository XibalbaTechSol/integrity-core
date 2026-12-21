"""Agent-registration ontology gate: tenant carrying and SHACL rejection."""
from __future__ import annotations

import pytest

from integrity_oracle.error import BadRequestError
from integrity_oracle.ontology_guard import (
    display_name_of,
    tenant_of,
    validate_agent_registration,
    with_tenant,
)

DID = "did:integrity:" + "a" * 64
TENANT = "jacob-v-universe-org"


def test_tenant_is_carried_into_the_stored_document():
    document = with_tenant({"name": "hermes"}, TENANT)
    assert document == {"name": "hermes", "tenant_id": TENANT}
    assert tenant_of(document) == TENANT


def test_explicit_tenant_wins_over_the_document():
    assert tenant_of({"tenant_id": "from-doc"}, "explicit") == "explicit"


def test_display_name_prefers_the_document_then_handle_then_did():
    assert display_name_of(did=DID, handle="h", document={"name": "hermes"}) == "hermes"
    assert display_name_of(did=DID, handle="h", document={}) == "h"
    assert display_name_of(did=DID) == DID


def test_valid_registration_passes_the_shape():
    validate_agent_registration(
        did=DID, display_name="hermes", tenant_id=TENANT, document={"name": "hermes"}
    )


def test_registration_without_tenant_is_skipped_not_rejected():
    # The shape needs a tenant; the Oracle must not invent one.
    validate_agent_registration(did=DID, display_name="hermes", tenant_id=None)


def test_malformed_registration_is_rejected_with_shape_reasons():
    with pytest.raises(BadRequestError) as caught:
        validate_agent_registration(
            did="did:integrity:not-a-did",
            display_name="",
            tenant_id=TENANT,
        )
    message = str(caught.value)
    assert "agent-registration" in message
    assert "DID" in message or "display name" in message
