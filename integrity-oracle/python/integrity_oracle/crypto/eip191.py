"""EIP-191 ('personal_sign') signature verification (port of `crypto/eip191.rs`)."""

from __future__ import annotations

from eth_account import Account
from eth_account.messages import encode_defunct


class Eip191Error(ValueError):
    """Base error for malformed EIP-191 signature inputs."""


class BadSignatureLengthError(Eip191Error):
    def __init__(self, actual: int) -> None:
        super().__init__(f"signature must be 65 bytes (r || s || v), got {actual}")
        self.actual = actual


class BadRecoveryIdError(Eip191Error):
    def __init__(self, v: int) -> None:
        super().__init__(f"invalid recovery id byte {v:x}")
        self.v = v


class BadAddressLengthError(Eip191Error):
    def __init__(self, actual: int) -> None:
        super().__init__(f"expected address must be 20 bytes, got {actual}")
        self.actual = actual


def _strip_0x(s: str) -> str:
    return s.removeprefix("0x")


def recover_eth_address(message: bytes, signature_hex: str) -> bytes:
    """Recover the 20-byte Ethereum address from a 65-byte `r || s || v` EIP-191 signature."""
    try:
        sig_bytes = bytes.fromhex(_strip_0x(signature_hex))
    except ValueError as exc:
        raise Eip191Error(f"invalid hex: {exc}") from exc

    if len(sig_bytes) != 65:
        raise BadSignatureLengthError(len(sig_bytes))

    v = sig_bytes[64]
    if v >= 27:
        v_norm = v - 27
    else:
        v_norm = v
    if v_norm not in (0, 1):
        raise BadRecoveryIdError(v_norm)

    normalized_sig = sig_bytes[:64] + bytes([v_norm + 27])
    try:
        signable = encode_defunct(primitive=message)
        recovered_hex = Account.recover_message(signable, signature=normalized_sig)
    except Exception as exc:
        raise Eip191Error(f"public key recovery failed: {exc}") from exc

    return bytes.fromhex(_strip_0x(recovered_hex))


def verify_eip191_signature(
    message: bytes,
    signature_hex: str,
    expected_address_hex: str,
) -> bool:
    """Verify `signature_hex` over `message` against `expected_address_hex` (20B)."""
    try:
        expected = bytes.fromhex(_strip_0x(expected_address_hex))
    except ValueError as exc:
        raise Eip191Error(f"invalid hex: {exc}") from exc

    if len(expected) != 20:
        raise BadAddressLengthError(len(expected))

    recovered = recover_eth_address(message, signature_hex)
    return recovered == expected
