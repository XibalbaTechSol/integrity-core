#!/usr/bin/env python3
"""
Extracts {abi, bytecode} for the contracts integrity-sdk's chain.py needs to
deploy directly or call, out of Foundry's `contracts/out/*.sol/*.json` build
artifacts, and writes trimmed JSON files into
integrity-sdk/integrity_sdk/abis/.

Run via `make sync-abis` from the repo root (that target runs `forge build`
first so this always reads fresh artifacts). This is a one-way, run-when-
contracts-change sync step, not a runtime dependency — integrity-sdk never
reads contracts/out/ directly, only these trimmed copies, so the SDK package
stays installable/usable without a Foundry toolchain present.

Also writes the identical trimmed JSON into integrity-cli/integrity_cli/abis/
-- integrity-cli's chain.py needs the exact same {abi, bytecode} artifacts
to deploy/call the same contracts, but per identity.py's "no sibling
dependency on integrity-sdk" philosophy the CLI carries its own copy rather
than importing integrity_sdk.abis. Single source of truth stays
contracts/out/; this script is what keeps both packages' copies in sync
rather than hand-copying whenever contracts change.

Does NOT write frontend ABIs/deployments. It used to, into a directory named
`integrity-mvp/` — the predecessor of today's `integrity-dashboard/` — but
that target was never renamed when the frontend was, so every `make
sync-abis` run silently regenerated a dead, untracked directory nothing
consumed. `integrity-dashboard` maintains its own ABI copies by hand
(`src/components/abi/*.json`, same trimmed-abi-array shape this script
produces) and its own deployments mirror (`src/deployments.baseSepolia.json`,
a curated singletons-only subset, NOT a raw copy of the root file — copying
this script's full deployments.*.json over it would silently drop that
curation). Re-add a real dashboard sync step deliberately, if one is wanted,
rather than resurrecting the stale path.
"""

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_OUT = REPO_ROOT / "contracts" / "out"
SDK_ABIS_DIR = REPO_ROOT / "integrity-sdk" / "integrity_sdk" / "abis"
CLI_ABIS_DIR = REPO_ROOT / "integrity-cli" / "integrity_cli" / "abis"

# (contract name, source file stem) — Foundry nests artifacts as
# out/<SourceFile>.sol/<ContractName>.json; every contract here happens to
# share its name with its source file stem, but this table stays explicit
# rather than assuming that always holds.
CONTRACTS = [
    ("SovereignAgent", "SovereignAgent"),
    ("StateAnchor", "StateAnchor"),
    # ReputationRegistry: the controller pins its Noir identity commitment
    # through SovereignAgent.execute before submitting any ZK attestation.
    ("ReputationRegistry", "ReputationRegistry"),
    ("AgentPrimitivesFactory", "AgentPrimitivesFactory"),
    # IntegrityToken: only `mint` is used (the funder wallet, holding
    # MINTER_ROLE, allocates each freshly-registered agent some testnet ITK
    # stake collateral — see registration.py). Not deployed by the SDK itself,
    # just called.
    ("IntegrityToken", "IntegrityToken"),
    # Integrity Health vertical (added for integrity-dashboard/demo's Clinician-Delta
    # persona, which is the first consumer to call these from Python):
    # ComplianceGate.setSelfDeclaredCompliance/isHealthcareCompliant,
    # CoveredEntityRegistry.registerEntity (REGISTRAR_ROLE, held by the funder/
    # governance address on the single-operator testnet deploy), and the real
    # BAA lifecycle (SmartBAAFactory.createBAA -> SmartBAA.sign).
    ("ComplianceGate", "ComplianceGate"),
    ("CoveredEntityRegistry", "CoveredEntityRegistry"),
    ("SmartBAAFactory", "SmartBAAFactory"),
    ("SmartBAA", "SmartBAA"),
    # EHRGate: the actual PHI-access enforcement contract (ComplianceGate does NOT
    # replace it, see EHRGate.sol's own NatSpec) — was missing from this list despite
    # being real, deployed (Deploy.s.sol), and needed by integrity-dashboard/demo's
    # Clinician-Delta persona for grantAccess/checkAccess/verifyAndLogAccess
    # (PRODUCTION_GAPS.md Sec3).
    ("EHRGate", "EHRGate"),
    # XibalbaNameService (XNS, added 2026-07-11): self-service handle
    # registration/resolution — see contracts/src/framework/
    # XibalbaNameService.sol's NatSpec. Needed by both packages' new `xns`
    # CLI/SDK commands to call register/resolve/setPrimaryHandle/release.
    ("XibalbaNameService", "XibalbaNameService"),
    # XibalbaAgentRegistry: not called directly by the SDK/CLI's own
    # transaction-building today (they resolve DIDs off-chain via the
    # oracle), but integrity-dashboard's frontend reads resolveAgent(sovereignAgent)
    # directly on-chain (e.g. to confirm a connected wallet's EOA is the
    # `controller` of the agent it's about to act as) — added for that.
    ("XibalbaAgentRegistry", "XibalbaAgentRegistry"),
    # DomainRegistry: was missing entirely until 2026-08-31, which is exactly why
    # neither the SDK nor the CLI could read domain state -- registerPrimitives()
    # reverts DomainJoinNotApproved() if the domain a new agent wants to join was
    # never registered on-chain, and with no synced ABI there was no way to check
    # that (or self-register a fresh per-agent domain) before spending gas on a
    # deploy that then failed at the last step. See registration.py's
    # preflight_register_agent()/register_domain().
    ("DomainRegistry", "DomainRegistry"),
    # AgentRegistry (registration v3, added 2026-11-15): the pubkey-keyed registry the
    # execute gate, AISRegistry, XNS, lineage and EHRGate read from Phase 3 on. The SDK/CLI
    # need register/registerDigest/bindActorDigest/resolveAgent for v3 onboarding (PR 3.4)
    # and isRegisteredAgent for the XNS handle-availability check.
    ("AgentRegistry", "AgentRegistry"),
    # ActionAnchor (v2 graph deletion slice D1, added 2026-11-16): the shared, actor-keyed
    # anchor that replaces the per-agent StateAnchor for vault, memory-DAG and receipt
    # evidence roots.
    ("ActionAnchor", "ActionAnchor"),
    # TrustConfig, StakeVault, AISRegistry (v2 graph deletion slice D2, added 2026-11-17):
    # bcc_middleware's quarantine gate reads StakeVault.disputeLockedOf through
    # AgentRegistry.trustConfig() -> TrustConfig.stakeVault(), and its scoring loop posts
    # AISRegistry.postCheckpoint and raises StakeVault.raiseDispute. It calls them through these
    # canonical ABIs, so its test mocks must match the real selectors and tuple shapes.
    ("TrustConfig", "TrustConfig"),
    ("StakeVault", "StakeVault"),
    ("AISRegistry", "AISRegistry"),
    ("CryptoSuiteRegistry", "CryptoSuiteRegistry"),
]


