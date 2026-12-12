"""Integrity identity v2: durable subjects, role-separated keys, verifiable envelopes.

The trust statement this package is built to make, and no more than it can prove:

  A verified envelope establishes that a named key, valid at the recorded signing
  instant and not revoked then, signed exactly these claims, for exactly this
  audience, at exactly this time, and that the claims had not been spent before.

That is the whole claim. It does not establish that the agent behaved correctly,
that a human consented, that the content is true, or that the memory behind it is
complete. Those are separate evidence classes and must be recorded separately.
"""

from __future__ import annotations

from .document import (
    DOCUMENT_VERSION,
    DEFAULT_AUDIENCE,
    DOCUMENT_UPDATE_TYPE,
    DocumentError,
    IdentityDocument,
    document_digest_hex,
    export_document_json,
)
from .envelope import (
    ENVELOPE_DOMAIN,
    ENVELOPE_VERSION,
    BadSignature,
    BodyHashMismatch,
    EnvelopeError,
    EnvelopeNotYetValid,
    InMemoryNonceStore,
    KeyNotPermitted,
    KeyNotValidAtSigningTime,
    LifetimeExceeded,
    MalformedEnvelope,
    NonceReplayed,
    NonceStore,
    NonceStoreUnavailable,
    StaleEnvelope,
    UnknownKey,
    VerifiedEnvelope,
    WrongAudience,
    WrongSubject,
    envelope_fields,
    issue_challenge,
    sign_envelope,
    signing_input,
    verify_envelope,
)
from .handles import HandleError, canonical_handle, handle_key, handles_equivalent
from .keys import (
    ENVELOPE_TYPES,
    ROLE_PURPOSES,
    KeyPolicyError,
    KeyRecord,
    KeyRole,
    key_id_for,
    new_key,
)
from .registration import (
    REGISTER_AUDIENCE,
    REGISTER_TYPE,
    RegistrationError,
    RegistrationResult,
    build_registration_envelope,
    verify_registration,
)
from .subject import (
    SUBJECT_BYTES,
    SUBJECT_PREFIX,
    SubjectIdError,
    describe,
    is_legacy_key_did,
    is_subject,
    new_subject,
    parse_subject,
)

__all__ = [
    "DOCUMENT_VERSION",
    "DEFAULT_AUDIENCE",
    "DOCUMENT_UPDATE_TYPE",
    "DocumentError",
    "IdentityDocument",
    "document_digest_hex",
    "export_document_json",
    "REGISTER_AUDIENCE",
    "REGISTER_TYPE",
    "RegistrationError",
    "RegistrationResult",
    "build_registration_envelope",
    "verify_registration",
    "ENVELOPE_DOMAIN",
    "ENVELOPE_VERSION",
    "BadSignature",
    "BodyHashMismatch",
    "EnvelopeError",
    "EnvelopeNotYetValid",
    "InMemoryNonceStore",
    "KeyNotPermitted",
    "KeyNotValidAtSigningTime",
    "LifetimeExceeded",
    "MalformedEnvelope",
    "NonceReplayed",
    "NonceStore",
    "NonceStoreUnavailable",
    "StaleEnvelope",
    "UnknownKey",
    "VerifiedEnvelope",
    "WrongAudience",
    "WrongSubject",
    "envelope_fields",
    "issue_challenge",
    "sign_envelope",
    "signing_input",
    "verify_envelope",
    "HandleError",
    "canonical_handle",
    "handle_key",
    "handles_equivalent",
    "ENVELOPE_TYPES",
    "ROLE_PURPOSES",
    "KeyPolicyError",
    "KeyRecord",
    "KeyRole",
    "key_id_for",
    "new_key",
    "SUBJECT_BYTES",
    "SUBJECT_PREFIX",
    "SubjectIdError",
    "describe",
    "is_legacy_key_did",
    "is_subject",
    "new_subject",
    "parse_subject",
]
