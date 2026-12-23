"""CliRunner-based tests for the `integrity` Typer app.

HTTP calls are mocked with pytest-httpx (see tests/test_client.py docstring
for why that's a legitimate use of mocks here: we're testing our own CLI
logic, not standing in for integrity-oracle/bcc_middleware).
"""
from __future__ import annotations

import json

from typer.testing import CliRunner

from integrity_cli import chain, config, identity
from integrity_cli.main import app

runner = CliRunner()


# --------------------------------------------------------------------------
# config / auth
# --------------------------------------------------------------------------

def test_config_set_and_show():
    result = runner.invoke(app, ["config", "set", "ORACLE_URL", "http://test-oracle"])
    assert result.exit_code == 0
    assert "ORACLE_URL = http://test-oracle" in result.stdout

    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 0
    assert "http://test-oracle" in result.stdout


def test_config_show_masks_auth_token():
    config.set_config_value("AUTH_TOKEN", "supersecretvalue")
    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 0
    assert "supersecretvalue" not in result.stdout
    assert "(masked)" in result.stdout


def test_auth_show_without_token_exits_nonzero():
    result = runner.invoke(app, ["auth", "show"])
    assert result.exit_code == 1
    assert "No AUTH_TOKEN configured" in result.stdout


def test_auth_set_token_then_show():
    result = runner.invoke(app, ["auth", "set-token", "abc123token"])
    assert result.exit_code == 0
    result = runner.invoke(app, ["auth", "show"])
    assert result.exit_code == 0
    assert "abc1" in result.stdout
    assert "abc123token" not in result.stdout  # full token never printed


def test_auth_show_fails_loudly_for_placeholder_outside_local():
    config.set_config_value("ENVIRONMENT", "staging")
    config.set_config_value("AUTH_TOKEN", "mock_demo_token")
    result = runner.invoke(app, ["auth", "show"])
    assert result.exit_code == 1
    assert "Refusing to use placeholder AUTH_TOKEN" in result.stdout


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------

def test_identity_new_and_show():
    result = runner.invoke(app, ["identity", "new"])
    assert result.exit_code == 0
    assert "Identity 'default' created" in result.stdout
    assert "did:integrity:" in result.stdout
    assert "Ed25519VerificationKey2020" in result.stdout

    result = runner.invoke(app, ["identity", "show"])
    assert result.exit_code == 0
    assert "did:integrity:" in result.stdout


def test_identity_new_refuses_overwrite_without_force():
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["identity", "new"])
    assert result.exit_code == 1
    assert "already exists" in result.stdout

    result = runner.invoke(app, ["identity", "new", "--force"])
    assert result.exit_code == 0


_TEST_MNEMONIC = "test test test test test test test test test test test junk"


def test_identity_from_mnemonic_derives_a_did_and_evm_wallet(monkeypatch):
    monkeypatch.setenv("INTEGRITY_WALLET_PASSWORD", "mnemonic-test-pw")
    monkeypatch.setattr("getpass.getpass", lambda *_a, **_k: _TEST_MNEMONIC)

    result = runner.invoke(app, ["identity", "from-mnemonic", "--name", "pair", "--json"])

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["did"].startswith("did:integrity:")
    # The standard test mnemonic's first BIP44 account.
    assert payload["evm_address"] == "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
    assert payload["ed25519_path"] == "m/44'/0'/0'/0'"
    assert "junk" not in result.stdout, "the mnemonic must never be echoed"


def test_identity_from_mnemonic_is_deterministic(monkeypatch):
    monkeypatch.setenv("INTEGRITY_WALLET_PASSWORD", "mnemonic-test-pw")
    monkeypatch.setattr("getpass.getpass", lambda *_a, **_k: _TEST_MNEMONIC)

    first = json.loads(runner.invoke(app, ["identity", "from-mnemonic", "--name", "a", "--json"]).stdout)
    second = json.loads(runner.invoke(app, ["identity", "from-mnemonic", "--name", "b", "--json"]).stdout)

    assert first["did"] == second["did"]
    assert first["evm_address"] == second["evm_address"]


