// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

import {AgentRegistry} from "../../src/framework/AgentRegistry.sol";
import {CryptoSuiteRegistry} from "../../src/framework/CryptoSuiteRegistry.sol";
import {ISignatureVerifier} from "../../src/framework/ISignatureVerifier.sol";
import {MockGovernedAccount} from "../wallet/mocks/MockGovernedAccount.sol";
import {AgentRegistryBase} from "./AgentRegistryBase.sol";

contract MockModularVerifier is ISignatureVerifier {
    mapping(bytes32 => bool) public allowed;

    function allow(bytes calldata pubkey, bytes32 digest, bytes calldata signature) external {
        allowed[keccak256(abi.encode(pubkey, digest, signature))] = true;
    }

    function verify(bytes calldata pubkey, bytes32 digest, bytes calldata signature) external view returns (bool) {
        return allowed[keccak256(abi.encode(pubkey, digest, signature))];
    }
}

contract CryptoSuiteRegistryTest is AgentRegistryBase {
    CryptoSuiteRegistry internal suiteRegistry;
    MockModularVerifier internal mldsaVerifier;
    MockModularVerifier internal hybridVerifier;

    function setUp() public override {
        super.setUp();
        suiteRegistry = new CryptoSuiteRegistry(admin);
        mldsaVerifier = new MockModularVerifier();
        hybridVerifier = new MockModularVerifier();

        vm.startPrank(admin);
        registry.setCryptoSuiteRegistry(address(suiteRegistry));
        suiteRegistry.configureSuite(
            suiteRegistry.ALG_ML_DSA_65(),
            address(mldsaVerifier),
            0x9124,
            1952,
            true
        );
        suiteRegistry.configureSuite(
            suiteRegistry.ALG_HYBRID_ED25519_ML_DSA_65(),
            address(hybridVerifier),
            0xa024,
            1984,
            true
        );
        vm.stopPrank();
    }

    function _makeBytes(uint256 len, uint8 fill) internal pure returns (bytes memory out) {
        out = new bytes(len);
        for (uint256 i = 0; i < len; i++) {
            out[i] = bytes1(uint8((uint256(fill) + i) & 0xFF));
        }
    }

    function test_domain_separated_fingerprints_match_sdk_convention() public view {
        // Ed25519 (0x01) preserves exact v1 backward compatibility: sha256(raw_32B_pk)
        bytes memory edPk = abi.encodePacked(PUBKEY);
        assertEq(suiteRegistry.fingerprintOf(0x01, edPk), FINGERPRINT);

        // ML-DSA-65 (0x10) uses sha256(0x9124 || raw_1952B_pk)
        bytes memory pqPk = _makeBytes(1952, 0x42);
        bytes32 expectedPqFp = sha256(abi.encodePacked(bytes2(0x9124), pqPk));
        assertEq(suiteRegistry.fingerprintOf(0x10, pqPk), expectedPqFp);

        // Hybrid Ed25519 + ML-DSA-65 (0x20) uses sha256(0xa024 || raw_1984B_pk)
        bytes memory hybPk = _makeBytes(1984, 0x77);
        bytes32 expectedHybFp = sha256(abi.encodePacked(bytes2(0xa024), hybPk));
        assertEq(suiteRegistry.fingerprintOf(0x20, hybPk), expectedHybFp);
    }

    function test_wrong_pubkey_length_reverts_closed() public {
        bytes memory wrongLen = _makeBytes(64, 0x11);
        vm.expectRevert(
            abi.encodeWithSelector(CryptoSuiteRegistry.InvalidPubkeyLength.selector, uint8(0x10), 1952, 64)
        );
        suiteRegistry.fingerprintOf(0x10, wrongLen);
    }

    function test_register_modular_mldsa65_via_onchain_verifier_and_bind_actor() public {
        bytes memory pqPk = _makeBytes(1952, 0x33);
        bytes memory pqSig = _makeBytes(3309, 0xAA);
        bytes32 expectedFp = sha256(abi.encodePacked(bytes2(0x9124), pqPk));
        uint256 dl = block.timestamp + 1 hours;

        MockGovernedAccount actor = _newActor();
        bytes memory consent = _consent(expectedFp, address(actor), dl);
        bytes32 digest = registry.registerModularDigest(
            0x10, expectedFp, guardian, address(actor), domainId, "ipfs://mldsa-doc", dl
        );

        // Rejects unapproved signature
        vm.expectRevert(AgentRegistry.InvalidProof.selector);
        registry.registerModular(
            0x10, pqPk, guardian, address(actor), domainId, "ipfs://mldsa-doc", dl, 3, pqSig, consent
        );

        // Approves once ISignatureVerifier validates
        mldsaVerifier.allow(pqPk, digest, pqSig);
        bytes32 fp = registry.registerModular(
            0x10, pqPk, guardian, address(actor), domainId, "ipfs://mldsa-doc", dl, 3, pqSig, consent
        );
        assertEq(fp, expectedFp);
        assertEq(registry.suiteOf(fp), 0x10);
        assertTrue(registry.isRegisteredAgent(address(actor)));
        AgentRegistry.AgentRecord memory rec = registry.resolve(fp);
        assertEq(rec.guardian, guardian);
        assertEq(rec.actor, address(actor));
        assertEq(rec.proofKind, 3);
    }

    function test_register_modular_hybrid_via_oracle_attestation() public {
        bytes memory hybPk = _makeBytes(1984, 0x55);
        bytes32 expectedFp = sha256(abi.encodePacked(bytes2(0xa024), hybPk));
        uint256 dl = block.timestamp + 1 hours;

        bytes32 digest = registry.registerModularDigest(
            0x20, expectedFp, guardian, address(0), bytes32(0), "ipfs://hybrid-doc", dl
        );
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(attesterPk, digest);
        bytes memory attestation = abi.encodePacked(r, s, v);

        bytes32 fp = registry.registerModular(
            0x20, hybPk, guardian, address(0), bytes32(0), "ipfs://hybrid-doc", dl, 1, attestation, ""
        );
        assertEq(fp, expectedFp);
        assertEq(registry.suiteOf(fp), 0x20);
        assertEq(registry.resolve(fp).guardian, guardian);
    }

    function test_circuit_breaker_deprecate_suite_immediately_halts_compromised_algorithm() public {
        bytes memory pqPk = _makeBytes(1952, 0x99);
        bytes memory pqSig = _makeBytes(3309, 0xBB);
        bytes32 expectedFp = sha256(abi.encodePacked(bytes2(0x9124), pqPk));
        uint256 dl = block.timestamp + 1 hours;
        bytes32 digest = registry.registerModularDigest(0x10, expectedFp, guardian, address(0), bytes32(0), "", dl);
        mldsaVerifier.allow(pqPk, digest, pqSig);

        // Emergency panic / algorithm compromise: circuit breaker deprecates 0x10 in O(1) gas
        vm.prank(admin);
        suiteRegistry.deprecateSuite(0x10);

        assertFalse(suiteRegistry.isSuiteUsable(0x10));

        // Registration under deprecated suite reverts immediately
        vm.expectRevert(abi.encodeWithSelector(CryptoSuiteRegistry.SuiteIsDeprecated.selector, uint8(0x10)));
        registry.registerModular(0x10, pqPk, guardian, address(0), bytes32(0), "", dl, 3, pqSig, "");

        // Deprecated suite cannot be silently re-enabled; requires new algId migration
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(CryptoSuiteRegistry.SuiteIsDeprecated.selector, uint8(0x10)));
        suiteRegistry.configureSuite(0x10, address(mldsaVerifier), 0x9124, 1952, true);
    }
}
