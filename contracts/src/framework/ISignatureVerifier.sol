// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

/// @title ISignatureVerifier
/// @notice Pluggable cryptographic signature verifier interface for `CryptoSuiteRegistry`
/// (SPEC §3.8, ADR-0003). Supports variable-length public keys and signatures so classical
/// curves (Ed25519, Ed448), NIST FIPS 204 post-quantum lattices (ML-DSA-44/65/87), and
/// composite hybrid schemes (`Ed25519 + ML-DSA-65`) share a single verification contract boundary.
interface ISignatureVerifier {
    /// @param pubkey Raw public key bytes for the target suite (validated against suite length).
    /// @param digest The 32-byte EIP-712 digest signed by the agent/signer.
    /// @param signature Raw signature bytes for the target suite.
    /// @return valid True iff `signature` is a valid signature over `digest` under `pubkey`.
    function verify(bytes calldata pubkey, bytes32 digest, bytes calldata signature) external view returns (bool valid);
}