def test_identity_from_mnemonic_refuses_an_existing_identity_without_force(monkeypatch):
    monkeypatch.setenv("INTEGRITY_WALLET_PASSWORD", "mnemonic-test-pw")
    monkeypatch.setattr("getpass.getpass", lambda *_a, **_k: _TEST_MNEMONIC)
    runner.invoke(app, ["identity", "from-mnemonic", "--name", "pair"])

    result = runner.invoke(app, ["identity", "from-mnemonic", "--name", "pair"])

    assert result.exit_code == 1
    assert "already exists" in result.stdout


def test_identity_show_missing_identity_exits_nonzero():
    result = runner.invoke(app, ["identity", "show", "--name", "nope"])
    assert result.exit_code == 1
    assert "No identity named 'nope'" in result.stdout


def test_wallet_inventory_json_lists_a_generated_address(monkeypatch, tmp_path):
    from integrity_cli import wallet

    monkeypatch.setenv("INTEGRITY_WALLET_PASSWORD", "inventory-test-pw")
    monkeypatch.setattr(wallet, "_LEGACY_IDENTITY_DIR", tmp_path / "legacy")
    monkeypatch.setattr(wallet, "_default_password_roots", lambda: [])
    account = wallet.generate_or_load_evm_wallet("agent-a")

    result = runner.invoke(app, ["wallet", "inventory", "--json"])

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["addresses"][0]["address"] == account.address


# --------------------------------------------------------------------------
# register (was `agent register`; hard-renamed in the v3 CLI, no alias)
# --------------------------------------------------------------------------

# `register` is the gas-free off-chain flow (integrity_sdk.registration_offchain):
# it proves control of the identity's Ed25519 key to the Oracle and never touches chain
# state, so it needs no funder key, no RPC and no deployments file. The old on-chain
# "7 primitives" flow was removed outright; `register_offchain` is stubbed here and its
# wire behavior is covered by the SDK's own tests.


def _stub_register_offchain(monkeypatch, *, result=None, error=None):
    from integrity_cli import main as cli_main
    from integrity_sdk.registration_offchain import OffchainRegistration

    calls = []

    def fake(oracle_url, did, keypair, **kwargs):
        calls.append({"oracle_url": oracle_url, "did": did, "keypair": keypair, **kwargs})
        if error is not None:
            raise error
        return result or OffchainRegistration(
            agent_id=did, verification_tier=1, outcome="created", handle=kwargs.get("handle")
        )

    monkeypatch.setattr(cli_main, "register_offchain", fake)
    return calls


def test_register_without_identity_exits_nonzero():
    result = runner.invoke(app, ["register"])
    assert result.exit_code == 1
    assert "No identity named 'default'" in result.stdout


def test_register_is_offchain_and_needs_no_funder(monkeypatch):
    for var in ("FUNDER_PRIVATE_KEY", "INTEGRITY_WALLET_PASSWORD", "RPC_URL"):
        monkeypatch.delenv(var, raising=False)
    calls = _stub_register_offchain(monkeypatch)
    runner.invoke(app, ["identity", "new"])
    did = identity.did_document("default")["id"]
    result = runner.invoke(app, ["register"])
    assert result.exit_code == 0, result.stdout
    assert "tier=1" in result.stdout
    assert f"registered {did}" in result.stdout
    assert len(calls) == 1
    assert calls[0]["did"] == did
    assert calls[0]["oracle_url"] == "http://localhost:8080"
    assert calls[0]["did_document"]["id"] == did


