import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def launcher(tmp_path, monkeypatch, model_tables):
    path = Path(__file__).resolve().parents[1] / "scripts/run_crm_experiment.py"
    spec = importlib.util.spec_from_file_location("crm_launcher", path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr("harnesslens.service.config.ROOT", tmp_path)
    (tmp_path / "private.env").write_text("DEEPSEEK_API_KEY=local-test-only\n")
    source = tmp_path / "initial"; source.mkdir()
    (source / "AGENTS.md").write_text("Initial rules")
    profile = tmp_path / "local.toml"
    profile.write_text('schema="harnesslens.experiment.v1"\nbenchmark="crm"\nenv_file="private.env"\ninitial_harness="initial"\n' + model_tables)
    return module, profile


def test_default_launcher_checks_only_and_never_launches_models(launcher, monkeypatch):
    module, profile = launcher
    calls = []
    monkeypatch.setattr(module, "execute", lambda command, env, stage, directory: calls.append((stage, command)))
    module.run(profile_path=profile, identity="one")
    assert [stage for stage, _ in calls] == ["offline_preflight"]
    assert "--smoke" not in calls[0][1]


@pytest.mark.parametrize("selected", ["v0", "candidate-01"])
def test_launcher_runs_frozen_test_only_for_a_new_version(launcher, monkeypatch, selected):
    module, profile = launcher
    calls = []
    def fake(command, env, stage, directory):
        assert env["HAI_EXECUTION_API_KEY"] == "execution-test-only"
        assert env["HAI_ANALYSIS_API_KEY"] == "analysis-test-only"
        calls.append((stage, command))
        if stage == "train":
            from harnesslens.harnesses.initial_harness import freeze_initial_harness
            root = module.ROOT / "runs/train/one"
            freeze_initial_harness(run_root=root, cell="crmarenapro", source=module.ROOT / "initial")
            final = root / "submission/final.json"; final.parent.mkdir()
            final.write_text(json.dumps({"selected_version": selected}))
    monkeypatch.setattr(module, "execute", fake)
    module.run(profile_path=profile, identity="one", live=True)
    stages = [stage for stage, _ in calls]
    train_stages = ["offline_preflight", "paid_smoke", "train"]
    result = json.loads((module.ROOT / "runs/local_experiments/one/result.json").read_text())
    assert result["selected_equals_initial"] == (selected == "v0")
    if selected == "v0":
        assert stages == train_stages
        assert result["test_status"] == "skipped_unchanged"
        assert "test_run_id" not in result
    else:
        assert stages == [*train_stages, "test_initial", "test_selected"]
        baseline_args = calls[-2][1]
        initial_package = Path(baseline_args[baseline_args.index("--initial-harness") + 1])
        assert "Initial rules" in initial_package.read_text()


def test_launcher_stops_after_failed_smoke_without_training(launcher, monkeypatch):
    module, profile = launcher
    stages = []
    def fake(command, env, stage, directory):
        stages.append(stage)
        if stage == "paid_smoke": raise RuntimeError("provider unavailable")
    monkeypatch.setattr(module, "execute", fake)
    with pytest.raises(RuntimeError, match="unavailable"):
        module.run(profile_path=profile, identity="one", live=True)
    assert stages == ["offline_preflight", "paid_smoke"]
