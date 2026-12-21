"""`integrity init` and the v2 branch of `integrity register`.

Developer experience, three commands:

    integrity init                  create a subject: 1 document, 4 keys, agent.did.json
    integrity register              prove possession to the Oracle and register the subject
    integrity memory ...            (Cortex) read and write only this subject's memory

Design notes that matter more than the ergonomics:

* The document lives at the root of the agent folder (`agent.did.json`), because
  that is the folder a human copies, zips, or mounts into a container. The
  private keys do NOT: they go to the profile key store outside the root, mode
  0600. A key inside an agent folder that gets shared is a leak by construction.

* The DID file records the full key document, not just the identifier, so
  registration can be reproduced offline and the file is verifiable on its own:
  every public key must decode, and every role must be one this version knows.

* `init` does not contact the network. It writes a local subject and prints the
  next command. Registration is a separate, explicit act.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import typer

from integrity_sdk import did
from integrity_sdk.did import Keypair
from integrity_sdk.identity import (
    ENVELOPE_TYPES,
    IdentityDocument,
    KeyRecord,
    KeyRole,
    build_registration_envelope,
    new_key,
)

DID_FILE_NAME = "agent.did.json"
DID_FILE_VERSION = 2

# The sentinel an empty-but-initialized vault commits to. An agent with a real
# vault passes its own --memory-root; this exists so `init` works before any
# memory has been written, without ever sending an all-zero root.
GENESIS_VAULT_ROOT_LABEL = "integrity.trust-vault.genesis.v1"

ROLE_KEY_IDS = (
    (KeyRole.SUBJECT, "subject-1"),
    (KeyRole.AUTHORIZE, "auth-1"),
    (KeyRole.TELEMETRY, "telemetry-1"),
    (KeyRole.DEVICE, "device-1"),
)


def genesis_memory_root() -> str:
    """Deterministic non-zero root for an empty vault."""
    return hashlib.sha256(GENESIS_VAULT_ROOT_LABEL.encode("utf-8")).hexdigest()


def _key_store(root: Path) -> Path:
    return did.key_store_for_profile(root)


def _write_key(path: Path, keypair: Keypair) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(keypair.private_pem())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _read_key(path: Path) -> Keypair:
    return Keypair.from_pem(path.read_bytes())


def did_file_path(root: Path | None = None) -> Path:
    return (Path(root) if root is not None else Path.cwd()) / DID_FILE_NAME


def has_v2_identity(root: Path | None = None) -> bool:
    """True when this agent folder already holds a v2 subject document."""
    path = did_file_path(root)
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return payload.get("did_file_version") == DID_FILE_VERSION and isinstance(
        payload.get("document"), dict
    )


def init_subject(
    *,
    folder: str | None = None,
    name: str = "default",
    guardian: str | None = None,
    memory_root: str | None = None,
    json_output: bool = False,
) -> dict[str, Any]:
    """Create a v2 subject: one document, four role keys, one public DID file."""
    root = Path(folder).expanduser().resolve() if folder else Path.cwd().resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / DID_FILE_NAME
    if path.exists():
        raise typer.BadParameter(
            f"{path} already exists; refusing to overwrite an identity. "
            "Use a different --folder, or rotate keys with the existing subject."
        )
    if guardian is not None and not guardian.startswith("did:integrity:"):
        raise typer.BadParameter("--guardian must be an Integrity DID (did:integrity:...)")

    root_hex = (memory_root or genesis_memory_root()).lower()
    if len(root_hex) != 64 or any(c not in "0123456789abcdef" for c in root_hex):
        raise typer.BadParameter("--memory-root must be 32 bytes of hex")
    if root_hex == "0" * 64:
        raise typer.BadParameter("--memory-root must be non-zero")

    now = int(time.time())
    document, subject_key = IdentityDocument.create(now=now)
    keypairs = {"subject-1": subject_key}
    for role, kid in ROLE_KEY_IDS[1:]:
        record, keypair = _record_and_key(role, kid, now)
        document.keys[kid] = record
        keypairs[kid] = keypair
    document.validate()

    store = _key_store(root)
    written: list[str] = []
    for kid, keypair in keypairs.items():
        _write_key(store / f"{kid}.pem", keypair)
        written.append(str(store / f"{kid}.pem"))

    payload = {
        "did_file_version": DID_FILE_VERSION,
        "subject": document.subject,
        "agent_id": name,
        "profile_root": str(root),
        "memory_root": root_hex,
        "guardian": guardian,
        "created_at": now,
        "document": document.to_dict(),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)

    result = {
        "subject": document.subject,
        "did_file": str(path),
        "key_store": str(store),
        "keys": [record.kid for record in document.keys.values()],
        "guardian": guardian,
        "memory_root": root_hex,
        "recoverable": guardian is not None,
        "next": "integrity register",
    }
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        typer.echo(f"subject      {document.subject}")
        typer.echo(f"did file     {path}")
        typer.echo(f"keys         {', '.join(sorted(result['keys']))} (private keys in {store}, mode 600)")
        typer.echo(f"memory root  {root_hex}")
        if guardian is None:
            typer.echo(
                "guardian     none -- if every subject-role key is lost this identity is "
                "unrecoverable, by design"
            )
        else:
            typer.echo(f"guardian     {guardian}")
        typer.echo("next         integrity register")
    return result


def _record_and_key(role: KeyRole, kid: str, now: int) -> tuple[KeyRecord, Keypair]:
    from integrity_sdk.identity import new_key

    return new_key(role, kid=kid, now=now)


def register_subject(
    *,
    folder: str | None = None,
    oracle_url: str | None = None,
    tenant: str | None = None,
    json_output: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Register the folder's v2 subject with the Oracle. Gas-free, permissionless."""
    root = Path(folder).expanduser().resolve() if folder else Path.cwd().resolve()
    path = root / DID_FILE_NAME
    if not has_v2_identity(root):
        raise typer.BadParameter(
            f"{path} is missing or is not a v2 subject document; run `integrity init` first"
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    document = IdentityDocument.from_dict(payload["document"])
    subject_key = _read_key(_key_store(root) / "subject-1.pem")

    from .transport_security import redact_url, validate_endpoint_url

    base = validate_endpoint_url(
        (oracle_url or os.getenv("ORACLE_URL") or "http://localhost:8080").rstrip("/"),
        name="oracle_url",
    )
    from integrity_sdk.identity.registration import REGISTER_AUDIENCE

    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            challenge = client.post(
                f"{base}/v1/subject/challenge", json={"audience": REGISTER_AUDIENCE}
            )
            challenge.raise_for_status()
            nonce = challenge.json()["nonce"]
            envelope = build_registration_envelope(
                document,
                subject_keypair=subject_key,
                subject_kid="subject-1",
                nonce=nonce,
                memory_root=payload["memory_root"],
                guardian=payload.get("guardian"),
                tenant_id=tenant or payload.get("tenant_id"),
            )
            response = client.post(f"{base}/v1/subject/register", json={"envelope": envelope})
    except httpx.HTTPError as exc:
        typer.echo(f"oracle unreachable at {redact_url(base)}: {exc}", err=True)
        raise typer.Exit(3) from exc

    if response.status_code not in (200, 201):
        typer.echo(f"registration refused ({response.status_code}): {response.text}", err=True)
        raise typer.Exit(1)
    body = response.json()
    result = {
        "subject": body["subject"],
        "version": body.get("version"),
        "guardian": body.get("guardian"),
        "memory_root": body.get("memory_root"),
        "tenant_id": body.get("tenant_id"),
        "oracle": base,
        "outcome": "registered" if response.status_code == 201 else "already-registered",
    }
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        typer.echo(f"subject   {result['subject']}")
        typer.echo(f"outcome   {result['outcome']} (oracle {base})")
        typer.echo(f"version   {result['version']}")
    return result


__all__ = [
    "DID_FILE_NAME",
    "DID_FILE_VERSION",
    "init_subject",
    "register_subject",
    "has_v2_identity",
    "genesis_memory_root",
    "did_file_path",
    "ENVELOPE_TYPES",
]
