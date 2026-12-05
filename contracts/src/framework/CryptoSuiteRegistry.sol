// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {AccessControl} from "@openzeppelin/contracts/access/AccessControl.sol";
import {ISignatureVerifier} from "./ISignatureVerifier.sol";

/// @title CryptoSuiteRegistry
/// @notice Governance-managed cryptographic agility registry and emergency deprecation
/// circuit-breaker (SPEC §3.8, ADR-0003). Maps canonical `algId` identifiers to pluggable
/// `ISignatureVerifier` contracts, enforces exact public-key byte lengths and multicodec
/// domain-separated DID fingerprints, and allows `CIRCUIT_BREAKER_ROLE` to deprecate a
/// compromised classical or post-quantum algorithm in O(1) gas without redeploying
/// `AgentRegistry` or migrating `SovereignAgent` accounts.
contract CryptoSuiteRegistry is AccessControl {
    bytes32 public constant CIRCUIT_BREAKER_ROLE = keccak256("CIRCUIT_BREAKER_ROLE");

    uint8 public constant ALG_ED25519 = 0x01;
    uint8 public constant ALG_ED448 = 0x03;
    uint8 public constant ALG_ML_DSA_65 = 0x10;
    uint8 public constant ALG_ML_DSA_44 = 0x11;
    uint8 public constant ALG_ML_DSA_87 = 0x12;
    uint8 public constant ALG_HYBRID_ED25519_ML_DSA_65 = 0x20;

    struct SuiteConfig {
        ISignatureVerifier verifier;
        bytes2 multicodecPrefix;
        uint16 expectedPubkeyLength;
        bool configured;
        bool active;
        bool deprecated;
    }

    mapping(uint8 algId => SuiteConfig) private _suites;

    event SuiteConfigured(
        uint8 indexed algId,
        address indexed verifier,
        bytes2 multicodecPrefix,
        uint16 expectedPubkeyLength,
        bool active
    );
    event SuiteDeprecated(uint8 indexed algId, address indexed triggeredBy);

    error InvalidSuiteConfig();
    error UnknownSuite(uint8 algId);
    error SuiteDisabled(uint8 algId);
    error SuiteIsDeprecated(uint8 algId);
    error InvalidPubkeyLength(uint8 algId, uint256 expected, uint256 actual);

    constructor(address admin) {
        _grantRole(DEFAULT_ADMIN_ROLE, admin);
        _grantRole(CIRCUIT_BREAKER_ROLE, admin);

        // Pre-seed canonical multicodec metadata (on-chain verifiers start inactive until
        // governance wires audited verifier contracts; off-chain Oracle attestation can
        // already compute canonical fingerprints immediately).
        _seedMetadata(ALG_ED25519, 0xed01, 32);
        _seedMetadata(ALG_ED448, 0x8324, 57);
        _seedMetadata(ALG_ML_DSA_44, 0x9024, 1312);
        _seedMetadata(ALG_ML_DSA_65, 0x9124, 1952);
        _seedMetadata(ALG_ML_DSA_87, 0x9224, 2592);
        _seedMetadata(ALG_HYBRID_ED25519_ML_DSA_65, 0xa024, 1984);
    }

    function _seedMetadata(uint8 algId, bytes2 multicodecPrefix, uint16 expectedPubkeyLength) internal {
        _suites[algId] = SuiteConfig({
            verifier: ISignatureVerifier(address(0)),
            multicodecPrefix: multicodecPrefix,
            expectedPubkeyLength: expectedPubkeyLength,
            configured: true,
            active: false,
            deprecated: false
        });
    }

    /// @notice Configure or update a suite's verifier and activation state. Cannot revive a deprecated suite.
    function configureSuite(
        uint8 algId,
        address verifier,
        bytes2 multicodecPrefix,
        uint16 expectedPubkeyLength,
        bool active
    ) external onlyRole(DEFAULT_ADMIN_ROLE) {
        if (algId == 0 || multicodecPrefix == bytes2(0) || expectedPubkeyLength == 0) {
            revert InvalidSuiteConfig();
        }
        if (active && verifier == address(0)) {
            revert InvalidSuiteConfig();
        }
        if (_suites[algId].deprecated) {
            revert SuiteIsDeprecated(algId);
        }
        _suites[algId] = SuiteConfig({
            verifier: ISignatureVerifier(verifier),
            multicodecPrefix: multicodecPrefix,
            expectedPubkeyLength: expectedPubkeyLength,
            configured: true,
            active: active,
            deprecated: false
        });
        emit SuiteConfigured(algId, verifier, multicodecPrefix, expectedPubkeyLength, active);
    }

    /// @notice Irreversible emergency circuit-breaker: disables `algId` permanently on this registry.
    function deprecateSuite(uint8 algId) external onlyRole(CIRCUIT_BREAKER_ROLE) {
        SuiteConfig storage cfg = _suites[algId];
        if (!cfg.configured) revert UnknownSuite(algId);
        cfg.active = false;
        cfg.deprecated = true;
        emit SuiteDeprecated(algId, msg.sender);
    }

    function getSuite(uint8 algId) external view returns (SuiteConfig memory) {
        return _suites[algId];
    }

    function isSuiteUsable(uint8 algId) external view returns (bool) {
        SuiteConfig storage cfg = _suites[algId];
        return cfg.configured && !cfg.deprecated;
    }

    /// @notice Compute the canonical `did:integrity:<fingerprint>` SHA-256 digest.
    /// - `ALG_ED25519` (0x01): `sha256(raw_32B_pubkey)` (100% backward-compatible with v1 records).
    /// - All other suites: `sha256(multicodecPrefix || rawPubkey)` (domain-separated).
    function fingerprintOf(uint8 algId, bytes calldata rawPubkey) public view returns (bytes32) {
        SuiteConfig storage cfg = _suites[algId];
        if (!cfg.configured) revert UnknownSuite(algId);
        if (cfg.deprecated) revert SuiteIsDeprecated(algId);
        if (rawPubkey.length != cfg.expectedPubkeyLength) {
            revert InvalidPubkeyLength(algId, cfg.expectedPubkeyLength, rawPubkey.length);
        }
        if (algId == ALG_ED25519) {
            return sha256(rawPubkey);
        }
        return sha256(abi.encodePacked(cfg.multicodecPrefix, rawPubkey));
    }

    /// @notice Verify `signature` over `digest` using the active `ISignatureVerifier` for `algId`.
    function verifySuiteSignature(
        uint8 algId,
        bytes calldata rawPubkey,
        bytes32 digest,
        bytes calldata signature
    ) external view returns (bool) {
        SuiteConfig storage cfg = _suites[algId];
        if (!cfg.configured) revert UnknownSuite(algId);
        if (cfg.deprecated) revert SuiteIsDeprecated(algId);
        if (!cfg.active || address(cfg.verifier) == address(0)) revert SuiteDisabled(algId);
        if (rawPubkey.length != cfg.expectedPubkeyLength) {
            revert InvalidPubkeyLength(algId, cfg.expectedPubkeyLength, rawPubkey.length);
        }
        return cfg.verifier.verify(rawPubkey, digest, signature);
    }
}
