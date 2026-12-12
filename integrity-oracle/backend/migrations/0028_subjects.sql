-- Identity v2: durable subjects with rotation, and single-use challenge nonces.
--
-- Why a separate table from `agents`:
--   `agents.id` is the DID, and v1 DIDs are sha256(pubkey) -- the identifier IS the
--   key. A subject must survive key rotation, so it cannot live in a table whose
--   primary key is derived from a key. Both can coexist: v1 rows stay untouched and
--   a subject may reference a legacy DID as an alias.
--
-- Why the key set is JSONB rather than a `subject_keys` table:
--   the document is verified and hashed as a whole (document_digest), and rotation is
--   a signed update naming prev_digest. A normalised child table would split that
--   whole into rows that can be edited independently, which is exactly the tampering
--   the digest chain exists to detect. The keys are only ever replaced atomically with
--   a new document version, so one JSONB column per version is the honest shape.
--
-- Nonces are rows, not memory: a multi-instance Oracle needs atomic single-use
-- consumption, which only the database can provide.

CREATE TABLE IF NOT EXISTS subjects (
    subject        TEXT PRIMARY KEY,
    document       JSONB        NOT NULL,
    version        INTEGER      NOT NULL DEFAULT 1,
    guardian       TEXT,
    memory_root    TEXT         NOT NULL,
    memory_epoch   INTEGER      NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),

    CONSTRAINT subjects_subject_is_v2
        CHECK (subject LIKE 'did:integrity:agent:%'),
    CONSTRAINT subjects_memory_root_is_32_bytes
        CHECK (memory_root ~ '^[0-9a-f]{64}$'),
    CONSTRAINT subjects_memory_epoch_positive
        CHECK (memory_epoch >= 1)
);

CREATE INDEX IF NOT EXISTS subjects_guardian_idx ON subjects (guardian)
    WHERE guardian IS NOT NULL;

COMMENT ON COLUMN subjects.guardian IS
    'Optional recovery authority. NULL means the subject is unrecoverable if every '
    'subject-role key is lost -- the documented consequence of anonymous registration.';
COMMENT ON COLUMN subjects.memory_root IS
    'Owner-signed genesis memory root commitment. Non-zero is required to register. '
    'This table does not verify on-chain anchoring; that is the higher trust tier.';

-- Single-use challenge nonces. `subject` is nullable because a challenge may be issued
-- before the subject exists (registration) or for an existing subject (rotation).
CREATE TABLE IF NOT EXISTS subject_nonces (
    nonce       TEXT PRIMARY KEY,
    subject     TEXT,
    audience    TEXT        NOT NULL,
    issued_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS subject_nonces_expires_idx ON subject_nonces (expires_at);
