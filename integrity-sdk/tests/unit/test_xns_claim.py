"""XNS claim client: signed `integrity.xns.claim.v1` proof. The golden vector is
shared with the Oracle's `xns_claim_signing_message_golden_vector` tests."""
import json
from unittest import mock

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integrity_sdk import did as did_mod
from integrity_sdk.did import Keypair, fingerprint_for_pubkey
from integrity_sdk.xns import (
    CLAIM_DOMAIN,
    XnsClaim,
    XnsClaimError,
    build_claim_request,
    claim_handle,
    claim_signing_message,
)

GOLDEN_PUBKEY_SEED7_HEX = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c"
NOW = 1_800_000_000
URL = "https://oracle.example"


def seed7() -> Keypair:
    return Keypair(Ed25519PrivateKey.from_private_bytes(bytes([7] * 32)))


def did_for(kp: Keypair) -> str:
    return "did:integrity:" + fingerprint_for_pubkey(kp.public_bytes())


def resp(status: int, body=None, text: str = ""):
    r = mock.Mock()
    r.status_code = status
    r.text = text or json.dumps(body or {})
    r.json.return_value = body if body is not None else json.loads(r.text)
    return r


def test_claim_signing_message_matches_oracle_golden_vector():
    kp = seed7()
    assert kp.public_bytes().hex() == GOLDEN_PUBKEY_SEED7_HEX
    did = did_for(kp)
    msg = claim_signing_message(did, "atlas", "0x" + GOLDEN_PUBKEY_SEED7_HEX.upper(), NOW).decode()
    assert CLAIM_DOMAIN == "integrity.xns.claim.v1"
    assert msg == (
        '{"agent_id":"%s","domain":"integrity.xns.claim.v1",'
        '"ed25519_pubkey_hex":"%s","handle":"atlas","timestamp":1800000000}'
        % (did, GOLDEN_PUBKEY_SEED7_HEX)
    )


def test_build_claim_request_signs_handle_and_agent():
    kp = Keypair.generate()
    did = did_for(kp)
    body = build_claim_request(did, "atlas", kp, now=NOW)
    assert set(body) == {"agent_id", "handle", "ed25519_pubkey_hex", "timestamp", "signature"}
    assert body["agent_id"] == did and body["handle"] == "atlas" and body["timestamp"] == NOW
    assert did_mod.verify_signature(
        kp.public_bytes(),
        claim_signing_message(did, "atlas", body["ed25519_pubkey_hex"], NOW),
        bytes.fromhex(body["signature"]),
    )
    # The proof is bound to this handle: it does not verify for another.
    assert not did_mod.verify_signature(
        kp.public_bytes(),
        claim_signing_message(did, "other", body["ed25519_pubkey_hex"], NOW),
        bytes.fromhex(body["signature"]),
    )


def test_build_claim_request_rejects_key_not_controlling_agent():
    kp = Keypair.generate()
    with pytest.raises(ValueError):
        build_claim_request(did_for(Keypair.generate()), "atlas", kp, now=NOW)


def test_claim_handle_posts_signed_body_and_maps_response():
    kp = Keypair.generate()
    did = did_for(kp)
    with mock.patch("integrity_sdk.xns.requests.post",
                    return_value=resp(200, {"agent_id": did, "handle": "atlas"})) as post:
        result = claim_handle(URL + "/", did, "atlas", kp, now=NOW)
    assert result == XnsClaim(did, "atlas")
    assert post.call_args.args[0] == URL + "/v1/xns/claim"
    body = post.call_args.kwargs["json"]
    assert body["signature"] and body["ed25519_pubkey_hex"] == kp.public_bytes().hex()


def test_claim_handle_raises_with_status_on_401_and_unreachable():
    kp = Keypair.generate()
    with mock.patch("integrity_sdk.xns.requests.post",
                    return_value=resp(401, {"error": "xns claim proof rejected: stale"})):
        with pytest.raises(XnsClaimError) as ei:
            claim_handle(URL, did_for(kp), "atlas", kp, now=NOW)
    assert ei.value.status == 401
    with mock.patch("integrity_sdk.xns.requests.post",
                    side_effect=requests.ConnectionError("down")):
        with pytest.raises(XnsClaimError) as ei:
            claim_handle(URL, did_for(kp), "atlas", kp, now=NOW)
    assert ei.value.status is None
