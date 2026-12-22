"""
EVM (secp256k1) wallet module for the Integrity CLI.

Deliberately a SEPARATE keypair from identity.py's Ed25519 DID key, not a
re-derivation of it -- same rationale as integrity-sdk's wallet.py (see that
module's docstring, which this file's logic mirrors): the DID key proves
"which agent said this" for off-chain DID documents; the EVM key proves
"which wallet deployed/controls this agent's on-chain primitives" -- per
docs/INTERFACE_CONTRACT.md's "Agent Primitives" section, self-sovereign
registration means the agent's OWN wallet signs the SovereignAgent
deployment transaction, so that signature is real,
independently-verifiable proof of control. EVM/secp256k1 and Ed25519 are
different curves with different scalar validity ranges -- there is no safe
bit-for-bit reuse between the two key types.

This is a CLI-local reimplementation, not an import of integrity_sdk.wallet
-- see identity.py's module docstring for why this package deliberately
duplicates identity/wallet logic instead of depending on the sibling SDK
package while both are still in flux. The on-disk format, library calls, AND
storage path convention now all match integrity-sdk's wallet.py exactly:
$INTEGRITY_WALLET_HOME/<name>/keystore.json (default ~/.integrity/wallet),
the same location and layout the SDK uses (tri-repo audit 2026-09-12, F2 --
see identity.py's module docstring for the full rationale). Previously this
colocated the keystore inside identity.IDENTITY_DIR under a different root
than the SDK's wallet storage; that's now fixed the same way DID storage was.

Storage posture is intentionally stronger than identity.py's plain PEM: this
key signs real value-bearing transactions (contract deploys, ITK transfers),
so it's persisted as an Ethereum V3 encrypted keystore (the same format
MetaMask/geth use) rather than plaintext, gated by a password the caller
must supply out-of-band (INTEGRITY_WALLET_PASSWORD) rather than a
convenience default.
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path
from typing import Optional

from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_utils import to_checksum_address

# Registers extended key-derivation/message-signing functionality onto
# `Account` (HD wallets, EIP-712, etc.) -- not strictly required for the
# plain `Account.create`/`Account.encrypt` calls below, but importing it
# keeps the full `eth_account` feature surface available, same as
# integrity-sdk's wallet.py.
Account.enable_unaudited_hdwallet_features()


class WalletPasswordNotSet(RuntimeError):
    """Raised when a keystore operation needs INTEGRITY_WALLET_PASSWORD and
    it isn't set. No silent fallback to an empty/default password -- an EVM
    wallet controls real (even if testnet) value, and a convenience default
    here would be exactly the kind of silent security downgrade identity.py's
    own docstring warns against for the DID key's storage posture."""


class CorruptedKeystoreError(RuntimeError):
    """Raised when a keystore file exists but isn't valid JSON (a truncated/
    torn write from a prior crash, disk corruption, etc). PRODUCTION_GAPS.md
    §3 -- mirrors integrity-sdk's wallet.py (same bug, duplicated logic, both
    packages fixed identically per that finding's own "duplicated in both
    packages" note)."""


class WalletDecryptionError(RuntimeError):
    """Raised when a keystore parses fine but the supplied
    INTEGRITY_WALLET_PASSWORD doesn't decrypt it. Wraps eth_account's raw
    ValueError with a clearer, keystore-specific error -- PRODUCTION_GAPS.md
    §3, mirrors integrity-sdk's wallet.py."""