def test_register_passes_handle(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(
        app, ["register", "--handle", "my-bot", "--oracle-url", "https://oracle.example"]
    )
    assert result.exit_code == 0, result.stdout
    assert calls[0]["handle"] == "my-bot"
    assert calls[0]["oracle_url"] == "https://oracle.example"


def test_register_carries_harness_and_name_into_did_document(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)
    runner.invoke(app, ["identity", "new", "--harness", "opencode", "--display-name", "OpenCode"])
    result = runner.invoke(app, ["register"])
    assert result.exit_code == 0, result.stdout
    assert calls[0]["did_document"]["harness"] == "opencode"
    assert calls[0]["did_document"]["name"] == "OpenCode"


def test_register_flags_override_stored_harness(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)
    runner.invoke(app, ["identity", "new", "--harness", "opencode"])
    result = runner.invoke(app, ["register", "--harness", "codex", "--name", "Codex"])
    assert result.exit_code == 0, result.stdout
    assert calls[0]["did_document"]["harness"] == "codex"
    assert calls[0]["did_document"]["name"] == "Codex"


def test_handle_slug_normalizes_to_the_oracle_rule():
    from integrity_cli.main import _handle_slug

    assert _handle_slug("OpenCode Harness!") == "opencode-harness"
    assert _handle_slug("9lives") == "agent-9lives"  # must start with a letter
    assert _handle_slug(None, "") == "agent"
    assert len(_handle_slug("a" * 100)) == 32


def _stub_availability(monkeypatch, taken=()):
    from integrity_sdk.xns import HandleAvailability

    checked = []

    def fake(oracle_url, handle, **kwargs):
        checked.append(handle)
        available = handle not in taken
        return HandleAvailability(
            handle=handle, available=available, valid=True,
            directory_available=available, onchain="free", suggestions=(),
        )

    monkeypatch.setattr("integrity_sdk.xns.check_handle_availability", fake)
    return checked


def test_register_mints_a_handle_when_omitted(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)
    checked = _stub_availability(monkeypatch)
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["register", "--name", "OpenCode"])
    assert result.exit_code == 0, result.stdout
    assert calls[0]["handle"] == "opencode"
    assert checked == ["opencode"]


def test_register_falls_back_to_a_numbered_handle_when_taken(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)
    _stub_availability(monkeypatch, taken={"opencode"})
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["register", "--name", "OpenCode"])
    assert result.exit_code == 0, result.stdout
    assert calls[0]["handle"] == "opencode-1"


def test_register_uses_an_explicit_handle_without_checking(monkeypatch):
    calls = _stub_register_offchain(monkeypatch)

    def must_not_check(*_a, **_k):
        raise AssertionError("an explicit --handle must not be availability-checked")

    monkeypatch.setattr("integrity_sdk.xns.check_handle_availability", must_not_check)
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["register", "--handle", "my-bot"])
    assert result.exit_code == 0, result.stdout
    assert calls[0]["handle"] == "my-bot"


def test_register_onchain_refuses_v2_subject_instead_of_ignoring_the_flag(monkeypatch, tmp_path):
    from integrity_cli.subject_cmd import DID_FILE_VERSION

    (tmp_path / "agent.did.json").write_text(
        json.dumps({"did_file_version": DID_FILE_VERSION, "document": {}})
    )
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["register", "--onchain"])
    assert result.exit_code == 2, result.stdout
    assert "--onchain is not supported for v2 subject identities" in result.stdout


def test_register_onchain_names_the_unfunded_guardian(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from integrity_cli import main as cli_main

    _stub_register_offchain(monkeypatch)
    deployments = tmp_path / "deployments.json"
    deployments.write_text(json.dumps({
        "singletons": {"AgentRegistry": "0x111111111111111111111111111111111111111a"},
    }))
    guardian = "0x2222222222222222222222222222222222222222"
    monkeypatch.setattr(cli_main.wallet, "generate_or_load_evm_wallet", lambda name: SimpleNamespace(address=guardian))
    monkeypatch.setattr(cli_main.chain, "get_w3", lambda url: object())

    def insufficient(*_a, **_k):
        raise ValueError("insufficient funds for gas * price + value")

    monkeypatch.setattr(cli_main.registration_onchain, "register_onchain", insufficient)
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(
        app,
        ["register", "--onchain", "--rpc-url", "https://rpc.example",
         "--deployments-file", str(deployments)],
    )
    assert result.exit_code == 1, result.stdout
    flat = " ".join(result.stdout.split())  # the console wraps at terminal width
    assert guardian in flat
    assert "cannot pay for gas" in flat
    assert "keystore.json" in flat


def test_register_reports_conflict_exit_1(monkeypatch):
    from integrity_sdk.registration_offchain import OffchainRegistrationError

    _stub_register_offchain(monkeypatch, error=OffchainRegistrationError(409, "handle already taken"))
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["register", "--handle", "taken"])
    assert result.exit_code == 1
    assert "409" in result.stdout
    assert "handle already taken" in result.stdout