# Contracts the CLI no longer loads (registration v3 PR 3.4 deleted its primitives registration
# path), and the D2 trust singletons only bcc_middleware calls. They stay synced for the SDK; the CLI ships
# without them.
CLI_SKIP = frozenset({"AgentPrimitivesFactory", "XibalbaAgentRegistry", "TrustConfig", "StakeVault", "AISRegistry"})


def _targets(contract_name: str) -> tuple[Path, ...]:
    return (SDK_ABIS_DIR,) if contract_name in CLI_SKIP else (SDK_ABIS_DIR, CLI_ABIS_DIR)


def _trimmed(contract_name: str, source_stem: str) -> str:
    artifact_path = CONTRACTS_OUT / f"{source_stem}.sol" / f"{contract_name}.json"
    if not artifact_path.exists():
        raise SystemExit(
            f"Missing forge artifact: {artifact_path} — run `forge build` in "
            f"contracts/ first (make sync-abis does this automatically)."
        )
    artifact = json.loads(artifact_path.read_text())
    trimmed = {
        "contractName": contract_name,
        "abi": artifact["abi"],
        "bytecode": artifact["bytecode"]["object"],
    }
    return json.dumps(trimmed, indent=2) + "\n"


def check() -> None:
    """Fail if any shipped artifact differs from the current forge build.

    The SDK and CLI DEPLOY agents from the bytecode in these files. A stale file
    is therefore not a documentation problem: it puts an older contract on-chain.
    That happened on the integrity-token-v2 branch, where the shipped
    SovereignAgent.json predated the trust gate, so onboarded agents had no
    freeze, policy or stake-lock at all. `AgentPrimitivesFactory` now pins the
    agent codehash, so a stale SovereignAgent.json also fails registration with
    `NotCanonicalAgent` — this check catches it before a release instead.
    """
    stale = []
    for contract_name, source_stem in CONTRACTS:
        expected = _trimmed(contract_name, source_stem)
        for abis_dir in _targets(contract_name):
            out_path = abis_dir / f"{contract_name}.json"
            if not out_path.exists() or out_path.read_text() != expected:
                stale.append(str(out_path.relative_to(REPO_ROOT)))
    if stale:
        raise SystemExit(
            "Shipped contract artifacts are out of date with contracts/out:\n  "
            + "\n  ".join(stale)
            + "\nRun `make sync-abis` and commit the result."
        )
    print(f"ok: {len(CONTRACTS)} contract artifacts match contracts/out in integrity-sdk and integrity-cli")


def main() -> None:
    if "--check" in sys.argv[1:]:
        check()
        return

    for abis_dir, package_name in ((SDK_ABIS_DIR, "integrity-sdk"), (CLI_ABIS_DIR, "integrity-cli")):
        abis_dir.mkdir(parents=True, exist_ok=True)
        (abis_dir / "__init__.py").write_text(
            f'"""Trimmed {{abi, bytecode}} JSON for contracts {package_name} deploys/calls '
            'directly. Synced from contracts/out/ via `make sync-abis` — do not hand-edit."""\n'
        )

    for contract_name, source_stem in CONTRACTS:
        trimmed = _trimmed(contract_name, source_stem)
        for abis_dir in _targets(contract_name):
            out_path = abis_dir / f"{contract_name}.json"
            out_path.write_text(trimmed)
            print(f"wrote {out_path.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    main()
