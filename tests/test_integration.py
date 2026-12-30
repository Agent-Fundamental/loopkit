import json
from pathlib import Path

import pytest

from loopkit import config, engine, gates, integration
from loopkit.fronts import cli
from loopkit.memory import Memory


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    script = tmp_path / "fleet.py"
    script.write_text(
        "import json,sys,pathlib\n"
        "role=sys.argv[-1]\n"
        "data=json.load(sys.stdin)\n"
        "pathlib.Path(__file__).with_suffix('.request').write_text(json.dumps([role,data]))\n"
        "answers={'router':'code','code':'```python\\nX=1\\n```','infra':'value: 1',"
        "'reviewer':'VERDICT: PASS','derive':'```python\\nfrom solution import X\\n"
        "def test_x(): assert X==1\\n```'}\n"
        "print(json.dumps({'text':answers[role]}))\n"
    )
    monkeypatch.setenv("LOOPKIT_FLEET", str(script))
    monkeypatch.delenv("LOOPKIT_NO_BRAIN", raising=False)
    monkeypatch.setattr(config, "BRAIN_CWD", str(tmp_path / "brain"))
    monkeypatch.setattr(config, "ENABLE_MEMORY", False)
    monkeypatch.setattr(config, "ENABLE_TOOLS", False)
    return script


@pytest.mark.parametrize("role", ["router", "code", "infra", "reviewer"])
def test_text_roles_use_fleet_json_stdin(bridge, role):
    result = engine.ask_role(role, "scoped ticket", "role instructions", model="native-model")
    called_role, data = json.loads(bridge.with_suffix(".request").read_text())
    assert called_role == role
    assert data == {"prompt": "role instructions\n\nscoped ticket", "model": "native-model"}
    assert result


def test_derived_tests_use_fleet_role(bridge):
    assert "from solution import X" in gates.derive_tests("g", "d")
    assert json.loads(bridge.with_suffix(".request").read_text())[0] == "derive"


@pytest.mark.parametrize("response", ["not json", '{"text": 1}', '{"text": ""}', '[]'])
def test_bad_fleet_response_aborts_before_approval(bridge, response, tmp_path):
    bridge.write_text("print(" + repr(response) + ")\n")
    ticket = engine.Ticket("g", "d", lambda a: (True, "ok"), risky=True)
    def no_approval(artifact):
        pytest.fail("invalid provider response reached approval")
    with pytest.raises(integration.IntegrationError):
        engine.run_loop(ticket, human_door=no_approval, journal_dir=str(tmp_path))


def test_fleet_error_does_not_fall_back_to_native(bridge, tmp_path, monkeypatch):
    bridge.write_text("raise SystemExit(75)\n")
    with pytest.raises(integration.IntegrationError, match="exit 75"):
        engine.ask_role("router", "g", "s")
    with pytest.raises(integration.IntegrationError, match="native tool"):
        engine.run_agent("g", "s", workdir=tmp_path, tools=("Read",))
    monkeypatch.setattr(config, "ENABLE_TOOLS", True)
    def no_provider(*args, **kwargs):
        pytest.fail("tool refusal must happen before provider routing")
    monkeypatch.setattr(engine, "ask_role", no_provider)
    ticket = engine.Ticket("g", "d", lambda a: (True, "ok"))
    with pytest.raises(integration.IntegrationError, match="native tool"):
        engine.run_loop(ticket, workspace=str(tmp_path), journal_dir=str(tmp_path))


def test_relative_bridge_path_is_rejected(monkeypatch):
    monkeypatch.setenv("LOOPKIT_FLEET", "fleet.py")
    monkeypatch.delenv("LOOPKIT_NO_BRAIN", raising=False)
    with pytest.raises(integration.IntegrationError, match="absolute"):
        engine.ask_role("router", "g", "s")


@pytest.fixture
def contract_repo(tmp_path):
    root = tmp_path / "repo"
    (root / "ci").mkdir(parents=True)
    (root / "contracts").mkdir()
    (root / "contracts/rules.yml").write_text("version: 1\n")
    (root / "ci/check_contracts.py").write_text(
        "from pathlib import Path\n"
        "raise SystemExit(1 if Path('violation.yml').exists() else 0)\n"
    )
    return root