def test_register_reports_unreachable_oracle_exit_3(monkeypatch):
    """Unreachable is "unverified" (3), never a definite no (1): scripts retry it."""
    from integrity_sdk.registration_offchain import OffchainRegistrationError

    _stub_register_offchain(monkeypatch, error=OffchainRegistrationError(None, "connection refused"))
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["register"])
    assert result.exit_code == 3
    assert "unreachable" in result.stdout.lower()


def test_register_removed_options_are_rejected():
    runner.invoke(app, ["identity", "new"])
    for flag in ("--alias", "--skip-oracle", "--rpc-url", "--full"):
        args = ["register", flag] + ([] if flag in ("--skip-oracle", "--full") else ["x"])
        assert runner.invoke(app, args).exit_code == 2, flag


def _set_resolvable_deployments_file(tmp_path, monkeypatch) -> None:
    """`gate check` (was `agent intercept`) resolves chain_id/verifying_contract from
    DEPLOYMENTS_FILE (docs/plans/2026-08-18-phase1-canonical-intent-encoding-
    proposal.md) -- point it at a throwaway file with just enough shape to
    resolve, rather than relying on whatever the ambient repo-root .env
    happens to have configured."""
    deployments_file = tmp_path / "deployments.local.json"
    deployments_file.write_text(json.dumps({
        "chainId": 31337,
        "singletons": {"XibalbaAgentRegistry": "0x111111111111111111111111111111111111111a"},
    }))
    monkeypatch.setenv("DEPLOYMENTS_FILE", str(deployments_file))


def test_gate_check_authorized(httpx_mock, tmp_path, monkeypatch):
    _set_resolvable_deployments_file(tmp_path, monkeypatch)
    runner.invoke(app, ["identity", "new"])
    httpx_mock.add_response(
        method="POST",
        url="http://localhost:8000/v1/bcc/intercept",
        json={"authorized": True, "reason": "policy ok", "verification_token": "tok-1"},
    )
    result = runner.invoke(
        app, ["gate", "check", "-t", "payment", "-p", '{"amount": 5}']
    )
    assert result.exit_code == 0
    assert "AUTHORIZED" in result.stdout
    assert "tok-1" in result.stdout

    # The request body must be the bare commitment object per
    # INTERFACE_CONTRACT.md section 4.2 -- not wrapped in an envelope.
    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert set(body.keys()) == {
        "agent_id", "intent_type", "intended_state_hash", "nonce", "timestamp",
        "covered_entity_address", "agent_public_key", "chain_id", "verifying_contract", "signature",
    }
    assert body["intent_type"] == "payment"
    assert body["chain_id"] == 31337
    assert body["verifying_contract"] == "0x111111111111111111111111111111111111111a"


def test_gate_check_rejected_exits_nonzero(httpx_mock, tmp_path, monkeypatch):
    _set_resolvable_deployments_file(tmp_path, monkeypatch)
    runner.invoke(app, ["identity", "new"])
    httpx_mock.add_response(
        method="POST",
        url="http://localhost:8000/v1/bcc/intercept",
        json={"authorized": False, "reason": "policy violation: HIPAA"},
    )
    result = runner.invoke(app, ["gate", "check", "-t", "data_access", "-p", "{}"])
    assert result.exit_code == 1
    assert "REJECTED" in result.stdout
    assert "HIPAA" in result.stdout


def test_gate_check_invalid_payload_json():
    runner.invoke(app, ["identity", "new"])
    result = runner.invoke(app, ["gate", "check", "-t", "payment", "-p", "not-json"])
    assert result.exit_code == 1
    assert "Invalid --payload JSON" in result.stdout


def test_gate_check_without_identity_exits_nonzero():
    result = runner.invoke(app, ["gate", "check", "-t", "payment", "-p", "{}"])
    assert result.exit_code == 1
    assert "No identity named 'default'" in result.stdout


def test_gate_check_middleware_unreachable(httpx_mock, tmp_path, monkeypatch):
    import httpx as httpx_module

    _set_resolvable_deployments_file(tmp_path, monkeypatch)
    runner.invoke(app, ["identity", "new"])
    httpx_mock.add_exception(httpx_module.ConnectError("refused"))
    result = runner.invoke(app, ["gate", "check", "-t", "payment", "-p", "{}"])
    assert result.exit_code == 3  # unreachable: unverified, not a policy denial
    assert "Error querying BCC middleware" in result.stdout