def _default_wallet_dir() -> Path:
    override = os.getenv("INTEGRITY_WALLET_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".integrity" / "wallet"


# Mirrors integrity-sdk's wallet.py::_default_wallet_home(). A plain module
# attribute, like identity.IDENTITY_DIR, so tests can monkeypatch it directly.
WALLET_DIR = _default_wallet_dir()


def wallet_dir(name: str) -> Path:
    return WALLET_DIR / name


def _wallet_path(name: str) -> Path:
    return wallet_dir(name) / "keystore.json"


def _load_keystore(keystore_path: Path, password: str) -> LocalAccount:
    try:
        keystore_json = json.loads(keystore_path.read_text())
    except json.JSONDecodeError as exc:
        raise CorruptedKeystoreError(
            f"keystore at {keystore_path} is not valid JSON (truncated write? disk "
            f"corruption?) -- cannot recover the private key from this file: {exc}"
        ) from exc
    try:
        private_key = Account.decrypt(keystore_json, password)
    except ValueError as exc:
        raise WalletDecryptionError(
            f"could not decrypt keystore at {keystore_path} with the supplied "
            f"INTEGRITY_WALLET_PASSWORD -- wrong password, or the file is corrupted: {exc}"
        ) from exc
    return Account.from_key(private_key)


def _wallet_password() -> str:
    password = os.getenv("INTEGRITY_WALLET_PASSWORD")
    if not password:
        raise WalletPasswordNotSet(
            "INTEGRITY_WALLET_PASSWORD is not set. An EVM wallet keystore "
            "cannot be created or unlocked without it -- see wallet.py's "
            "module docstring for why this has no default."
        )
    return password


def wallet_exists(name: str = "default") -> bool:
    return _wallet_path(name).exists()


def generate_or_load_evm_wallet(name: str = "default") -> LocalAccount:
    """
    Load the persisted EVM keypair for the local identity `name`, or
    generate a fresh secp256k1 keypair and encrypted keystore if none exists
    yet.

    Returns an `eth_account.signers.local.LocalAccount` -- has `.address`
    and `.key` (raw private key bytes) and can sign transactions/messages
    directly, or be handed to `chain.py`'s deploy/registration functions.

    Creation is atomic against two concurrent callers for the same `name`
    (PRODUCTION_GAPS.md §3): the old `.exists()` check then `write_text()`
    was a check-then-act race where two callers racing to bootstrap the same
    identity could each generate a DIFFERENT keypair, with whichever wrote
    last silently winning -- the loser then keeps signing with an in-memory
    account whose key the persisted file no longer contains. Fixed by
    writing the new keystore to a per-call temp file first, then claiming
    the final path with `os.link` (fails atomically with `FileExistsError`
    if another caller already claimed it, unlike `os.rename`, which would
    silently overwrite) -- the loser discards its own generated keypair and
    loads the winner's instead. Mirrors integrity-sdk's wallet.py fix
    exactly (same bug, duplicated logic, both packages fixed identically).
    """
    wallet_dir(name).mkdir(parents=True, exist_ok=True)
    keystore_path = _wallet_path(name)

    password = _wallet_password()

    if keystore_path.exists():
        return _load_keystore(keystore_path, password)

    account: LocalAccount = Account.create()
    keystore_json = Account.encrypt(account.key, password)

    tmp_path = keystore_path.parent / f".{keystore_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(keystore_json, indent=2) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        try:
            os.link(str(tmp_path), str(keystore_path))
        except FileExistsError:
            # Another caller won the race and already created a (possibly
            # different) keypair between our .exists() check and this claim
            # -- load THEIRS rather than silently returning a keypair no
            # persisted file will ever agree with again.
            return _load_keystore(keystore_path, password)
    finally:
        tmp_path.unlink(missing_ok=True)

    # Keystore JSON is password-encrypted, but owner-only permissions are
    # still the right default posture -- same reasoning as identity.py's PEM.
    # (Already created 0o600 via os.open above; chmod again defensively in
    # case umask altered it.)
    os.chmod(str(keystore_path), stat.S_IRUSR | stat.S_IWUSR)

    return account


class WalletAlreadyExistsError(RuntimeError):
    """Raised by import_evm_wallet when a keystore already exists for `name`
    and `force` was not set -- protects against silently clobbering an
    existing identity's wallet with an unrelated imported key."""


def import_evm_wallet(name: str, private_key: str, *, force: bool = False) -> LocalAccount:
    """
    Encrypt an EXISTING raw private key into this identity's keystore, so it
    never has to be typed, pasted, or exported as plaintext again after this
    one-time import.

    Added 2026-09-14 after the protocol's single operator key (holding
    DEFAULT_ADMIN_ROLE/MINTER_ROLE/governance/arbitrator/disputer on Base
    Sepolia) was pasted into a chat session during troubleshooting and later
    could not be relocated -- every OTHER identity on this machine (agent
    wallets, Shield, Quant) already gets this keystore treatment via
    generate_or_load_evm_wallet(); the operator/funder key never did, which
    is exactly why it ended up as a bare value someone had to paste instead
    of a password-gated file. Use this once to bring a recovered or freshly
    rotated operator key under the same protection, then reference it by
    name (e.g. via agent_register's --funder-identity) instead of ever
    setting FUNDER_PRIVATE_KEY to a raw value again.

    Raises WalletAlreadyExistsError unless `force=True` -- importing must be
    a deliberate, explicit action, never an accidental overwrite of a
    keystore that already has real funds/roles behind it.
    """
    keystore_path = _wallet_path(name)
    if keystore_path.exists() and not force:
        raise WalletAlreadyExistsError(
            f"a keystore already exists for identity {name!r} at {keystore_path} -- "
            "pass force=True (CLI: --force) if you really mean to replace it"
        )

    password = _wallet_password()
    account: LocalAccount = Account.from_key(private_key)
    keystore_json = Account.encrypt(account.key, password)

    wallet_dir(name).mkdir(parents=True, exist_ok=True)
    tmp_path = keystore_path.parent / f".{keystore_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(keystore_json, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        # os.replace (not os.link) here: unlike generate_or_load_evm_wallet's
        # first-writer-wins race guard, an explicit import is a deliberate
        # overwrite the caller already confirmed (force=True, or no prior
        # file) -- the atomicity we need is "never leave a half-written
        # keystore," not "protect against a concurrent bootstrap."
        os.replace(str(tmp_path), str(keystore_path))
    finally:
        tmp_path.unlink(missing_ok=True)

    os.chmod(str(keystore_path), stat.S_IRUSR | stat.S_IWUSR)
    return account


def load_evm_address(name: str = "default") -> Optional[str]:
    """
    Read-only address lookup that does NOT require the wallet password --
    the V3 keystore format's top-level `address` field is unencrypted (only
    the private key material inside `crypto` is), so callers that just need
    "does this identity have a wallet, and what's its address" don't need to
    prompt for a password. Returns None if no keystore exists yet.
    """
    keystore_path = _wallet_path(name)
    if not keystore_path.exists():
        return None
    try:
        keystore_json = json.loads(keystore_path.read_text())
    except json.JSONDecodeError as exc:
        raise CorruptedKeystoreError(
            f"keystore at {keystore_path} is not valid JSON (truncated write? disk corruption?): {exc}"
        ) from exc
    raw_address = keystore_json.get("address")
    if not raw_address:
        return None
    return to_checksum_address("0x" + raw_address.removeprefix("0x"))


# ---------------------------------------------------------------------------
# Inventory: where every EVM key lives, without reading any key material
# ---------------------------------------------------------------------------

#: Extra roots scanned beside WALLET_DIR -- the pre-F2 flat identity store keeps
#: legacy `*.wallet.json` keystores that were never migrated.
_LEGACY_IDENTITY_DIR = Path.home() / ".integrity-cli" / "identity"


def _keystore_address(path: Path) -> Optional[str]:
    """The public address of a V3 keystore, or None when `path` is not one.

    Reads only the unencrypted top-level `address` field; `crypto`/`keyring`
    is required so an ordinary JSON file that happens to have an `address`
    key is not mistaken for a wallet.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not any(k in data for k in ("crypto", "Crypto", "keyring")):
        return None
    raw = data.get("address")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return to_checksum_address("0x" + raw.removeprefix("0x"))
    except ValueError:
        return None


def _default_inventory_roots() -> list[Path]:
    return [root for root in (WALLET_DIR, _LEGACY_IDENTITY_DIR) if root.exists()]


def _default_password_roots() -> list[Path]:
    integrity = Path.home() / ".integrity"
    return [root for root in (integrity, integrity / "secrets") if root.exists()]


def inventory(
    *,
    roots: Optional[list[Path]] = None,
    password_roots: Optional[list[Path]] = None,
) -> dict:
    """Map every EVM keystore address to the files that hold it.

    Read-only and password-free: a V3 keystore's `address` is public, so this
    answers "which key is where" without unlocking anything, and it never
    returns key material or password contents. Password files are listed by
    name only, so an operator can see which secrets exist and where.

    Repeated addresses are the point: the same key under two labels (e.g. a
    daemon's name and a product name) reads as one address with two copies,
    while an address with a single keystore has no second copy to fall back on.
    """
    scan_roots = _default_inventory_roots() if roots is None else [Path(r) for r in roots]
    secret_roots = _default_password_roots() if password_roots is None else [Path(r) for r in password_roots]

    by_address: dict[str, list[dict]] = {}
    for root in scan_roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.json")):
            address = _keystore_address(path)
            if address is None:
                continue
            name = path.parent.name if path.name == "keystore.json" else path.stem
            by_address.setdefault(address, []).append({"name": name, "path": str(path)})

    password_files: list[str] = []
    for root in secret_roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            lowered = path.name.lower()
            if ("password" in lowered or "passwd" in lowered) and path.stat().st_size <= 4096:
                text = str(path)
                if text not in password_files:
                    password_files.append(text)

    addresses = [
        {
            "address": address,
            "names": sorted({entry["name"] for entry in entries}),
            "keystores": [entry["path"] for entry in entries],
        }
        for address, entries in sorted(by_address.items())
    ]
    return {
        "wallet_home": str(WALLET_DIR),
        "roots": [str(root) for root in scan_roots],
        "addresses": addresses,
        "duplicate_addresses": [item["address"] for item in addresses if len(item["keystores"]) > 1],
        "single_copy": [item["address"] for item in addresses if len(item["keystores"]) == 1],
        "password_files": password_files,
    }