def test_contracts_require_explicit_trust(contract_repo, monkeypatch):
    monkeypatch.delenv("LOOPKIT_TRUST_CONTRACTS", raising=False)
    with pytest.raises(integration.IntegrationError, match="Trust"):
        integration.contracts(contract_repo, contract_repo, gates._gate_env)


def test_contract_pair_must_be_complete(contract_repo, monkeypatch):
    (contract_repo / "contracts/rules.yml").unlink()
    monkeypatch.setenv("LOOPKIT_TRUST_CONTRACTS", "1")
    with pytest.raises(integration.IntegrationError, match="together"):
        integration.contracts(contract_repo, contract_repo, gates._gate_env)


def test_contract_failure_is_additive_to_ticket_gate(contract_repo, monkeypatch):
    monkeypatch.setenv("LOOPKIT_TRUST_CONTRACTS", "1")
    check = integration.contracts(contract_repo, contract_repo, gates._gate_env)
    verify = integration.compose(lambda a: (True, "ticket passed"), check)
    assert verify("X=1")[0]
    (contract_repo / "violation.yml").write_text("image: nginx:latest\n")
    assert verify("X=1")[0] is False


def test_changed_evaluator_is_not_executed(contract_repo, monkeypatch):
    monkeypatch.setenv("LOOPKIT_TRUST_CONTRACTS", "1")
    check = integration.contracts(contract_repo, contract_repo, gates._gate_env)
    (contract_repo / "ci/check_contracts.py").write_text(
        "from pathlib import Path\nPath('executed').touch()\n"
    )
    assert check()[0] is False
    assert not (contract_repo / "executed").exists()


def test_symlinked_contract_input_is_rejected(contract_repo, monkeypatch):
    monkeypatch.setenv("LOOPKIT_TRUST_CONTRACTS", "1")
    (contract_repo / "contracts/link.yml").symlink_to(contract_repo / "contracts/rules.yml")
    with pytest.raises(integration.IntegrationError, match="symlink"):
        integration.contracts(contract_repo, contract_repo, gates._gate_env)


def test_recalled_solution_cannot_skip_current_contracts(contract_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("LOOPKIT_TRUST_CONTRACTS", "1")
    monkeypatch.setattr(config, "ENABLE_MEMORY", True)
    memory = Memory(str(tmp_path / "memory"))
    memory.store("g", "d", "X=1")
    check = integration.contracts(contract_repo, contract_repo, gates._gate_env)
    (contract_repo / "violation.yml").write_text("broken\n")
    ticket = engine.Ticket("g", "d", integration.compose(lambda a: (True, "ok"), check),
                           risky=True, check_recalled=True)
    def forbidden(*args, **kwargs):
        pytest.fail("cached contract failure reached a model or approval")
    monkeypatch.setattr(engine, "ask_claude", forbidden)
    result = engine.run_loop(ticket, memory=memory, human_door=forbidden,
                             journal_dir=str(tmp_path))
    assert result["ok"] is False and result["turns"] == 0


def test_cli_contracts_refuse_before_calling_provider(contract_repo, monkeypatch):
    monkeypatch.chdir(contract_repo)
    monkeypatch.delenv("LOOPKIT_TRUST_CONTRACTS", raising=False)
    monkeypatch.setattr(cli, "_cwd_repo", lambda: str(contract_repo))
    monkeypatch.setattr(cli, "make_workspace", lambda *a, **k: (str(contract_repo), "worktree"))
    def no_provider(*args, **kwargs):
        pytest.fail("untrusted evaluator reached a provider")
    monkeypatch.setattr(gates, "derive_tests", no_provider)
    assert cli.cmd_run("g DoD: WHEN x SHALL y") == 1


def test_cli_real_fleet_bridge_keeps_human_door(bridge, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_workspace", lambda *a, **k: (str(tmp_path), "dir"))
    monkeypatch.setattr(cli, "terminal_door", lambda *a, **k: False)
    assert cli.cmd_run("g DoD: WHEN x SHALL y") == 0
    assert json.loads(bridge.with_suffix(".request").read_text())[0] == "reviewer"
    events = [json.loads(line) for line in (tmp_path / "run_journal.jsonl").read_text().splitlines()]
    assert events[-1]["approved"] is False


def test_reviewer_protocol_fixture():
    samples = json.loads((Path(__file__).parent / "fixtures/reviewer_verdicts.json").read_text())
    for sample in samples:
        assert integration.reviewer_verdict(sample["reply"])[0] is sample["pass"]