def test_gate_check_http_5xx_is_unverified_and_4xx_is_a_no(httpx_mock, tmp_path, monkeypatch):
    _set_resolvable_deployments_file(tmp_path, monkeypatch)
    runner.invoke(app, ["identity", "new"])
    httpx_mock.add_response(method="POST", url="http://localhost:8000/v1/bcc/intercept", status_code=503, text="down")
    assert runner.invoke(app, ["gate", "check", "-t", "payment", "-p", "{}"]).exit_code == 3
    httpx_mock.add_response(method="POST", url="http://localhost:8000/v1/bcc/intercept", status_code=422, text="bad")
    assert runner.invoke(app, ["gate", "check", "-t", "payment", "-p", "{}"]).exit_code == 1


# --------------------------------------------------------------------------
# xns
# --------------------------------------------------------------------------

# NOTE: like `agent register`, the five `xns` commands (see main.py's
# `_xns_setup`/`_resolve_own_sovereign_agent`) run a real on-chain sequence --
# the full happy path against a real anvil chain is covered by
# tests/test_chain.py, mirroring the "real integration test" pattern used for
# `agent register`. What's tested here is the CLI's own argument-parsing and
# error-surfacing layer: the pre-flight checks every xns command runs before
# it ever needs a live chain (RPC reachability) or a funded wallet
# (INTEGRITY_WALLET_PASSWORD), fast and with no external services required.


class _FakeEth:
    chain_id = 31337


class _FakeConnectedW3:
    """Stands in for `chain.get_w3(...)` once RPC connectivity has already
    been established -- lets these tests reach the wallet-password check in
    the write commands without needing a real anvil chain listening."""

    eth = _FakeEth()

    def is_connected(self) -> bool:
        return True


def _write_xns_deployments(tmp_path) -> str:
    """A minimal deployments.local.json with just the one key `_xns_setup`
    reads (`singletons.XibalbaNameService`)."""
    deployments_file = tmp_path / "deployments.local.json"
    deployments_file.write_text(
        json.dumps({"singletons": {"XibalbaNameService": "0x" + "11" * 20, "AgentRegistry": "0x" + "22" * 20}})
    )
    return str(deployments_file)


def test_xns_resolve_requires_reachable_rpc(monkeypatch):
    monkeypatch.setenv("RPC_URL", "http://127.0.0.1:1")
    result = runner.invoke(app, ["handle", "resolve", "hermes.integrity"])
    assert result.exit_code == 1
    assert "RPC" in result.stdout or "connect" in result.stdout


def test_xns_primary_handle_requires_reachable_rpc(monkeypatch):
    monkeypatch.setenv("RPC_URL", "http://127.0.0.1:1")
    result = runner.invoke(app, ["handle", "primary-handle", "0x" + "22" * 20])
    assert result.exit_code == 1
    assert "RPC" in result.stdout or "connect" in result.stdout


def test_xns_register_without_identity_exits_nonzero(monkeypatch, tmp_path):
    # RPC/deployments both resolve fine here -- the command should still stop
    # at the identity check (mirrors `agent register`'s equivalent test)
    # rather than reaching any wallet/chain logic.
    monkeypatch.setattr(chain, "get_w3", lambda rpc_url: _FakeConnectedW3())
    deployments_file = _write_xns_deployments(tmp_path)
    result = runner.invoke(
        app,
        ["handle", "register", "hermes.integrity", "--onchain", "--deployments-file", deployments_file],
    )
    assert result.exit_code == 1
    assert "No identity named 'default'" in result.stdout


