"""Subject identity document and key rotation.

The document is the subject's current key set. It is versioned, append-only in
history, and self-describing: every update is a signed `identity.rotate`
envelope that names the digest of the document it replaces, so an audit can walk
the chain backward to genesis and no update can be spliced out of order.

Rules that exist because their absence is exploitable:

1. Only a `subject`-role key may sign an update. Authorization keys cannot
   rewrite the key set.
2. An update names `prev_digest`. An update that does not match the document it
   is applied to is rejected, so updates cannot be replayed onto a later state.
3. The last valid subject key cannot be revoked by a routine update. Locking
   yourself out of your own identity is a recovery operation with its own
   authorization, not a side effect of a rotation.
4. A subject identifier never changes. Keys change around it. Rotation of the
   subject (transfer of the logical agent to a new owner) is a separate,
   explicitly recorded lineage event.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Final

import base64

from ..core.jcs import canonical_bytes, sha256_hex
from ..did import Keypair
from .envelope import (
    EnvelopeError,
    KeyNotPermitted,
    MalformedEnvelope,
    NonceStore,
    VerifiedEnvelope,
    sign_envelope,
    verify_envelope,
)
from .keys import KeyPolicyError, KeyRecord, KeyRole, new_key
from .subject import SubjectIdError, is_subject, new_subject

DOCUMENT_VERSION: Final = "integrity.identity.document.v2"
DEFAULT_AUDIENCE: Final = "integrity:identity-document"
DOCUMENT_UPDATE_TYPE: Final = "identity.rotate"


class DocumentError(ValueError):
    """The identity document is malformed or an update cannot be applied."""


@dataclass
class IdentityDocument:
    subject: str
    created_at: int
    updated_at: int
    keys: dict[str, KeyRecord]
    aliases: list[str] = field(default_factory=list)
    predecessors: list[str] = field(default_factory=list)
    version: int = 1
    doc_version: str = DOCUMENT_VERSION

    # ── construction ──────────────────────────────────────────────────────

    @classmethod
    def create(cls, *, subject: str | None = None, now: int | None = None) -> tuple["IdentityDocument", Keypair]:
        """Create a genesis document with one subject-role key.

        Returns the document and its subject key. The caller is responsible for
        storing that private key outside the agent's own directory.
        """
        subject = new_subject() if subject is None else subject
        if not is_subject(subject):
            raise SubjectIdError(
                f"{subject!r} is not a v2 subject identifier; a document cannot be "
                "rooted on a legacy key-derived DID"
            )
        stamp = int(time.time()) if now is None else int(now)
        record, keypair = new_key(KeyRole.SUBJECT, kid="subject-1", now=stamp)
        doc = cls(subject=subject, created_at=stamp, updated_at=stamp, keys={record.kid: record})
        doc.validate()
        return doc, keypair

    # ── projection and hashing ────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_version": self.doc_version,
            "subject": self.subject,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "keys": [self.keys[kid].to_dict() for kid in sorted(self.keys)],
            "aliases": list(self.aliases),
            "predecessors": list(self.predecessors),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IdentityDocument":
        if data.get("doc_version") != DOCUMENT_VERSION:
            raise DocumentError(f"unsupported document version {data.get('doc_version')!r}")
        try:
            keys = {item["kid"]: KeyRecord.from_dict(item) for item in data["keys"]}
        except (KeyError, TypeError) as exc:
            raise DocumentError(f"document keys are malformed: {exc}") from exc
        doc = cls(
            subject=data["subject"],
            created_at=int(data["created_at"]),
            updated_at=int(data["updated_at"]),
            keys=keys,
            aliases=list(data.get("aliases") or []),
            predecessors=list(data.get("predecessors") or []),
            version=int(data.get("version", 1)),
        )
        doc.validate()
        return doc

    def digest(self) -> str:
        """SHA-256 over the JCS form of the document, excluding volatile timestamps.

        `updated_at` and `version` are included so an update cannot be replayed
        against an older or newer state with the same key set.
        """
        public = self.to_dict()
        return sha256_hex(public)

    # ── validation ────────────────────────────────────────────────────────

    def validate(self) -> None:
        if self.doc_version != DOCUMENT_VERSION:
            raise DocumentError(f"unsupported document version {self.doc_version!r}")
        if not is_subject(self.subject):
            raise DocumentError(f"document subject {self.subject!r} is not a v2 subject identifier")
        if not self.keys:
            raise DocumentError("document must carry at least one key")
        subject_keys = [k for k in self.keys.values() if k.role is KeyRole.SUBJECT]
        if not subject_keys:
            raise DocumentError("document must carry at least one subject-role key")
        if self.version < 1:
            raise DocumentError("document version must be >= 1")
        if self.updated_at < self.created_at:
            raise DocumentError("updated_at precedes created_at")
        seen_aliases: set[str] = set()
        for alias in self.aliases:
            if alias in seen_aliases:
                raise DocumentError(f"duplicate alias {alias!r}")
            seen_aliases.add(alias)

    def key_set(self) -> dict[str, KeyRecord]:
        """The mapping `verify_envelope` expects (both `kid` and `#kid` resolve)."""
        out: dict[str, KeyRecord] = {}
        for kid, record in self.keys.items():
            out[kid] = record
            out[f"#{kid}"] = record
        return out

    # ── updates ───────────────────────────────────────────────────────────

    def build_update(
        self,
        *,
        subject_keypair: Keypair,
        subject_kid: str,
        nonce: str,
        add: list[KeyRecord] | None = None,
        revoke: list[str] | None = None,
        add_aliases: list[str] | None = None,
        audience: str = DEFAULT_AUDIENCE,
        issued_at: int | None = None,
    ) -> dict[str, Any]:
        """Build the signed `identity.rotate` envelope that would produce the next state."""
        signer = self.keys.get(subject_kid) or self.keys.get(str(subject_kid).lstrip("#"))
        if signer is None:
            raise DocumentError(f"unknown key {subject_kid!r} for subject {self.subject!r}")
        if signer.role is not KeyRole.SUBJECT:
            raise KeyNotPermitted(
                f"key {signer.kid!r} has role {signer.role.value!r}; only a subject-role key "
                "may rotate the key set"
            )
        body: dict[str, Any] = {
            "prev_digest": self.digest(),
            "add": [record.to_dict() for record in (add or [])],
            "revoke": list(revoke or []),
            "add_aliases": list(add_aliases or []),
        }
        return sign_envelope(
            typ=DOCUMENT_UPDATE_TYPE,
            subject=self.subject,
            kid=signer.kid,
            role=signer.role,
            keypair=subject_keypair,
            audience=audience,
            nonce=nonce,
            body=body,
            issued_at=issued_at,
        )

    def apply_update(
        self,
        envelope: dict[str, Any],
        *,
        nonce_store: NonceStore | None = None,
        audience: str = DEFAULT_AUDIENCE,
        now: int | None = None,
        require_nonce: bool = True,
    ) -> "IdentityDocument":
        """Verify a rotation envelope and return the next document.

        `require_nonce=False` is for server-side callers that verify first and then
        consume the nonce atomically in their own store; a client-side caller should
        leave it True and pass a store.
        """
        verified = verify_envelope(
            envelope,
            keys=self.key_set(),
            subject=self.subject,
            audience=audience,
            nonce_store=nonce_store,
            now=now,
            max_lifetime_secs=3600,
            require_nonce=require_nonce,
        )
        body = verified.body
        if body.get("prev_digest") != self.digest():
            raise DocumentError(
                "rotation names a different document digest; refusing to apply it to this state"
            )

        stamp = verified.verified_at
        keys = dict(self.keys)
        for raw in body.get("add") or []:
            record = KeyRecord.from_dict(raw)
            if record.kid in keys:
                raise DocumentError(f"rotation adds key {record.kid!r}, which already exists")
            keys[record.kid] = record
        for kid in body.get("revoke") or []:
            existing = keys.get(kid) or keys.get(str(kid).lstrip("#"))
            if existing is None:
                raise DocumentError(f"rotation revokes unknown key {kid!r}")
            keys[existing.kid] = KeyRecord(
                kid=existing.kid,
                role=existing.role,
                public_key_multibase=existing.public_key_multibase,
                suite=existing.suite,
                valid_from=existing.valid_from,
                valid_until=existing.valid_until,
                revoked_at=stamp,
                revocation_reason="rotated",
            )

        remaining = [k for k in keys.values() if k.role is KeyRole.SUBJECT and k.valid_at(stamp + 1)]
        if not remaining:
            raise DocumentError(
                "rotation would leave the subject with no valid subject-role key; "
                "recovery is a separate authorized operation"
            )

        doc = IdentityDocument(
            subject=self.subject,
            created_at=self.created_at,
            updated_at=stamp,
            keys=keys,
            aliases=list(dict.fromkeys([*self.aliases, *(body.get("add_aliases") or [])])),
            predecessors=list(self.predecessors),
            version=self.version + 1,
        )
        doc.validate()
        return doc


def export_document_json(doc: IdentityDocument) -> dict[str, Any]:
    """Public projection suitable for `agent.did.json` / a DID document body."""
    return doc.to_dict()


def document_digest_hex(doc: IdentityDocument) -> str:
    return doc.digest()