def _register_identity_and_mock_sovereign_agent(monkeypatch, sovereign_agent: str) -> None:
    """A local identity whose DID the v3 AgentRegistry binds to `sovereign_agent` (PR 4.1:
    the on-chain actor comes from `AgentRegistry.resolveDID`, not the Oracle)."""
    from integrity_cli import status_cmd

    runner.invoke(app, ["identity", "new"])
    record = (b"\x01" * 32, "0x" + "00" * 20, sovereign_agent, 1, "", 1700000000, 0, b"")

    class _Call:
        def call(self):
            return record

    class _Registry:
        class functions:  # noqa: N801 -- mirrors web3's contract.functions
            @staticmethod
            def resolveDID(did):  # noqa: N802
                return _Call()

    monkeypatch.setattr(status_cmd, "get_w3", lambda rpc_url: _FakeConnectedW3())
    monkeypatch.setattr(status_cmd, "agent_registry_contract", lambda w3, address: _Registry())


def test_xns_register_requires_wallet_password(monkeypatch, tmp_path, httpx_mock):
    monkeypatch.delenv("INTEGRITY_WALLET_PASSWORD", raising=False)
    monkeypatch.setattr(chain, "get_w3", lambda rpc_url: _FakeConnectedW3())
    deployments_file = _write_xns_deployments(tmp_path)
    sovereign_agent = "0x" + "33" * 20
    _register_identity_and_mock_sovereign_agent(monkeypatch, sovereign_agent)

    result = runner.invoke(
        app,
        ["handle", "register", "hermes.integrity", "--onchain", "--deployments-file", deployments_file],
    )
    assert result.exit_code == 1
    assert "INTEGRITY_WALLET_PASSWORD" in result.stdout


def test_xns_set_primary_requires_wallet_password(monkeypatch, tmp_path, httpx_mock):
    monkeypatch.delenv("INTEGRITY_WALLET_PASSWORD", raising=False)
    monkeypatch.setattr(chain, "get_w3", lambda rpc_url: _FakeConnectedW3())
    deployments_file = _write_xns_deployments(tmp_path)
    sovereign_agent = "0x" + "44" * 20
    _register_identity_and_mock_sovereign_agent(monkeypatch, sovereign_agent)

    result = runner.invoke(
        app,
        ["handle", "set-primary", "hermes.integrity", "--onchain", "--deployments-file", deployments_file],
    )
    assert result.exit_code == 1
    assert "INTEGRITY_WALLET_PASSWORD" in result.stdout


def test_xns_release_requires_wallet_password(monkeypatch, tmp_path, httpx_mock):
    monkeypatch.delenv("INTEGRITY_WALLET_PASSWORD", raising=False)
    monkeypatch.setattr(chain, "get_w3", lambda rpc_url: _FakeConnectedW3())
    deployments_file = _write_xns_deployments(tmp_path)
    sovereign_agent = "0x" + "55" * 20
    _register_identity_and_mock_sovereign_agent(monkeypatch, sovereign_agent)

    result = runner.invoke(
        app,
        ["handle", "release", "hermes.integrity", "--onchain", "--deployments-file", deployments_file],
    )
    assert result.exit_code == 1
    assert "INTEGRITY_WALLET_PASSWORD" in result.stdout


# --------------------------------------------------------------------------
# hooks install --gate shield: what the operator is told
# --------------------------------------------------------------------------

def test_hooks_install_shield_warns_that_the_runner_fails_open_without_a_daemon(tmp_path, monkeypatch):
    for var in ("HERMES_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "INTEGRITY_PROFILE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "did_home"))
    monkeypatch.setenv("XIBALBA_SHIELD_GATE_SOCKET", str(tmp_path / "gate.sock"))
    root = tmp_path / "harness_root"
    root.mkdir()

    result = runner.invoke(app, ["hooks", "install", "--harness", "claude-code", "--gate", "shield",
                                 "--profile-root", str(root)])

    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())  # rich wraps lines; compare on normalized text
    assert "no Shield gate daemon is listening" in output
    assert "UNCHECKED" in output
    assert "--register-agent did:" in output, "the operator needs the DID to give the daemon"


def test_hooks_install_bcc_prints_no_shield_guidance(tmp_path, monkeypatch):
    for var in ("HERMES_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "INTEGRITY_PROFILE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "did_home"))
    root = tmp_path / "harness_root"
    root.mkdir()

    result = runner.invoke(app, ["hooks", "install", "--harness", "claude-code", "--gate", "bcc",
                                 "--profile-root", str(root)])

    assert result.exit_code == 0, result.output
    assert "Shield" not in result.output
